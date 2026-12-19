"""Tools exposed to the Gemini agent loop. Thin wrappers over TaskService / CalendarService.

execute_tool never raises. Every result has "ok" and, where relevant, "task_ids".
Dates in/out are ISO 8601 in Israel local time; the DB stores naive UTC.
"""
import json
import logging
import re
from datetime import datetime, timedelta, date as date_cls

import pytz
from google.genai import types

from ..models.database import db, Task

logger = logging.getLogger(__name__)

ISRAEL_TZ = pytz.timezone('Asia/Jerusalem')
CONFIRM_TOOLS = {"delete_tasks", "bulk_reschedule", "stop_recurring"}
_DAY_NAMES = ['sunday', 'monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday']
_TASK_DURATION_MIN = 30


# ---------------------------------------------------------------- helpers
def _task_service():
    from .. import app as app_module
    return app_module.task_service


def _calendar_service():
    ts = _task_service()
    return getattr(ts, 'calendar_service', None)


def _now_israel():
    return datetime.now(ISRAEL_TZ)


def _parse_local(value):
    """ISO string (Israel local unless it carries an offset) -> aware Israel datetime."""
    if value is None or value == "":
        return None
    dt = datetime.fromisoformat(str(value).strip().replace('Z', '+00:00'))
    if dt.tzinfo is None:
        return ISRAEL_TZ.localize(dt)
    return dt.astimezone(ISRAEL_TZ)


def _to_utc_naive(dt_israel):
    return dt_israel.astimezone(pytz.UTC).replace(tzinfo=None) if dt_israel else None


def _utc_naive_to_israel(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = pytz.UTC.localize(dt)
    return dt.astimezone(ISRAEL_TZ)


def _iso(dt):
    d = _utc_naive_to_israel(dt)
    return d.strftime('%Y-%m-%dT%H:%M') if d else None


def _task_dict(t):
    return {
        "id": t.id,
        "description": t.description,
        "due": _iso(t.due_date),
        "status": t.status,
        "recurring": bool(t.is_recurring or t.parent_recurring_id),
    }


def _day_bounds_utc(d: date_cls):
    start = ISRAEL_TZ.localize(datetime(d.year, d.month, d.day))
    end = ISRAEL_TZ.localize(datetime(d.year, d.month, d.day)) + timedelta(days=1)
    # normalize handles DST days
    end = ISRAEL_TZ.normalize(end)
    return start, end


def _own_task(user, task_id, recurring=None):
    try:
        tid = int(task_id)
    except (TypeError, ValueError):
        return None
    q = Task.query.filter_by(id=tid, user_id=user.id)
    if recurring is not None:
        q = q.filter_by(is_recurring=recurring)
    return q.first()


def _not_found():
    return {"ok": False, "error": "not found"}


def _tasks_result(tasks, **extra):
    out = {"ok": True, "tasks": [_task_dict(t) for t in tasks], "task_ids": [t.id for t in tasks]}
    out.update(extra)
    return out


# ---------------------------------------------------------------- tools
def find_tasks(user, query, status="pending", **_):
    ts = _task_service()
    q = Task.query.filter(Task.user_id == user.id, Task.is_recurring == False)  # noqa: E712
    if status and status != "all":
        q = q.filter(Task.status == status)
    tasks = q.all()
    matches = ts.fuzzy_matcher.find_best_matches(str(query), tasks, top_n=5)
    if not matches:
        needle = str(query).lower()
        matches = [(t, 50.0) for t in tasks if needle and needle in (t.description or '').lower()][:5]
    cands = []
    for t, score in matches:
        d = _task_dict(t)
        d["score"] = round(float(score), 1)
        cands.append(d)
    return {"ok": True, "candidates": cands, "task_ids": [c["id"] for c in cands]}


def _task_query(user, filter):
    """Query for a list filter, or None for an invalid filter."""
    now = datetime.utcnow()
    q = Task.query.filter(Task.user_id == user.id, Task.is_recurring == False)  # noqa: E712
    if filter == "completed":
        return q.filter(Task.status == "completed").order_by(Task.completed_at.desc())
    q = q.filter(Task.status == "pending")
    if filter == "today":
        s, e = _day_bounds_utc(_now_israel().date())
        q = q.filter(Task.due_date >= _to_utc_naive(s), Task.due_date < _to_utc_naive(e))
    elif filter == "overdue":
        q = q.filter(Task.due_date.isnot(None), Task.due_date < now)
    elif filter == "upcoming":
        q = q.filter(Task.due_date.isnot(None), Task.due_date >= now)
    elif filter == "no_date":
        q = q.filter(Task.due_date.is_(None))
    elif filter != "all":
        return None
    return q.order_by(Task.due_date.asc().nullslast(), Task.created_at.desc())


def list_tasks(user, filter="all", limit=20, **_):
    limit = max(1, min(int(limit or 20), 50))
    q = _task_query(user, filter)
    if q is None:
        return {"ok": False, "error": "invalid filter"}
    total = q.count()
    tasks = q.limit(limit).all()
    return _tasks_result(tasks, total=total)


_LIST_TITLES = {"today": "המשימות להיום", "overdue": "משימות באיחור", "upcoming": "משימות קרובות",
                "no_date": "משימות ללא תאריך", "all": "המשימות שלך"}


def show_task_list(user, filter="all", **_):
    """Ends the turn: code renders ONE numbered message and freezes the numbering as the shown list."""
    from . import recurring, task_ui
    if filter == "recurring":
        return {"ok": True, "reply": recurring.list_reply(user.id),
                "task_ids": [p.id for p in recurring.series_of(user.id)]}
    if filter == "completed":
        return {"ok": False, "error": "invalid filter"}
    q = _task_query(user, filter)
    if q is None:
        return {"ok": False, "error": "invalid filter"}
    total = q.count()
    tasks = q.limit(task_ui.LIST_MAX).all()
    if not tasks and filter != "all":
        reply = {"text": f"📋 אין {_LIST_TITLES[filter]}"}
    else:
        reply = task_ui.task_list_reply(user.id, tasks, _LIST_TITLES[filter], total=total)
    return {"ok": True, "reply": reply, "task_ids": [t.id for t in tasks]}


def create_task(user, description, due=None, reminder_minutes_before=None, **_):
    if not description or not str(description).strip():
        return {"ok": False, "error": "description required"}
    due_local = _parse_local(due)
    due_utc = _to_utc_naive(due_local)
    task = _task_service().create_task(user.id, str(description), due_utc)
    if reminder_minutes_before is not None and due_utc:
        task.reminder_date = due_utc - timedelta(minutes=int(reminder_minutes_before))
        db.session.commit()
    return _tasks_result([task], task=_task_dict(task))


def _next_start(time_str, days=None, day_of_month=None):
    """First occurrence (aware Israel dt) at HH:MM, today if still ahead, honoring days/day_of_month."""
    hh, mm = (int(x) for x in str(time_str or "09:00").split(":")[:2])
    now = _now_israel()
    for i in range(0, 400):
        d = (now + timedelta(days=i)).date()
        cand = ISRAEL_TZ.localize(datetime(d.year, d.month, d.day, hh, mm))
        if cand <= now:
            continue
        if days and _DAY_NAMES[(cand.weekday() + 1) % 7] not in days:
            continue
        if day_of_month and cand.day != int(day_of_month):
            continue
        return cand
    return ISRAEL_TZ.localize(datetime(now.year, now.month, now.day, hh, mm)) + timedelta(days=1)


def create_recurring_task(user, description, pattern, time="09:00", interval=1, days_of_week=None,
                          day_of_month=None, end_date=None, **_):
    if not description or not str(description).strip():
        return {"ok": False, "error": "description required"}
    days = [str(d).lower() for d in (days_of_week or [])] or None
    if pattern == "weekly" and days:
        pattern = "specific_days"
    if pattern == "specific_days" and not days:
        return {"ok": False, "error": "days_of_week required"}
    if pattern == "monthly" and not day_of_month:
        return {"ok": False, "error": "day_of_month required"}
    if pattern not in ('daily', 'weekly', 'specific_days', 'interval', 'monthly'):
        return {"ok": False, "error": "invalid pattern"}
    start = _next_start(time, days if pattern == "specific_days" else None,
                        day_of_month if pattern == "monthly" else None)
    end = _to_utc_naive(_parse_local(str(end_date)[:10] + "T23:59")) if end_date else None  # last day included
    task = _task_service().create_recurring_task(
        user_id=user.id, description=str(description), due_date=_to_utc_naive(start),
        recurrence_pattern=pattern, recurrence_interval=int(interval or 1),
        recurrence_days_of_week=days, recurrence_end_date=end,
        recurrence_day_of_month=int(day_of_month) if day_of_month else None)
    ids = [task.id] + [t.id for t in Task.query.filter_by(parent_recurring_id=task.id).all()]
    # start, not task.due_date: that one already moved on if the first instance was created just now
    return {"ok": True, "pattern_id": task.id, "first_due": _iso(_to_utc_naive(start)), "task_ids": ids,
            "description": task.description, "pattern_text": _task_service()._format_recurrence_pattern(task)}


def _int_list(v):
    if v is None or v == "":
        return []
    out = []
    for x in (v if isinstance(v, (list, tuple)) else [v]):
        try:
            i = int(x)
        except (TypeError, ValueError):
            continue
        if i not in out:
            out.append(i)
    return out


def _targets(user, numbers=None, task_ids=None):
    """-> (ordered unique ids, unresolved numbers). Numbers are positions in the list last shown to the user;
    all of them are resolved up front (before any mutation) against the frozen list."""
    from . import task_ui
    ids, missing = [], []
    for n in _int_list(numbers):
        tid = task_ui.resolve_number(user.id, n, _task_service())
        if tid is None:
            missing.append(n)
        elif tid not in ids:
            ids.append(tid)
    for i in _int_list(task_ids):
        if i not in ids:
            ids.append(i)
    return ids, missing


def update_task(user, task_id=None, description=None, due=None, number=None, **_):
    if task_id is None and number is not None:
        task_id, _missing = _targets(user, numbers=[number])
        task_id = task_id[0] if task_id else None
    task = _own_task(user, task_id)
    if not task:
        return _not_found()
    if description is None and due is None:
        return {"ok": False, "error": "nothing to update"}
    due_utc = _to_utc_naive(_parse_local(due)) if due else None
    ok, msg = _task_service().update_task(task.id, user.id, new_description=description, new_due_date=due_utc)
    if not ok:
        return {"ok": False, "error": "update failed", "detail": msg}
    db.session.refresh(task)
    return _tasks_result([task], task=_task_dict(task))


def _open_instances(user, ids):
    """A series id means its open instance when completing or postponing. -> (ids, failed items)"""
    from . import recurring
    out, failed = [], []
    for i in ids:
        p = _own_task(user, i, recurring=True)
        inst = recurring.open_instance(p) if p else None
        if p and not inst:
            failed.append({"id": p.id, "description": p.description, "due": None, "status": "failed",
                           "note": "אין כרגע פעם פתוחה של המשימה החוזרת הזו"})
        elif (inst.id if inst else i) not in out:
            out.append(inst.id if inst else i)
    return out, failed


def _batch(user, numbers, task_ids, act, missing_numbers=None, instances=False):
    """Resolve every target first, then run act(task) -> (status, detail) per item. Partial success is fine."""
    ids, missing = _targets(user, numbers, task_ids)
    ids, failed = _open_instances(user, ids) if instances else (ids, [])
    for n in _int_list(missing_numbers):
        if n not in missing:
            missing.append(n)
    if not ids and not missing and not failed:
        return {"ok": False, "error": "numbers or task_ids required"}
    items, missing_ids = failed, []
    for tid in ids:
        t = _own_task(user, tid)
        if not t:
            missing_ids.append(tid)
            continue
        it = {"id": t.id, "description": t.description, "due": _iso(t.due_date)}
        it["status"], it["detail"] = act(t)
        if it["status"] == "ok":  # reflect a changed due date (the row is gone after a delete)
            db.session.expire_all()
            row = db.session.get(Task, it["id"])
            it["due"] = _iso(row.due_date) if row else it["due"]
        items.append(it)
    good = [i["id"] for i in items if i["status"] in ("ok", "already")]
    return {"ok": any(i["status"] == "ok" for i in items), "items": items, "missing": missing,
            "missing_ids": missing_ids, "task_ids": good}


def complete_tasks(user, numbers=None, task_ids=None, **_):
    def _do_complete(t):
        if t.status == "completed":
            return "already", None
        ok, msg = _task_service().complete_task(t.id, user.id)
        return ("ok", None) if ok else ("failed", msg)
    res = _batch(user, numbers, task_ids, _do_complete, instances=True)
    for it in res.get("items", []):
        t = db.session.get(Task, it["id"]) if it["status"] == "ok" else None
        p = t.get_recurring_pattern() if t else None
        if p and p.status == "pending":
            it["next"] = _iso(p.due_date)
    return res


def delete_tasks(user, numbers=None, task_ids=None, missing_numbers=None, **_):
    def _do_delete(t):
        if t.is_recurring:  # a whole series: stop it together with its open instance
            ok, msg = _task_service().stop_recurring_series(t.id, user.id, delete_instances=True)
            return ("ok", None) if ok else ("failed", msg)
        ok, msg = _task_service().delete_task(t.id, user.id)
        return ("ok", None) if ok else ("failed", msg)
    return _batch(user, numbers, task_ids, _do_delete, missing_numbers)


def reschedule_tasks(user, due=None, numbers=None, task_ids=None, **_):
    try:
        due_utc = _to_utc_naive(_parse_local(due))
    except ValueError:
        due_utc = None
    if not due_utc:
        return {"ok": False, "error": "valid due required"}

    def _do_reschedule(t):
        if t.status == "completed":
            return "already", None
        ok, msg = _task_service().update_task(t.id, user.id, new_due_date=due_utc)
        return ("ok", None) if ok else ("failed", msg)
    return _batch(user, numbers, task_ids, _do_reschedule, instances=True)


def bulk_reschedule(user, filter, target, **_):
    ts = _task_service()
    if target != "next_hour":
        return {"ok": False, "error": "only target next_hour is supported"}
    if filter == "overdue":
        msg = ts.delay_all_overdue_to_next_hour(user.id)
    elif filter == "no_date":
        msg = ts.assign_due_date_to_dateless_tasks(user.id)
    else:
        return {"ok": False, "error": "unsupported filter"}
    return {"ok": True, "message": msg}


def _series_targets(user, args):
    """pattern_id / pattern_ids / numbers -> (unique own series, unresolved numbers)."""
    from . import recurring
    found, missing = [], _int_list(args.get("missing_numbers"))
    refs = [("id", i) for i in _int_list(args.get("pattern_ids")) + _int_list(args.get("pattern_id"))]
    refs += [("n", n) for n in _int_list(args.get("numbers")) + _int_list(args.get("number"))]
    for kind, v in refs:
        p = recurring.get(user.id, v) if kind == "id" else recurring.by_number(user.id, v)
        if p and p not in found:
            found.append(p)
        elif not p and v not in missing:
            missing.append(v)
    return found, missing


def stop_recurring(user, delete_instances=True, **args):
    ps, missing = _series_targets(user, args)
    if not ps:
        return _not_found()
    items = []
    for p in ps:
        it = {"id": p.id, "description": p.description, "due": None}
        if p.status not in ("pending", "paused"):
            it["status"] = "already"
        else:
            ok, _msg = _task_service().stop_recurring_series(p.id, user.id, delete_instances=bool(delete_instances))
            it["status"] = "ok" if ok else "failed"
        items.append(it)
    return {"ok": any(i["status"] == "ok" for i in items), "items": items, "missing": missing,
            "missing_ids": [], "task_ids": [i["id"] for i in items]}


def update_recurring(user, pattern_id=None, number=None, description=None, time=None, pattern=None, interval=None,
                     days_of_week=None, day_of_month=None, end_date=None, **_):
    from . import recurring
    ps, _missing = _series_targets(user, {"pattern_id": pattern_id, "number": number})
    p = ps[0] if ps and ps[0].status in recurring.ACTIVE else None
    if not p:
        return _not_found()
    if not any((description, time, pattern, interval, days_of_week, day_of_month, end_date)):
        return {"ok": False, "error": "nothing to update"}
    recurring.update(p, description=description, time=time, pattern=pattern, interval=interval, days=days_of_week,
                     day_of_month=day_of_month, end_date=end_date)
    return {"ok": True, "pattern_id": p.id, "description": p.description, "task_ids": [p.id],
            "pattern_text": recurring.schedule_text(p), "next_due": _iso(p.due_date)}


def manage_recurring(user, action=None, pattern_id=None, number=None, **_):
    from . import recurring
    ps, _missing = _series_targets(user, {"pattern_id": pattern_id, "number": number})
    if not ps or ps[0].status not in recurring.ACTIVE:
        return _not_found()
    if action not in ("pause", "resume", "skip", "once"):
        return {"ok": False, "error": "action must be pause, resume, skip or once"}
    reply = recurring.manage(ps[0], action)
    return {"ok": True, "receipt": reply["text"], "buttons": reply.get("buttons"), "task_ids": [ps[0].id]}


def _fetch_events(user, start_local, end_local):
    """Returns (events, error). events: [{title,start,end,all_day}] with aware Israel datetimes."""
    cal = _calendar_service()
    if cal is None or not getattr(user, 'google_calendar_enabled', False):
        return [], None
    try:
        raw = cal.fetch_events(user, start_local, end_local, fetch_all=True) or []
    except Exception as e:  # tolerate calendar failures
        logger.warning("calendar fetch failed: %s", e)
        return [], "calendar unavailable"
    out = []
    for ev in raw:
        if ev.get('transparency') == 'transparent' or ev.get('status') == 'cancelled':
            continue
        s, e = ev['start'], ev['end']
        out.append({"title": ev.get('title', ''), "start": s.astimezone(ISRAEL_TZ), "end": e.astimezone(ISRAEL_TZ)})
    return out, None


def _timed_tasks(user, start_local, end_local):
    return Task.query.filter(
        Task.user_id == user.id, Task.status == 'pending', Task.is_recurring == False,  # noqa: E712
        Task.due_date >= _to_utc_naive(start_local), Task.due_date < _to_utc_naive(end_local)
    ).order_by(Task.due_date.asc()).all()


def get_schedule(user, **kwargs):
    frm, to = kwargs.get('from'), kwargs.get('to')
    start = _parse_local(frm) or _now_israel().replace(hour=0, minute=0, second=0, microsecond=0)
    end = _parse_local(to) or (start + timedelta(days=1))
    if end <= start:
        return {"ok": False, "error": "invalid range"}
    tasks = _timed_tasks(user, start, end)[:50]
    events, err = _fetch_events(user, start, end)
    res = _tasks_result(tasks, events=[
        {"title": e["title"], "start": e["start"].strftime('%Y-%m-%dT%H:%M'),
         "end": e["end"].strftime('%Y-%m-%dT%H:%M')} for e in events[:50]])
    if err:
        res["calendar_error"] = err
    return res


def find_free_slots(user, date, min_minutes=30, work_hours_only=True, **_):
    d = _parse_local(date) if "T" in str(date) else None
    day = d.date() if d else datetime.strptime(str(date)[:10], '%Y-%m-%d').date()
    lo, hi = (9, 18) if work_hours_only else (8, 20)
    win_start = ISRAEL_TZ.localize(datetime(day.year, day.month, day.day, lo))
    win_end = ISRAEL_TZ.localize(datetime(day.year, day.month, day.day, hi))
    s, e = _day_bounds_utc(day)
    busy = []
    events, err = _fetch_events(user, s, e)
    busy += [(ev["start"], ev["end"]) for ev in events]
    for t in _timed_tasks(user, s, e):
        ts_ = _utc_naive_to_israel(t.due_date)
        busy.append((ts_, ts_ + timedelta(minutes=_TASK_DURATION_MIN)))
    busy.sort(key=lambda x: x[0])
    cursor = max(win_start, _now_israel()) if day == _now_israel().date() else win_start
    slots = []
    need = timedelta(minutes=int(min_minutes or 30))
    for bs, be in busy:
        if bs - cursor >= need and cursor < win_end:
            slots.append((cursor, min(bs, win_end)))
        cursor = max(cursor, be)
    if win_end - cursor >= need:
        slots.append((cursor, win_end))
    slots = [(a, b) for a, b in slots if b - a >= need][:6]
    res = {"ok": True, "date": day.isoformat(), "slots": [
        {"start": a.strftime('%H:%M'), "end": b.strftime('%H:%M'),
         "minutes": int((b - a).total_seconds() // 60)} for a, b in slots], "task_ids": []}
    if err:
        res["calendar_error"] = err
    return res


def get_stats(user, **_):
    stats = _task_service().get_task_stats(user.id)
    return {"ok": True, "stats": stats, "task_ids": []}


def ask_user_choice(user, **_):
    return {"ok": True, "ui": "list"}


# ---------------------------------------------------------------- guards against a misread request
# Any sign of a schedule, or of the user asking for a repeating task
_REPEAT_RE = re.compile(
    r"כו?ל\s+(?:ה|ב)?[-־]?(?:\d|יום|יומ|ימי|שבוע|חודש|שנה|שעה|בוקר|ערב|לילה|צהריים|פעם|סוף|ראשון|שני|שלישי|רביעי|חמישי"
    r"|שישי|שבת|[א-ו][׳'])|מי?די\s|יומי|שבועי|חודשי|פעם ב|פעמיי?ם ב|בימי|ימי\s|ימים\s"
    r"|(?:משימה|תזכורת|סדרה)\s+(?:חוזרת|קבועה)|ל(?:חוזרת|קבועה)|every|each|daily|weekly|monthly|recurring", re.I)
_ADD_RE = re.compile(r"^\W*(?:הוסף|הוסיפי|תוסיף|תוסיפי|להוסיף|צור|תיצור|תזכיר|תזכירי|משימה חדשה|add)\b", re.I)
_REMOVE_RE = re.compile(r"מחק|מחוק|עצור|עצרי|הפסק|תפסיק|בטל|הסר|תסיר|delete|stop|cancel", re.I)


def refuse_reason(name, text, context=""):
    """Why this call contradicts what the user wrote (told to the model, never to the user), or None."""
    if name == "create_recurring_task" and not _REPEAT_RE.search(f"{context}\n{text}"):
        return "The user gave no repeating schedule, so this is a ONE-TIME task: call create_task instead."
    if name in ("delete_tasks", "stop_recurring") and _ADD_RE.search(text) and not _REMOVE_RE.search(text):
        return "The user asked to ADD a task; nothing should be deleted or stopped. Call create_task with their text."
    return None


# ---------------------------------------------------------------- dispatch
_TOOLS = {
    "find_tasks": find_tasks, "list_tasks": list_tasks, "create_task": create_task,
    "create_recurring_task": create_recurring_task, "update_task": update_task,
    "complete_tasks": complete_tasks, "delete_tasks": delete_tasks, "reschedule_tasks": reschedule_tasks,
    "show_task_list": show_task_list, "bulk_reschedule": bulk_reschedule,
    "stop_recurring": stop_recurring, "update_recurring": update_recurring, "manage_recurring": manage_recurring,
    "get_schedule": get_schedule, "find_free_slots": find_free_slots, "get_stats": get_stats,
    "ask_user_choice": ask_user_choice,
}


def execute_tool(user, name: str, args: dict) -> dict:
    fn = _TOOLS.get(name)
    if fn is None:
        return {"ok": False, "error": "unknown tool"}
    try:
        return fn(user, **(dict(args or {})))
    except Exception as e:
        logger.exception("tool %s failed", name)
        try:
            db.session.rollback()
        except Exception:
            pass
        return {"ok": False, "error": (str(e) or type(e).__name__)[:200]}


def prepare_confirm(user, name, args):
    """Called when a confirmation is created. Numbers are resolved NOW into ids, so a list displayed in between
    cannot change the target. Returns (args, has_targets); no targets -> nothing to confirm."""
    args = dict(args or {})
    if name == "stop_recurring":
        ps, missing = _series_targets(user, args)
        ps = [p for p in ps if p.status in ("pending", "paused")]
        if not ps:
            return args, False
        return {"pattern_ids": [p.id for p in ps], "missing_numbers": missing,
                "delete_instances": args.get("delete_instances", True)}, True
    if name != "delete_tasks":
        return args, True
    ids, missing = _targets(user, args.get("numbers"), args.get("task_ids"))
    ids = [i for i in ids if _own_task(user, i)]
    for n in _int_list(args.get("missing_numbers")):
        if n not in missing:
            missing.append(n)
    return {"task_ids": ids, "missing_numbers": missing}, bool(ids)


def merge_confirm_args(a, b):
    """Several delete_tasks calls in one response -> one confirmation."""
    return {"task_ids": _int_list(a.get("task_ids")) + [i for i in _int_list(b.get("task_ids"))
                                                        if i not in _int_list(a.get("task_ids"))],
            "missing_numbers": _int_list(a.get("missing_numbers")) + [n for n in _int_list(b.get("missing_numbers"))
                                                                      if n not in _int_list(a.get("missing_numbers"))]}


def describe_action(name: str, args: dict, user) -> str:
    args = args or {}
    try:
        if name == "delete_tasks":
            if "task_ids" not in args:
                args, _ok = prepare_confirm(user, name, args)
            tasks = [t for t in (_own_task(user, i) for i in _int_list(args.get("task_ids"))) if t]
            if not tasks:
                return "למחוק את המשימות?"
            from . import task_ui
            head = "🗑️ למחוק את המשימה?" if len(tasks) == 1 else f"🗑️ למחוק {len(tasks)} משימות?"
            lines = [head]
            for t in tasks:
                note = (" (🔄 כל הסדרה)" if t.is_recurring
                        else " (🔄 רק הפעם הזו, הסדרה ממשיכה)" if t.parent_recurring_id else "")
                lines.append(f"• *{task_ui._clip(t.description)}*{note}")
            miss = _int_list(args.get("missing_numbers"))
            if miss:
                lines.append("⚠️ לא מצאתי משימה מספר " + ", ".join(str(n) for n in miss) + " ברשימה")
            return "\n".join(lines)
        if name == "complete_tasks":
            return f"✅ לסמן {len(_int_list(args.get('task_ids')))} משימות כבוצעו?"
        if name == "stop_recurring":
            from . import recurring, task_ui
            ps, _missing = _series_targets(user, args)
            head = "🛑 לעצור את המשימה החוזרת?" if len(ps) == 1 else f"🛑 לעצור {len(ps)} משימות חוזרות?"
            lines = [head] + [f"• *{task_ui._clip(p.description)}* ({recurring.schedule_text(p)})" for p in ps]
            if args.get("delete_instances", True) and any(recurring.open_instance(p) for p in ps):
                lines.append("גם הפעם הפתוחה תימחק מהרשימה.")
            return "\n".join(lines)
        if name == "bulk_reschedule":
            what = "המשימות שעבר זמנן" if args.get("filter") == "overdue" else "המשימות ללא תאריך"
            target = "לשעה הקרובה" if args.get("target") == "next_hour" else f"ל-{args.get('target')}"
            return f"להזיז את {what} {target}?"
    except Exception:
        pass
    return "לבצע את הפעולה?"


# ---------------------------------------------------------------- declarations
def _s(type_, description=None, **kw):
    return types.Schema(type=type_, description=description, **kw)


def _obj(props, required=None):
    return types.Schema(type="OBJECT", properties=props, required=required or [])


_STR, _INT, _BOOL = "STRING", "INTEGER", "BOOLEAN"
_DUE = "ISO 8601 local Israel time, e.g. 2026-12-15T10:00"
_NUMBERS = "Positions in the task list last shown to the user, exactly as the user said them"

TOOL_DECLARATIONS = [
    types.FunctionDeclaration(
        name="find_tasks",
        description="Fuzzy-search the user's tasks by text. Returns up to 5 candidates with ids and match score. Use before acting on a task whose id is unknown.",
        parameters=_obj({"query": _s(_STR, "Text to match against task descriptions"),
                         "status": _s(_STR, "pending (default), completed or all")}, ["query"])),
    types.FunctionDeclaration(
        name="list_tasks",
        description="List the user's tasks by filter.",
        parameters=_obj({"filter": _s(_STR, "today, overdue, upcoming, no_date, all or completed"),
                         "limit": _s(_INT, "Max tasks, default 20")}, ["filter"])),
    types.FunctionDeclaration(
        name="create_task",
        description="Create a one-time task, optionally with a due date and a reminder.",
        parameters=_obj({"description": _s(_STR), "due": _s(_STR, _DUE),
                         "reminder_minutes_before": _s(_INT, "Remind this many minutes before due")}, ["description"])),
    types.FunctionDeclaration(
        name="create_recurring_task",
        description="Create a recurring task series. ONLY when the user gives a repeating schedule (every day, every Monday, monthly...) or explicitly asks for a recurring task. Words like 'משימות חוזרות' inside the task's own text do not count.",
        parameters=_obj({"description": _s(_STR),
                         "pattern": _s(_STR, "daily, weekly, specific_days, interval or monthly"),
                         "time": _s(_STR, "HH:MM local time"),
                         "interval": _s(_INT, "Every N days (pattern=interval) or every N weeks (weekly / specific_days). Default 1"),
                         "days_of_week": _s("ARRAY", "English lowercase day names, e.g. monday", items=_s(_STR)),
                         "day_of_month": _s(_INT, "1-31, for monthly"),
                         "end_date": _s(_STR, "ISO date when the series ends")}, ["description", "pattern", "time"])),
    types.FunctionDeclaration(
        name="update_task",
        description="Change ONE task's description and/or due date. Identify it by task_id or number (position in the list last shown).",
        parameters=_obj({"task_id": _s(_INT), "number": _s(_INT, "Position in the list last shown to the user"),
                         "description": _s(_STR), "due": _s(_STR, _DUE)})),
    types.FunctionDeclaration(
        name="complete_tasks",
        description="Mark one or more tasks as done in ONE call. Put every number the user said in `numbers`.",
        parameters=_obj({"numbers": _s("ARRAY", _NUMBERS, items=_s(_INT)),
                         "task_ids": _s("ARRAY", "Task ids (from tools or Recently touched tasks)", items=_s(_INT))})),
    types.FunctionDeclaration(
        name="delete_tasks",
        description="Delete one or more tasks in ONE call. Requires user confirmation (asked automatically).",
        parameters=_obj({"numbers": _s("ARRAY", _NUMBERS, items=_s(_INT)),
                         "task_ids": _s("ARRAY", "Task ids", items=_s(_INT))})),
    types.FunctionDeclaration(
        name="reschedule_tasks",
        description="Move one or more tasks to a new due date/time in ONE call.",
        parameters=_obj({"numbers": _s("ARRAY", _NUMBERS, items=_s(_INT)),
                         "task_ids": _s("ARRAY", "Task ids", items=_s(_INT)),
                         "due": _s(_STR, _DUE)}, ["due"])),
    types.FunctionDeclaration(
        name="show_task_list",
        description="Show the user their numbered task list. Ends the turn; the code renders the list. Never write a numbered list yourself.",
        parameters=_obj({"filter": _s(_STR, "today, overdue, upcoming, no_date, all, or recurring for the list of recurring series")}, ["filter"])),
    types.FunctionDeclaration(
        name="bulk_reschedule",
        description="Move all overdue or dateless tasks to the next full hour. Requires user confirmation.",
        parameters=_obj({"filter": _s(_STR, "overdue or no_date"),
                         "target": _s(_STR, "next_hour")}, ["filter", "target"])),
    types.FunctionDeclaration(
        name="stop_recurring",
        description="Stop one or more recurring series in ONE call. Requires user confirmation (asked automatically).",
        parameters=_obj({"pattern_ids": _s("ARRAY", "Series ids", items=_s(_INT)),
                         "numbers": _s("ARRAY", _NUMBERS, items=_s(_INT)),
                         "delete_instances": _s(_BOOL, "Default true: the open occurrence is removed too")})),
    types.FunctionDeclaration(
        name="manage_recurring",
        description="Pause or resume a recurring series, skip only its next occurrence, or turn it into one ordinary (non-recurring) task.",
        parameters=_obj({"action": _s(_STR, "pause, resume, skip or once (= make it a regular one-time task)"),
                         "pattern_id": _s(_INT), "number": _s(_INT, "Position in the list last shown to the user")},
                        ["action"])),
    types.FunctionDeclaration(
        name="update_recurring",
        description="Update a recurring series (description, time of day, pattern, interval, days, end date).",
        parameters=_obj({"pattern_id": _s(_INT), "number": _s(_INT, "Position in the list last shown to the user"),
                         "description": _s(_STR), "time": _s(_STR, "HH:MM"),
                         "pattern": _s(_STR, "daily, weekly, specific_days, interval or monthly"), "interval": _s(_INT),
                         "days_of_week": _s("ARRAY", items=_s(_STR)), "day_of_month": _s(_INT),
                         "end_date": _s(_STR, "ISO date")})),
    types.FunctionDeclaration(
        name="get_schedule",
        description="Tasks and calendar events between two times.",
        parameters=_obj({"from": _s(_STR, _DUE), "to": _s(_STR, _DUE)}, ["from", "to"])),
    types.FunctionDeclaration(
        name="find_free_slots",
        description="Find free time gaps on a date, from calendar events and timed tasks (max 6).",
        parameters=_obj({"date": _s(_STR, "YYYY-MM-DD"), "min_minutes": _s(_INT, "Default 30"),
                         "work_hours_only": _s(_BOOL, "09:00-18:00 if true (default), else 08:00-20:00")}, ["date"])),
    types.FunctionDeclaration(
        name="get_stats", description="Task statistics: totals, due today, overdue, completion rate.",
        parameters=_obj({})),
    types.FunctionDeclaration(
        name="ask_user_choice",
        description="Ask the user a question with tappable answers when the request is ambiguous: up to 3 short options become buttons, more become a list. Ends the turn.",
        parameters=_obj({"question": _s(_STR),
                         "options": _s("ARRAY", items=_obj({"id": _s(_STR), "title": _s(_STR, "Max 24 chars"),
                                                            "description": _s(_STR)}, ["id", "title"]))},
                        ["question", "options"])),
]

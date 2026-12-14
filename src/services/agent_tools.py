"""Tools exposed to the Gemini agent loop. Thin wrappers over TaskService / CalendarService.

execute_tool never raises. Every result has "ok" and, where relevant, "task_ids".
Dates in/out are ISO 8601 in Israel local time; the DB stores naive UTC.
"""
import json
import logging
from datetime import datetime, timedelta, date as date_cls

import pytz
from google.genai import types

from ..models.database import db, Task

logger = logging.getLogger(__name__)

ISRAEL_TZ = pytz.timezone('Asia/Jerusalem')
CONFIRM_TOOLS = {"delete_task", "bulk_reschedule", "stop_recurring"}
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


def list_tasks(user, filter="all", limit=20, **_):
    limit = max(1, min(int(limit or 20), 50))
    now = datetime.utcnow()
    q = Task.query.filter(Task.user_id == user.id, Task.is_recurring == False)  # noqa: E712
    if filter == "completed":
        q = q.filter(Task.status == "completed").order_by(Task.completed_at.desc())
    else:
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
            return {"ok": False, "error": "invalid filter"}
        q = q.order_by(Task.due_date.asc().nullslast(), Task.created_at.desc())
    total = q.count()
    tasks = q.limit(limit).all()
    return _tasks_result(tasks, total=total)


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
    end = _to_utc_naive(_parse_local(end_date)) if end_date else None
    task = _task_service().create_recurring_task(
        user_id=user.id, description=str(description), due_date=_to_utc_naive(start),
        recurrence_pattern=pattern, recurrence_interval=int(interval or 1),
        recurrence_days_of_week=days, recurrence_end_date=end,
        recurrence_day_of_month=int(day_of_month) if day_of_month else None)
    ids = [task.id] + [t.id for t in Task.query.filter_by(parent_recurring_id=task.id).all()]
    return {"ok": True, "pattern_id": task.id, "first_due": _iso(task.due_date), "task_ids": ids}


def update_task(user, task_id, description=None, due=None, **_):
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


def complete_task(user, task_id, **_):
    task = _own_task(user, task_id)
    if not task:
        return _not_found()
    desc = task.description
    ok, msg = _task_service().complete_task(task.id, user.id)
    if not ok:
        return {"ok": False, "error": "complete failed", "detail": msg}
    return {"ok": True, "completed": {"id": task.id, "description": desc}, "task_ids": [task.id]}


def delete_task(user, task_id, **_):
    task = _own_task(user, task_id)
    if not task:
        return _not_found()
    desc = task.description
    tid = task.id
    ok, msg = _task_service().delete_task(tid, user.id)
    if not ok:
        return {"ok": False, "error": "delete failed", "detail": msg}
    return {"ok": True, "deleted": {"id": tid, "description": desc}, "task_ids": [tid]}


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


def stop_recurring(user, pattern_id, delete_instances=False, **_):
    p = _own_task(user, pattern_id, recurring=True)
    if not p:
        return _not_found()
    ok, msg = _task_service().stop_recurring_series(p.id, user.id, delete_instances=bool(delete_instances))
    if not ok:
        return {"ok": False, "error": "stop failed", "detail": msg}
    return {"ok": True, "stopped": {"id": p.id, "description": p.description}, "task_ids": [p.id]}


def update_recurring(user, pattern_id, description=None, time=None, pattern=None, interval=None,
                     days_of_week=None, end_date=None, **_):
    p = _own_task(user, pattern_id, recurring=True)
    if not p:
        return _not_found()
    data = {}
    if description:
        data['new_description'] = description
    if time:
        hh, mm = (int(x) for x in str(time).split(":")[:2])
        base = _utc_naive_to_israel(p.due_date) or _now_israel()
        new = ISRAEL_TZ.localize(datetime(base.year, base.month, base.day, hh, mm))
        data['due_date'] = new.strftime('%Y-%m-%d %H:%M')
    if pattern:
        data['recurrence_pattern'] = pattern
    if interval is not None:
        data['recurrence_interval'] = interval
    if days_of_week:
        data['recurrence_days_of_week'] = [str(d).lower() for d in days_of_week]
    if end_date:
        data['recurrence_end_date'] = str(end_date)[:10]
    if not data:
        return {"ok": False, "error": "nothing to update"}
    ok, msg = _task_service().update_recurring_pattern(p.id, user.id, data)
    if not ok:
        return {"ok": False, "error": "update failed", "detail": msg}
    return {"ok": True, "pattern_id": p.id, "task_ids": [p.id]}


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


# ---------------------------------------------------------------- dispatch
_TOOLS = {
    "find_tasks": find_tasks, "list_tasks": list_tasks, "create_task": create_task,
    "create_recurring_task": create_recurring_task, "update_task": update_task,
    "complete_task": complete_task, "delete_task": delete_task, "bulk_reschedule": bulk_reschedule,
    "stop_recurring": stop_recurring, "update_recurring": update_recurring,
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


def describe_action(name: str, args: dict, user) -> str:
    args = args or {}
    try:
        if name == "delete_task":
            t = _own_task(user, args.get("task_id"))
            return f"למחוק את המשימה '{t.description}'?" if t else "למחוק את המשימה?"
        if name == "stop_recurring":
            t = _own_task(user, args.get("pattern_id"), recurring=True)
            extra = " ולמחוק גם את המופעים הקרובים" if args.get("delete_instances") else ""
            return f"להפסיק את המשימה החוזרת '{t.description}'{extra}?" if t else "להפסיק את המשימה החוזרת?"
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
        description="Create a recurring task series.",
        parameters=_obj({"description": _s(_STR),
                         "pattern": _s(_STR, "daily, weekly, specific_days, interval or monthly"),
                         "time": _s(_STR, "HH:MM local time"),
                         "interval": _s(_INT, "Every N days (pattern=interval)"),
                         "days_of_week": _s("ARRAY", "English lowercase day names, e.g. monday", items=_s(_STR)),
                         "day_of_month": _s(_INT, "1-31, for monthly"),
                         "end_date": _s(_STR, "ISO date when the series ends")}, ["description", "pattern", "time"])),
    types.FunctionDeclaration(
        name="update_task",
        description="Change a task's description and/or due date (also used to reschedule).",
        parameters=_obj({"task_id": _s(_INT), "description": _s(_STR), "due": _s(_STR, _DUE)}, ["task_id"])),
    types.FunctionDeclaration(
        name="complete_task", description="Mark a task as done.",
        parameters=_obj({"task_id": _s(_INT)}, ["task_id"])),
    types.FunctionDeclaration(
        name="delete_task", description="Delete a task. Requires user confirmation.",
        parameters=_obj({"task_id": _s(_INT)}, ["task_id"])),
    types.FunctionDeclaration(
        name="bulk_reschedule",
        description="Move all overdue or dateless tasks to the next full hour. Requires user confirmation.",
        parameters=_obj({"filter": _s(_STR, "overdue or no_date"),
                         "target": _s(_STR, "next_hour")}, ["filter", "target"])),
    types.FunctionDeclaration(
        name="stop_recurring", description="Stop a recurring series. Requires user confirmation.",
        parameters=_obj({"pattern_id": _s(_INT), "delete_instances": _s(_BOOL, "Also delete pending instances")},
                        ["pattern_id"])),
    types.FunctionDeclaration(
        name="update_recurring",
        description="Update a recurring series (description, time of day, pattern, interval, days, end date).",
        parameters=_obj({"pattern_id": _s(_INT), "description": _s(_STR), "time": _s(_STR, "HH:MM"),
                         "pattern": _s(_STR), "interval": _s(_INT),
                         "days_of_week": _s("ARRAY", items=_s(_STR)), "end_date": _s(_STR)}, ["pattern_id"])),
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
        description="Show the user a list of options to pick from when the request is ambiguous. Ends the turn.",
        parameters=_obj({"question": _s(_STR),
                         "options": _s("ARRAY", items=_obj({"id": _s(_STR), "title": _s(_STR, "Max 24 chars"),
                                                            "description": _s(_STR)}, ["id", "title"]))},
                        ["question", "options"])),
]

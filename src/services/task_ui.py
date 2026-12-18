"""Shared task UI helpers: the frozen "shown list" numbering, receipts, list replies, fast-path parsing.

The shown list is the numbered pending list the user last saw. Its numbering is FROZEN: completing,
deleting or creating tasks never renumbers it; only displaying a new numbered list replaces it.
"""
import re
import secrets
import unicodedata
from datetime import datetime, timedelta

import pytz

from . import state_store

IL = pytz.timezone('Asia/Jerusalem')
SHOWN_TTL = 24 * 3600
UNDO_TTL = 24 * 3600
LIST_MAX = 100  # tasks in one list message (long text is split by the sender)
MENU_PAGE = 8  # WhatsApp allows 10 menu rows: 8 tasks + "more" + "all"
FOOTER = 'אפשר לכתוב למשל: "5 ו-6 הושלמו"'
EMPTY_TEXT = "📋 אין לך משימות פתוחות 🎉\nכתוב לי מה לעשות, למשל: \"להתקשר לאמא מחר ב-15:00\""


# ---------------------------------------------------------------- frozen shown list
def _key(user_id):
    return f"shown_list:{user_id}"


def save_shown_list(user_id, ids):
    state_store.put(_key(user_id), [int(i) for i in ids], SHOWN_TTL)


def get_shown_list(user_id):
    v = state_store.get(_key(user_id))
    return [int(i) for i in v] if isinstance(v, list) else None


def _snapshot(user_id, ts=None):
    if ts is None:
        from .. import app as app_module
        ts = app_module.task_service
    ids = [t.id for t in ts.get_user_tasks(user_id, status='pending', limit=100)]
    save_shown_list(user_id, ids)
    return ids


def _own_id(user_id, task_id):
    from ..models.database import Task
    if not isinstance(task_id, int) or not (0 < task_id < 2 ** 31):
        return None
    t = Task.query.filter_by(id=task_id, user_id=user_id).first()
    return t.id if t else None


def resolve_number(user_id, n, ts=None, allow_id=False):
    """Position n in the list last shown -> task id, else None.
    allow_id (old pipeline only, its parser may pass real ids): beyond the list, n may be an own task id."""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return None
    ids = get_shown_list(user_id)
    if ids is None:  # restart/expired: freeze the current pending order now
        ids = _snapshot(user_id, ts)
    if 1 <= n <= len(ids):
        return _own_id(user_id, ids[n - 1])
    return _own_id(user_id, n) if allow_id else None


# ---------------------------------------------------------------- dates
def _local(dt_utc):
    if dt_utc.tzinfo is None:
        dt_utc = pytz.UTC.localize(dt_utc)
    return dt_utc.astimezone(IL)


def when_label(local_dt):
    """'מחר, 18/12 בשעה 15:00' (aware or naive Israel datetime)."""
    today = datetime.now(IL).date()
    d = local_dt.date()
    date = local_dt.strftime('%d/%m')
    if d == today:
        date = f"היום, {date}"
    elif d == today + timedelta(days=1):
        date = f"מחר, {date}"
    return f"{date} בשעה {local_dt.strftime('%H:%M')}"


def iso_label(iso):
    """'2026-12-18T15:00' (Israel local) -> label, or 'ללא תאריך'."""
    if not iso:
        return "ללא תאריך"
    try:
        return when_label(datetime.strptime(str(iso)[:16], '%Y-%m-%dT%H:%M'))
    except ValueError:
        return "ללא תאריך"


def list_date_line(due_utc):
    if not due_utc:
        return ""
    local = _local(due_utc)
    hm, dm = local.strftime('%H:%M'), local.strftime('%d/%m')
    today = datetime.now(IL).date()
    if due_utc < datetime.utcnow():
        return f"⚠️ באיחור · {dm} {hm}"
    if local.date() == today:
        return f"🔥 היום {hm}"
    if local.date() == today + timedelta(days=1):
        return f"🔥 מחר {hm}"
    return f"📅 {dm} {hm}"


# ---------------------------------------------------------------- list replies
def _clip(s, n=200):
    s = " ".join(str(s or "").replace("*", "").split())
    return s if len(s) <= n else s[:n - 1] + "…"


def _bold(s):
    return f"*{_clip(s)}*"


NEW_TASK_TEXT = '📝 מה המשימה?\nכתוב או הקלט, למשל: "להתקשר לאמא מחר ב-15:00"'


def task_list_reply(user_id, tasks, title="המשימות שלך", total=None, save=True):
    """ONE message with a numbered list (+ a menu to pick a task). Saves the shown list (frozen numbering)."""
    if not tasks:
        return {"text": EMPTY_TEXT}
    shown = list(tasks)[:LIST_MAX]
    if save:
        save_shown_list(user_id, [t.id for t in shown])
    total = total if total is not None else len(tasks)
    lines = [f"📋 *{title} ({total}):*", ""]
    for i, t in enumerate(shown, 1):
        lines.append(f"{i}. {'🔄 ' if t.parent_recurring_id else ''}{_clip(t.description)}")
        dl = list_date_line(t.due_date)
        if dl:
            lines.append(dl)
        lines.append("")  # blank line between tasks
    if total > len(shown):
        lines += [f"… ועוד {total - len(shown)} משימות", ""]
    lines.append(FOOTER)
    return {
        "text": "\n".join(lines),
        "list": {"button": "בחר משימה", "rows": _menu_rows(list(enumerate(shown, 1)), 0)},
    }


def _menu_rows(numbered, page):
    """One menu page of (number, task) pairs, plus rows for the next page and for acting on all of them."""
    pages = max(1, -(-len(numbered) // MENU_PAGE))
    page = page if 0 <= page < pages else 0
    rows = [_row(n, t) for n, t in numbered[page * MENU_PAGE:(page + 1) * MENU_PAGE]]
    if pages > 1:
        last = page == pages - 1
        rows.append({"id": f"task:page:{0 if last else page + 1}", "title": "⏮️ חזרה להתחלה" if last else "➡️ עוד משימות",
                     "description": f"עמוד {page + 1} מתוך {pages}"})
    if len(numbered) > 1:
        rows.append({"id": "task:all:0", "title": "☑️ בחירת הכול", "description": f"כל {len(numbered)} המשימות ברשימה"})
    return rows


def shown_pending(user_id):
    """(number, task) pairs of the shown list that are still open; numbers stay frozen."""
    from ..models.database import Task
    ids = get_shown_list(user_id)
    if ids is None:
        ids = _snapshot(user_id)
    rows = {t.id: t for t in Task.query.filter(Task.id.in_(ids), Task.user_id == user_id,
                                               Task.status == 'pending').all()} if ids else {}
    return [(n, rows[i]) for n, i in enumerate(ids, 1) if i in rows]


def menu_page_reply(user_id, page):
    numbered = shown_pending(user_id)
    if not numbered:
        return {"text": EMPTY_TEXT}
    return {"text": "📋 בחר משימה מהרשימה:", "list": {"button": "בחר משימה", "rows": _menu_rows(numbered, page)}}


def select_all_reply(user_id):
    count = len(shown_pending(user_id))
    if not count:
        return {"text": EMPTY_TEXT}
    return {"text": f"☑️ נבחרו כל המשימות ברשימה ({count}). מה לעשות?",
            "buttons": [{"id": "task:alldone:0", "title": "✅ סמן הכול כבוצע"},
                        {"id": "task:alldelete:0", "title": "🗑️ מחק הכול"},
                        {"id": "tasks", "title": "📋 חזרה לרשימה"}]}


def _row(n, t):
    row = {"id": f"task:menu:{t.id}", "title": _clip(f"{n}. {t.description}", 24)}
    dl = list_date_line(t.due_date)
    if dl:
        row["description"] = dl[:72]
    return row


# ---------------------------------------------------------------- receipts
MUTATING = {"create_task", "create_recurring_task", "update_task", "complete_tasks", "delete_tasks",
            "reschedule_tasks", "bulk_reschedule", "stop_recurring", "update_recurring"}
_VERBS = {"complete_tasks": "להשלים", "delete_tasks": "למחוק", "reschedule_tasks": "לדחות"}
_BATCH_OK = {"complete_tasks": "completed", "delete_tasks": "deleted", "reschedule_tasks": "rescheduled"}


def events_from_result(name, args, result):
    """Turn one mutating tool result into receipt events (built by code, never by the model)."""
    if name not in MUTATING or not isinstance(result, dict):
        return []
    ev = []
    if name in _BATCH_OK and "items" in result:
        for it in result["items"]:
            st = it.get("status")
            kind = _BATCH_OK[name] if st == "ok" else "already" if st == "already" else "failed"
            ev.append({"kind": kind, "id": it.get("id"), "description": it.get("description", ""),
                       "due": it.get("due"), "verb": _VERBS[name], "detail": it.get("detail")})
        miss = list(result.get("missing") or [])
        miss_ids = list(result.get("missing_ids") or [])
        if miss or miss_ids:
            ev.append({"kind": "missing", "numbers": miss, "ids": miss_ids})
        return ev
    if not result.get("ok"):
        detail = result.get("detail")
        if result.get("error") == "not found":
            return [{"kind": "text", "text": "⚠️ לא מצאתי את המשימה"}]
        txt = detail if isinstance(detail, str) and detail.startswith("❌") else "❌ לא הצלחתי לבצע את הפעולה"
        return [{"kind": "text", "text": txt}]
    if name == "create_task":
        t = result.get("task") or {}
        return [{"kind": "created", "id": t.get("id"), "description": t.get("description", ""), "due": t.get("due")}]
    if name == "create_recurring_task":
        return [{"kind": "created_rec", "id": result.get("pattern_id"), "description": result.get("description", ""),
                 "pattern": result.get("pattern_text", ""), "due": result.get("first_due")}]
    if name == "update_task":
        t = result.get("task") or {}
        return [{"kind": "updated", "id": t.get("id"), "description": t.get("description", ""), "due": t.get("due")}]
    if name == "update_recurring":
        return [{"kind": "updated_rec", "id": result.get("pattern_id"), "description": result.get("description", "")}]
    if name == "stop_recurring":
        s = result.get("stopped") or {}
        return [{"kind": "stopped", "id": s.get("id"), "description": s.get("description", "")}]
    if name == "bulk_reschedule":
        return [{"kind": "text", "text": str(result.get("message") or "✅ בוצע")}]
    return []


# kind -> (icon, singular verb, plural header, per-item suffix)
_GROUPS = [
    ("created", "📝", "נוצרה", "נוצרו"),
    ("completed", "✅", "הושלמה", "הושלמו"),
    ("rescheduled", "⏰", "נדחתה", "נדחו"),
    ("updated", "✏️", "עודכנה", "עודכנו"),
    ("deleted", "🗑️", "נמחקה", "נמחקו"),
    ("reopened", "↩️", "הסימון בוטל", "הסימון בוטל ל-"),
]


def render_events(events):
    by = {}
    for e in events:
        by.setdefault(e["kind"], []).append(e)
    out = []
    for e in by.get("text", []):
        out.append(e["text"])
    for kind, icon, one, many in _GROUPS:
        items = by.get(kind)
        if not items:
            continue
        if len(items) == 1:
            e = items[0]
            line = f"{icon} {one}: {_bold(e['description'])}"
            if kind == "created":
                line += f"\n📅 {iso_label(e.get('due'))}"
            elif kind == "rescheduled":
                line += f" ← {iso_label(e.get('due'))}"
            elif kind == "updated" and e.get("due"):
                line += f"\n📅 {iso_label(e['due'])}"
            out.append(line)
            continue
        head = f"{icon} {many} {len(items)} משימות:" if kind != "reopened" else f"{icon} {many}{len(items)} משימות:"
        rows = []
        for e in items:
            row = f"• {_bold(e['description'])}"
            if kind == "created":
                row += f" — {iso_label(e.get('due'))}"
            elif kind == "rescheduled":
                row += f" ← {iso_label(e.get('due'))}"
            rows.append(row)
        out.append(head + "\n" + "\n".join(rows))
    for e in by.get("created_rec", []):
        line = f"🔄 נוצרה משימה חוזרת: {_bold(e['description'])}"
        if e.get("pattern"):
            line += f"\n{e['pattern']}"
        if e.get("due"):
            line += f"\n📅 מופע ראשון: {iso_label(e['due'])}"
        out.append(line)
    for e in by.get("updated_rec", []):
        out.append(f"✏️ עודכנה משימה חוזרת: {_bold(e['description'])}")
    for e in by.get("stopped", []):
        out.append(f"🛑 המשימה החוזרת נעצרה: {_bold(e['description'])}")
    for e in by.get("already", []):
        out.append(f"ℹ️ כבר הושלמה: {_bold(e['description'])}")
    for e in by.get("failed", []):
        out.append(f"❌ לא הצלחתי {e.get('verb') or 'לבצע'}: {_bold(e['description'])}")
    nums = sorted({n for e in by.get("missing", []) for n in e.get("numbers", [])})
    ids = sorted({n for e in by.get("missing", []) for n in e.get("ids", [])})
    if nums:
        out.append(f"⚠️ לא מצאתי משימה מספר {nums[0]} ברשימה" if len(nums) == 1
                   else f"⚠️ לא מצאתי משימות מספר {', '.join(str(n) for n in nums)} ברשימה")
    if ids:
        out.append("⚠️ לא מצאתי את המשימה" if len(ids) == 1 else f"⚠️ לא מצאתי {len(ids)} משימות")
    return "\n\n".join(out)


def build_receipt_reply(user_id, events):
    """Receipts text + buttons: undo after completions, a question or quick actions after creating one task."""
    reply = {"text": render_events(events)}
    done = [e["id"] for e in events if e["kind"] == "completed" and e.get("id")]
    if done:
        token = secrets.token_hex(4)
        state_store.put(f"undo:{token}", {"user_id": user_id, "ids": done}, UNDO_TTL)
        reply["buttons"] = [{"id": f"undo:{token}", "title": "↩️ ביטול סימון"},
                            {"id": "tasks", "title": "📋 הרשימה שלי"}]
    elif len(events) == 1 and events[0]["kind"] == "created" and events[0].get("id"):
        tid = events[0]["id"]
        if not events[0].get("due"):  # no date given: ask, answers are buttons
            reply["text"] += "\n\n⏰ מתי להזכיר לך?"
            reply["buttons"] = [{"id": f"task:hour:{tid}", "title": "⏰ בעוד שעה"},
                                {"id": f"task:tomorrow:{tid}", "title": "📅 מחר"},
                                {"id": f"task:nodate:{tid}", "title": "בלי תזכורת"}]
            return reply
        reply["buttons"] = [{"id": f"task:done:{tid}", "title": "✅ בוצע"},
                            {"id": f"task:tomorrow:{tid}", "title": "📅 למחר"},
                            {"id": f"task:delete:{tid}", "title": "🗑️ מחיקה"}]
    return reply


def get_undo(token, user_id):
    """Single use: returns the completed ids for this user's token, or None."""
    key = f"undo:{token}"
    rec = state_store.get(key)
    if not rec or rec.get("user_id") != user_id:
        return None
    state_store.delete(key)
    return [int(i) for i in rec.get("ids", [])]


# ---------------------------------------------------------------- fast path ("5 וגם 6 הושלמו")
_DONE_WORDS = {"סיימתי", "סיימנו", "השלמתי", "השלמנו", "הושלם", "הושלמה", "הושלמו", "בוצע", "בוצעה", "בוצעו",
               "עשיתי", "עשינו", "סיים", "סיימה", "סמן", "סמני", "כבוצע", "כבוצעו", "כהושלם", "כהושלמו", "כהושלמה"}
_FILLERS = {"משימה", "משימות", "מספר", "את", "גם", "וגם", "ו", "מס"}
_BIDI = dict.fromkeys(map(ord, "\u200f\u200e\ufeff\u202a\u202b\u202c\u202d"), None)


def parse_fast_complete(text):
    """Only completion words + fillers + numbers -> list of numbers; anything else -> None (goes to the agent)."""
    if not text or not isinstance(text, str):
        return None
    s = unicodedata.normalize('NFC', text).translate(_BIDI).strip().lower()
    s = re.sub(r'(?<!\w)ו-?(?=\d)', ' ', s)  # "ו-7" / "ו7"
    s = re.sub(r'[,+،&]', ' ', s)
    if re.search(r'^\D*\d+\s+משימות\b\D*$', s):  # "סיימתי 2 משימות" is a count, not list number 2
        return None
    nums, has_word = [], False
    for tok in s.split():
        t = tok.strip('.!?:;"\'()')
        if re.fullmatch(r'[0-9]{1,3}', t):
            n = int(t)
            if n < 1:
                return None
            if n not in nums:
                nums.append(n)
        elif t in _DONE_WORDS:
            has_word = True
        elif t not in _FILLERS:
            return None
    return nums if (nums and has_word) else None


def complete_by_numbers_reply(user, numbers):
    from . import agent_tools
    res = agent_tools.execute_tool(user, "complete_tasks", {"numbers": numbers})
    return build_receipt_reply(user.id, events_from_result("complete_tasks", {}, res))

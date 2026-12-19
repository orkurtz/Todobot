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
HINT_HEAD = "💬 לא חייבים כפתורים, אפשר פשוט לכתוב:"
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
    """Position n in the list last shown -> task id, else None. A number above LIST_MAX is a real id ("[#1904]").
    allow_id (old pipeline only, its parser may pass small ids too): beyond the list, n may be an own task id."""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return None
    ids = get_shown_list(user_id)
    if ids is None:  # restart/expired: freeze the current pending order now
        ids = _snapshot(user_id, ts)
    if 1 <= n <= len(ids):
        return _own_id(user_id, ids[n - 1])
    return _own_id(user_id, n) if allow_id or n > LIST_MAX else None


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


def write_hint(numbers, series=False):
    """Closing lines of every list: what to write instead of tapping. Examples use numbers that are on the list."""
    nums = list(numbers)[:2]
    if not nums:
        return ""
    a = nums[0]
    out = [HINT_HEAD, f'• "משימה {a} הושלמה"']
    if len(nums) > 1:
        out.append(f'• "משימות {a} {nums[1]} הושלמו"')
    out += [f'• "דלג על סדרה {a}"', f'• "עצור סדרה {a}"'] if series else [f'• "דחה משימה {a} למחר"', f'• "מחק משימה {a}"']
    return "\n".join(out)


def task_list_reply(user_id, tasks, title="המשימות שלך", total=None, save=True):
    """ONE message with a numbered list (+ a menu to pick a task). Saves the shown list (frozen numbering)."""
    if not tasks:
        return {"text": EMPTY_TEXT}
    shown = list(tasks)[:LIST_MAX]
    if save:
        save_shown_list(user_id, [t.id for t in shown])
    total = total if total is not None else len(tasks)
    lines = [f"📋 *{title} ({total}):*", ""]
    rhythm = _rhythms(shown)
    for i, t in enumerate(shown, 1):
        lines.append(f"{i}. {'🔄 ' if t.parent_recurring_id else ''}{_clip(t.description)} [#{t.id}]")
        dl = " · ".join(x for x in (list_date_line(t.due_date), rhythm.get(t.parent_recurring_id)) if x)
        if dl:
            lines.append(dl)
        lines.append("")  # blank line between tasks
    if total > len(shown):
        lines += [f"… ועוד {total - len(shown)} משימות", ""]
    lines.append(write_hint(range(1, len(shown) + 1)))
    return {
        "text": "\n".join(lines),
        "list": {"button": "בחר משימה", "rows": _menu_rows(list(enumerate(shown, 1)), 0)},
    }


def _rhythms(tasks):
    """{series id: "🔁 כל יום"} for the recurring instances in a list (one query)."""
    from ..models.database import Task
    from .. import app as app_module
    ids = {t.parent_recurring_id for t in tasks if t.parent_recurring_id}
    if not ids:
        return {}
    return {p.id: f"🔁 {app_module.task_service._format_recurrence_pattern(p)}"
            for p in Task.query.filter(Task.id.in_(ids)).all()}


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
    """(number, task) pairs of the shown list that are still open; numbers stay frozen.
    An old menu tapped while the recurring list is on screen gets the current pending list."""
    from ..models.database import Task
    ids = get_shown_list(user_id)
    if ids is None or (ids and Task.query.filter(Task.id.in_(ids), Task.is_recurring == True).first()):  # noqa: E712
        ids = _snapshot(user_id)
    rows = {t.id: t for t in Task.query.filter(Task.id.in_(ids), Task.user_id == user_id,
                                               Task.status == 'pending').all()} if ids else {}
    return [(n, rows[i]) for n, i in enumerate(ids, 1) if i in rows]


def menu_page_reply(user_id, page):
    numbered = shown_pending(user_id)
    if not numbered:
        return {"text": EMPTY_TEXT}
    page_numbers = [n for n, _t in numbered[page * MENU_PAGE:(page + 1) * MENU_PAGE]] or [n for n, _t in numbered]
    return {"text": "📋 בחר משימה מהרשימה:\n\n" + write_hint(page_numbers), "list": {"button": "בחר משימה", "rows": _menu_rows(numbered, page)}}


def select_all_reply(user_id):
    numbered = shown_pending(user_id)
    count = len(numbered)
    if not count:
        return {"text": EMPTY_TEXT}
    return {"text": f"☑️ נבחרו כל המשימות ברשימה ({count}). מה לעשות?\n\n" + write_hint(n for n, _t in numbered),
            "buttons": [{"id": "task:alldone:0", "title": "✅ סמן הכול כבוצע"},
                        {"id": "task:alldelete:0", "title": "🗑️ מחק הכול"},
                        {"id": "tasks", "title": "📋 חזרה לרשימה"}]}


def _row(n, t):
    row = {"id": f"task:menu:{t.id}", "title": _clip(f"{n}. {t.description}", 24)}
    row["description"] = " · ".join(x for x in (f"#{t.id}", list_date_line(t.due_date)) if x)[:72]
    return row


# ---------------------------------------------------------------- receipts
MUTATING = {"create_task", "create_recurring_task", "update_task", "complete_tasks", "delete_tasks",
            "reschedule_tasks", "bulk_reschedule", "stop_recurring", "update_recurring", "manage_recurring"}
_VERBS = {"complete_tasks": "להשלים", "delete_tasks": "למחוק", "reschedule_tasks": "לדחות", "stop_recurring": "לעצור"}
_BATCH_OK = {"complete_tasks": "completed", "delete_tasks": "deleted", "reschedule_tasks": "rescheduled",
             "stop_recurring": "stopped"}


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
                       "due": it.get("due"), "verb": _VERBS[name], "note": it.get("note"), "next": it.get("next"),
                       "state": "נעצרה" if name == "stop_recurring" else "הושלמה"})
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
        return [{"kind": "updated_rec", "id": result.get("pattern_id"), "description": result.get("description", ""),
                 "pattern": result.get("pattern_text", ""), "due": result.get("next_due")}]
    if name == "manage_recurring":  # the receipt itself is built by code in recurring.manage
        return [{"kind": "text", "text": result.get("receipt", ""), "buttons": result.get("buttons")}]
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
            elif kind == "completed" and e.get("next"):
                line += f"\n🔄 הפעם הבאה: {iso_label(e['next'])}"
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
            elif kind == "completed" and e.get("next"):
                row += f" (🔄 הבאה: {iso_label(e['next'])})"
            rows.append(row)
        out.append(head + "\n" + "\n".join(rows))
    for e in by.get("created_rec", []):
        line = f"🔄 נוצרה משימה חוזרת: {_bold(e['description'])}"
        if e.get("pattern"):
            line += f"\n🔁 {e['pattern']}"
        if e.get("due"):
            line += f"\n📅 פעם ראשונה: {iso_label(e['due'])}"
        out.append(line)
    for e in by.get("updated_rec", []):
        line = f"✏️ עודכנה משימה חוזרת: {_bold(e['description'])}"
        if e.get("pattern"):
            line += f"\n🔁 {e['pattern']}"
        if e.get("due"):
            line += f"\n📅 הבא: {iso_label(e['due'])}"
        out.append(line)
    for e in by.get("stopped", []):
        out.append(f"🛑 המשימה החוזרת נעצרה: {_bold(e['description'])}")
    for e in by.get("already", []):
        out.append(f"ℹ️ כבר {e.get('state') or 'הושלמה'}: {_bold(e['description'])}")
    for e in by.get("failed", []):
        out.append(f"❌ לא הצלחתי {e.get('verb') or 'לבצע'}: {_bold(e['description'])}"
                   + (f"\n{e['note']}" if e.get("note") else ""))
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
    elif len(events) == 1 and events[0].get("id") and events[0]["kind"] in ("created_rec", "updated_rec"):
        pid = events[0]["id"]
        reply["buttons"] = [{"id": f"rec:time:{pid}", "title": "⏰ שינוי שעה"},
                            {"id": f"rec:once:{pid}", "title": "📌 לא חוזרת"},
                            {"id": f"rec:menu:{pid}", "title": "⚙️ ניהול"}]
    elif len(events) == 1 and events[0].get("buttons"):
        reply["buttons"] = events[0]["buttons"]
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
_DELETE_WORDS = {"מחק", "מחקי", "תמחק", "תמחקי", "למחוק", "הסר", "תסיר"}
_FILLERS = {"משימה", "משימות", "מספר", "את", "גם", "וגם", "ו", "מס"}
_BIDI = dict.fromkeys(map(ord, "\u200f\u200e\ufeff\u202a\u202b\u202c\u202d"), None)


def parse_fast_actions(text):
    """Every line is only "complete numbers" or "delete numbers" -> {"complete": [...], "delete": [...]}, else None.
    A number belongs to the verb on its own line: "מחק 8" / "9 7 הושלם"."""
    out = {"complete": [], "delete": []}
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        done, gone = parse_fast_complete(line), parse_fast_complete(line, _DELETE_WORDS)
        if not done and not gone:
            return None
        bucket = out["complete" if done else "delete"]
        bucket += [n for n in done or gone if n not in bucket]
    if not (out["complete"] or out["delete"]) or set(out["complete"]) & set(out["delete"]):
        return None
    return out


def parse_fast_complete(text, words=_DONE_WORDS):
    """Only action words + fillers + numbers -> list of numbers; anything else -> None (goes to the agent)."""
    if not text or not isinstance(text, str):
        return None
    s = unicodedata.normalize('NFC', text).translate(_BIDI).strip().lower()
    s = re.sub(r'(?<!\w)ו-?(?=\d)', ' ', s)  # "ו-7" / "ו7"
    s = re.sub(r'\[?#(\d+)\]?', r' \1 ', s)  # ids as shown in the list: [#1904]
    s = re.sub(r'[,+،&]', ' ', s)
    if re.search(r'^\D*\d+\s+משימות\b\D*$', s):  # "סיימתי 2 משימות" is a count, not list number 2
        return None
    nums, has_word = [], False
    for tok in s.split():
        t = tok.strip('.!?:;"\'()')
        if re.fullmatch(r'[0-9]{1,7}', t):
            n = int(t)
            if n < 1:
                return None
            if n not in nums:
                nums.append(n)
        elif t in words:
            has_word = True
        elif t not in _FILLERS:
            return None
    return nums if (nums and has_word) else None

"""Recurring series: one schedule calculation, the generator, management actions and their WhatsApp UI.

A series is a Task with is_recurring=True (the pattern). Its due_date is ALWAYS the next occurrence that has no
instance yet; instances are ordinary tasks with parent_recurring_id. Status: pending = active, paused, cancelled.
"""
import json
import re
from calendar import monthrange
from datetime import date, datetime, timedelta

import pytz

from . import task_ui
from ..models.database import db, Task

IL = task_ui.IL
DAY_NUM = {'monday': 0, 'tuesday': 1, 'wednesday': 2, 'thursday': 3, 'friday': 4, 'saturday': 5, 'sunday': 6}
DAY_NAME = {v: k for k, v in DAY_NUM.items()}
WORKDAYS = ['sunday', 'monday', 'tuesday', 'wednesday', 'thursday']
ALL_DAYS = WORKDAYS + ['friday', 'saturday']
ACTIVE = ('pending', 'paused')
NOT_FOUND = "⚠️ לא מצאתי את המשימה החוזרת"
EMPTY_TEXT = '🔄 אין לך משימות חוזרות.\nכתוב לי למשל: "תזכיר לי כל יום ב-9 לקחת ויטמינים"'
TIMES = ["07:00", "08:00", "09:00", "10:00", "12:00", "15:00", "18:00", "20:00", "21:00", "22:00"]


def _ts():
    from .. import app as app_module
    return app_module.task_service


# ---------------------------------------------------------------- schedule
def _at(day, hh, mm):
    """Israel wall-clock time -> naive UTC (correct across daylight saving changes)."""
    return IL.localize(datetime(day.year, day.month, day.day, hh, mm)).astimezone(pytz.UTC).replace(tzinfo=None)


def _weekdays(p):
    try:
        names = json.loads(p.recurrence_days_of_week or "[]")
    except ValueError:
        names = []
    return {DAY_NUM[str(n).lower()] for n in names if str(n).lower() in DAY_NUM}


def _week_start(d):
    return d - timedelta(days=(d.weekday() + 1) % 7)  # Sunday


def next_date(p, day):
    """First scheduled date that is >= day and >= the series' own next date."""
    anchor = task_ui._local(p.due_date).date()
    day = max(day, anchor)
    every = max(1, int(p.recurrence_interval or 1))
    if p.recurrence_pattern in ('daily', 'interval'):
        return anchor + timedelta(days=-(-(day - anchor).days // every) * every)
    if p.recurrence_pattern in ('weekly', 'specific_days'):
        days = _weekdays(p) or {anchor.weekday()}
        every = every if every <= 4 else 1  # old rows may hold a meaningless interval such as 7
        for i in range(7 * every + 7):
            d = day + timedelta(days=i)
            if d.weekday() in days and ((_week_start(d) - _week_start(anchor)).days // 7) % every == 0:
                return d
        return None
    if p.recurrence_pattern == 'monthly':
        dom = p.recurrence_day_of_month or anchor.day
        y, m = day.year, day.month
        for _ in range(2):
            d = date(y, m, min(dom, monthrange(y, m)[1]))
            if d >= day:
                return d
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return None


def occurrence(p, day):
    """next_date as naive UTC at the series' time of day."""
    if not p.due_date:
        return None
    d = next_date(p, day)
    local = task_ui._local(p.due_date)
    return _at(d, local.hour, local.minute) if d else None


def after_current(p):
    return occurrence(p, task_ui._local(p.due_date).date() + timedelta(days=1)) if p.due_date else None


# ---------------------------------------------------------------- generator
def generate_one(ts, p):
    """Create today's instance if the series is due today. Safe to call any number of times."""
    if p.status != 'pending' or not p.due_date:
        return None
    today = datetime.now(IL).date()
    due = occurrence(p, today)
    if due is None:
        return None
    due_day = task_ui._local(due).date()
    if p.recurrence_end_date and due_day > task_ui._local(p.recurrence_end_date).date():
        p.status, p.completed_at = 'completed', datetime.utcnow()  # the series reached its end date
        db.session.commit()
        return None
    if p.due_date != due:
        p.due_date = due
        db.session.commit()
    if due_day > today:
        return None
    exists = Task.query.filter(Task.parent_recurring_id == p.id, Task.due_date >= _at(today, 0, 0),
                               Task.due_date < _at(today + timedelta(days=1), 0, 0)).first()
    if exists:
        p.due_date = after_current(p) or p.due_date
        db.session.commit()
        return None
    return ts.generate_next_instance(p)


def generate_due(ts):
    """Hourly job: one bad series never stops the others. Returns how many instances were created."""
    made = 0
    ids = [i for (i,) in db.session.query(Task.id).filter(Task.is_recurring == True, Task.status == 'pending')]  # noqa: E712
    for pid in ids:
        try:
            if generate_one(ts, db.session.get(Task, pid)):
                made += 1
        except Exception as e:
            print(f"❌ Error generating instance for pattern {pid}: {e}")
            db.session.rollback()
    return made


# ---------------------------------------------------------------- lookup
def series_of(user_id):
    """Active series first, then paused, each by next occurrence."""
    rows = Task.query.filter(Task.user_id == user_id, Task.is_recurring == True, Task.status.in_(ACTIVE)).all()  # noqa: E712
    return sorted(rows, key=lambda p: (p.status != 'pending', p.due_date or datetime.max, p.id))


def get(user_id, pid):
    """The series with this id, or the series this instance belongs to (own tasks only)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if not 0 < pid < 2 ** 31:
        return None
    t = Task.query.filter_by(id=pid, user_id=user_id).first()
    if t and not t.is_recurring and t.parent_recurring_id:
        t = Task.query.filter_by(id=t.parent_recurring_id, user_id=user_id).first()
    return t if t and t.is_recurring else None


def by_number(user_id, n):
    """'סדרה 2' = position in the list on screen, or in the recurring list; a big number is the id."""
    if n > task_ui.LIST_MAX:
        return get(user_id, n)
    shown = task_ui.get_shown_list(user_id) or []
    p = get(user_id, shown[n - 1]) if 1 <= n <= len(shown) else None
    if p:
        return p
    rows = series_of(user_id)
    return rows[n - 1] if 1 <= n <= len(rows) else None


def open_instance(p):
    return Task.query.filter_by(parent_recurring_id=p.id, status='pending').order_by(Task.due_date.desc()).first()


# ---------------------------------------------------------------- text
def schedule_text(p):
    txt = _ts()._format_recurrence_pattern(p)
    return f"{txt} · {task_ui._local(p.due_date).strftime('%H:%M')}" if p.due_date else txt


def next_line(p):
    if p.status == 'paused':
        return "⏸️ מושהית"
    if p.status != 'pending' or not p.due_date:
        return ""
    return f"📅 הבא: {task_ui.when_label(task_ui._local(p.due_date))}"


def _receipt(head, p, buttons=True):
    lines = [f"{head}: {task_ui._bold(p.description)}", f"🔁 {schedule_text(p)}", next_line(p)]
    reply = {"text": "\n".join(x for x in lines if x)}
    if buttons:
        reply["buttons"] = [{"id": f"rec:menu:{p.id}", "title": "⚙️ ניהול"},
                            {"id": "rec:list:0", "title": "🔄 החוזרות שלי"}]
    return reply


# ---------------------------------------------------------------- actions
def pause(p):
    p.status = 'paused'
    db.session.commit()


def resume(p):
    """Continue from the next occurrence that is still ahead."""
    now = datetime.now(IL)
    due = occurrence(p, now.date())
    if due and due <= datetime.utcnow():
        due = occurrence(p, now.date() + timedelta(days=1))
    p.status, p.due_date = 'pending', due or p.due_date
    db.session.commit()
    generate_one(_ts(), p)


def skip(p):
    """Skip the open instance, or the next occurrence if nothing is open."""
    inst = open_instance(p)
    if inst:
        return _ts().delete_task(inst.id, p.user_id)[0]
    p.due_date = after_current(p) or p.due_date
    db.session.commit()
    return True


def make_once(p):
    """Turn the series into one ordinary task. Returns the task."""
    inst = open_instance(p)
    p.status = 'cancelled'
    if inst:
        inst.parent_recurring_id = None
    db.session.commit()
    return inst or _ts().create_task(p.user_id, p.description, p.due_date)


def update(p, description=None, time=None, pattern=None, interval=None, days=None, day_of_month=None, end_date=None):
    """Change a series and its open instance. Raises ValueError on invalid values, before changing anything."""
    local = task_ui._local(p.due_date) if p.due_date else datetime.now(IL).replace(hour=9, minute=0)
    hh, mm = local.hour, local.minute
    if time:
        m = re.fullmatch(r'\s*(\d{1,2})(?::(\d{2}))?\s*', str(time))
        hh, mm = (int(m.group(1)), int(m.group(2) or 0)) if m else (99, 0)
        if hh > 23 or mm > 59:
            raise ValueError("invalid time")
    days = [d for d in (str(x).lower() for x in days or []) if d in DAY_NUM]
    if days:
        pattern = 'specific_days'
    elif day_of_month:
        pattern = 'monthly'
    if pattern and pattern not in ('daily', 'weekly', 'specific_days', 'interval', 'monthly'):
        raise ValueError("invalid pattern")
    if pattern == 'specific_days' and not days:
        raise ValueError("days_of_week required")
    every = max(1, int(interval)) if interval is not None else None
    dom = int(day_of_month) if day_of_month else None
    if dom is not None and not 1 <= dom <= 31:
        raise ValueError("invalid day_of_month")
    end = datetime.strptime(str(end_date)[:10], '%Y-%m-%d').date() if end_date else None

    inst = open_instance(p)
    if description and str(description).strip():
        p.description = str(description).strip()[:500]
    if end:
        p.recurrence_end_date = _at(end, 23, 59)
    if pattern or every:
        if pattern:
            p.recurrence_pattern = pattern
            p.recurrence_interval = every or 1
            names = {'daily': ALL_DAYS, 'interval': ALL_DAYS, 'specific_days': days,
                     'weekly': [DAY_NAME[local.weekday()]]}.get(pattern)
            p.recurrence_days_of_week = json.dumps(names) if names else None
            p.recurrence_day_of_month = (dom or local.day) if pattern == 'monthly' else None
        else:
            p.recurrence_interval = every
        # a new rhythm starts now: today if still possible, else the next matching day
        today = datetime.now(IL).date()
        p.due_date = _at(today, hh, mm)
        had_today = Task.query.filter(Task.parent_recurring_id == p.id, Task.due_date >= _at(today, 0, 0),
                                      Task.due_date < _at(today + timedelta(days=1), 0, 0)).first()
        late = had_today or p.due_date <= datetime.utcnow()
        p.due_date = occurrence(p, today + timedelta(days=1) if late else today) or p.due_date
    elif time:
        p.due_date = _at(local.date(), hh, mm)
    db.session.commit()

    if inst and (description or time):
        new_due = _at(task_ui._local(inst.due_date).date(), hh, mm) if time and inst.due_date else None
        _ts().update_task(inst.id, p.user_id, new_description=p.description if description else None,
                          new_due_date=new_due)
    if p.status == 'pending':
        generate_one(_ts(), p)


# ---------------------------------------------------------------- list and menus
def _numbered(user_id):
    """(number, series) of the recurring list on screen; builds and freezes it if another list was shown since."""
    shown = task_ui.get_shown_list(user_id) or []
    rows = {p.id: p for p in series_of(user_id)}
    if not any(i in rows for i in shown):
        shown = list(rows)
        task_ui.save_shown_list(user_id, shown)
    return [(n, rows[i]) for n, i in enumerate(shown, 1) if i in rows]


def _menu_rows(numbered, page):
    size = task_ui.MENU_PAGE
    pages = max(1, -(-len(numbered) // size))
    page = page if 0 <= page < pages else 0
    rows = [{"id": f"rec:menu:{p.id}", "title": task_ui._clip(f"{n}. {p.description}", 24),
             "description": (("⏸️ מושהית · " if p.status == 'paused' else "") + schedule_text(p))[:72]}
            for n, p in numbered[page * size:(page + 1) * size]]
    if pages > 1:
        last = page == pages - 1
        rows.append({"id": f"rec:page:{0 if last else page + 1}", "title": "⏮️ חזרה להתחלה" if last else "➡️ עוד משימות",
                     "description": f"עמוד {page + 1} מתוך {pages}"})
    if len(numbered) > 1:
        rows.append({"id": "rec:all:0", "title": "☑️ בחירת הכול", "description": f"כל {len(numbered)} המשימות החוזרות"})
    return rows


def list_reply(user_id):
    """Same look as the task list; it becomes the list that numbers refer to."""
    rows = series_of(user_id)[:task_ui.LIST_MAX]
    if not rows:
        return {"text": EMPTY_TEXT}
    task_ui.save_shown_list(user_id, [p.id for p in rows])
    lines = [f"🔄 *המשימות החוזרות שלך ({len(rows)}):*", ""]
    for n, p in enumerate(rows, 1):
        lines += [f"{n}. {task_ui._clip(p.description)} [#{p.id}]", f"🔁 {schedule_text(p)}"]
        lines += [x for x in (next_line(p),) if x] + [""]
    lines.append(task_ui.write_hint(range(1, len(rows) + 1), series=True))
    return {"text": "\n".join(lines),
            "list": {"button": "בחר משימה", "rows": _menu_rows(list(enumerate(rows, 1)), 0)}}


def menu_reply(p):
    inst = open_instance(p)
    since = datetime.utcnow() - timedelta(days=30)
    done = Task.query.filter(Task.parent_recurring_id == p.id, Task.status == 'completed',
                             Task.completed_at >= since).count()
    lines = [f"🔄 {task_ui._bold(p.description)} [#{p.id}]", f"🔁 {schedule_text(p)}", next_line(p)]
    if inst:
        lines.append(f"⏳ פתוחה עכשיו: {task_ui.list_date_line(inst.due_date) or 'ללא תאריך'}")
    if done:
        lines.append(f"✅ הושלמה {done} פעמים ב-30 הימים האחרונים")
    lines += ["", f'לשינוי השם כתוב: "שנה את השם של סדרה {p.id} ל..."']
    rows = []
    if inst:
        rows.append(("done", "✅ בוצע להפעם", "מסמן רק את הפעם הפתוחה"))
    if p.status == 'paused':
        rows.append(("resume", "▶️ המשך", "חוזרת לפעול מהפעם הבאה"))
    else:
        rows.append(("skip", "⏭️ דלג על הפעם הזו", "הסדרה ממשיכה כרגיל"))
        rows.append(("pause", "⏸️ השהיה", "עוצר עד שתבקש להמשיך"))
    rows += [("time", "⏰ שינוי שעה", "בחירה מרשימת שעות"),
             ("freq", "🔁 שינוי תדירות", "כל יום, ימי חול, שבועי ועוד"),
             ("once", "📌 הפוך לחד-פעמית", "נשארת משימה רגילה אחת"),
             ("stop", "🛑 עצירת הסדרה", "לא תחזור יותר")]
    return {"text": "\n".join(x for i, x in enumerate(lines) if x or i == len(lines) - 2),
            "list": {"button": "מה לעשות?", "rows": [
                {"id": f"rec:{a}:{p.id}", "title": t, "description": d} for a, t, d in rows]}}


def _freq_rows(p):
    local = task_ui._local(p.due_date) if p.due_date else datetime.now(IL)
    day = {'sunday': 'ראשון', 'monday': 'שני', 'tuesday': 'שלישי', 'wednesday': 'רביעי', 'thursday': 'חמישי',
           'friday': 'שישי', 'saturday': 'שבת'}[DAY_NAME[local.weekday()]]
    return [("daily", "כל יום", {"pattern": "daily"}),
            ("workdays", "ימי חול (א׳-ה׳)", {"days": WORKDAYS}),
            ("two", "כל יומיים", {"pattern": "interval", "interval": 2}),
            ("weekly", f"כל שבוע ביום {day}", {"pattern": "weekly"}),
            ("biweekly", f"כל שבועיים ביום {day}"[:24], {"pattern": "weekly", "interval": 2}),
            ("monthly", f"כל חודש ב-{local.day}", {"pattern": "monthly", "day_of_month": local.day})]


def handle_action(user_id, rest):
    """rec:<action>:<id>[:<value>]. Ownership-checked, safe on double tap."""
    from . import agent_service
    from ..models.database import User
    action, _, tail = rest.partition(":")
    raw, _, value = tail.partition(":")
    if action == "list":
        return list_reply(user_id)
    if action == "page":
        numbered = _numbered(user_id)
        if not numbered:
            return {"text": EMPTY_TEXT}
        page, size = int(raw) if raw.isdigit() else 0, task_ui.MENU_PAGE
        on_page = [n for n, _p in numbered[page * size:(page + 1) * size]] or [n for n, _p in numbered]
        return {"text": "🔄 בחר משימה חוזרת:\n\n" + task_ui.write_hint(on_page, series=True), "list": {
            "button": "בחר משימה", "rows": _menu_rows(numbered, page)}}
    if action in ("all", "allstop", "allpause"):
        rows = [p for _n, p in _numbered(user_id)]
        if not rows:
            return {"text": EMPTY_TEXT}
        if action == "all":
            return {"text": f"☑️ נבחרו כל המשימות החוזרות ({len(rows)}). מה לעשות?\n\n"
                            + task_ui.write_hint((n for n, _p in _numbered(user_id)), series=True),
                    "buttons": [{"id": "rec:allpause:0", "title": "⏸️ השהה הכול"},
                                {"id": "rec:allstop:0", "title": "🛑 עצור הכול"},
                                {"id": "rec:list:0", "title": "🔄 חזרה לרשימה"}]}
        if action == "allstop":
            return agent_service._confirm_reply(User.query.get(user_id), "stop_recurring",
                                                {"pattern_ids": [p.id for p in rows]})
        active = [p for p in rows if p.status == 'pending']
        for p in active:
            pause(p)
        return {"text": f"⏸️ הושהו {len(active)} משימות חוזרות.\nכדי להמשיך אחת מהן, בחר אותה מהרשימה.",
                "buttons": [{"id": "rec:list:0", "title": "🔄 החוזרות שלי"}]}

    p = get(user_id, raw)
    if not p:
        return {"text": NOT_FOUND}
    if p.status not in ACTIVE:
        return {"text": f"ℹ️ המשימה החוזרת כבר לא פעילה: {task_ui._bold(p.description)}"}
    if action == "menu":
        return menu_reply(p)
    if action == "done":
        return agent_service._receipt(user_id, "complete_tasks", agent_service._tools().execute_tool(
            User.query.get(user_id), "complete_tasks", {"task_ids": [p.id]}))
    if action == "stop":
        return agent_service._confirm_reply(User.query.get(user_id), "stop_recurring", {"pattern_ids": [p.id]})
    if action == "time":
        return {"text": f"⏰ באיזו שעה {task_ui._bold(p.description)}?\nלשעה אחרת כתוב: \"שנה את סדרה {p.id} לשעה 06:30\"",
                "list": {"button": "בחר שעה", "rows": [
                    {"id": f"rec:settime:{p.id}:{t}", "title": t} for t in TIMES]}}
    if action == "settime" and value in TIMES:
        update(p, time=value)
        return _receipt("✏️ השעה עודכנה", p)
    if action == "freq":
        return {"text": f"🔁 כל כמה זמן {task_ui._bold(p.description)}?\nלימים אחרים כתוב: \"שנה את סדרה {p.id} לימי שני ורביעי\"",
                "list": {"button": "בחר תדירות", "rows": [
                    {"id": f"rec:setfreq:{p.id}:{k}", "title": t} for k, t, _a in _freq_rows(p)]}}
    if action == "setfreq":
        args = next((a for k, _t, a in _freq_rows(p) if k == value), None)
        if args:
            update(p, **args)
            return _receipt("✏️ התדירות עודכנה", p)
        return None
    return manage(p, action)


def manage(p, action):
    """pause / resume / skip / once -> a Reply."""
    if action == "pause":
        pause(p)
        return _receipt("⏸️ הושהתה", p)
    if action == "resume":
        if p.status == 'paused':
            resume(p)
        return _receipt("▶️ ממשיכה", p)
    if action == "skip":
        if not skip(p):
            return {"text": "❌ לא הצלחתי לדלג, נסה שוב"}
        return _receipt("⏭️ דילגתי על הפעם הזו", p)
    if action == "once":
        t = make_once(p)
        when = task_ui.when_label(task_ui._local(t.due_date)) if t.due_date else "ללא תאריך"
        return {"text": f"📌 עכשיו זו משימה רגילה, לא חוזרת: {task_ui._bold(t.description)} [#{t.id}]\n📅 {when}",
                "buttons": [{"id": f"task:menu:{t.id}", "title": "⚙️ פעולות"},
                            {"id": "tasks", "title": "📋 הרשימה שלי"}]}
    return None


# ---------------------------------------------------------------- commands without AI: "עצור סדרה 2"
_VERBS = {"עצור": "stop", "עצרי": "stop", "הפסק": "stop", "בטל": "stop", "מחק": "stop", "תעצור": "stop", "תמחק": "stop",
          "השהה": "pause", "תשהה": "pause", "חדש": "resume", "המשך": "resume", "דלג": "skip"}
_CMD = re.compile(r'(\S+)\s+(?:את\s+|על\s+)?ה?סדרה\s+(?:מספר\s+)?\[?#?(\d{1,9})\]?[.!]?')


def command_reply(user, text):
    """Reply for an exact series command, or None."""
    from . import agent_service
    m = _CMD.fullmatch((text or "").translate(task_ui._BIDI).strip())
    action = _VERBS.get(m.group(1)) if m else None
    if not action:
        return None
    p = by_number(user.id, int(m.group(2)))
    if not p:
        return {"text": f"⚠️ לא מצאתי סדרה {m.group(2)}", "buttons": [{"id": "rec:list:0", "title": "🔄 החוזרות שלי"}]}
    return handle_action(user.id, f"{action}:{p.id}")

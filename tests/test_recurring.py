"""Recurring series: schedule, generator, management UI, and the misreadings seen in production on 2026-12-19."""
import json
from datetime import date, datetime, timedelta

import pytest
import pytz

import src.app as app_module
from src.models.database import db, Message, Task, User
from src.routes.webhook import handle_basic_commands, handle_button_click
from src.services import agent_service, agent_tools as at, recurring, state_store, task_ui
from test_agent_loop import FakeClient, FakeResponse

IL = pytz.timezone('Asia/Jerusalem')


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    state_store._mem.clear()
    monkeypatch.setenv("AGENT_MODE", "off")


def _today():
    return datetime.now(IL).date()


def _series(user, desc="ויטמינים", day=None, pattern="daily", hh=9, mm=0, **kw):
    p = Task(user_id=user.id, description=desc, status="pending", is_recurring=True, recurrence_pattern=pattern,
             recurrence_interval=kw.pop("interval", 1), due_date=recurring._at(day or _today(), hh, mm),
             recurring_instance_count=kw.pop("count", 0), recurring_max_instances=100, **kw)
    db.session.add(p)
    db.session.commit()
    return p


def _open(p):
    return Task.query.filter_by(parent_recurring_id=p.id, status="pending").all()


def _local(dt):
    return pytz.UTC.localize(dt).astimezone(IL)


# ------------------------------------------------------------------ schedule
@pytest.mark.parametrize("kw,anchor,day,expected", [
    (dict(pattern="daily"), date(2026, 3, 1), date(2026, 3, 9), date(2026, 3, 9)),
    (dict(pattern="daily"), date(2026, 3, 9), date(2026, 3, 1), date(2026, 3, 9)),  # never before its own next date
    (dict(pattern="interval", interval=3), date(2026, 3, 1), date(2026, 3, 5), date(2026, 3, 7)),
    (dict(pattern="weekly", interval=2), date(2026, 3, 2), date(2026, 3, 3), date(2026, 3, 16)),
    (dict(pattern="specific_days", recurrence_days_of_week='["monday", "wednesday"]'),
     date(2026, 3, 2), date(2026, 3, 3), date(2026, 3, 4)),
    (dict(pattern="monthly", recurrence_day_of_month=31), date(2026, 1, 31), date(2026, 2, 1), date(2026, 2, 28)),
    (dict(pattern="monthly", recurrence_day_of_month=31), date(2026, 2, 28), date(2026, 3, 1), date(2026, 3, 31)),
])
def test_next_date(user, kw, anchor, day, expected):
    assert recurring.next_date(_series(user, day=anchor, **kw), day) == expected


def test_time_of_day_survives_daylight_saving(user):
    p = _series(user, day=date(2026, 3, 26))  # Israel moves the clock on 2026-03-27
    assert _local(recurring.after_current(p)).strftime('%d %H:%M') == "27 09:00"


# ------------------------------------------------------------------ generator
def test_generator_has_no_100_limit_and_is_idempotent(user, task_service):
    p = _series(user, count=100)
    assert recurring.generate_due(task_service) == 1
    assert recurring.generate_due(task_service) == 0
    assert len(_open(p)) == 1 and _local(p.due_date).date() == _today() + timedelta(days=1)
    task_service.complete_task(_open(p)[0].id, user.id)
    assert recurring.generate_due(task_service) == 0


def test_generator_catches_up_after_downtime_and_replaces_old_instance(user, task_service):
    p = _series(user, day=_today() - timedelta(days=3))
    old = Task(user_id=user.id, description="ויטמינים", status="pending", parent_recurring_id=p.id,
               due_date=recurring._at(_today() - timedelta(days=4), 9, 0))
    db.session.add(old)
    db.session.commit()
    assert recurring.generate_due(task_service) == 1
    assert [_local(t.due_date).date() for t in _open(p)] == [_today()]


def test_generator_respects_interval_pause_and_end(user, task_service):
    later = _series(user, pattern="weekly", interval=2, day=_today() + timedelta(days=14))
    paused = _series(user)
    paused.status = "paused"
    ended = _series(user, recurrence_end_date=recurring._at(_today() - timedelta(days=1), 23, 59))
    last_day = _series(user, recurrence_end_date=recurring._at(_today(), 0, 0))
    db.session.commit()
    assert recurring.generate_due(task_service) == 1
    assert not _open(later) and not _open(paused) and not _open(ended) and len(_open(last_day)) == 1
    assert ended.status == "completed"


# ------------------------------------------------------------------ list, menu, actions
def test_list_looks_like_tasks_and_numbers_refer_to_it(user, task_service):
    a = _series(user, "לצחצח שיניים")
    _series(user, "יומן", day=_today() + timedelta(days=2))
    recurring.generate_due(task_service)
    reply = handle_basic_commands(user.id, "משימות חוזרות")
    assert f"2. לצחצח שיניים [#{a.id}]\n🔁 כל יום · 09:00\n📅 הבא: מחר" in reply["text"] or \
           f"1. לצחצח שיניים [#{a.id}]\n🔁 כל יום · 09:00\n📅 הבא: מחר" in reply["text"]
    assert "\n\n2. " in reply["text"] and reply["list"]["rows"][-1]["id"] == "rec:all:0"
    n = task_ui.get_shown_list(user.id).index(a.id) + 1
    done = agent_service.handle_user_input(user, text=f"{n} הושלם")
    assert "✅ הושלמה: *לצחצח שיניים*\n🔄 הפעם הבאה: מחר" in done["text"] and not _open(a)
    again = agent_service.handle_user_input(user, text=f"{n} הושלם")
    assert "אין כרגע פעם פתוחה" in again["text"]


def test_many_series_every_one_reachable(user):
    for i in range(20):
        _series(user, f"סדרה {i}")
    rows, seen = handle_basic_commands(user.id, "משימות חוזרות")["list"]["rows"], []
    for _ in range(3):
        assert len(rows) <= 10 and all(len(r["title"]) <= 24 for r in rows)
        seen += [r["id"] for r in rows if r["id"].startswith("rec:menu:")]
        rows = handle_button_click(user.id, next(r["id"] for r in rows if r["id"].startswith("rec:page:")))["list"]["rows"]
    assert len(set(seen)) == 20


def test_menu_actions(user, task_service):
    p = _series(user)
    recurring.generate_due(task_service)
    menu = handle_button_click(user.id, f"rec:menu:{p.id}")
    rows = menu["list"]["rows"]
    assert len(rows) <= 10 and all(len(r["title"]) <= 24 and len(r["description"]) <= 72 for r in rows)
    assert "הושהתה" in handle_button_click(user.id, f"rec:pause:{p.id}")["text"] and p.status == "paused"
    assert "⏸️ מושהית" in handle_basic_commands(user.id, "סדרות")["text"]
    assert "ממשיכה" in handle_button_click(user.id, f"rec:resume:{p.id}")["text"] and p.status == "pending"
    assert "דילגתי" in handle_button_click(user.id, f"rec:skip:{p.id}")["text"] and not _open(p)
    times = handle_button_click(user.id, f"rec:time:{p.id}")["list"]["rows"]
    assert len(times) <= 10
    assert "כל יום · 07:00" in handle_button_click(user.id, times[0]["id"])["text"]
    freq = handle_button_click(user.id, f"rec:freq:{p.id}")["list"]["rows"]
    for r in freq:
        assert "עודכנה" in handle_button_click(user.id, r["id"])["text"]
        assert len(r["title"]) <= 24 and p.due_date > datetime.utcnow()
    assert p.recurrence_pattern == "monthly"
    ask = handle_button_click(user.id, f"rec:stop:{p.id}")
    assert "ויטמינים" in ask["text"] and p.status == "pending"
    assert "נעצרה" in handle_button_click(user.id, ask["buttons"][0]["id"])["text"] and p.status == "cancelled"
    assert "כבר לא פעילה" in handle_button_click(user.id, f"rec:stop:{p.id}")["text"]


def test_change_time_moves_the_open_instance(user, task_service):
    p = _series(user)
    recurring.generate_due(task_service)
    inst = _open(p)[0]
    inst.reminder_sent = True
    db.session.commit()
    r = at.execute_tool(user, "update_recurring", {"pattern_id": p.id, "time": "23:30", "description": "ויטמין D"})
    assert r["ok"] and r["pattern_text"] == "כל יום · 23:30"
    assert _local(inst.due_date).strftime('%H:%M') == "23:30" and inst.description == "ויטמין D" and not inst.reminder_sent
    assert not at.execute_tool(user, "update_recurring", {"pattern_id": p.id, "time": "29:00"})["ok"]


def test_change_days_replaces_the_old_rhythm(user):
    p = _series(user)
    day = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'][
        (_today() + timedelta(days=2)).weekday()]
    assert at.execute_tool(user, "update_recurring", {"pattern_id": p.id, "days_of_week": [day]})["ok"]
    assert json.loads(p.recurrence_days_of_week) == [day] and _local(p.due_date).date() == _today() + timedelta(days=2)


def test_once_keeps_one_regular_task(user, task_service):
    p = _series(user, "לתקן", day=_today() + timedelta(days=1))
    text = handle_button_click(user.id, f"rec:once:{p.id}")["text"]
    left = Task.query.filter_by(user_id=user.id, status="pending").all()
    assert "לא חוזרת" in text and [(t.description, t.is_recurring, t.parent_recurring_id) for t in left] == [("לתקן", False, None)]


def test_select_all_stop_and_ownership(user, user2, task_service):
    mine = [_series(user, "א"), _series(user, "ב")]
    other = _series(user2, "של אחר")
    recurring.generate_due(task_service)
    handle_basic_commands(user.id, "משימות חוזרות")
    assert "rec:allstop:0" in [b["id"] for b in handle_button_click(user.id, "rec:all:0")["buttons"]]
    ask = handle_button_click(user.id, "rec:allstop:0")
    assert "לעצור 2 משימות חוזרות" in ask["text"]
    handle_button_click(user.id, ask["buttons"][0]["id"])
    assert [p.status for p in mine] == ["cancelled"] * 2 and other.status == "pending" and len(_open(other)) == 1
    for action in ("menu", "pause", "stop", "once", "skip", "done"):
        assert handle_button_click(user.id, f"rec:{action}:{other.id}")["text"] == recurring.NOT_FOUND
    assert other.status == "pending"


@pytest.fixture
def user2(app):
    u = User()
    u.phone_number = "972500000002"
    db.session.add(u)
    db.session.commit()
    return u


def test_old_task_menu_after_recurring_list_still_shows_tasks(user):
    for i in range(10):
        task_service = app_module.task_service
        task_service.create_task(user.id, f"רגילה {i}")
    _series(user)
    handle_basic_commands(user.id, "משימות")
    handle_basic_commands(user.id, "משימות חוזרות")
    rows = handle_button_click(user.id, "task:page:1")["list"]["rows"]
    assert rows[0]["title"].startswith("9. רגילה")


# ------------------------------------------------------------------ text commands without AI, ids
def test_series_commands_and_ids(user, task_service):
    _series(user, "ראשונה")
    p = _series(user, "גדולה", id=1904)
    t = Task(id=1950, user_id=user.id, description="רגילה", status="pending")
    db.session.add(t)
    db.session.commit()
    ask = agent_service.handle_user_input(user, text="עצור סדרה 1904")
    assert "גדולה" in ask["text"] and p.status == "pending"
    assert "הושהתה" in agent_service.handle_user_input(user, text="השהה סדרה 1904")["text"]
    assert "לא מצאתי סדרה 99" in agent_service.handle_user_input(user, text="עצור סדרה 99")["text"]
    assert "רגילה" in agent_service.handle_user_input(user, text="מחק 1950")["text"] and db.session.get(Task, 1950)
    assert "הושלמה: *רגילה*" in agent_service.handle_user_input(user, text="[#1950] הושלם")["text"]


def test_each_line_has_its_own_verb(user):
    """Production: "מחק 8 / 9 7 הושלם" deleted 9 instead of completing it."""
    ts = [Task(user_id=user.id, description=f"משימה {i}", status="pending",
               due_date=datetime.utcnow() + timedelta(days=i)) for i in range(1, 10)]
    db.session.add_all(ts)
    db.session.commit()
    ids = [t.id for t in ts]
    handle_basic_commands(user.id, "?")
    reply = agent_service.handle_user_input(user, text="מחק 8 \n9  7 הושלם")
    assert "הושלמו 2 משימות" in reply["text"] and "למחוק את המשימה?\n• *משימה 8*" in reply["text"]
    handle_button_click(user.id, reply["buttons"][0]["id"])
    assert db.session.get(Task, ids[7]) is None
    assert [t.id for t in Task.query.filter_by(status="completed").order_by(Task.id)] == [ids[6], ids[8]]
    assert task_ui.parse_fast_actions("מחק 8 9 הושלם") is None and task_ui.parse_fast_actions("מחק 8\nסיימתי 8") is None


def test_calendar_word_inside_a_message_is_not_a_command(user):
    assert handle_basic_commands(user.id, "תזכיר לי לקנות יומן") is None
    assert handle_basic_commands(user.id, "מה יש לי ביומן מחר?") is None
    assert handle_basic_commands(user.id, "יומן") is not None


# ------------------------------------------------------------------ guards on the model's choice
@pytest.mark.parametrize("text,refused", [
    ("הוסף לתקן את משימות חוזרוצ כמו הרשימה גם.", True),
    ("הוסף משימה חוזרת לצחצח שיניים כול יום ב09", False),
    ("תזכיר לי כל שני ורביעי ב-10 להתקשר", False), ("כל ה-15 בחודש להעביר שכירות", False),
    ("תזכיר לי פעם בשבוע לשאוב", False), ("לקנות חלב", True), ("ספורט בימי שלישי", False),
])
def test_recurring_needs_a_schedule_in_the_message(text, refused):
    assert bool(at.refuse_reason("create_recurring_task", text)) is refused


def _agent(monkeypatch, script):
    from types import SimpleNamespace
    monkeypatch.setenv("AGENT_MODE", "all")
    client = FakeClient(script)
    monkeypatch.setattr(app_module, "ai_service", SimpleNamespace(
        client=client, agent_model="m", fast_model="m", is_over_budget=lambda uid: False, _log_usage=lambda *a, **k: None))
    return client


@pytest.mark.parametrize("wrong", [
    ("create_recurring_task", {"description": "x", "pattern": "daily", "time": "09:00"}),
    ("stop_recurring", {"pattern_ids": [1]}),
])
def test_add_request_never_becomes_a_series_or_a_stop(user, monkeypatch, wrong):
    """Production: the same sentence once created a daily series and once offered to stop one."""
    p = _series(user)
    text = "הוסף לתקן את ״משימות חוזרוצ״ כמו הרשימה גם.\nאת כול המערכת הזאת!"
    client = _agent(monkeypatch, [FakeResponse(calls=[wrong]),
                                  FakeResponse(calls=[("create_task", {"description": "לתקן את משימות חוזרות"})]),
                                  FakeResponse(text="")])
    reply = agent_service.handle_user_input(user, text=text)
    assert "📝 נוצרה: *לתקן את משימות חוזרות*" in reply["text"] and "לעצור" not in reply["text"]
    assert p.status == "pending" and Task.query.filter_by(is_recurring=True).count() == 1 and len(client.calls) == 3


def test_schedule_may_come_from_the_question_before(user, monkeypatch):
    m = Message(user_id=user.id, message_type="text")
    m.content, m.ai_response = "תזכיר לי כל יום ויטמינים", "באיזו שעה?"
    db.session.add(m)
    db.session.commit()
    _agent(monkeypatch, [FakeResponse(calls=[("create_recurring_task",
                                             {"description": "ויטמינים", "pattern": "daily", "time": "08:00"})]),
                         FakeResponse(text="")])
    reply = agent_service.handle_user_input(user, text="ב-8")
    assert "נוצרה משימה חוזרת" in reply["text"] and reply["buttons"][1]["title"] == "📌 לא חוזרת"


def test_agent_sees_series_and_can_make_it_regular(user, monkeypatch):
    p = _series(user, "לתקן", day=_today() + timedelta(days=1))
    _agent(monkeypatch, [FakeResponse(calls=[("manage_recurring", {"action": "once", "pattern_id": p.id})]),
                         FakeResponse(text="")])
    assert f"#{p.id} לתקן (כל יום · 09:00)" in agent_service._build_system_prompt(user)
    reply = agent_service.handle_user_input(user, text="זו משימה רגילה לא חוזרת")
    assert "לא חוזרת: *לתקן*" in reply["text"] and reply["buttons"][1]["id"] == "tasks" and p.status == "cancelled"


def test_stopping_a_stopped_series_says_so(user):
    p = _series(user)
    p.status = "cancelled"
    db.session.commit()
    res = at.execute_tool(user, "stop_recurring", {"pattern_ids": [p.id]})
    assert task_ui.render_events(task_ui.events_from_result("stop_recurring", {}, res)) == "ℹ️ כבר נעצרה: *ויטמינים*"
    assert at.prepare_confirm(user, "stop_recurring", {"pattern_ids": [p.id]})[1] is False

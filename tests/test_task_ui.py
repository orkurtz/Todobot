"""Frozen numbering, receipts, fast path, undo, task:/undo: ids, against sqlite (no network)."""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import pytz

import src.app as app_module
from src.models.database import db, User, Task, Message
from src.routes import webhook
from src.routes.webhook import handle_basic_commands, handle_button_click
from src.services import agent_service, agent_tools as at, state_store, task_ui

IL = pytz.timezone('Asia/Jerusalem')


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    state_store._mem.clear()
    monkeypatch.setenv("AGENT_MODE", "off")  # no model: only code paths


@pytest.fixture
def user2(app):
    u = User()
    u.phone_number = "972500000002"
    db.session.add(u)
    db.session.commit()
    return u


def _seven(user):
    """7 pending tasks; ids are in REVERSE of list order so a number is never equal to its id."""
    base = datetime.utcnow() + timedelta(days=1)
    ts = []
    for i in range(7):
        t = Task(user_id=user.id, description=f"משימה {i + 1}", status="pending", due_date=base + timedelta(hours=7 - i))
        db.session.add(t)
        db.session.commit()
        ts.append(t)
    by_pos = list(reversed(ts))  # position 1 = earliest due = last created
    return by_pos


def _status(t):
    db.session.refresh(t)
    return t.status


# ------------------------------------------------------------------ list reply
def test_list_reply_shape_and_frozen_list(user):
    by_pos = _seven(user)
    reply = handle_basic_commands(user.id, "?")
    text = reply["text"]
    assert text.startswith("📋 *המשימות שלך (7):*") and "[#" not in text and "**" not in text
    assert "1. משימה 7" in text and text.rstrip().endswith('אפשר לכתוב למשל: "5 ו-6 הושלמו"')
    rows = reply["list"]["rows"]
    assert reply["list"]["button"] == "בחר משימה" and len(rows) <= 10
    assert rows[0]["id"] == f"task:menu:{by_pos[0].id}" and all(len(r["title"]) <= 24 for r in rows)
    assert task_ui.get_shown_list(user.id) == [t.id for t in by_pos]


def test_numbering_frozen_after_completing_in_one_call(user):
    by_pos = _seven(user)
    handle_basic_commands(user.id, "משימות")
    r = at.execute_tool(user, "complete_tasks", {"numbers": [5, 6]})
    assert [i["id"] for i in r["items"]] == [by_pos[4].id, by_pos[5].id]
    assert _status(by_pos[4]) == _status(by_pos[5]) == "completed"
    # the old behaviour renumbered after the first completion; now 7 is still the original 7th
    r = at.execute_tool(user, "complete_tasks", {"numbers": [7]})
    assert r["items"][0]["id"] == by_pos[6].id and _status(by_pos[6]) == "completed"
    assert all(_status(by_pos[i]) == "pending" for i in range(4))


def test_numbering_frozen_via_old_by_number_path(user, task_service):
    by_pos = _seven(user)
    handle_basic_commands(user.id, "משימות")
    out = task_service.execute_parsed_tasks(user.id, [{"action": "complete", "task_id": "5"},
                                                      {"action": "complete", "task_id": "6"}])
    assert "משימה 3" in out and "משימה 2" in out  # position 5/6 = "משימה 3"/"משימה 2"
    assert _status(by_pos[4]) == _status(by_pos[5]) == "completed"
    out = task_service.execute_parsed_tasks(user.id, [{"action": "delete", "task_id": "7"}])
    assert db.session.get(Task, by_pos[6].id) is None and "משימה 1" in out
    assert _status(by_pos[0]) == "pending"


def test_no_shown_list_snapshots_pending_order(user):
    by_pos = _seven(user)
    assert task_ui.get_shown_list(user.id) is None
    assert task_ui.resolve_number(user.id, 2) == by_pos[1].id
    assert task_ui.get_shown_list(user.id) == [t.id for t in by_pos]


def test_resolve_number_ownership_and_id_fallback(user, user2):
    by_pos = _seven(user)
    mine = Task(user_id=user.id, description="late", status="pending")
    db.session.add(mine)
    db.session.commit()
    task_ui.save_shown_list(user.id, [t.id for t in by_pos])
    assert task_ui.resolve_number(user.id, mine.id) is None  # beyond the list: never a hidden id
    assert task_ui.resolve_number(user.id, mine.id, allow_id=True) == mine.id
    assert task_ui.resolve_number(user2.id, mine.id) is None
    assert task_ui.resolve_number(user.id, 0) is None and task_ui.resolve_number(user.id, "x") is None
    task_ui.save_shown_list(user2.id, [mine.id])  # someone else's id in my list is never resolved for me
    assert task_ui.resolve_number(user2.id, 1) is None


def test_recurring_pattern_and_completed_lists_do_not_overwrite(user, task_service):
    by_pos = _seven(user)
    handle_basic_commands(user.id, "משימות")
    handle_basic_commands(user.id, "הושלמו")
    handle_basic_commands(user.id, "משימות חוזרות")
    assert task_ui.get_shown_list(user.id) == [t.id for t in by_pos]
    out = task_service._handle_query_action(user.id, "מה המשימות שלי", {})
    assert out and task_ui.get_shown_list(user.id) == [t.id for t in by_pos]


# ------------------------------------------------------------------ receipts
def test_receipts_create_complete_delete_partial_failure(user):
    r = at.execute_tool(user, "create_task", {"description": "להתקשר לאמא",
                                              "due": (datetime.now(IL) + timedelta(days=1)).strftime('%Y-%m-%dT15:00')})
    rep = task_ui.build_receipt_reply(user.id, task_ui.events_from_result("create_task", {}, r))
    assert rep["text"].startswith("📝 נוצרה: *להתקשר לאמא*\n📅 מחר, ") and "בשעה 15:00" in rep["text"]
    assert [b["id"].split(":")[1] for b in rep["buttons"]] == ["done", "tomorrow", "delete"]
    nd = at.execute_tool(user, "create_task", {"description": "בלי תאריך"})
    assert "📅 ללא תאריך" in task_ui.render_events(task_ui.events_from_result("create_task", {}, nd))
    rec = at.execute_tool(user, "create_recurring_task", {"description": "ויטמינים", "pattern": "daily", "time": "09:00"})
    assert task_ui.render_events(task_ui.events_from_result("create_recurring_task", {}, rec)).startswith(
        "🔄 נוצרה משימה חוזרת: *ויטמינים*\nכל יום")

    tid = r["task_ids"][0]
    long_desc = "ארוך " * 30
    db.session.get(Task, nd["task_ids"][0]).description = long_desc.strip()
    db.session.commit()
    task_ui.save_shown_list(user.id, [tid, nd["task_ids"][0]])
    res = at.execute_tool(user, "complete_tasks", {"numbers": [1, 2, 9]})
    rep = task_ui.build_receipt_reply(user.id, task_ui.events_from_result("complete_tasks", {}, res))
    assert "✅ הושלמו 2 משימות:" in rep["text"] and "• *להתקשר לאמא*" in rep["text"]
    assert long_desc.strip()[:150] in rep["text"]  # not cut at 50
    assert "⚠️ לא מצאתי משימה מספר 9 ברשימה" in rep["text"]
    assert rep["buttons"][1] == {"id": "tasks", "title": "📋 הרשימה שלי"}
    again = at.execute_tool(user, "complete_tasks", {"numbers": [1]})
    assert task_ui.render_events(task_ui.events_from_result("complete_tasks", {}, again)) == "ℹ️ כבר הושלמה: *להתקשר לאמא*"

    args, _ = at.prepare_confirm(user, "delete_tasks", {"task_ids": [tid]})
    res = at.execute_tool(user, "delete_tasks", args)
    assert task_ui.render_events(task_ui.events_from_result("delete_tasks", {}, res)) == "🗑️ נמחקה: *להתקשר לאמא*"


def test_receipt_reschedule_and_update(user):
    t = Task(user_id=user.id, description="פגישה", status="pending")
    db.session.add(t)
    db.session.commit()
    due = (datetime.now(IL) + timedelta(days=1)).strftime('%Y-%m-%dT10:00')
    res = at.execute_tool(user, "reschedule_tasks", {"task_ids": [t.id], "due": due})
    txt = task_ui.render_events(task_ui.events_from_result("reschedule_tasks", {}, res))
    assert txt.startswith("⏰ נדחתה: *פגישה* ← מחר, ") and txt.endswith("בשעה 10:00")
    res = at.execute_tool(user, "update_task", {"task_id": t.id, "description": "פגישה חדשה"})
    assert task_ui.render_events(task_ui.events_from_result("update_task", {}, res)).startswith("✏️ עודכנה: *פגישה חדשה*")


# ------------------------------------------------------------------ fast path
@pytest.mark.parametrize("text,expected", [
    ("5 וגם 6 הושלמו", [5, 6]), ("סיימתי 5, 6 ו-7", [5, 6, 7]), ("סיימתי משימה 2", [2]),
    ("הושלמו 3 ו4", [3, 4]), ("סמן 1+2 כבוצע", [1, 2]), ("בוצע!", None), ("2", None),
    ("סיימתי 5 מחר", None), ("סיימתי 10:00", None), ("לא סיימתי 5", None), ("סיימתי לקנות חלב 5", None),
    ("סיימתי 18/12", None), ("סיימתי 5-6", None), ("דחה 5 ל-6 הושלם", None), ("", None),
])
def test_fast_path_parse(text, expected):
    assert task_ui.parse_fast_complete(text) == expected


def test_fast_path_completes_without_agent(user, monkeypatch):
    by_pos = _seven(user)
    handle_basic_commands(user.id, "משימות")
    monkeypatch.setattr(agent_service, "agent_applies", lambda u: False)
    reply = agent_service.handle_user_input(user, text="5 וגם 6 הושלמו")
    assert "✅ הושלמו 2 משימות:" in reply["text"] and "• *משימה 3*" in reply["text"] and "• *משימה 2*" in reply["text"]
    assert _status(by_pos[4]) == _status(by_pos[5]) == "completed" and _status(by_pos[6]) == "pending"
    reply = agent_service.handle_user_input(user, text="סיימתי 7")
    assert "✅ הושלמה: *משימה 1*" in reply["text"]


# ------------------------------------------------------------------ undo
def test_undo_single_use_and_owner_only(user, user2, task_service):
    by_pos = _seven(user)
    task_ui.save_shown_list(user.id, [t.id for t in by_pos])
    res = at.execute_tool(user, "complete_tasks", {"numbers": [1, 2]})
    rep = task_ui.build_receipt_reply(user.id, task_ui.events_from_result("complete_tasks", {}, res))
    undo_id = rep["buttons"][0]["id"]
    assert handle_button_click(user2.id, undo_id)["text"].startswith("ℹ️")  # other user: nothing happens
    assert _status(by_pos[0]) == "completed"
    out = handle_button_click(user.id, undo_id)
    assert out["text"].startswith("↩️ הסימון בוטל ל-2 משימות:")
    assert _status(by_pos[0]) == _status(by_pos[1]) == "pending" and by_pos[0].completed_at is None
    assert handle_button_click(user.id, undo_id)["text"].startswith("ℹ️")  # single use
    assert handle_button_click(user.id, "undo:zzzz")["text"].startswith("ℹ️")


def test_reopen_task_restores_calendar_event(user, task_service):
    t = Task(user_id=user.id, description="x", status="completed", completed_at=datetime.utcnow(), calendar_event_id="ev1")
    db.session.add(t)
    db.session.commit()
    calls = []
    task_service.calendar_service = SimpleNamespace(update_calendar_event=lambda task: calls.append(task.id) or (True, None))
    assert task_service.reopen_task(t.id, user.id)[0] and calls == [t.id]
    assert not task_service.reopen_task(t.id, user.id)[0]  # not completed any more


# ------------------------------------------------------------------ task:<action>:<id>
def _pending(user, desc="משימה", due=None):
    t = Task(user_id=user.id, description=desc, status="pending", due_date=due)
    db.session.add(t)
    db.session.commit()
    return t


def test_task_menu_done_hour_tomorrow_double_tap(user):
    t = _pending(user, "לקנות חלב", datetime.utcnow() + timedelta(days=3))
    menu = handle_button_click(user.id, f"task:menu:{t.id}")
    assert "*לקנות חלב*" in menu["text"] and [b["id"].split(":")[1] for b in menu["buttons"]] == ["done", "hour", "tomorrow"]
    assert menu["buttons"][1]["title"] == "⏰ בעוד שעה"
    out = handle_button_click(user.id, f"task:hour:{t.id}")
    assert out["text"].startswith("⏰ נדחתה: *לקנות חלב* ← היום, ")
    db.session.refresh(t)
    assert timedelta(minutes=58) < t.due_date - datetime.utcnow() < timedelta(minutes=62) and t.reminder_sent is False
    out = handle_button_click(user.id, f"task:tomorrow:{t.id}")
    assert "← מחר, " in out["text"]
    out = handle_button_click(user.id, f"task:done:{t.id}")
    assert out["text"].startswith("✅ הושלמה: *לקנות חלב*") and out["buttons"][0]["id"].startswith("undo:")
    assert handle_button_click(user.id, f"task:done:{t.id}")["text"] == "ℹ️ כבר הושלמה: *לקנות חלב*"  # double tap
    assert handle_button_click(user.id, f"task:hour:{t.id}")["text"] == "ℹ️ כבר הושלמה: *לקנות חלב*"
    assert handle_button_click(user.id, f"task:menu:{t.id}")["text"].startswith("ℹ️ כבר הושלמה")


def test_task_tomorrow_keeps_time_or_9(user):
    local = IL.localize(datetime.now(IL).replace(hour=14, minute=30, second=0, microsecond=0, tzinfo=None))
    a = _pending(user, "a", local.astimezone(pytz.UTC).replace(tzinfo=None))
    b = _pending(user, "b")
    handle_button_click(user.id, f"task:tomorrow:{a.id}")
    handle_button_click(user.id, f"task:tomorrow:{b.id}")
    for t, hhmm in ((a, "14:30"), (b, "09:00")):
        db.session.refresh(t)
        local_due = pytz.UTC.localize(t.due_date).astimezone(IL)
        assert local_due.strftime('%H:%M') == hhmm
        assert local_due.date() == datetime.now(IL).date() + timedelta(days=1)


def test_task_delete_goes_through_confirm(user):
    t = _pending(user, "למחוק אותי")
    reply = handle_button_click(user.id, f"task:delete:{t.id}")
    assert "• *למחוק אותי*" in reply["text"] and [b["title"] for b in reply["buttons"]] == ["✅ אישור", "❌ ביטול"]
    assert db.session.get(Task, t.id) is not None
    out = handle_button_click(user.id, reply["buttons"][0]["id"])
    assert out["text"] == "🗑️ נמחקה: *למחוק אותי*" and db.session.get(Task, t.id) is None
    assert handle_button_click(user.id, reply["buttons"][0]["id"])["text"] == agent_service.EXPIRED_TEXT


def test_task_ids_other_user_and_malformed(user, user2):
    t = _pending(user, "private")
    for action in ("menu", "done", "hour", "tomorrow", "delete"):
        assert handle_button_click(user2.id, f"task:{action}:{t.id}")["text"] == agent_service.NOT_FOUND_TEXT
    for bad in ("task:done:abc", "task:done:", "task:done", "task:", "task:done:-5", "task:done:99999999999999999999",
                "task:bogus:1", "task:done:1:2"):
        out = handle_button_click(user.id, bad)
        assert out is None or isinstance(out, dict)
    assert _status(t) == "pending"
    assert handle_button_click(user.id, "task:bogus:%d" % t.id) is None


def test_created_without_date_asks_when(user):
    t = _pending(user, "לקנות חלב")
    t.due_date = None
    db.session.commit()
    ev = [{"kind": "created", "id": t.id, "description": t.description, "due": None}]
    rep = task_ui.build_receipt_reply(user.id, ev)
    assert "נוצרה: *לקנות חלב*" in rep["text"] and rep["text"].endswith("מתי להזכיר לך?")
    dated = task_ui.build_receipt_reply(user.id, [dict(ev[0], due="2030-01-01T10:00")])
    assert [b["id"].split(":")[1] for b in dated["buttons"]] == ["done", "tomorrow", "delete"]
    hour, tomorrow, none = [b["id"] for b in rep["buttons"]]
    assert handle_button_click(user.id, none)["text"] == "👍 בלי תזכורת: *לקנות חלב*"
    assert handle_button_click(user.id, tomorrow)["text"].startswith("⏰ נדחתה: *לקנות חלב* ← מחר, ")
    assert "📅 מחר, " in handle_button_click(user.id, none)["text"]  # date already set: show the real state


def test_fast_path_count_is_not_a_number():
    assert task_ui.parse_fast_complete("סיימתי 2 משימות") is None
    assert task_ui.parse_fast_complete("2 משימות הושלמו") is None
    assert task_ui.parse_fast_complete("סיימתי משימות 5 ו-6") == [5, 6]


# ------------------------------------------------------------------ full list, menu pages, select all
def _many(user, n):
    for i in range(n):
        db.session.add(Task(user_id=user.id, description=f"פריט {i + 1}", status="pending"))
    db.session.commit()


def test_full_list_is_spaced_and_menu_pages_reach_every_task(user):
    _many(user, 25)
    reply = handle_basic_commands(user.id, "?")
    assert "\n25. " in reply["text"] and "ועוד" not in reply["text"]
    assert "\n\n2. " in reply["text"] and "\n\n\n" not in reply["text"]
    seen, rows = [], reply["list"]["rows"]
    for _ in range(4):
        assert len(rows) <= 10 and all(len(r["title"]) <= 24 for r in rows)
        seen += [r["id"] for r in rows if r["id"].startswith("task:menu:")]
        nxt = next(r["id"] for r in rows if r["id"].startswith("task:page:"))
        rows = handle_button_click(user.id, nxt)["list"]["rows"]
    assert len(seen) == len(set(seen)) == 25 and nxt == "task:page:0"


@pytest.mark.parametrize("action", ["alldone", "alldelete"])
def test_select_all_asks_then_acts_only_on_own_tasks(user, user2, action):
    _many(user, 12)
    _many(user2, 1)
    reply = handle_basic_commands(user.id, "?")
    assert reply["list"]["rows"][-1]["id"] == "task:all:0"
    assert f"task:{action}:0" in [b["id"] for b in handle_button_click(user.id, "task:all:0")["buttons"]]
    ask = handle_button_click(user.id, f"task:{action}:0")
    assert "12 משימות" in ask["text"] and Task.query.filter_by(status="pending").count() == 13
    done = handle_button_click(user.id, ask["buttons"][0]["id"])
    assert "12 משימות" in done["text"]
    assert [t.user_id for t in Task.query.filter_by(status="pending").all()] == [user2.id]

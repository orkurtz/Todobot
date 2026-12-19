"""Every list says that buttons are optional, and every example it gives really works."""
import re
from datetime import datetime, timedelta

import pytest

from src.models.database import db, Task
from src.routes.webhook import handle_basic_commands
from src.services import agent_service, recurring, state_store, task_ui
from src.services.daily_summary_service import DailySummaryService


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    state_store._mem.clear()
    monkeypatch.setenv("AGENT_MODE", "off")


def _add(user, n, **kw):
    rows = [Task(user_id=user.id, description=f"משימה {i}", status="pending", **kw) for i in range(n)]
    db.session.add_all(rows)
    db.session.commit()
    return rows


def _examples(text):
    assert task_ui.HINT_HEAD in text
    return re.findall(r'• "(.+)"', text.split(task_ui.HINT_HEAD)[1])


def test_task_list_page_and_select_all(user):
    _add(user, 10)
    assert _examples(handle_basic_commands(user.id, "משימות")["text"])[:2] == ["משימה 1 הושלמה", "משימות 1 2 הושלמו"]
    assert _examples(task_ui.menu_page_reply(user.id, 1)["text"])[:2] == ["משימה 9 הושלמה", "משימות 9 10 הושלמו"]
    assert _examples(task_ui.select_all_reply(user.id)["text"])[0] == "משימה 1 הושלמה"
    agent_service.handle_user_input(user, text="משימות 9 10 הושלמו")
    assert Task.query.filter_by(status="completed").count() == 2


def test_one_task_has_no_plural_example(user):
    _add(user, 1)
    assert not any("משימות" in e for e in _examples(handle_basic_commands(user.id, "משימות")["text"]))


def test_recurring_lists_and_their_examples(user, task_service):
    ps = _add(user, 2, is_recurring=True, recurrence_pattern="daily", recurrence_interval=1,
              due_date=datetime.utcnow() - timedelta(minutes=5))
    recurring.generate_due(task_service)
    ex = _examples(recurring.list_reply(user.id)["text"])
    for action in ("page:0", "all:0"):
        assert _examples(recurring.handle_action(user.id, action)["text"]) == ex
    agent_service.handle_user_input(user, text=ex[1])
    assert Task.query.filter_by(status="completed", is_recurring=False).count() == 2
    assert [p.status for p in ps] == ["pending", "pending"]
    for e in ex[2:]:
        assert recurring.command_reply(user, e)


def test_daily_summary_examples_use_ids(user):
    t = Task(id=1908, user_id=user.id, description="חלב", status="pending", due_date=datetime.utcnow() - timedelta(minutes=5))
    db.session.add(t)
    db.session.commit()
    text = DailySummaryService().build(user, source="cron")
    assert "חלב [#1908]" in text
    agent_service.handle_user_input(user, text=_examples(text)[0])
    assert t.status == "completed"


def test_three_times_a_day_reminder(app, user):
    from src.services.scheduler_service import SchedulerService
    sent = []

    class WA:
        def send_proactive(self, _user, text, *_a):
            sent.append(text)
            return {"success": True}

    user.last_active = datetime.utcnow()
    _add(user, 1, due_date=datetime.utcnow())
    s = SchedulerService.__new__(SchedulerService)
    s.whatsapp_service, s.israel_tz = WA(), task_ui.IL
    s._send_daily_task_reminder(app)
    assert len(sent) == 1 and _examples(sent[0])

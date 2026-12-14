"""Tests for agent tools against sqlite fixtures; calendar is absent or fake."""
from datetime import datetime, timedelta

import pytest
import pytz

from src.models.database import db, User, Task
from src.services import agent_tools as at

IL = pytz.timezone('Asia/Jerusalem')


def _utc(dt_local):
    return IL.localize(dt_local).astimezone(pytz.UTC).replace(tzinfo=None)


def _tomorrow(h=10, m=0):
    d = datetime.now(IL).date() + timedelta(days=1)
    return datetime(d.year, d.month, d.day, h, m)


def _add(user, desc, due=None, **kw):
    t = Task(user_id=user.id, description=desc, due_date=due, status='pending', **kw)
    db.session.add(t)
    db.session.commit()
    return t


@pytest.fixture
def user2(app):
    u = User()
    u.phone_number = "972500000002"
    db.session.add(u)
    db.session.commit()
    return u


def test_declarations_construct():
    names = {d.name for d in at.TOOL_DECLARATIONS}
    assert at.CONFIRM_TOOLS <= names
    assert "ask_user_choice" in names and len(names) == len(at.TOOL_DECLARATIONS) == 14


def test_unknown_tool_and_bad_args(user):
    assert at.execute_tool(user, "nope", {}) == {"ok": False, "error": "unknown tool"}
    r = at.execute_tool(user, "complete_task", {"bogus": 1})
    assert r["ok"] is False


def test_create_and_list(user):
    iso = _tomorrow().strftime('%Y-%m-%dT%H:%M')
    r = at.execute_tool(user, "create_task", {"description": "ללכת לרופא", "due": iso, "reminder_minutes_before": 30})
    assert r["ok"] and r["tasks"][0]["due"] == iso
    t = db.session.get(Task, r["task_ids"][0])
    assert t.due_date == _utc(_tomorrow())
    assert t.reminder_date == t.due_date - timedelta(minutes=30)
    at.execute_tool(user, "create_task", {"description": "בלי תאריך"})
    assert at.execute_tool(user, "list_tasks", {"filter": "no_date"})["tasks"][0]["description"] == "בלי תאריך"
    assert at.execute_tool(user, "list_tasks", {"filter": "upcoming"})["task_ids"] == [t.id]
    assert at.execute_tool(user, "list_tasks", {"filter": "all"})["total"] == 2


def test_overdue_list_and_bulk(user):
    t = _add(user, "late", datetime.utcnow() - timedelta(hours=3))
    assert at.execute_tool(user, "list_tasks", {"filter": "overdue"})["task_ids"] == [t.id]
    assert at.execute_tool(user, "bulk_reschedule", {"filter": "overdue", "target": "next_hour"})["ok"]
    db.session.refresh(t)
    assert t.due_date > datetime.utcnow()
    assert not at.execute_tool(user, "bulk_reschedule", {"filter": "overdue", "target": "2026-12-20T10:00"})["ok"]
    d = _add(user, "dateless")
    assert at.execute_tool(user, "bulk_reschedule", {"filter": "no_date", "target": "next_hour"})["ok"]
    db.session.refresh(d)
    assert d.due_date is not None


def test_find_tasks(user):
    t = _add(user, "לקנות חלב")
    _add(user, "להתקשר לאמא")
    r = at.execute_tool(user, "find_tasks", {"query": "חלב"})
    assert r["ok"] and r["candidates"][0]["id"] == t.id and "score" in r["candidates"][0]


def test_update_and_complete(user):
    t = _add(user, "old")
    iso = _tomorrow(15).strftime('%Y-%m-%dT%H:%M')
    r = at.execute_tool(user, "update_task", {"task_id": t.id, "description": "new", "due": iso})
    assert r["ok"], r
    db.session.refresh(t)
    assert t.description == "new" and t.due_date == _utc(_tomorrow(15))
    assert at.execute_tool(user, "complete_task", {"task_id": t.id})["ok"]
    db.session.refresh(t)
    assert t.status == "completed"
    assert at.execute_tool(user, "list_tasks", {"filter": "completed"})["task_ids"] == [t.id]


def test_delete_and_describe(user):
    t = _add(user, "ללכת לרופא")
    assert at.describe_action("delete_task", {"task_id": t.id}, user) == "למחוק את המשימה 'ללכת לרופא'?"
    assert at.execute_tool(user, "delete_task", {"task_id": t.id})["ok"]
    assert db.session.get(Task, t.id) is None


def test_ownership(user, user2):
    t = _add(user, "private")
    for name, args in [("delete_task", {"task_id": t.id}), ("complete_task", {"task_id": t.id}),
                       ("update_task", {"task_id": t.id, "description": "x"}),
                       ("stop_recurring", {"pattern_id": t.id})]:
        r = at.execute_tool(user2, name, args)
        assert r == {"ok": False, "error": "not found"}, name
    assert db.session.get(Task, t.id) is not None
    assert at.execute_tool(user2, "list_tasks", {"filter": "all"})["task_ids"] == []


def test_recurring_create_update_stop(user):
    r = at.execute_tool(user, "create_recurring_task",
                        {"description": "ספורט", "pattern": "weekly", "days_of_week": ["monday", "thursday"], "time": "07:30"})
    assert r["ok"], r
    pid = r["pattern_id"]
    p = db.session.get(Task, pid)
    assert p.recurrence_pattern == "specific_days" and p.is_recurring
    r2 = at.execute_tool(user, "update_recurring", {"pattern_id": pid, "description": "ריצה"})
    assert r2["ok"], r2
    db.session.refresh(p)
    assert p.description == "ריצה"
    assert "ריצה" in at.describe_action("stop_recurring", {"pattern_id": pid}, user)
    assert at.execute_tool(user, "stop_recurring", {"pattern_id": pid, "delete_instances": True})["ok"]
    db.session.refresh(p)
    assert p.status == "cancelled"


def test_monthly_requires_day(user):
    assert not at.execute_tool(user, "create_recurring_task", {"description": "x", "pattern": "monthly", "time": "09:00"})["ok"]
    assert at.execute_tool(user, "create_recurring_task",
                           {"description": "שכר דירה", "pattern": "monthly", "day_of_month": 1, "time": "09:00"})["ok"]


def test_stats_and_ask_choice(user):
    _add(user, "a")
    assert at.execute_tool(user, "get_stats", {})["stats"]["pending"] == 1
    assert at.execute_tool(user, "ask_user_choice", {"question": "?", "options": []}) == {"ok": True, "ui": "list"}


class FakeCal:
    def __init__(self, events=None, fail=False):
        self.events, self.fail = events or [], fail

    def fetch_events(self, user, s, e, fetch_all=False):
        if self.fail:
            raise RuntimeError("boom")
        return self.events


def test_schedule_and_free_slots(user, task_service):
    day = _tomorrow(0).date()
    ev = {"title": "meeting", "start": IL.localize(datetime(day.year, day.month, day.day, 10, 0)),
          "end": IL.localize(datetime(day.year, day.month, day.day, 12, 0))}
    task_service.calendar_service = FakeCal([ev])
    user.google_calendar_enabled = True
    db.session.commit()
    _add(user, "call", _utc(_tomorrow(14, 0)))
    r = at.execute_tool(user, "get_schedule", {"from": f"{day}T00:00", "to": f"{day}T23:59"})
    assert r["ok"] and len(r["tasks"]) == 1 and r["events"][0]["title"] == "meeting"
    r = at.execute_tool(user, "find_free_slots", {"date": str(day), "min_minutes": 60})
    got = [(s["start"], s["end"]) for s in r["slots"]]
    assert got == [("09:00", "10:00"), ("12:00", "14:00"), ("14:30", "18:00")]


def test_calendar_failure_tolerated(user, task_service):
    task_service.calendar_service = FakeCal(fail=True)
    user.google_calendar_enabled = True
    db.session.commit()
    day = _tomorrow().date()
    r = at.execute_tool(user, "get_schedule", {"from": f"{day}T00:00", "to": f"{day}T23:59"})
    assert r["ok"] and r["events"] == [] and r["calendar_error"]
    assert at.execute_tool(user, "find_free_slots", {"date": str(day)})["slots"][0]["start"] == "09:00"

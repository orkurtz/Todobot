from datetime import datetime, timedelta

import pytz

from src.models.database import db, Task

ISRAEL = pytz.timezone("Asia/Jerusalem")


def _add(user, desc, **kw):
    t = Task(user_id=user.id, description=desc, **kw)
    db.session.add(t)
    db.session.commit()
    return t


def _next_hour_utc():
    now = datetime.now(ISRAEL).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    return now.astimezone(pytz.UTC).replace(tzinfo=None)


def test_assign_due_date_to_dateless_tasks(task_service, user):
    plain = _add(user, "plain")
    template = _add(user, "template", is_recurring=True, recurrence_pattern="daily")
    done = _add(user, "done", status="completed")
    dated_due = datetime.utcnow() + timedelta(days=3)
    dated = _add(user, "dated", due_date=dated_due)

    msg = task_service.assign_due_date_to_dateless_tasks(user.id)

    assert "עודכנו 1" in msg
    db.session.expire_all()
    expected = _next_hour_utc()
    # tolerate an hour rollover between the call and the expectation
    assert abs((Task.query.get(plain.id).due_date - expected).total_seconds()) <= 3600
    assert Task.query.get(plain.id).due_date.minute == 0
    assert Task.query.get(template.id).due_date is None
    assert Task.query.get(done.id).due_date is None
    assert Task.query.get(dated.id).due_date == dated_due


def test_assign_due_date_none_found(task_service, user):
    assert task_service.assign_due_date_to_dateless_tasks(user.id) == "📋 אין משימות ללא תאריך יעד."


def test_delay_all_overdue_to_next_hour(task_service, user):
    overdue = _add(user, "overdue", due_date=datetime.utcnow() - timedelta(days=1))
    future_due = datetime.utcnow() + timedelta(days=2)
    future = _add(user, "future", due_date=future_due)
    done = _add(user, "done", status="completed", due_date=datetime.utcnow() - timedelta(days=1))
    done_due = done.due_date
    no_date = _add(user, "nodate")

    msg = task_service.delay_all_overdue_to_next_hour(user.id)

    assert "עודכנו 1" in msg
    db.session.expire_all()
    new_due = Task.query.get(overdue.id).due_date
    assert new_due > datetime.utcnow() and new_due.minute == 0
    assert Task.query.get(future.id).due_date == future_due
    assert Task.query.get(done.id).due_date == done_due
    assert Task.query.get(no_date.id).due_date is None


def test_delay_overdue_none_found(task_service, user):
    assert task_service.delay_all_overdue_to_next_hour(user.id) == "📋 אין משימות שעבר זמנן."

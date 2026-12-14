from src.routes.webhook import handle_basic_commands


def _has_hebrew(s):
    return any("\u05d0" <= c <= "\u05ea" for c in s)


def test_help_command(user):
    reply = handle_basic_commands(user.id, "עזרה")
    assert reply and _has_hebrew(reply)


def test_full_help_command(user):
    reply = handle_basic_commands(user.id, "עזרה מלאה")
    assert reply and "המדריך המלא" in reply


def test_task_list_empty(user):
    reply = handle_basic_commands(user.id, "משימות")
    assert reply and _has_hebrew(reply)

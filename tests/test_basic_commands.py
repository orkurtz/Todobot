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
    assert isinstance(reply, dict) and _has_hebrew(reply["text"])
    assert "list" not in reply and "buttons" not in reply


def test_new_task_command_asks_what(user):
    assert handle_basic_commands(user.id, "משימה חדשה")["text"].startswith("📝 מה המשימה?")


def test_help_mentions_multi_done_and_no_form(user):
    for text in ("עזרה", "עזרה מלאה"):
        reply = handle_basic_commands(user.id, text)
        assert "5 ו-6 הושלמו" in reply and "טופס" not in reply

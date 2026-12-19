"""Agent loop tests with a scripted fake genai client and a fake agent_tools module."""
import time
from types import SimpleNamespace

import pytest
from google.genai import types

import src.app as app_module
from src.services import agent_service, state_store
from src.routes.webhook import handle_button_click


class FakeResponse:
    def __init__(self, text=None, calls=None):
        self.text = text
        parts = [types.Part.from_function_call(name=n, args=a) for n, a in (calls or [])]
        if text:
            parts.append(types.Part.from_text(text=text))
        self.candidates = [SimpleNamespace(content=types.Content(role="model", parts=parts))]
        self.function_calls = [SimpleNamespace(name=n, args=a) for n, a in (calls or [])] or None
        self.usage_metadata = None


class FakeClient:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []
        self.models = SimpleNamespace(generate_content=self._gen)

    def _gen(self, model, contents, config):
        self.calls.append(list(contents))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeTools:
    TOOL_DECLARATIONS = []
    CONFIRM_TOOLS = {"delete_tasks", "bulk_reschedule", "stop_recurring"}

    def __init__(self):
        self.executed = []

    def execute_tool(self, user, name, args):
        self.executed.append((name, args))
        if name == "list_tasks":
            return {"ok": True, "task_ids": [5, 3]}
        if name == "delete_tasks":
            return {"ok": True, "message": "נמחק", "task_ids": [3]}
        if name == "create_task":
            return {"ok": True, "task": {"id": 9, "description": "לקנות חלב", "due": None}, "task_ids": [9]}
        if name == "complete_tasks":
            return {"ok": True, "items": [{"status": "ok", "id": 5, "description": "משימה חמש", "due": None},
                                          {"status": "ok", "id": 6, "description": "משימה שש", "due": None}],
                    "missing": [], "missing_ids": [], "task_ids": [5, 6]}
        return {"ok": True}

    def prepare_confirm(self, user, name, args):
        return {"task_ids": list(args.get("task_ids") or []), "missing_numbers": []}, True

    def merge_confirm_args(self, a, b):
        return {"task_ids": a["task_ids"] + b["task_ids"], "missing_numbers": []}

    def describe_action(self, name, args, user):
        return f"למחוק {args}?"


@pytest.fixture
def setup(app, user, monkeypatch):
    monkeypatch.setenv("AGENT_MODE", "all")
    tools = FakeTools()
    monkeypatch.setattr(agent_service, "_tools", lambda: tools)
    state_store._mem.clear()

    def install(script):
        client = FakeClient(script)
        fake_ai = SimpleNamespace(client=client, agent_model="m", fast_model="m", is_over_budget=lambda uid: False,
                                  _log_usage=lambda *a, **k: None)
        monkeypatch.setattr(app_module, "ai_service", fake_ai)
        return client
    return SimpleNamespace(tools=tools, install=install, user=user)


def test_plain_answer(setup):
    client = setup.install([FakeResponse(text="שלום!")])
    reply = agent_service.handle_user_input(setup.user, text="היי")
    assert reply == {"text": "שלום!"}
    assert len(client.calls) == 1


def test_tool_call_then_answer_and_working_set(setup):
    client = setup.install([FakeResponse(calls=[("list_tasks", {"filter": "today"})]), FakeResponse(text="הנה")])
    reply = agent_service.handle_user_input(setup.user, text="מה יש לי")
    assert reply["text"] == "הנה"
    assert setup.tools.executed == [("list_tasks", {"filter": "today"})]
    # second call has: user, model call (as-is), function response
    assert [c.role for c in client.calls[1]] == ["user", "model", "user"]
    assert state_store.get(f"agent:ws:{setup.user.id}") == [5, 3]


def test_confirm_flow_and_cancel(setup):
    setup.install([FakeResponse(calls=[("delete_tasks", {"task_ids": [3]})])])
    reply = agent_service.handle_user_input(setup.user, text="מחק את הפגישה")
    assert [b["title"] for b in reply["buttons"]] == ["✅ אישור", "❌ ביטול"]
    assert setup.tools.executed == []  # not executed yet
    confirm_id, cancel_id = (b["id"] for b in reply["buttons"])
    out = handle_button_click(setup.user.id, confirm_id)
    assert out["text"].startswith("✅ בוצע")
    assert setup.tools.executed == [("delete_tasks", {"task_ids": [3], "missing_numbers": []})]
    assert handle_button_click(setup.user.id, confirm_id)["text"] == agent_service.EXPIRED_TEXT  # no double run

    setup.install([FakeResponse(calls=[("delete_tasks", {"task_ids": [4]})])])
    reply = agent_service.handle_user_input(setup.user, text="מחק 4")
    cid = reply["buttons"][1]["id"]
    assert handle_button_click(setup.user.id, cid)["text"] == "בוטל 👍"
    assert handle_button_click(setup.user.id, reply["buttons"][0]["id"])["text"] == agent_service.EXPIRED_TEXT
    assert len(setup.tools.executed) == 1


def test_confirm_wrong_user(setup):
    setup.install([FakeResponse(calls=[("delete_tasks", {"task_ids": [3]})])])
    reply = agent_service.handle_user_input(setup.user, text="מחק 3")
    assert handle_button_click(setup.user.id + 99, reply["buttons"][0]["id"])["text"] == agent_service.EXPIRED_TEXT


def test_ask_user_choice_list_and_selection(setup):
    opts = [{"id": "7", "title": "x" * 40, "description": "d" * 100}, {"id": "8", "title": "שניה"}]
    client = setup.install([FakeResponse(calls=[("ask_user_choice", {"question": "איזו?", "options": opts})]),
                            FakeResponse(text="סגור")])
    reply = agent_service.handle_user_input(setup.user, text="מחק את הפגישה")
    rows = reply["list"]["rows"]
    assert reply["text"] == "איזו?" and len(rows) == 2
    assert len(rows[0]["title"]) == 24 and len(rows[0]["description"]) == 72
    out = handle_button_click(setup.user.id, rows[1]["id"])
    assert out["text"] == "סגור"
    last_user_text = client.calls[1][-1].parts[0].text
    assert "מחק את הפגישה" in last_user_text and "[בחירה] שניה (id=8)" in last_user_text


def test_short_choice_becomes_buttons(setup):
    opts = [{"id": "yes", "title": "כן"}, {"id": "no", "title": "לא"}]
    client = setup.install([FakeResponse(calls=[("ask_user_choice", {"question": "להוסיף ליומן?", "options": opts})]),
                            FakeResponse(text="סגור")])
    reply = agent_service.handle_user_input(setup.user, text="פגישה מחר")
    assert "list" not in reply and [b["title"] for b in reply["buttons"]] == ["כן", "לא"]
    assert handle_button_click(setup.user.id, reply["buttons"][0]["id"])["text"] == "סגור"
    assert "[בחירה] כן (id=yes)" in client.calls[1][-1].parts[0].text


def test_duplicate_choice_titles_stay_a_list(setup):
    opts = [{"id": "1", "title": "פגישה"}, {"id": "2", "title": "פגישה"}]
    setup.install([FakeResponse(calls=[("ask_user_choice", {"question": "איזו?", "options": opts})])])
    assert "list" in agent_service.handle_user_input(setup.user, text="מחק פגישה")


def test_expired_pending(setup, monkeypatch):
    setup.install([FakeResponse(calls=[("delete_tasks", {"task_ids": [3]})])])
    reply = agent_service.handle_user_input(setup.user, text="מחק 3")
    t = time.time()
    monkeypatch.setattr(time, "time", lambda: t + 16 * 60)
    assert handle_button_click(setup.user.id, reply["buttons"][0]["id"])["text"] == agent_service.EXPIRED_TEXT


def test_mode_off_uses_old_pipeline(setup, monkeypatch):
    monkeypatch.setenv("AGENT_MODE", "off")
    client = setup.install([])
    monkeypatch.setattr(app_module.ai_service, "parse_tasks", lambda *a, **k: [], raising=False)
    monkeypatch.setattr(app_module.ai_service, "get_response", lambda *a, **k: "ישן", raising=False)
    reply = agent_service.handle_user_input(setup.user, text="היי מה נשמע")
    assert "ישן" in reply["text"] and client.calls == []


def test_agent_exception_falls_back(setup, monkeypatch):
    client = setup.install([RuntimeError("404 model not found")])
    monkeypatch.setattr(app_module.ai_service, "parse_tasks", lambda *a, **k: [], raising=False)
    monkeypatch.setattr(app_module.ai_service, "get_response", lambda *a, **k: "גיבוי", raising=False)
    reply = agent_service.handle_user_input(setup.user, text="היי מה נשמע")
    assert "גיבוי" in reply["text"] and len(client.calls) == 1


def test_over_budget_no_model_call(setup, monkeypatch):
    client = setup.install([])
    monkeypatch.setattr(app_module.ai_service, "is_over_budget", lambda uid: True)
    reply = agent_service.handle_user_input(setup.user, text="היי מה נשמע")
    assert reply["text"] == agent_service.OVER_BUDGET_TEXT and client.calls == []


def test_help_list_for_agent_users(setup):
    reply = agent_service.handle_user_input(setup.user, text="עזרה")
    assert len(reply["list"]["rows"]) <= 10 and reply["list"]["rows"][0]["id"] == "help:0"


def test_voice_through_agent(setup):
    client = setup.install([FakeResponse(text="שמעתי אותך")])
    reply = agent_service.handle_user_input(setup.user, audio=b"abc", mime_type="audio/ogg; codecs=opus")
    assert reply["text"] == "שמעתי אותך"
    assert client.calls[0][-1].parts[0].inline_data.mime_type == "audio/ogg"


def test_state_store_expiry(monkeypatch):
    state_store._mem.clear()
    state_store.put("k", {"a": 1}, ttl=10)
    assert state_store.get("k") == {"a": 1}
    t = time.time()
    monkeypatch.setattr(time, "time", lambda: t + 11)
    assert state_store.get("k") is None


def test_agent_applies_reads_admin_env(monkeypatch):
    from types import SimpleNamespace
    from src.services import agent_service
    monkeypatch.setenv('AGENT_MODE', 'admins')
    monkeypatch.setenv('ADMIN_PHONE_NUMBERS', '["+972500000001", "972500000002"]')
    assert agent_service.agent_applies(SimpleNamespace(phone_number='972500000001'))
    assert agent_service.agent_applies(SimpleNamespace(phone_number='+972500000002'))
    assert not agent_service.agent_applies(SimpleNamespace(phone_number='972500000003'))


def test_agent_switches_to_fast_model_when_busy(monkeypatch):
    """A 503 on the agent model must retry the same turn on the fast model, not fall back."""
    import src.services.agent_service as svc
    from types import SimpleNamespace
    calls = []

    class Models:
        def generate_content(self, model, contents, config):
            calls.append(model)
            if model == 'agent-m':
                raise RuntimeError('503 UNAVAILABLE')
            return SimpleNamespace(function_calls=None, text='שלום', candidates=[], usage_metadata=None)

    ai = SimpleNamespace(client=SimpleNamespace(models=Models()), agent_model='agent-m', fast_model='fast-m',
                         is_over_budget=lambda uid: False, _log_usage=lambda *a, **k: None)
    import src.app as app_mod
    monkeypatch.setattr(app_mod, 'ai_service', ai, raising=False)
    monkeypatch.setattr(svc, '_history_contents', lambda uid: [])
    monkeypatch.setattr(svc, '_build_system_prompt', lambda u: 'sys')
    monkeypatch.setattr(svc, '_tools', lambda: SimpleNamespace(TOOL_DECLARATIONS=[], CONFIRM_TOOLS=set()))
    import src.routes.webhook as wh
    monkeypatch.setattr(wh, 'save_message', lambda *a, **k: None)
    reply = svc._run_agent(SimpleNamespace(id=1), text='היי')
    assert reply['text'] == 'שלום'
    assert calls == ['agent-m', 'fast-m']


def test_receipt_names_the_task_and_model_text_dropped(setup):
    setup.install([FakeResponse(calls=[("create_task", {"description": "לקנות חלב"})]), FakeResponse(text="סגור, הוספתי")])
    reply = agent_service.handle_user_input(setup.user, text="תוסיף חלב")
    assert "📝 נוצרה: *לקנות חלב*" in reply["text"] and "סגור" not in reply["text"]
    assert [b["id"] for b in reply["buttons"]] == ["task:hour:9", "task:tomorrow:9", "task:nodate:9"]  # no date: asks when


def test_model_question_kept_after_receipt(setup):
    setup.install([FakeResponse(calls=[("complete_tasks", {"numbers": [5, 6]})]), FakeResponse(text="לסמן עוד משהו?")])
    reply = agent_service.handle_user_input(setup.user, text="5 ו-6 סיימתי, יש עוד")
    assert "✅ הושלמו 2 משימות:" in reply["text"] and "• *משימה חמש*" in reply["text"]
    assert reply["text"].endswith("לסמן עוד משהו?")
    assert reply["buttons"][0]["id"].startswith("undo:")


def test_model_fails_after_tools_returns_receipts(setup):
    setup.install([FakeResponse(calls=[("create_task", {"description": "לקנות חלב"})]), RuntimeError("503")])
    reply = agent_service.handle_user_input(setup.user, text="תוסיף חלב")
    assert "📝 נוצרה: *לקנות חלב*" in reply["text"] and reply["text"] != agent_service.PARTIAL_TEXT


def test_mutation_and_confirm_in_same_response(setup):
    setup.install([FakeResponse(calls=[("create_task", {"description": "x"}), ("delete_tasks", {"task_ids": [3]}),
                                       ("delete_tasks", {"task_ids": [4]})])])
    reply = agent_service.handle_user_input(setup.user, text="הוסף ומחק")
    assert [n for n, _ in setup.tools.executed] == ["create_task"]  # delete waits for confirmation
    assert reply["text"].startswith("📝 נוצרה: *לקנות חלב*") and "למחוק" in reply["text"]
    out = handle_button_click(setup.user.id, reply["buttons"][0]["id"])
    assert setup.tools.executed[-1] == ("delete_tasks", {"task_ids": [3, 4], "missing_numbers": []})  # merged into one
    assert out["text"].startswith("✅ בוצע")


def test_shown_list_in_prompt_is_frozen_numbering(setup):
    from src.models.database import db, Task
    from src.services import task_ui
    ids = []
    for d in ("a", "b", "c"):
        t = Task(user_id=setup.user.id, description=d, status="pending")
        db.session.add(t)
        db.session.commit()
        ids.append(t.id)
    task_ui.save_shown_list(setup.user.id, ids)
    t = db.session.get(Task, ids[1])
    t.status = "completed"
    db.session.commit()
    prompt = agent_service._build_system_prompt(setup.user)
    assert "Task list last shown to the user" in prompt and f"2) #{ids[1]} b" in prompt and "[already done]" in prompt
    assert "Recently touched tasks" in prompt


def test_fake_receipt_is_not_sent_and_tool_runs(setup):
    """The model copied a receipt instead of calling create_task: ask it again, the task must really be created."""
    client = setup.install([FakeResponse(text="📝 נוצרה: *לקנות חלב*\n📅 ללא תאריך"),
                            FakeResponse(calls=[("create_task", {"description": "לקנות חלב"})]), FakeResponse(text="")])
    reply = agent_service.handle_user_input(setup.user, text="לקנות חלב")
    assert setup.tools.executed == [("create_task", {"description": "לקנות חלב"})]
    assert reply["text"].startswith("📝 נוצרה: *לקנות חלב*") and len(client.calls) == 3


@pytest.mark.parametrize("fake", ["📝 נוצרה: *לקנות חלב*", "[system receipt] 🗑️ נמחקה: *חלב*",
                                  "✅ הושלמו 2 משימות:\n• *א*", "הוספתי את לקנות חלב"])
def test_repeated_fake_receipt_becomes_honest_failure(setup, fake):
    setup.install([FakeResponse(text=fake), FakeResponse(text=fake)])
    reply = agent_service.handle_user_input(setup.user, text="לקנות חלב")
    assert reply == {"text": agent_service.NOT_DONE_TEXT} and setup.tools.executed == []


def test_truthful_answer_about_the_past_is_kept(setup):
    ans = "המשימה לקנות חלב הושלמה אתמול"
    setup.install([FakeResponse(text=ans), FakeResponse(text=ans)])
    assert agent_service.handle_user_input(setup.user, text="מה עם החלב")["text"] == ans


def test_receipts_are_marked_in_history(setup):
    setup.install([FakeResponse(calls=[("create_task", {"description": "לקנות חלב"})]), FakeResponse(text="")])
    agent_service.handle_user_input(setup.user, text="לקנות חלב")
    client = setup.install([FakeResponse(text="שלום!")])
    agent_service.handle_user_input(setup.user, text="היי")
    assert client.calls[0][1].parts[0].text.startswith(agent_service.RECEIPT_MARK)

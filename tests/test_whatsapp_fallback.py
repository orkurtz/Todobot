import os
from types import SimpleNamespace

os.environ.setdefault("WHATSAPP_TOKEN", "dummy")

from src.services.whatsapp_service import WhatsAppService  # noqa: E402


def _svc(monkeypatch):
    monkeypatch.setenv("WHATSAPP_TOKEN", "dummy")
    monkeypatch.setenv("WA_TEMPLATES_ENABLED", "true")
    svc = WhatsAppService(redis_client=None)
    calls = []
    monkeypatch.setattr(svc, "send_message", lambda to, text: {"success": True, "response": {"messages": [{"id": "wamid.X"}]}})
    monkeypatch.setattr(svc, "send_template", lambda to, name, params, language='he': calls.append((to, name, params)) or {"success": True})
    return svc, calls


def test_fallback_on_131047_once(monkeypatch):
    svc, calls = _svc(monkeypatch)
    svc.send_proactive(SimpleNamespace(id=1, phone_number="972500000000"), "hi", "task_reminder", ["buy milk"])
    svc.handle_failed_status("wamid.X", [131047])
    assert calls == [("972500000000", "task_reminder", ["buy milk"])]
    svc.handle_failed_status("wamid.X", [131047])
    assert len(calls) == 1


def test_other_code_does_nothing(monkeypatch):
    svc, calls = _svc(monkeypatch)
    svc.send_proactive(SimpleNamespace(id=1, phone_number="972500000000"), "hi", "task_reminder", ["x"])
    svc.handle_failed_status("wamid.X", [131000])
    assert calls == []

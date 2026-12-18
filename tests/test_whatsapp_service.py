import os
import pytest
from types import SimpleNamespace

os.environ.setdefault("WHATSAPP_TOKEN", "dummy")
from src.services.whatsapp_service import WhatsAppService


@pytest.fixture
def svc(monkeypatch):
    monkeypatch.setenv("WHATSAPP_TOKEN", "dummy")
    s = WhatsAppService()
    s.sent = []
    s.fail_types = set()

    def fake(payload, max_retries=3):
        kind = payload.get("interactive", {}).get("type", "text")
        s.sent.append(payload)
        if kind in s.fail_types:
            raise Exception("WhatsApp client error: HTTP 400: bad flow")
        return {"messages": [{"id": "wamid.X"}]}
    monkeypatch.setattr(s, "_make_api_call_with_retry", fake)
    return s


def test_long_text_sent_first(svc):
    long = "שורה\n" * 400  # > 1024
    svc.send_reply("972", {"text": long, "buttons": [{"id": "a", "title": "A"}]})
    assert svc.sent[0]["text"]["body"].endswith("שורה\n") or "שורה" in svc.sent[0]["text"]["body"]
    assert svc.sent[1]["interactive"]["body"]["text"] == "מה עושים? 👇"
    assert len(svc.sent) == 2


def test_text_over_4096_split(svc):
    svc.send_message("972", "\n".join(["x" * 100] * 100))
    assert len(svc.sent) >= 3 and all(len(p["text"]["body"]) <= 4097 for p in svc.sent)


def test_proactive_buttons(svc):
    user = SimpleNamespace(phone_number="972", id=1)
    r = svc.send_proactive(user, "תזכורת", "tpl", [], buttons=[{"id": "a", "title": "A"}])
    assert r["success"] and r["response"]["messages"][0]["id"] == "wamid.X"
    assert svc.sent[0]["interactive"]["type"] == "button"

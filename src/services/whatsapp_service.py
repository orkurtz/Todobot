"""
WhatsApp API service for sending messages and handling interactions
"""
import os
import requests
import json
import time
import random
from typing import Dict, Any, List, Optional

from ..utils.rate_limiter import APIRateLimiter
from ..utils.circuit_breaker import CircuitBreaker

TEXT_LIMIT = 4096        # plain text body
BUTTON_BODY_LIMIT = 1024  # reply buttons body (official docs)
LIST_BODY_LIMIT = 4096    # list body (official docs)
SHORT_BODY = "מה עושים? 👇"


class WhatsAppService:
    """Handle WhatsApp API interactions"""
    
    def __init__(self, redis_client=None):
        self.api_url = "https://graph.facebook.com/v22.0/928083353711261/messages"
        self.token = os.getenv('WHATSAPP_TOKEN')
        if not self.token:
            raise ValueError("WHATSAPP_TOKEN environment variable is required")
        
        self.headers = {
            'Authorization': f'Bearer {self.token}',
            'Content-Type': 'application/json'
        }
        
        # Rate limiting and circuit breaker
        self.rate_limiter = APIRateLimiter(
            service_name="whatsapp",
            requests_per_minute=50,
            requests_per_hour=1000,
            requests_per_day=10000,
            redis_client=redis_client
        )
        
        self.circuit_breaker = CircuitBreaker(
            service_name="whatsapp",
            failure_threshold=5,
            recovery_timeout=60
        )
        self.redis_client = redis_client
        self._pending_fallbacks: Dict[str, str] = {}  # in-memory fallback when Redis is unavailable
    
    def send_message(self, to: str, text: str) -> Dict[str, Any]:
        """Send a text message via WhatsApp API with RTL support (splits >4096 chars on line breaks)"""
        if len(text) > TEXT_LIMIT:
            result = {"success": True}
            for chunk in self._split_text(text, TEXT_LIMIT):
                result = self.send_message(to, chunk)
                if not result.get("success"):
                    return result
            return result
        # Check rate limiting
        allowed, error_msg = self.rate_limiter.is_allowed()
        if not allowed:
            return {"success": False, "error": f"Rate limit exceeded: {error_msg}"}
        
        # Check circuit breaker
        available, status_msg = self.circuit_breaker.is_available()
        if not available:
            return {"success": False, "error": f"Service unavailable: {status_msg}"}
        
        # Add RTL marker for Hebrew text
        rtl_text = f"\u200F{text}"  # Add Right-to-Left Mark at start
        
        payload = {
            "messaging_product": "whatsapp",
            "to": to,
            "text": {"body": rtl_text}
        }
        
        try:
            response = self._make_api_call_with_retry(payload)
            self.circuit_breaker.record_success()
            return {"success": True, "response": response}
            
        except Exception as e:
            print(f"❌ WhatsApp send message error: {e}")
            self.circuit_breaker.record_failure(e)
            return {"success": False, "error": str(e)}
    
    def send_template(self, to: str, template_name: str, params: List[str], language: str = 'he') -> Dict[str, Any]:
        """Send an approved template message (works outside the 24h window)"""
        allowed, error_msg = self.rate_limiter.is_allowed()
        if not allowed:
            return {"success": False, "error": f"Rate limit exceeded: {error_msg}"}

        available, status_msg = self.circuit_breaker.is_available()
        if not available:
            return {"success": False, "error": f"Service unavailable: {status_msg}"}

        payload = {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": language},
                "components": [{
                    "type": "body",
                    "parameters": [{"type": "text", "text": str(p)} for p in params]
                }]
            }
        }

        try:
            response = self._make_api_call_with_retry(payload)
            self.circuit_breaker.record_success()
            return {"success": True, "response": response}
        except Exception as e:
            print(f"❌ WhatsApp send template error: {e}")
            self.circuit_breaker.record_failure(e)
            return {"success": False, "error": str(e)}

    def send_proactive(self, user, text: str, template_name: str, params: List[str],
                       buttons: Optional[List[Dict]] = None) -> Dict[str, Any]:
        """Try free-form first. Outside the 24h window Meta usually accepts the send and reports 131047
        later via the status webhook, so a pending template fallback is stored (see handle_failed_status)."""
        if buttons:
            result = self.send_interactive_message(user.phone_number, text, buttons)
        else:
            result = self.send_message(user.phone_number, text)
        templates_on = os.getenv('WA_TEMPLATES_ENABLED', 'false').lower() == 'true'
        if result.get("success"):
            if templates_on:
                try:
                    wamid = result["response"]["messages"][0]["id"]
                    self._store_fallback(wamid, {"user_id": user.id, "phone": user.phone_number,
                                                 "template_name": template_name, "params": list(params)})
                except (KeyError, IndexError, TypeError):
                    pass
            return result
        if '131047' not in str(result.get("error", "")):
            return result
        if templates_on:
            return self.send_template(user.phone_number, template_name, params)
        print(f"❌ Reminder NOT delivered to user {user.id}: outside 24h window and templates disabled "
              f"(set WA_TEMPLATES_ENABLED=true after templates are approved)")
        return result

    def _store_fallback(self, wamid: str, record: Dict[str, Any]):
        key, payload = f"wa_fallback:{wamid}", json.dumps(record)
        if self.redis_client is not None:
            try:
                self.redis_client.setex(key, 3600, payload)
                return
            except Exception as e:
                print(f"⚠️ Redis unavailable for fallback record, using memory: {e}")
        self._pending_fallbacks[key] = payload

    def _pop_fallback(self, wamid: str) -> Optional[Dict[str, Any]]:
        key = f"wa_fallback:{wamid}"
        raw = self._pending_fallbacks.pop(key, None)
        if raw is None and self.redis_client is not None:
            try:
                raw = self.redis_client.get(key)
                if raw is not None:
                    self.redis_client.delete(key)
            except Exception as e:
                print(f"⚠️ Redis error reading fallback record: {e}")
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode('utf-8')
        return json.loads(raw)

    def handle_failed_status(self, wamid: str, error_codes: List[int]):
        """Called from the status webhook when a message failed; sends the template fallback on 131047"""
        if 131047 not in (error_codes or []):
            return
        record = self._pop_fallback(wamid)
        if not record:
            print(f"❌ Not delivered (outside 24h window): wamid={wamid}")
            return
        result = self.send_template(record["phone"], record["template_name"], record["params"])
        if result.get("success"):
            print(f"✅ Template fallback sent for wamid={wamid} (user {record['user_id']}, {record['template_name']})")
        else:
            print(f"❌ Template fallback FAILED for wamid={wamid} (user {record['user_id']}): {result.get('error')}")

    @staticmethod
    def _split_text(text: str, limit: int) -> List[str]:
        """Split on line breaks into chunks <= limit (hard-cut a single over-long line)"""
        chunks, cur = [], ""
        for line in text.split("\n"):
            while len(line) > limit:
                if cur:
                    chunks.append(cur)
                    cur = ""
                chunks.append(line[:limit])
                line = line[limit:]
            if cur and len(cur) + 1 + len(line) > limit:
                chunks.append(cur)
                cur = line
            else:
                cur = f"{cur}\n{line}" if cur else line
        if cur:
            chunks.append(cur)
        return chunks or [text]

    def send_reply(self, to: str, reply: dict) -> Dict[str, Any]:
        """Send a Reply dict ({"text", "buttons"?, "list"?}).
        Preference: list -> buttons -> text; exactly one user-visible version is delivered."""
        text = reply["text"]
        limit = LIST_BODY_LIMIT if (reply.get("list") and not reply.get("buttons")) else BUTTON_BODY_LIMIT
        body = text
        if (reply.get("list") or reply.get("buttons")) and len(text) > limit:
            sent = self.send_message(to, text)  # full text first, then a short interactive body
            if not sent.get("success"):
                return sent
            body = SHORT_BODY
        if reply.get("list"):
            lst = reply["list"]
            return self.send_list(to, body, lst["button"], lst["rows"])
        if reply.get("buttons"):
            return self.send_interactive_message(to, body, reply["buttons"])
        return self.send_message(to, body)

    def send_list(self, to: str, body: str, button_label: str, rows: List[Dict]) -> Dict[str, Any]:
        """Send an interactive list message (one section; Graph limits: button 20, title 24, description 72, 10 rows)"""
        allowed, error_msg = self.rate_limiter.is_allowed()
        if not allowed:
            return {"success": False, "error": f"Rate limit exceeded: {error_msg}"}
        available, status_msg = self.circuit_breaker.is_available()
        if not available:
            return {"success": False, "error": f"Service unavailable: {status_msg}"}
        if not rows:
            return self.send_message(to, body)
        if len(body) > LIST_BODY_LIMIT:
            sent = self.send_message(to, body)
            if not sent.get("success"):
                return sent
            body = SHORT_BODY

        section_rows = []
        for r in rows[:10]:
            row = {"id": str(r["id"])[:200], "title": str(r["title"])[:24]}
            if r.get("description"):
                row["description"] = str(r["description"])[:72]
            section_rows.append(row)
        payload = {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "interactive",
            "interactive": {
                "type": "list",
                "body": {"text": body},
                "action": {"button": button_label[:20], "sections": [{"title": "אפשרויות", "rows": section_rows}]}
            }
        }
        try:
            response = self._make_api_call_with_retry(payload)
            self.circuit_breaker.record_success()
            return {"success": True, "response": response}
        except Exception as e:
            print(f"❌ WhatsApp list message error: {e}")
            self.circuit_breaker.record_failure(e)
            return self.send_message(to, body)

    def send_interactive_message(self, to: str, text: str, buttons: List[Dict] = None) -> Dict[str, Any]:
        """Send an interactive message with buttons"""
        # Check rate limiting
        allowed, error_msg = self.rate_limiter.is_allowed()
        if not allowed:
            return {"success": False, "error": f"Rate limit exceeded: {error_msg}"}
        
        # Check circuit breaker  
        available, status_msg = self.circuit_breaker.is_available()
        if not available:
            return {"success": False, "error": f"Service unavailable: {status_msg}"}
        
        if not buttons:
            # Fallback to regular message if no buttons
            return self.send_message(to, text)
        
        if len(text) > BUTTON_BODY_LIMIT:
            sent = self.send_message(to, text)
            if not sent.get("success"):
                return sent
            text = SHORT_BODY

        # Build interactive message payload
        interactive_buttons = []
        for i, button in enumerate(buttons[:3]):  # WhatsApp allows max 3 buttons
            interactive_buttons.append({
                "type": "reply",
                "reply": {
                    "id": button.get("id", f"btn_{i}"),
                    "title": button.get("title", "Button")[:20]  # Max 20 chars
                }
            })
        
        payload = {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": text},
                "action": {"buttons": interactive_buttons}
            }
        }
        
        try:
            response = self._make_api_call_with_retry(payload)
            self.circuit_breaker.record_success()
            return {"success": True, "response": response}
            
        except Exception as e:
            print(f"❌ WhatsApp interactive message error: {e}")
            self.circuit_breaker.record_failure(e)
            # Fallback to regular message
            return self.send_message(to, text)
    
    def send_welcome_message_with_button(self, to: str) -> Dict[str, Any]:
        """Send welcome message with quick action buttons"""
        welcome_text = self._get_welcome_message()
        buttons = [
            {"id": "help", "title": "📋 עזרה"},
            {"id": "tasks", "title": "✅ המשימות שלי"},
            {"id": "stats", "title": "📊 סטטיסטיקה"}
        ]
        
        return self.send_interactive_message(to, welcome_text, buttons)
    
    def _get_welcome_message(self) -> str:
        """Get welcome message text"""
        messages = [
            "👋 ברוכים הבאים לעוזר המשימות החכם שלך!\n\nאני יכול לעזור לך:\n• ליצור ולנהל משימות\n• להגדיר תזכורות\n• לעקוב אחר הפרודוקטיביות שלך\n• לענות על שאלות\n\nפשוט שלח לי הודעה ואני אעזור לארגן את המשימות שלך!",
            
            "🤖 שלום! אני מנהל המשימות האישי שלך.\n\n✨ מה אני יכול לעשות:\n• לחלץ משימות מההודעות שלך\n• להגדיר תאריכי יעד ותזכורות\n• לעקוב אחר ההתקדמות שלך\n• לענות על שאלות\n\nנסה לספר לי על משהו שאתה צריך לעשות!",
            
            "🎯 היי! מוכן להתארגן?\n\nאני אעזור לך:\n📝 להפוך הודעות למשימות ברורות\n⏰ לא לפספס דדליינים\n📊 לעקוב אחר הפרודוקטיביות\n💬 לענות על שאלותיך\n\nמה תרצה להשיג היום?"
        ]
        footer = (
            "\n\n⏰ משימות שעבר זמן? שלח: דחה משימות שעברו (או delay_all_expired_tasks_to_today)\n"
            "💡 לתפריט מלא: עזרה"
        )
        return random.choice(messages) + footer
    
    def _make_api_call_with_retry(self, payload: Dict, max_retries: int = 3) -> Dict:
        """Make WhatsApp API call with exponential backoff retry"""
        for attempt in range(max_retries):
            try:
                response = requests.post(
                    self.api_url,
                    headers=self.headers,
                    json=payload,
                    timeout=30
                )
                
                if response.status_code == 200:
                    return response.json()
                else:
                    error_msg = f"HTTP {response.status_code}: {response.text}"
                    if response.status_code == 429:  # Rate limit
                        raise Exception(f"Rate limited by WhatsApp: {error_msg}")
                    elif response.status_code >= 500:  # Server errors - retry
                        raise Exception(f"WhatsApp server error: {error_msg}")
                    else:  # Client errors - don't retry
                        raise Exception(f"WhatsApp client error: {error_msg}")
                
            except requests.exceptions.Timeout:
                if attempt < max_retries - 1:
                    delay = (2 ** attempt) + random.uniform(0, 1)
                    print(f"WhatsApp API timeout, retrying in {delay:.1f}s...")
                    time.sleep(delay)
                else:
                    raise Exception("WhatsApp API timeout after retries")
                    
            except requests.exceptions.RequestException as e:
                if attempt < max_retries - 1:
                    delay = (2 ** attempt) + random.uniform(0, 1)
                    print(f"WhatsApp API request failed, retrying in {delay:.1f}s: {e}")
                    time.sleep(delay)
                else:
                    raise Exception(f"WhatsApp API request failed: {e}")
                    
            except Exception as e:
                if attempt < max_retries - 1 and "server error" in str(e).lower():
                    delay = (2 ** attempt) + random.uniform(0, 1)
                    print(f"WhatsApp API error, retrying in {delay:.1f}s: {e}")
                    time.sleep(delay)
                else:
                    raise e
    
    def get_rate_limit_status(self) -> Dict[str, Any]:
        """Get current rate limit status"""
        return self.rate_limiter.get_usage_stats()
    
    def reset_circuit_breaker(self):
        """Reset circuit breaker (for admin use)"""
        from ..utils.circuit_breaker import CircuitState
        self.circuit_breaker.state = CircuitState.CLOSED
        self.circuit_breaker.failure_count = 0
        self.circuit_breaker.last_failure_time = None
        self.circuit_breaker.next_attempt_time = None

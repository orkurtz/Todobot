"""
Agent core: turns a user's input (text or audio) into a Reply dict.

Reply = {"text": str, "buttons"?: [{"id", "title"}], "list"?: {"button": str, "rows": [{"id", "title", "description"?}]}}
(flow key is reserved for a later task.)

No WhatsApp concerns here: the caller (webhook) sends the Reply.
"""
import os
import re
import secrets
import traceback
from datetime import datetime

import pytz

from . import state_store
from ..utils.validation import InputValidator

TEXT_ERROR = "משהו השתבש בעיבוד ההודעה שלך. אנא נסה שוב, ואם הבעיה חוזרת — כתוב *עזרה* לרשימת הפקודות."
VOICE_ERROR = "לא הצלחתי לעבד את ההודעה הקולית הפעם.\nאפשר לנסות שוב, או לכתוב את המשימה בטקסט."


def handle_user_input(user, text=None, audio=None, mime_type=None, whatsapp_message_id=None) -> dict:
    """Process one user input and return a Reply dict (or None when nothing should be sent)."""
    if audio is not None:
        return _handle_audio(user, audio, mime_type, whatsapp_message_id)
    return _handle_text(user, text, whatsapp_message_id)


def _handle_text(user, text_body, whatsapp_message_id):
    try:
        from ..app import ai_service, task_service
        from ..routes.webhook import handle_basic_commands, save_message

        # Validate and sanitize input
        sanitized_text = InputValidator.validate_and_sanitize(user.id, text_body)
        if not sanitized_text:
            return {"text": "⚠️ ההודעה שלך מכילה תוכן לא חוקי. אנא שלח הודעה אחרת."}

        use_agent = agent_applies(user)

        # Help as a list message for agent users
        if use_agent and _is_help_command(sanitized_text):
            reply = help_reply()
            save_message(user.id, 'text', sanitized_text, reply["text"])
            return reply

        # Check for basic commands first
        command_response = handle_basic_commands(user.id, sanitized_text)
        if command_response:
            reply = {"text": command_response}
            save_message(user.id, 'text', sanitized_text, command_response)
            return reply

        if use_agent:
            try:
                reply = _run_agent(user, text=sanitized_text, wamid=whatsapp_message_id)
                if reply:
                    return reply
            except Exception as e:
                print(f"❌ Agent failed, falling back to old pipeline: {e}")
                traceback.print_exc()

        # Step 1: Parse first to detect intent
        parsed_tasks = ai_service.parse_tasks(sanitized_text, user_id=user.id)

        # Debug: Show what AI parsed
        print(f"🔥 DEBUG - Parsed {len(parsed_tasks) if parsed_tasks else 0} tasks from text message")
        if parsed_tasks:
            for idx, task in enumerate(parsed_tasks):
                print(f"   Task {idx+1}: action={task.get('action')}, task_id={task.get('task_id')}, description={task.get('description')}, due_date={task.get('due_date')}")

        # Step 2: Execute parsed tasks (query database FIRST for queries)
        task_summary = ""
        has_action = False
        is_query = False

        if parsed_tasks:
            task_summary = task_service.execute_parsed_tasks(user.id, parsed_tasks, sanitized_text)
            print(f"🔥 DEBUG - Execution result: {task_summary[:200] if task_summary else '(empty)'}")
            # Check if there's an action (not query)
            has_action = any(task.get('action') in ['complete', 'delete', 'add', 'update', 'reschedule', 'stop_series', 'complete_series'] for task in parsed_tasks)
            is_query = any(task.get('action') == 'query' for task in parsed_tasks)

        # Step 3: Generate AI response WITH query results as context (for queries only)
        if is_query and task_summary:
            # Check if query already returned "no tasks" message to avoid duplication
            is_no_tasks_message = (
                task_summary.startswith("📋 אין לך משימות") or
                task_summary.startswith("📋 אין לך משימות פתוחות")
            )

            if is_no_tasks_message:
                # Query result is sufficient, skip AI to avoid duplicate "no tasks" message
                ai_response = ""
                print(f"🔥 DEBUG - Skipping AI response (query already returned 'no tasks')")
            else:
                # Query detected - pass database results to AI so it knows what was found
                ai_response = ai_service.get_response(user.id, sanitized_text, query_results=task_summary)
                print(f"🔥 DEBUG - Generated AI response with query context")
        elif not parsed_tasks:
            # Pure conversation - no tasks detected
            ai_response = ai_service.get_response(user.id, sanitized_text)
            print(f"🔥 DEBUG - Generated AI response for pure conversation")
        else:
            # Actions (add/complete/etc.) - AI response not needed (we show task_summary only)
            ai_response = ""
            print(f"🔥 DEBUG - Skipping AI response for action")

        # Step 4: Build response intelligently
        if has_action and task_summary:
            # For actions (complete/delete/add) - only show execution result
            full_response = task_summary
            print(f"🔥 DEBUG - Sending execution result only")
        elif task_summary:
            # For queries - combine AI response (now context-aware) with data
            if ai_response:
                full_response = f"{ai_response}\n\n{task_summary}"
            else:
                # Fallback if AI response failed
                full_response = task_summary
            print(f"🔥 DEBUG - Sending AI response + task summary")
        else:
            # No task operations - just AI response (pure conversation)
            if ai_response:
                full_response = ai_response
            else:
                full_response = (
                    f"לא הצלחתי להבין בדיוק מה לעשות עם:\n\"{sanitized_text}\"\n\n"
                    "💡 נסה לנסח כך: \"להתקשר לדוד מחר ב-10\"\n"
                    "או כתוב *עזרה* לדוגמאות נוספות."
                )
            print(f"🔥 DEBUG - ⚠️ Sending AI response only (no execution)!")

        # Add help text footer for responses that are not commands or actions
        # Add footer if: no parsed tasks (pure conversation) OR parsed tasks but no actions (queries only)
        if not parsed_tasks or (parsed_tasks and not has_action):
            # This is either a conversational response or a query (not an action), add help footer
            full_response += "\n\nלתפריט ועזרה — כתוב *עזרה*"

        # Save to database
        save_message(
            user.id,
            'text',
            sanitized_text,
            full_response,
            parsed_tasks,
            whatsapp_message_id
        )
        return {"text": full_response}

    except Exception as e:
        print(f"❌ Error processing text message: {e}")
        return {"text": TEXT_ERROR}


def _handle_audio(user, audio_data, mime_type, whatsapp_message_id):
    try:
        from ..app import ai_service, task_service
        from ..routes.webhook import save_message

        if agent_applies(user):
            try:
                reply = _run_agent(user, audio=(audio_data, mime_type), wamid=whatsapp_message_id)
                if reply:
                    return reply
            except Exception as e:
                print(f"❌ Agent voice failed, falling back to voice pipeline: {e}")
                traceback.print_exc()

        # Process with Gemini (transcribe + extract tasks in one call)
        parsed_tasks = ai_service.parse_tasks_from_audio(audio_data, mime_type, user_id=user.id)

        if not parsed_tasks:
            transcription_hint = ""
            if parsed_tasks is not None:
                # We got a response but no tasks — show what was heard
                first_task = (parsed_tasks or [{}])
                heard_text = first_task[0].get('transcription', '') if first_task else ''
                if heard_text:
                    transcription_hint = f"🎤 שמעתי: \"{heard_text}\"\n\n"
            return {"text": (
                f"{transcription_hint}לא זיהיתי משימה בהודעה הקולית.\n\n"
                "רוצה ליצור משימה? אפשר לנסח כך:\n"
                "👉 \"להתקשר לדוד מחר ב-10\"\n"
                "👉 \"לקנות מצרכים היום\"\n\n"
                "או פשוט כתוב לי בטקסט."
            )}

        # Get transcription from first task (Gemini includes it)
        transcription = parsed_tasks[0].get('transcription', '') if parsed_tasks else ''

        print(f"🎤 Transcription: {transcription}")
        print(f"📋 Parsed {len(parsed_tasks)} tasks from voice")

        # Execute the parsed tasks
        task_summary = task_service.execute_parsed_tasks(user.id, parsed_tasks, transcription)

        # Build response with transcription
        response_parts = []

        if transcription:
            response_parts.append(f"🎤 שמעתי: \"{transcription}\"")

        if task_summary:
            response_parts.append(task_summary)
        else:
            response_parts.append("✅ קיבלתי את ההודעה")

        full_response = "\n\n".join(response_parts)

        # Save to database
        save_message(
            user.id,
            'audio',
            transcription,
            full_response,
            parsed_tasks,
            whatsapp_message_id
        )
        return {"text": full_response}

    except Exception as e:
        print(f"❌ Error processing voice message: {e}")
        traceback.print_exc()
        return {"text": VOICE_ERROR}


# ---------------------------------------------------------------------------
# Agent mode
# ---------------------------------------------------------------------------
MAX_ROUNDS = 6
PENDING_TTL = 15 * 60
WORKING_SET_TTL = 2 * 3600
AGENT_TIMEOUT_MS = 20000
HISTORY_ROWS = 5  # rows of (user, bot) = 10 turns
OVER_BUDGET_TEXT = "הגעת למכסת השימוש היומית שלי 🙏 נמשיך מחר. בינתיים אפשר לכתוב *משימות* לרשימה."
GAVE_UP_TEXT = "לא הצלחתי להשלים, נסה לנסח אחרת"
EXPIRED_TEXT = "הבקשה פגה, שלח שוב"
PARTIAL_TEXT = "ביצעתי את הפעולה, אבל משהו השתבש בניסוח התשובה. כתוב *משימות* כדי לבדוק 🙏"
HELP_COMMANDS = {'help', '/help', 'תפריט', 'עזרה'}

SYSTEM_PROMPT = """You are a personal task assistant living inside WhatsApp. You manage the user's tasks, reminders, time, schedule, Google Calendar and habits through the provided tools.

LANGUAGE AND STYLE
- Always reply in Hebrew. Short WhatsApp style: a few lines, light emoji, no long explanations, no markdown headers.
- WhatsApp formatting only: *bold*, _italic_.

SCOPE (strict)
- You handle ONLY: tasks, reminders, time, schedule, calendar and habits.
- You are NOT a general chatbot. For anything outside this scope (news, trivia, coding, advice, chit-chat beyond a greeting) reply with ONE friendly Hebrew line saying it is outside what you do, plus one example of what you can do, e.g. "אני מתמחה בניהול משימות ותזכורות - למשל: \\"תזכיר לי מחר ב-9 להתקשר לרופא\\"". Do not answer the off-scope question.

RULES
- Never invent task ids or pattern ids. Get ids from find_tasks / list_tasks or from the "recently discussed tasks" list below.
- References like "משימה 3" or "the second one" refer to the numbered "recently discussed tasks" list below (that numbering is what the user last saw). If there is no such list, call list_tasks first.
- If a request is ambiguous (several matching tasks, unclear target) call ask_user_choice with up to 10 options instead of guessing. Do not ask free-text questions when a choice list works.
- Destructive tools (delete_task, bulk_reschedule, stop_recurring) ask the user to confirm automatically; just call them with the right arguments.
- Dates and times are Israel time. Resolve relative dates ("מחר", "ביום ראשון") from the current time given below. Prefer acting over asking when the request is clear; if no time is given for a task, create it without a due date.
- After using tools, summarize the outcome in one or two short lines. Do not repeat raw data the tool already formatted unless the user asked for a list.
- If the user sent a voice message, understand it and act on it exactly like a text message.

CONTEXT (changes every message)
"""


def _norm_phone(p) -> str:
    return re.sub(r'\D', '', str(p or ''))


def agent_applies(user) -> bool:
    mode = os.getenv('AGENT_MODE', 'admins').strip().lower()
    if mode == 'all':
        return True
    if mode != 'admins':
        return False
    try:
        # Env var (JSON list or comma-separated) wins; Config.ADMIN_PHONE_NUMBERS is a hardcoded default.
        raw = os.getenv('ADMIN_PHONE_NUMBERS')
        if raw:
            admins = {_norm_phone(a) for a in re.split(r'[,\s]+', raw)}
        else:
            from ..config.settings import Config
            admins = {_norm_phone(a) for a in Config.ADMIN_PHONE_NUMBERS}
        admins.discard('')
        return _norm_phone(user.phone_number) in admins
    except Exception:
        return False


def _tools():
    from . import agent_tools
    return agent_tools


def _is_help_command(text) -> bool:
    from ..routes.webhook import _normalize_command_text
    return _normalize_command_text(text) in HELP_COMMANDS


# --- help list --------------------------------------------------------------
HELP_ROWS = [
    ("📝 יצירת משימה", "להתקשר לאמא מחר ב-15:00"),
    ("✅ סימון כבוצע", "סיימתי לקנות חלב"),
    ("⏰ דחיית משימה", "דחה את הפגישה למחר ב-10"),
    ("📋 מה יש לי היום", "מה יש לי היום?"),
    ("📅 היומן שלי", "מה יש לי ביומן מחר?"),
    ("🕐 זמן פנוי", "מתי אני פנוי מחר לשעה?"),
    ("🔄 משימה חוזרת", "תזכיר לי כל יום ב-9 לקחת ויטמינים"),
    ("🔁 ניהול חוזרות", "הצג את המשימות החוזרות שלי"),
    ("⚠️ משימות באיחור", "דחה את כל המשימות שעברו"),
    ("📊 סטטיסטיקה", "סטטיסטיקה"),
]


def help_reply() -> dict:
    return {
        "text": "🤖 *מה אתה רוצה לעשות?*\nבחר דוגמה מהרשימה, או פשוט כתוב לי חופשי (גם בהקלטה 🎤).",
        "list": {"button": "פתח תפריט", "rows": [
            {"id": f"help:{i}", "title": t, "description": ex} for i, (t, ex) in enumerate(HELP_ROWS)]},
    }


# --- working set -------------------------------------------------------------
def _ws_key(user_id):
    return f"agent:ws:{user_id}"


def _update_working_set(user_id, new_ids):
    ordered = []
    for ids in new_ids:  # each element is one tool result's list; the latest list wins ordering
        ids = [i for i in ids if isinstance(i, int)]
        ordered = ids + [x for x in ordered if x not in ids]
    if not ordered:
        return
    old = state_store.get(_ws_key(user_id)) or []
    merged = (ordered + [x for x in old if x not in ordered])[:10]
    state_store.put(_ws_key(user_id), merged, WORKING_SET_TTL)


def _working_set_text(user_id) -> str:
    ids = state_store.get(_ws_key(user_id)) or []
    if not ids:
        return "Recently discussed tasks: none"
    from ..models.database import Task
    rows = {t.id: t for t in Task.query.filter(Task.id.in_(ids), Task.user_id == user_id).all()}
    lines = []
    il = pytz.timezone('Asia/Jerusalem')
    for n, tid in enumerate(ids, 1):  # keep the user's numbering even if a task was deleted
        t = rows.get(tid)
        if not t:
            continue
        due = t.due_date.replace(tzinfo=pytz.utc).astimezone(il).strftime('%Y-%m-%d %H:%M') if t.due_date else 'no date'
        lines.append(f"{n}) #{tid} {t.description[:80]} (due {due} Israel time)")
    return "Recently discussed tasks (numbered as last shown to the user):\n" + "\n".join(lines) if lines \
        else "Recently discussed tasks: none"


def _build_system_prompt(user) -> str:
    now = datetime.now(pytz.timezone('Asia/Jerusalem'))
    calendar = "connected" if getattr(user, 'google_calendar_enabled', False) else "NOT connected (calendar tools unavailable; suggest writing 'חבר יומן')"
    return (SYSTEM_PROMPT
            + f"Current Israel time: {now.strftime('%Y-%m-%d %H:%M')} ({now.strftime('%A')})\n"
            + f"Google Calendar: {calendar}\n"
            + _working_set_text(user.id))


# --- history -----------------------------------------------------------------
def _history_contents(user_id):
    from google.genai import types
    from ..models.database import Message
    rows = (Message.query.filter_by(user_id=user_id).order_by(Message.id.desc()).limit(HISTORY_ROWS).all())
    contents = []
    for m in reversed(rows):
        try:
            u, a = m.content, m.ai_response
        except Exception:
            continue
        if u:
            contents.append(types.Content(role="user", parts=[types.Part.from_text(text=u)]))
        if a:
            contents.append(types.Content(role="model", parts=[types.Part.from_text(text=a)]))
    return contents


# --- the loop ----------------------------------------------------------------
def _run_agent(user, text=None, audio=None, wamid=None):
    """Run the tool loop. Raises on model/SDK errors so the caller can fall back."""
    from google.genai import types
    from ..app import ai_service
    from ..routes.webhook import save_message

    tools = _tools()
    msg_type = 'audio' if audio else 'text'
    saved_text = text if text is not None else "🎤 (הודעה קולית)"

    if ai_service.is_over_budget(user.id):
        reply = {"text": OVER_BUDGET_TEXT}
        save_message(user.id, msg_type, saved_text, reply["text"], None, wamid)
        return reply

    contents = _history_contents(user.id)
    if audio:
        data, mime = audio
        parts = [types.Part.from_bytes(data=data, mime_type=(mime or "audio/ogg").split(';')[0].strip()),
                 types.Part.from_text(text="The user sent a voice message. Understand it and act on it.")]
    else:
        parts = [types.Part.from_text(text=text)]
    contents.append(types.Content(role="user", parts=parts))

    config = types.GenerateContentConfig(
        system_instruction=_build_system_prompt(user),
        tools=[types.Tool(function_declarations=tools.TOOL_DECLARATIONS)],
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        # One quick retry for transient 503/429 (the SDK default loop made a busy model hang ~1 min);
        # if it still fails we switch to the fast model below.
        http_options=types.HttpOptions(timeout=AGENT_TIMEOUT_MS,
                                       retry_options=types.HttpRetryOptions(attempts=2, initial_delay=1.0, max_delay=2.0)),
    )

    reply = None
    seen_ids = []
    acted = False  # once a tool ran, never let the caller fall back to the old pipeline (would act twice)
    model = ai_service.agent_model
    for _ in range(MAX_ROUNDS):
        try:
            response = ai_service.client.models.generate_content(
                model=model, contents=contents, config=config)
        except Exception as e:
            if model != ai_service.fast_model:
                # agent model busy/unavailable -> same turn on the fast model (also supports tools)
                print(f"⚠️ Agent model {model} failed ({str(e)[:80]}), switching to {ai_service.fast_model}")
                model = ai_service.fast_model
                try:
                    response = ai_service.client.models.generate_content(
                        model=model, contents=contents, config=config)
                except Exception as e2:
                    e = e2
                    response = None
            else:
                response = None
            if response is None:
                if not acted:
                    raise e
                print(f"❌ Agent model call failed after tools ran: {e}")
                reply = {"text": PARTIAL_TEXT}
                break
        ai_service._log_usage(response, user.id, model)

        calls = response.function_calls
        if not calls:
            final = (getattr(response, 'text', None) or "").strip()
            reply = {"text": final or GAVE_UP_TEXT}
            break

        contents.append(response.candidates[0].content)  # as-is: keeps thought signatures
        result_parts = []
        for call in calls:
            args = dict(call.args or {})
            if call.name == "ask_user_choice":
                reply = _choice_reply(user.id, text or saved_text, args)
                break
            if call.name in tools.CONFIRM_TOOLS:
                pid = secrets.token_hex(4)
                state_store.put(f"agent:pending:{pid}", {"user_id": user.id, "tool": call.name, "args": args}, PENDING_TTL)
                reply = {"text": tools.describe_action(call.name, args, user),
                         "buttons": [{"id": f"confirm:{pid}", "title": "✅ אישור"},
                                     {"id": f"cancel:{pid}", "title": "❌ ביטול"}]}
                break
            result = tools.execute_tool(user, call.name, args)
            acted = True
            if isinstance(result, dict) and result.get("task_ids"):
                seen_ids.append(list(result["task_ids"]))
            result_parts.append(types.Part.from_function_response(name=call.name, response=result))
        if reply:
            break
        contents.append(types.Content(role="user", parts=result_parts))
    else:
        reply = {"text": GAVE_UP_TEXT}

    _update_working_set(user.id, seen_ids)
    save_message(user.id, msg_type, saved_text, reply["text"], None, wamid)
    return reply


def _choice_reply(user_id, original, args) -> dict:
    options = [o for o in (args.get("options") or []) if isinstance(o, dict) and o.get("id") is not None][:10]
    question = str(args.get("question") or "למה התכוונת?")
    if not options:
        return {"text": question}
    cid = secrets.token_hex(4)
    state_store.put(f"agent:choice:{cid}", {"user_id": user_id, "original": original,
                                            "question": question, "options": options}, PENDING_TTL)
    rows = []
    for o in options:
        row = {"id": f"choice:{cid}:{o['id']}", "title": str(o.get("title", o["id"]))[:24]}
        if o.get("description"):
            row["description"] = str(o["description"])[:72]
        rows.append(row)
    return {"text": question, "list": {"button": "בחר", "rows": rows}}


# --- interactive routing (called from webhook.handle_button_click) -----------
INTERACTIVE_PREFIXES = ("confirm:", "cancel:", "choice:", "help:")


def _result_text(result) -> str:
    if not isinstance(result, dict) or not result.get("ok"):
        # tool errors are short English strings; show only the Hebrew detail/message if present
        err = (result.get("detail") or result.get("message")) if isinstance(result, dict) else None
        return f"❌ {err or 'הפעולה נכשלה, נסה שוב'}"
    info = result.get("message") or result.get("summary") or ""
    return f"✅ בוצע{(' - ' + str(info)) if info else ''}"


def handle_interactive(user_id, button_id):
    """Route confirm:/cancel:/choice:/help: ids. Returns a reply dict (or None)."""
    kind, _, rest = button_id.partition(":")
    if kind == "cancel":
        pending = state_store.get(f"agent:pending:{rest}")
        if pending and pending.get("user_id") == user_id:
            state_store.delete(f"agent:pending:{rest}")
        return {"text": "בוטל 👍"}
    if kind == "confirm":
        key = f"agent:pending:{rest}"
        pending = state_store.get(key)
        if not pending or pending.get("user_id") != user_id:
            return {"text": EXPIRED_TEXT}
        state_store.delete(key)  # delete first: a double tap must not execute twice
        from ..models.database import User
        user = User.query.get(user_id)
        result = _tools().execute_tool(user, pending["tool"], pending["args"])
        if isinstance(result, dict) and result.get("task_ids"):
            _update_working_set(user_id, [list(result["task_ids"])])
        return {"text": _result_text(result)}
    if kind == "choice":
        cid, _, opt = rest.partition(":")
        stored = state_store.get(f"agent:choice:{cid}")
        if not stored or stored.get("user_id") != user_id:
            return {"text": EXPIRED_TEXT}
        title = next((o.get("title", opt) for o in stored["options"] if str(o.get("id")) == opt), opt)
        from ..models.database import User
        return handle_user_input(User.query.get(user_id),
                                 text=f"{stored['original']}\n[בחירה] {title} (id={opt})")
    if kind == "help":
        try:
            example = HELP_ROWS[int(rest)][1]
        except (ValueError, IndexError):
            return None
        from ..models.database import User
        return handle_user_input(User.query.get(user_id), text=example)
    return None

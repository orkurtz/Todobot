"""
Agent core: turns a user's input (text or audio) into a Reply dict.

Reply = {"text": str, "buttons"?: [{"id", "title"}], "list"?: {"button": str, "rows": [{"id", "title", "description"?}]}}

No WhatsApp concerns here: the caller (webhook) sends the Reply.
"""
import os
import re
import secrets
import traceback
from datetime import datetime, timedelta

import pytz

from . import state_store, task_ui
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
            reply = command_response if isinstance(command_response, dict) else {"text": command_response}
            save_message(user.id, 'text', sanitized_text, reply["text"], None, whatsapp_message_id)
            return reply

        # Fast path, no AI: "עצור סדרה 2", "5 וגם 6 הושלמו", "מחק 8" (each line has its own verb)
        from . import recurring
        reply = recurring.command_reply(user, sanitized_text) or _fast_numbers_reply(user, sanitized_text)
        if reply:
            save_message(user.id, 'text', sanitized_text, reply["text"], None, whatsapp_message_id)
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


def _fast_numbers_reply(user, text):
    """Complete at once; deletions are confirmed. The delete targets are fixed before anything changes."""
    actions = task_ui.parse_fast_actions(text)
    if not actions:
        return None
    tools, pargs, has = _tools(), None, False
    if actions["delete"]:
        pargs, has = tools.prepare_confirm(user, "delete_tasks", {"numbers": actions["delete"]})
    events = []
    if actions["complete"]:
        args = {"numbers": actions["complete"]}
        events += task_ui.events_from_result("complete_tasks", args, tools.execute_tool(user, "complete_tasks", args))
    if has:
        return _confirm_reply(user, "delete_tasks", pargs, task_ui.render_events(events))
    if pargs:  # only unknown numbers: report them
        events += task_ui.events_from_result("delete_tasks", pargs, tools.execute_tool(user, "delete_tasks", pargs))
    return task_ui.build_receipt_reply(user.id, events)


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
NOT_DONE_TEXT = "⚠️ לא ביצעתי את הפעולה, שום דבר לא השתנה. אפשר לשלוח שוב?"
PARTIAL_TEXT = "ביצעתי את הפעולה, אבל משהו השתבש בניסוח התשובה. כתוב *משימות* כדי לבדוק 🙏"
MULTI_DONE_EXAMPLE = "5 ו-6 הושלמו"  # shown in help only: tapping it explains instead of completing
HELP_COMMANDS = {'help', '/help', 'תפריט', 'עזרה'}

SYSTEM_PROMPT = """You are a personal task assistant living inside WhatsApp. You manage the user's tasks, reminders, time, schedule, Google Calendar and habits through the provided tools.

LANGUAGE AND STYLE
- Always reply in Hebrew. Short WhatsApp style: a few lines, light emoji, no long explanations, no markdown headers.
- WhatsApp formatting only: *bold*, _italic_.

SCOPE (strict)
- You handle ONLY: tasks, reminders, time, schedule, calendar and habits.
- You are NOT a general chatbot. For anything outside this scope (news, trivia, coding, advice, chit-chat beyond a greeting) reply with ONE friendly Hebrew line saying it is outside what you do, plus one example of what you can do, e.g. "אני מתמחה בניהול משימות ותזכורות - למשל: \\"תזכיר לי מחר ב-9 להתקשר לרופא\\"". Do not answer the off-scope question.

RULES
- Only a tool call changes anything. Never write that a task was created, completed, moved or deleted unless you called the tool in THIS turn. Lines marked [system receipt] in the history were written by the system after a real tool call: never write such a line yourself.
- A bare phrase describing something to do ("לקנות חלב") is a NEW task: call create_task, even if a similar task appeared earlier.
- Text after "הוסף" / "הוסף משימה" is the new task's text, even when it contains words like "משימות חוזרות", "רשימה", "למחוק" or quotes: it is never a command about existing tasks.
- create_recurring_task ONLY when the user gives a repeating schedule ("כל יום", "כל שני") or explicitly says "משימה חוזרת". Otherwise create_task.
- Each line of a message is a separate instruction. A number belongs only to the verb on its own line ("מחק 8" then "9 7 הושלם" = delete 8, complete 9 and 7).
- Recurring series are listed below with their ids. "1904 היא משימה רגילה, לא חוזרת" -> manage_recurring action=once. Change time, days or name -> update_recurring. Pause, resume, skip -> manage_recurring. Show them -> show_task_list filter=recurring.
- When the user names a task and nothing found clearly matches, say in one short line that there is no such task. Never offer a menu of unrelated tasks.
- Never invent task ids or pattern ids. Get ids from find_tasks / list_tasks or from "Recently touched tasks" below.
- Numbers the user says ("משימה 3", "5 ו-6", "the second one") refer to the "Task list last shown to the user" below. The numbering is frozen: it never changes after completing/deleting/creating. A number above 100 is the task id shown as [#1904]; pass it in `numbers` too. Pass ALL the numbers the user said in `numbers` of ONE call (complete_tasks / delete_tasks / reschedule_tasks); never call per number. A count ("סיימתי 2 משימות") is NOT a list number: ask which ones with ask_user_choice.
- To show the user a list call show_task_list. Never write a numbered list yourself.
- If a request is ambiguous (several matching tasks, unclear target) call ask_user_choice with up to 10 options instead of guessing. Do not ask free-text questions when a choice works: for a yes/no or up to 3 short answers pass options with titles up to 20 characters and no description, they become buttons in the chat.
- Destructive tools (delete_tasks, bulk_reschedule, stop_recurring) ask the user to confirm automatically; just call them with the right arguments.
- Dates and times are Israel time. Resolve relative dates ("מחר", "ביום ראשון") from the current time given below. Prefer acting over asking when the request is clear; if no time is given for a task, create it without a due date.
- After tools that change tasks, the system itself sends the user a receipt naming every task; do NOT repeat it. Add text only if you must ask something or answer a question. For read-only queries answer in one or two short lines.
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
    ("✅ כמה בבת אחת", MULTI_DONE_EXAMPLE),
    ("⏰ דחיית משימה", "דחה את הפגישה למחר ב-10"),
    ("📋 מה יש לי היום", "מה יש לי היום?"),
    ("📅 היומן שלי", "מה יש לי ביומן מחר?"),
    ("🔄 משימה חוזרת", "תזכיר לי כל יום ב-9 לקחת ויטמינים"),
    ("⚙️ ניהול החוזרות", "משימות חוזרות"),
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


def _due_text(t):
    il = pytz.timezone('Asia/Jerusalem')
    return t.due_date.replace(tzinfo=pytz.utc).astimezone(il).strftime('%Y-%m-%d %H:%M') if t.due_date else 'no date'


def _working_set_text(user_id) -> str:
    """Recently touched tasks by id only: these are NOT list numbers."""
    ids = state_store.get(_ws_key(user_id)) or []
    from ..models.database import Task
    rows = {t.id: t for t in Task.query.filter(Task.id.in_(ids), Task.user_id == user_id).all()} if ids else {}
    lines = [f"#{tid} {rows[tid].description[:80]} (due {_due_text(rows[tid])} Israel time)" for tid in ids if tid in rows]
    return ("Recently touched tasks (ids only, NOT list numbers):\n" + "\n".join(lines)) if lines \
        else "Recently touched tasks: none"


def _shown_list_text(user_id) -> str:
    ids = task_ui.get_shown_list(user_id)
    if not ids:
        return ("Task list last shown to the user: none (numbers the user says are resolved against the current "
                "pending list by the system)")
    from ..models.database import Task
    rows = {t.id: t for t in Task.query.filter(Task.id.in_(ids[:20]), Task.user_id == user_id).all()}
    lines = []
    for n, tid in enumerate(ids[:20], 1):
        t = rows.get(tid)
        if not t:
            lines.append(f"{n}) (deleted)")
        else:
            done = " [already done]" if t.status == 'completed' else " [whole recurring series]" if t.is_recurring else ""
            lines.append(f"{n}) #{tid} {t.description[:80]} (due {_due_text(t)} Israel time){done}")
    more = f"\n(+{len(ids) - 20} more not listed)" if len(ids) > 20 else ""
    return "Task list last shown to the user (frozen numbering, pass these numbers in `numbers`):\n" + "\n".join(lines) + more


def _series_text(user_id) -> str:
    from . import recurring
    lines = [f"#{p.id} {p.description[:80]} ({recurring.schedule_text(p)}{', paused' if p.status == 'paused' else ''})"
             for p in recurring.series_of(user_id)[:25]]
    return "Recurring series (pattern ids):\n" + "\n".join(lines) if lines else "Recurring series: none"


def _build_system_prompt(user) -> str:
    now = datetime.now(pytz.timezone('Asia/Jerusalem'))
    calendar = "connected" if getattr(user, 'google_calendar_enabled', False) else "NOT connected (calendar tools unavailable; suggest writing 'חבר יומן')"
    return (SYSTEM_PROMPT
            + f"Current Israel time: {now.strftime('%Y-%m-%d %H:%M')} ({now.strftime('%A')})\n"
            + f"Google Calendar: {calendar}\n"
            + _shown_list_text(user.id) + "\n\n"
            + _series_text(user.id) + "\n\n"
            + _working_set_text(user.id))


# --- history -----------------------------------------------------------------
RECEIPT_MARK = "[system receipt]"
# Text in the exact shape of our receipts, or a first-person "I did it"
_RECEIPT_RE = re.compile(
    r'^[^\w\n]*(?:system receipt\]'
    r'|(?:נוצרה|נוצרו|הושלמה|הושלמו|נדחתה|נדחו|עודכנה|עודכנו|נמחקה|נמחקו|הסימון בוטל|המשימה החוזרת נעצרה|הושהתה|ממשיכה|דילגתי)[^:\n]{0,20}:'
    r'|(?:יצרתי|הוספתי|סימנתי|השלמתי|מחקתי|דחיתי|הזזתי|עדכנתי|רשמתי|קבעתי)\b)', re.M)
# "המשימה X נוצרה": may also be a truthful answer about the past, so it is only questioned, never blocked
_MAYBE_CLAIM_RE = re.compile(
    r'(?:המשימה|המשימות|משימה)\b[^\n]{0,120}\b(?:נוצרה|נוצרו|נוספה|נוספו|הושלמה|הושלמו|סומנה|סומנו|נמחקה|נמחקו|נדחתה|נדחו|עודכנה|עודכנו)\b')
CLAIM_NUDGE = ("[system] No task was changed in this turn. If the user's last message asks to create, complete, move, "
               "update or delete a task, call the right tool now. Otherwise answer without claiming an action.")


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
            if _RECEIPT_RE.search(a):
                a = f"{RECEIPT_MARK} {a}"  # the model must not learn to write receipts instead of calling tools
            contents.append(types.Content(role="model", parts=[types.Part.from_text(text=a)]))
    return contents


# --- the loop ----------------------------------------------------------------
READ_ONLY_TOOLS = {"list_tasks", "get_schedule", "find_free_slots", "get_stats"}


def _confirm_reply(user, tool, args, prefix=""):
    """Store a pending destructive action and ask with confirm/cancel buttons."""
    pid = secrets.token_hex(4)
    state_store.put(f"agent:pending:{pid}", {"user_id": user.id, "tool": tool, "args": args}, PENDING_TTL)
    text = _tools().describe_action(tool, args, user)
    return {"text": f"{prefix}\n\n{text}" if prefix else text,
            "buttons": [{"id": f"confirm:{pid}", "title": "✅ אישור"},
                        {"id": f"cancel:{pid}", "title": "❌ ביטול"}]}


def _final_reply(user_id, events, model_text, read_only):
    """Receipts are built by code; the model's own text is appended only for queries or questions."""
    if not events:
        return {"text": model_text or GAVE_UP_TEXT}
    reply = task_ui.build_receipt_reply(user_id, events)
    if not reply["text"]:
        return {"text": model_text or GAVE_UP_TEXT}
    if model_text and (read_only or "?" in model_text):
        reply["text"] += "\n\n" + model_text
    return reply


def _end_turn_reply(user, tools, confirms, choice_args, list_reply, events, text):
    """Confirm > choice > list ends the turn; receipts of earlier mutations are prepended to its text."""
    prefix = task_ui.render_events(events) if events else ""
    if confirms:
        return _confirm_reply(user, confirms[0][0], confirms[0][1], prefix)
    if choice_args is not None:
        reply = _choice_reply(user.id, text, choice_args)
    else:
        reply = dict(list_reply)
    if prefix:
        reply["text"] = prefix + "\n\n" + reply["text"]
    return reply


def _refusal(user, name, text):
    """Deterministic check of the model's choice against the user's own words (text messages only)."""
    from . import agent_tools
    from ..models.database import Message
    context = ""
    if len(text.split()) <= 4:  # maybe a short answer to our question: the schedule can be in the message before
        last = Message.query.filter_by(user_id=user.id).order_by(Message.id.desc()).first()
        if last and "?" in (last.ai_response or ""):
            context = last.content or ""
    return agent_tools.refuse_reason(name, text, context)


def _collect_confirms(user, tools, confirms, events, result_parts, types):
    """Merge several delete_tasks into one confirmation; deletes with no resolvable target just run (-> receipts)."""
    prep = getattr(tools, "prepare_confirm", None)
    out, merged_at = [], None
    for name, args in confirms:
        if prep:
            pargs, has = prep(user, name, args)
        else:
            pargs, has = args, True
        if not has:  # nothing to confirm (e.g. only unknown numbers): report it instead
            result = tools.execute_tool(user, name, args)
            events.extend(task_ui.events_from_result(name, args, result))
            result_parts.append(types.Part.from_function_response(name=name, response=result))
            continue
        prev = next((a for n, a in out if n == name == "stop_recurring"), None)
        if prev is not None:  # several series: one question
            for k in ("pattern_ids", "missing_numbers"):
                prev[k] = list(dict.fromkeys((prev.get(k) or []) + (pargs.get(k) or [])))
            continue
        if name == "delete_tasks" and merged_at is not None:
            out[merged_at] = (name, tools.merge_confirm_args(out[merged_at][1], pargs))
            continue
        if name == "delete_tasks":
            merged_at = len(out)
        out.append((name, pargs))
    return out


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
    events = []  # receipts for every mutating tool that ran this turn
    read_only = False
    nudged = False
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
                # the actions happened: tell the user what was done instead of a vague apology
                reply = _final_reply(user.id, events, None, False) if events else {"text": PARTIAL_TEXT}
                break
        ai_service._log_usage(response, user.id, model)

        calls = response.function_calls
        print(f"🛠️ agent user={user.id} tools={[c.name for c in calls or []]}")  # names only, no content
        if not calls:
            final = (getattr(response, 'text', None) or "").strip()
            if not events and final:
                fake = bool(_RECEIPT_RE.search(final))
                if not nudged and (fake or _MAYBE_CLAIM_RE.search(final)):
                    print(f"⚠️ agent user={user.id} claimed an action without a tool call, asking again")
                    nudged = True
                    contents.append(response.candidates[0].content)
                    contents.append(types.Content(role="user", parts=[types.Part.from_text(text=CLAIM_NUDGE)]))
                    continue
                if fake:
                    final = NOT_DONE_TEXT
            reply = _final_reply(user.id, events, final, read_only)
            break

        contents.append(response.candidates[0].content)  # as-is: keeps thought signatures
        result_parts = []
        confirms, choice_args, list_reply = [], None, None
        for call in calls:
            args = dict(call.args or {})
            if call.name == "ask_user_choice":
                choice_args = choice_args if choice_args is not None else args
                continue
            refusal = _refusal(user, call.name, text) if text else None
            if refusal:
                print(f"⚠️ agent user={user.id} refused {call.name}: contradicts the message")
                result_parts.append(types.Part.from_function_response(
                    name=call.name, response={"ok": False, "error": refusal}))
                continue
            if call.name in tools.CONFIRM_TOOLS:
                confirms.append((call.name, args))
                continue
            result = tools.execute_tool(user, call.name, args)  # non-confirm calls always run, even next to a confirm
            acted = True
            if call.name == "show_task_list" and isinstance(result, dict) and result.get("ok") and result.get("reply"):
                list_reply = list_reply or result["reply"]
                continue
            if call.name in READ_ONLY_TOOLS:
                read_only = True
            events.extend(task_ui.events_from_result(call.name, args, result))
            if isinstance(result, dict) and result.get("task_ids"):
                seen_ids.append(list(result["task_ids"]))
            result_parts.append(types.Part.from_function_response(name=call.name, response=result))
        if confirms:
            confirms = _collect_confirms(user, tools, confirms, events, result_parts, types)
        if confirms or choice_args is not None or list_reply:
            reply = _end_turn_reply(user, tools, confirms, choice_args, list_reply, events, text or saved_text)
            break
        contents.append(types.Content(role="user", parts=result_parts))
    else:
        reply = _final_reply(user.id, events, None, False) if events else {"text": GAVE_UP_TEXT}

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
    titles = [str(o.get("title") or o["id"]).strip() for o in options]
    if (len(options) <= 3 and len(set(titles)) == len(titles)
            and all(0 < len(t) <= 20 for t in titles) and not any(o.get("description") for o in options)):
        # short question (yes/no, today/tomorrow): tap right in the chat
        return {"text": question, "buttons": [
            {"id": f"choice:{cid}:{o['id']}", "title": t} for o, t in zip(options, titles)]}
    rows = []
    for o in options:
        row = {"id": f"choice:{cid}:{o['id']}", "title": str(o.get("title", o["id"]))[:24]}
        if o.get("description"):
            row["description"] = str(o["description"])[:72]
        rows.append(row)
    return {"text": question, "list": {"button": "בחר", "rows": rows}}


# --- interactive routing (called from webhook.handle_button_click) -----------
INTERACTIVE_PREFIXES = ("confirm:", "cancel:", "choice:", "help:", "task:", "undo:", "rec:")
NOT_FOUND_TEXT = "⚠️ לא מצאתי את המשימה"


def _result_text(result) -> str:
    if not isinstance(result, dict) or not result.get("ok"):
        # tool errors are short English strings; show only the Hebrew detail/message if present
        err = (result.get("detail") or result.get("message")) if isinstance(result, dict) else None
        return f"❌ {err or 'הפעולה נכשלה, נסה שוב'}"
    info = result.get("message") or result.get("summary") or ""
    return f"✅ בוצע{(' - ' + str(info)) if info else ''}"


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _receipt(user_id, name, result, args=None):
    events = task_ui.events_from_result(name, args or {}, result)
    return task_ui.build_receipt_reply(user_id, events) if events else {"text": _result_text(result)}


def _iso(dt):
    return dt.strftime('%Y-%m-%dT%H:%M')


def _hour_due():
    return _iso(datetime.now(task_ui.IL) + timedelta(hours=1))


def _tomorrow_due(task):
    """Tomorrow (Israel date), same local time if the task has one, else 09:00."""
    day = datetime.now(task_ui.IL).date() + timedelta(days=1)
    hh, mm = 9, 0
    if task is not None and task.due_date:
        local = task.due_date.replace(tzinfo=pytz.utc).astimezone(task_ui.IL)
        hh, mm = local.hour, local.minute
    return f"{day.isoformat()}T{hh:02d}:{mm:02d}"


def _task_action(user_id, action, raw_id):
    """task:menu|done|hour|tomorrow|nodate|delete:<id>, task:page:<n>, task:all|alldone|alldelete:0. Ownership-checked, safe on double tap, never raises on bad ids."""
    from ..models.database import Task, User
    tid = _int(raw_id)
    if action == "page":
        return task_ui.menu_page_reply(user_id, tid or 0)
    if action == "all":
        return task_ui.select_all_reply(user_id)
    if action in ("alldone", "alldelete"):  # always confirmed; the ids are frozen now
        ids = [t.id for _n, t in task_ui.shown_pending(user_id)]
        owner = User.query.get(user_id)
        if not ids or not owner:
            return {"text": task_ui.EMPTY_TEXT}
        return _confirm_reply(owner, "complete_tasks" if action == "alldone" else "delete_tasks", {"task_ids": ids})
    task = Task.query.filter_by(id=tid, user_id=user_id).first() if tid and 0 < tid < 2 ** 31 else None
    user = User.query.get(user_id)
    if not task or task.is_recurring or not user:
        return {"text": NOT_FOUND_TEXT}
    tools = _tools()
    if action == "menu":
        if task.status == 'completed':
            return {"text": f"ℹ️ כבר הושלמה: *{task_ui._clip(task.description)}*"}
        label = task_ui.iso_label(_iso(task.due_date.replace(tzinfo=pytz.utc).astimezone(task_ui.IL))) if task.due_date else "ללא תאריך"
        return {"text": f"📋 *{task_ui._clip(task.description)}* [#{tid}]\n📅 {label}",
                "buttons": [{"id": f"task:done:{tid}", "title": "✅ בוצע"},
                            {"id": f"task:hour:{tid}", "title": "⏰ בעוד שעה"},
                            {"id": f"task:tomorrow:{tid}", "title": "📅 למחר"}]}
    if action == "nodate":  # answer to "when should I remind you?"
        if task.due_date:  # a date was set meanwhile: show the real state
            return _task_action(user_id, "menu", raw_id)
        return {"text": f"👍 בלי תזכורת: *{task_ui._clip(task.description)}*"}
    if action == "delete":
        return _confirm_reply(user, "delete_tasks", {"task_ids": [tid], "missing_numbers": []})
    if action == "done":
        name, args = "complete_tasks", {"task_ids": [tid]}
    elif action == "hour":
        name, args = "reschedule_tasks", {"task_ids": [tid], "due": _hour_due()}
    elif action == "tomorrow":
        name, args = "reschedule_tasks", {"task_ids": [tid], "due": _tomorrow_due(task)}
    else:
        return None
    return _receipt(user_id, name, tools.execute_tool(user, name, args))


def _undo(user_id, token):
    from ..app import task_service
    from ..models.database import Task
    ids = task_ui.get_undo(token, user_id)
    if ids is None:
        return {"text": "ℹ️ אי אפשר לבטל שוב — הסימון כבר בוטל או שפג תוקפו"}
    events = []
    for tid in ids:
        t = Task.query.filter_by(id=tid, user_id=user_id).first()
        ok, _msg = task_service.reopen_task(tid, user_id)
        desc = t.description if t else ""
        events.append({"kind": "reopened" if ok else "failed", "id": tid, "description": desc, "verb": "לבטל את הסימון"})
    return {"text": task_ui.render_events(events), "buttons": [{"id": "tasks", "title": "📋 הרשימה שלי"}]}


def handle_interactive(user_id, button_id):
    """Route confirm:/cancel:/choice:/help:/task:/undo: ids. Returns a reply dict (or None)."""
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
        return _receipt(user_id, pending["tool"], result, pending["args"])
    if kind == "task":
        action, _, raw_id = rest.partition(":")
        return _task_action(user_id, action, raw_id)
    if kind == "rec":
        from . import recurring
        return recurring.handle_action(user_id, rest)
    if kind == "undo":
        return _undo(user_id, rest)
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
        if example == MULTI_DONE_EXAMPLE:  # explain, never execute
            return {"text": 'כתוב למשל: "5 ו-6 הושלמו" ואסמן את שתיהן.\nהמספרים הם לפי הרשימה האחרונה שהצגתי לך (כתוב *משימות* להצגה).'}
        from ..models.database import User
        return handle_user_input(User.query.get(user_id), text=example)
    return None

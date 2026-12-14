"""
Agent core: turns a user's input (text or audio) into a Reply dict.

Reply = {"text": str, "buttons": optional list[{"id", "title"}]}
(list / flow keys are reserved for later tasks.)

No WhatsApp concerns here: the caller (webhook) sends the Reply.
"""
import traceback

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

        # Check for basic commands first
        command_response = handle_basic_commands(user.id, sanitized_text)
        if command_response:
            reply = {"text": command_response}
            save_message(user.id, 'text', sanitized_text, command_response)
            return reply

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

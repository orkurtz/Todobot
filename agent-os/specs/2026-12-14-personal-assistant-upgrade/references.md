# References for Personal Assistant Upgrade

## Code that gets wrapped or replaced

### Current AI pipeline (to be replaced by the agent loop)
- **Location:** `src/routes/webhook.py` `process_text_message` (L271), `process_voice_message` (L391);
  `src/services/ai_service.py` `parse_tasks` (L257), `parse_tasks_from_audio` (L381), `get_response` (L198);
  `src/services/task_service.py` `execute_parsed_tasks` (L715)
- **Relevance:** today: model → JSON action list → `execute_parsed_tasks` → text. The action names
  (`add`, `complete`, `delete`, `update`, `reschedule`, `query`, `stop_series`, `complete_series`) map 1:1
  onto the first tool set.
- **Model setup:** `ai_service.py:L27-29` — `genai.configure` + hardcoded `gemini-3.1-flash-lite`.
  Circuit breaker + rate limiter wiring at L30-45 is kept.

### Task operations the tools wrap (`src/services/task_service.py`)
| Tool | Existing method |
|---|---|
| `create_task` | `create_task` L23, `create_recurring_task` L1681 |
| `list_tasks` | `get_user_tasks` L57, `format_task_list` L672 |
| `find_tasks` | `_complete_task_by_description` L1034 matching logic → `src/utils/fuzzy_matcher.py` |
| `update_task` / `reschedule_task` | `update_task` L505 |
| `complete_task` | `complete_task` L77 (+ recurring instance selection L1097) |
| `delete_task` | `delete_task` L116 |
| `delay_overdue` | `delay_all_overdue_to_next_hour` L577 |
| `assign_dates_to_dateless` | `assign_due_date_to_dateless_tasks` L626 |
| `stop_recurring` / `update_recurring` | `stop_recurring_series` L2069, `update_recurring_pattern` L2244 |
| `get_stats` | `get_task_stats` L150 |
| date parsing fallback | `parse_date_from_text` L202 |

### Calendar (`src/services/calendar_service.py`, `src/services/ai_service.py`)
- `fetch_events` L701 — basis for `get_schedule` and `find_free_slots`.
- `ai_service.get_full_schedule` L592 / `format_schedule_response` L676 — current "הצג יומן".
- Calendar writes already happen inside `TaskService` on create/update/complete — tools must not call
  the calendar again.

### WhatsApp sending (`src/services/whatsapp_service.py`)
- `send_message` L43, `send_interactive_message` L74 (reply buttons, max 3, title ≤ 20 chars) — extend
  with list messages, Flow messages, CTA URL, templates. Retry/circuit breaker in
  `_make_api_call_with_retry` L149.
- Incoming buttons/lists: `process_button_message` L498, `process_interactive_message` L510,
  `handle_button_click` L1208 in `webhook.py`.
- Reactions: `process_reaction_message` L525 + `save_task_message_mapping` L842 (keep as is).
- Media download: `src/utils/media_handler.py` `download_whatsapp_media` L15 (reuse for images/PDFs).

### Scheduler (`src/services/scheduler_service.py`)
- Jobs registered in `initialize_scheduler` L30: due reminders L195, daily summary L278, 3×/day reminder
  L325, midnight recurring generation L594, calendar sync L775. New jobs (weekly review, meeting prep)
  follow the same app-context + Redis-lock pattern.
- `daily_summary_service.py` `build` L21 — single source for summaries; planning suggestions are added
  here, not in a new service.

### Models (`src/models/database.py`)
- `User` L12, `Message` L101 (encrypted `content`/`ai_response` properties L113-131 — copy this pattern
  for memory), `Task` L143 (`reminder_date` L149 already exists, unused — reuse for smart reminders).
- Migrations: `migrations/versions/` (Alembic). Newest: `20251031004134_add_unique_parent_due_index.py`.

### Previous spec to mirror in structure
- `agent-os/specs/2026-06-21-1605-add-date-to-dateless-tasks/`

## External docs to read during implementation
- Gemini API function calling (`google-genai`): https://ai.google.dev/gemini-api/docs/function-calling
- Gemini pricing / model IDs: https://ai.google.dev/pricing
- WhatsApp interactive messages (buttons, lists, CTA URL): https://developers.facebook.com/docs/whatsapp/cloud-api/messages/interactive-messages
- WhatsApp Flows (navigate action, Flow JSON): https://developers.facebook.com/docs/whatsapp/flows
- WhatsApp message templates & 24h customer-service window: https://developers.facebook.com/docs/whatsapp/pricing
- Policy background: https://techcrunch.com/2025/10/18/whatssapp-changes-its-terms-to-bar-general-purpose-chatbots-from-its-platform

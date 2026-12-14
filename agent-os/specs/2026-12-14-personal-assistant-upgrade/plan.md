# Plan: Personal Assistant Upgrade (Levels 1–3)

## State Tracking & Execution Rules
Future agents MUST strictly update this file during execution.
- [x] Completed — list modified files next to the item
- [ ] Pending
- [/] In Progress

**PONYTAIL RULE (YAGNI & MINIMIZATION):** Before writing any new code or creating new files, you MUST run through the Ponytail checklist:
  1. Is this feature/code absolutely necessary? (YAGNI)
  2. Does the standard library or native platform features already solve this?
  3. Can we reuse an existing utility, helper, or package in the codebase instead of writing new code?
  4. Can the solution be simplified or written in fewer lines?
  *Goal:* Act like the "laziest senior developer." Do not write code you don't need. Keep it simple, minimal, and clean.

**VERIFICATION GATE:** Before changing any task to `[x]`, you MUST:
  1. Read the project manifest to find the defined lint/check/typecheck script.
  2. Run ONLY scripts explicitly defined in that manifest. NEVER invent commands.
  3. If no lint script exists → run `python -m py_compile` on changed files. Once Task 0.5 exists, also run the pytest tests that cover the changed code.
  4. If no manifest exists → skip and note: "No manifest detected — manual review advised."
  5. Scan output for: "error", "Error", "FAILED", "Cannot find". Exit code 0 with zero errors required. Warnings are acceptable but must be noted.
  6. If errors exist → remain in `[/]` and fix. Mark `[x]` ONLY upon a clean result.

**RECOVERY RULE:** If you find a `[/] In Progress` item at session start, re-read the files from the previous `[x]` completed entries, verify the partial work, then decide: resume or reset to `[ ]`.

**PHASE GATE:** Do not start a phase until the previous phase is deployed to Railway and the owner has confirmed it works in WhatsApp. Each phase is one or more commits; no phase mixes with another.

**POST-TASK CHECKLIST:** After completing each task, output:
- [ ] Updated plan.md state marker to `[x]`
- [ ] Listed all modified files in the `[x]` entry
- [ ] Ran Verification Gate — result: [clean / warnings noted / errors fixed]

Do NOT rewrite task text. Only mutate the state markers.

---

## Task 1: Save Spec Documentation
- [x] Create `agent-os/specs/2026-12-14-personal-assistant-upgrade/` with plan.md, shape.md, standards.md, references.md

---

# Phase 0 — Foundations (no user-visible change)

## Task 0.1: Migrate to the `google-genai` SDK
- [x] Replace `google-generativeai` with `google-genai` in `requirements.txt`.
- [x] Port `AIService` (`__init__`, `_make_api_call_with_retry`, `parse_tasks`, `parse_tasks_from_audio`, `get_response`) to `genai.Client`. Behaviour must be identical; prompts unchanged.
- [x] Keep circuit breaker and rate limiter wiring.
  - Modified: requirements.txt, src/services/ai_service.py

## Task 0.2: Model names from env
- [x] Read `GEMINI_AGENT_MODEL` (default: the Gemini 4 Hydrogen model ID, verified against Google docs) and `GEMINI_FAST_MODEL` (default `gemini-3.1-flash-lite`) in `src/config/settings.py`.
- [x] Existing parse/response calls use `GEMINI_FAST_MODEL` until Phase 1 switches them.
- [x] Add both to `.env.example`. Remove the hardcoded `DATABASE_URL` default from `settings.py` (fall back to empty / fail clearly).
  - Modified: src/config/settings.py, .env.example, src/services/ai_service.py

## Task 0.3: Token usage logging
- [x] After every model call, log `user_id, model, input_tokens, output_tokens, cached_tokens` (from response usage metadata) to the app log in one line.
- [x] Add a daily per-user token counter in Redis (in-memory fallback). If a user passes `AGENT_DAILY_TOKEN_BUDGET` (env, default 400k), alert admins once via `MonitoringService` and fall back to the fast model for the rest of the day.
  - Modified: src/services/ai_service.py, src/app.py (wires monitoring_service into ai_service)

## Task 0.4: Split the agent core out of the webhook
- [ ] Create `src/services/agent_service.py` with one entry point: `handle_user_input(user, text=None, media=None, source='text') -> Reply`, where `Reply` is a plain dict `{text, buttons?, list?, flow?}`.
- [x] In Phase 0 it simply wraps the current pipeline (fast-path commands → parse → execute → response) moved out of `process_text_message` / `process_voice_message`.
- [x] `webhook.py` keeps only WhatsApp concerns: verify, ACK, dedup, sanitize, download media, call `handle_user_input`, render the `Reply` via `WhatsAppService`, save the message.
- [x] Add `WhatsAppService.send_reply(to, reply)` that renders text / buttons / list / flow (list + flow rendering added in Task 1.4 and 2.3). _(done: text+buttons only; `src/services/whatsapp_service.py`)_
_Modified: `src/services/agent_service.py` (new), `src/routes/webhook.py`, `src/services/whatsapp_service.py`. Signature as built: `handle_user_input(user, text=None, audio=None, mime_type=None, whatsapp_message_id=None)`; message save happens inside agent before send._

## Task 0.5: Local CLI channel + test harness
- [x] `scripts/chat_cli.py`: interactive loop that creates/loads a local test user and calls `handle_user_input`, printing the `Reply` (buttons shown as `[id] title`; typing `!btn <id>` simulates a press).
- [x] Add `pytest` to a `requirements-dev.txt`; `tests/conftest.py` using `TestingConfig` (SQLite in-memory) and a fake model client that returns scripted responses.
- [x] First tests: fast-path commands, `assign_due_date_to_dateless_tasks`, `delay_all_overdue_to_next_hour`.
  - Modified: scripts/chat_cli.py, requirements-dev.txt, pytest.ini, tests/conftest.py, tests/test_task_service.py, tests/test_basic_commands.py, src/services/agent_service.py (user_id to parse_tasks*), .gitignore. No fake AI client (no test needs it yet).

## Task 0.6: 24-hour window & templates
- [x] Check Railway logs for WhatsApp error code `131047` (re-engagement required) on scheduled sends; record findings in this file.
  - Finding 2026-12-14: no 131047 in recent prod logs; only transient 131000 (Meta server errors).
- [x] Add `last_inbound_at` usage (use `User.last_active`) and `WhatsAppService.send_proactive(user, text, template_name, params)`: free-form if inside 24h, otherwise the template.
  - Changed 2026-12-14: always try free-form first; template only on 131047.
  - Changed 2026-12-14: 131047 arrives via status webhook (prod logs: 1,044 failed vs 59 delivered in 30 days) → template fallback triggered from status webhook.
- Decided 2026-12-14 (owner): templates are OPTIONAL, deferred to a later version. Not submitted to Meta; `WA_TEMPLATES_ENABLED` stays false (code path is dormant). No Redis service either (cost) — in-memory fallback is the accepted runtime store.
- [x] Draft 3 Utility templates (Hebrew) in `whatsapp-templates.md` (owner must submit in WhatsApp Manager): `task_reminder` ("⏰ תזכורת: {{1}}"), `daily_summary` ("☀️ הסיכום היומי שלך מוכן: {{1}} משימות להיום. ענה להודעה כדי לראות"), `weekly_review` ("📊 הסקירה השבועית מוכנה. ענה כדי לראות").
- [x] Switch scheduler sends (reminders, daily summary, 3×/day reminder) to `send_proactive`.

---

# Phase 1 — Agent with tools (Level 1)

## Task 1.1: Agent loop
- [x] In `agent_service.py`: build system prompt (persona, policy scope, Israel time now, user settings, working set) + last 10 messages + user input; call `GEMINI_AGENT_MODEL` with tool declarations; execute tool calls (parallel calls allowed); feed results back; stop on final text or after 6 rounds.
- [x] System prompt (Hebrew output, English instructions) states: scope is tasks/time/schedule/reminders/habits; off-scope → one-line friendly refusal + example of what the bot can do; never invent task ids — use `find_tasks`; ask when ambiguous; confirm destructive actions via tools.
- [x] Prompt caching: keep system prompt + tool declarations as a stable prefix.
- [x] `AGENT_MODE` env: `off` (old pipeline), `admins` (agent only for `ADMIN_PHONE_NUMBERS`), `all`.

## Task 1.2: Task & calendar tools (`src/services/agent_tools.py`)
Each tool: declaration (name, Hebrew-agnostic English description, JSON schema) + a function calling existing services and returning compact JSON (`ok`, data, short message). Dates in/out as ISO in Israel time.
- [x] `find_tasks(query, status?)` → up to 5 candidates with id, description, due, match score (RapidFuzz hybrid).
- [x] `list_tasks(filter: today|overdue|upcoming|no_date|all|completed, limit?)`
- [x] `create_task(description, due?, reminder_minutes_before?)`
- [x] `create_recurring_task(description, pattern, interval?, days_of_week?, day_of_month?, time, end_date?)`
- [x] `update_task(task_id, description?, due?)` (covers reschedule)
- [x] `complete_task(task_id)` (recurring instance aware)
- [x] `delete_task(task_id)` → needs confirmation
- [x] `bulk_reschedule(filter: overdue|no_date, target: next_hour|ISO)` → needs confirmation; wraps the two existing bulk methods
  - Note 2026-12-14: only target next_hour is supported (existing methods); ISO target returns ok:false.
- [x] `stop_recurring(pattern_id, delete_instances?)` → needs confirmation; `update_recurring(pattern_id, …)`
- [x] `get_schedule(from, to)` → tasks + calendar events merged
- [x] `find_free_slots(date, min_minutes, work_hours_only?)` → from `fetch_events` + timed tasks
- [x] `get_stats()`
- [x] Unit tests per tool against SQLite with a fake calendar service.

## Task 1.3: Confirmation flow
- [x] Tools marked "needs confirmation" do not execute; they store `{user_id, tool, args}` under a pending id (Redis, in-memory fallback, TTL 15 min) and return `needs_confirmation` with a Hebrew summary.
- [x] Agent turn ends with buttons `✅ אישור` (`confirm:<id>`) / `❌ ביטול` (`cancel:<id>`).
- [x] `handle_button_click` executes or discards the stored action directly (no model call) and replies with the result. Expired id → "הבקשה פגה, שלח שוב".

## Task 1.4: Clarification with list messages
- [x] UI tool `ask_user_choice(question, options[{id, title, description?}])` → ends the turn with a WhatsApp **list message** (≤ 10 rows, row title ≤ 24 chars). Option ids are stored like pending actions.
- [x] `WhatsAppService.send_list(to, body, button_label, rows)`; `process_interactive_message` routes `list_reply` back into `handle_user_input` as `"[בחירה] <title>"` + the stored context, so the agent continues the original request.

## Task 1.5: Conversation context / working set
- [x] After each turn store the task ids touched or listed (max 10, Redis TTL 2h) and inject them in the next system prompt as "recently discussed tasks".
- [x] Number-based references ("משימה 3") keep working: the last listed order is part of the working set.

## Task 1.6: Voice through the agent
- [x] Voice: one multimodal call with the audio inline and the same tools (per `api/multimodal-voice`). On failure, show transcript + "מה תרצה לעשות עם זה?".

## Task 1.7: Help menu as list message
- [x] `עזרה` returns a list message grouped by sections (משימות / יומן / חוזרות / הגדרות) whose rows send an example to the agent.

- Note 2026-12-14: tools store Task.reminder_date but the scheduler does not read it yet → wire it in Task 2.5.

## Task 1.8: Rollout & cleanup
- [ ] Deploy with `AGENT_MODE=admins`; owner tests for ≥ 3 days using the checklist in TESTING_GUIDE.md (add an "Agent" section).
- [ ] Switch to `all`. After 2 weeks stable, delete the old parse→execute pipeline (`parse_tasks`, `execute_parsed_tasks` and helpers that only it uses) and the `old-todobot-ai-prompt-keep.txt` dependency.

---

# Phase 2 — Memory & initiative (Level 2)

## Task 2.1: Long-term memory
- [ ] Migration: table `user_memory(id, user_id, content_encrypted, category[preference|person|place|routine|other], created_at, last_used_at)`.
- [ ] Tools: `remember(content, category)`, `recall(query?)`, `forget(memory_id)` (forget → confirmation).
- [ ] Inject memories into the system prompt (all if < 50, else top 20 by keyword overlap + recency). Update `last_used_at`.
- [ ] Prompt rule: save stable facts the user states about themselves without asking ("אני עובד עד 17"); never save one-off task content as memory.
- [ ] Command `מה אתה זוכר עליי` → list with per-item delete via list message.

## Task 2.2: User settings
- [ ] Migration on `user`: `quiet_start`, `quiet_end` (default 22:00–07:00), `summary_time` (default 09:00), `work_days` (default Sun–Thu), `work_start`/`work_end`, `default_reminder_minutes` (default 30).
- [ ] All proactive sends check quiet hours and defer to the next allowed time.
- [ ] Daily summary job becomes per-user `summary_time` (scheduler runs every 15 min and sends to users whose time has come; Redis lock per user per day).

## Task 2.3: Settings Flow
- [ ] Author Flow JSON (one screen: time pickers, day checkboxes, toggles) in `flows/settings.json`; owner publishes it in WhatsApp Manager and puts the Flow id in env `WA_FLOW_SETTINGS_ID`.
- [ ] `WhatsAppService.send_flow(to, flow_id, cta, screen, data)` using `flow_action: navigate` with current values as initial data (no data endpoint).
- [ ] Handle `nfm_reply` in `process_interactive_message`: validate, save, confirm in Hebrew.
- [ ] Command `הגדרות` and the agent UI tool `open_flow('settings')` send it. Old calendar-settings text commands keep working.

## Task 2.4: Daily planning in the morning summary
- [ ] In `DailySummaryService.build`: if there are today/overdue tasks without a time and free slots exist in work hours, add a proposed schedule (max 4 items).
- [ ] Buttons: `📅 שבץ ביומן` (executes the proposal: sets due times → TaskService syncs calendar) / `✏️ שנה` (hands the proposal to the agent).

## Task 2.5: Smart reminders
- [ ] Use existing `Task.reminder_date`: `create_task`/`update_task` tools accept `reminder_minutes_before`; agent picks lead time by task type (e.g. leave-the-house tasks earlier) using memories.
- [ ] Due-reminder job uses `reminder_date` when set, else `due - default_reminder_minutes`.
- [ ] Reminder message buttons: `✅ בוצע` / `⏰ עוד שעה` / `📅 מחר`.

## Task 2.6: Weekly review
- [ ] Migration on `task`: `reschedule_count` (int, default 0), incremented by `update_task` when due date moves later.
- [ ] Scheduler: Sunday at `summary_time` + 1h (respecting quiet hours): completed this week, still open, and "stuck" tasks (`reschedule_count ≥ 3` or pending > 14 days).
- [ ] Each stuck task offered via list message → agent handles "דחה / פרק לשלבים / מחק".
- [ ] Includes habit progress (Task 2.7).

## Task 2.7: Habits (on top of recurring tasks)
- [ ] No new table: a habit is a recurring task; add `weekly_target` (nullable int) to `task` for templates.
- [ ] Tool `get_habit_progress()` → completions this week vs target per habit.
- [ ] Mid-week nudge (Wednesday, inside the 24h window only) when a habit is behind target.

---

# Phase 3 — Inputs from the world (Level 3)

## Task 3.1: Images & documents → tasks/events
- [ ] Accept `image` and `document` (PDF) message types in `process_incoming_message`; download via `media_handler`; reject > `MAX_VOICE_FILE_SIZE` or unsupported mime.
- [ ] Send media inline to the agent with the caption (if any) and the instruction to extract dates, deadlines, amounts, places. Media text is wrapped as untrusted data.
- [ ] Agent proposes items (`propose_items` UI tool): message "מצאתי: …" + buttons `➕ הוסף` / `✏️ ערוך` / `❌ בטל`. Add = execute stored proposal (confirmation pattern). Nothing is written without a button press.
- [ ] Do not store the media; store only the extracted text in the encrypted `Message.content`.

## Task 3.2: Task edit Flow
- [ ] `flows/task_edit.json`: description, date, time, reminder lead time, recurrence. Env `WA_FLOW_TASK_EDIT_ID`.
- [ ] Opened by `✏️ ערוך` (prefilled from the proposal) and by a new `✏️ ערוך` option on task reminders. `nfm_reply` → create/update via TaskService.

## Task 3.3: Forwarded messages
- [ ] Detect `context.forwarded` / `frequently_forwarded`; route to the agent framed as "the user forwarded this content" (untrusted data) → same proposal + buttons flow as 3.1.

## Task 3.4: Locations
- [ ] Migration on `task`: `location_name`, `location_lat`, `location_lng` (nullable).
- [ ] A `location` message attaches to the task in the working set, or asks via list message which task (or "new task here").
- [ ] Location shown in task lists and passed to the calendar event `location` field (via TaskService sync).

## Task 3.5: Meeting prep
- [ ] Scheduler every 15 min: calendar events starting in 50–65 min that are not bot tasks. For each, `find_tasks` + `recall` with the event title/attendee names.
- [ ] Send a short brief only if something relevant exists (open tasks with that person, memories); otherwise send nothing. Respects quiet hours and the 24h window (skip if outside — no template for this).
- [ ] Per-user toggle in the settings Flow (`meeting_prep`, default on).

## Task 3.6: Final verification
- [ ] Full pytest run, `py_compile` on all `src/`, update README (features, commands, env vars) and TESTING_GUIDE.md, update `agent-os/standards` if new patterns emerged (`/index-standards`).

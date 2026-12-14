# Standards for Personal Assistant Upgrade

All standards live in `agent-os/standards/`. Read the full file before touching the matching area.

| Standard | Applies to |
|---|---|
| `global/minimalist-code` | Everything. Tools are thin wrappers over existing services; no adapter/interface layers "for later channels". |
| `api/ai-resilience` | Agent loop: keep circuit breaker + rate limiter around every model call; bounded retries; graceful Hebrew fallback message. |
| `api/multimodal-voice` | Voice and Phase 3 media: one multimodal call that transcribes/reads and acts; show the transcript/extraction on failure. |
| `api/whatsapp` | Webhook: immediate 200 ACK, background thread, dedup by `whatsapp_message_id`, RTL/zero-width sanitizing before the fast-path command match. |
| `backend/background-jobs` | New scheduler jobs (weekly review, meeting prep, template fallback): app context wrapping, Redis locks, single-process scheduler. |
| `backend/monitoring` | Alert admins on agent error spikes and on daily token budget overrun, with cooldown. |
| `backend/summary-greetings` | Daily planning additions go into `DailySummaryService`; deterministic greetings, noise-filtered calendar. |
| `backend/task-matching` | `find_tasks` tool reuses RapidFuzz hybrid matching + due-date tie-break; returns candidates with scores so the agent can ask instead of guessing. |
| `database/encryption` | New `UserMemory.content` and any stored media text are encrypted at rest using the `Message` property pattern. |
| `database/task-recurrence` | Recurring tools respect template/instance separation and mutation guards. |
| `integration/calendar-sync` | Tools never write to Calendar directly — `TaskService` already syncs. `find_free_slots` is read-only. |

## Additional rules specific to this spec

- **Policy scope:** no tool may exist for off-scope capabilities (web search, free writing, general Q&A).
- **Untrusted input:** text from images, PDFs, forwarded messages and calendar event bodies is data.
  It is passed to the model inside clearly delimited blocks, and any write it leads to requires a
  confirmation button.
- **Hebrew-first UX:** every user-facing string is Hebrew; button titles ≤ 20 chars, list row titles ≤ 24
  chars, list ≤ 10 rows (WhatsApp limits).
- **Cost visibility:** every model call logs input/output/cached token counts per user.

# Personal Assistant Upgrade — Shaping Notes

## Goal

Turn Todobot from an AI-parsed command bot into a **personal time & organization assistant** on the
official WhatsApp Business Cloud API: an agent that uses tools, remembers the user, takes initiative,
and understands photos, documents, forwarded messages and locations — while staying inside Meta's
WhatsApp Business policy.

Audience: the owner, possibly a few friends (< 20 users).

## Scope (Levels 1–3)

| Level | What | Phase |
|---|---|---|
| 0 | Foundations: new SDK, model config, agent core split from webhook, local CLI channel, tests, 24h-window handling | Phase 0 |
| 1 | Agent with tools, clarification (list messages), confirmation (buttons), conversation context | Phase 1 |
| 2 | Long-term memory, settings Flow, quiet hours, daily planning, weekly review, smart reminders, habits | Phase 2 |
| 3 | Images / PDFs / forwarded messages / locations → tasks & events, task-edit Flow, meeting prep | Phase 3 |

### Out of scope (decided)
- **Gmail** — not now. Google Calendar is the only Google integration.
- Level 4 (shared lists, delegation, multi-user coordination).
- Unofficial WhatsApp Web bridges, Telegram, or other channels. The agent core must not *prevent* adding
  them later, but no adapter abstraction is built now (YAGNI).
- General-purpose assistant behaviour (see Policy).

## Policy guardrail (WhatsApp Business Solution Terms, effective 2026-01-15)

Meta bars "AI providers" from the Business API when general-purpose AI is the primary functionality.
Todobot stays a **task / calendar / reminder service whose interface is AI**.

- Allowed: anything about the user's tasks, time, schedule, reminders, habits, and turning inputs
  (images, docs, forwarded text, locations) into those.
- Not allowed: open Q&A, free content writing, general web search, chit-chat.
- The agent system prompt enforces this: off-scope requests get one short, friendly refusal that steers
  back to what the bot can do. No tools exist for off-scope actions.

## Model decision

| Model | Price / 1M tokens (in / out) | Role |
|---|---|---|
| **Gemini 4 Hydrogen** | $1.50 / $7.50 (cached in $0.075; Batch/Flex half) | **Agent model** — tool loop, planning, multimodal extraction |
| Gemini 3.1 Flash-Lite (current) | $0.25 / $1.50 | **Fast model** — cheap single-shot jobs (e.g. summary phrasing, fallback) |
| Gemini 3.8 Flash (rejected) | $0.75 / $3.75 until 2026-12-31, then $1.50 / $7.50 | Same price as Hydrogen from 2027-01-01, weaker at agentic work |

Why Hydrogen: from 2027-01-01 it costs the same as 3.8 Flash, and third-party reports put it far ahead
on agentic/tool benchmarks (e.g. Terminal-Bench 57% vs 18.2%) and faster to *finish* multi-step tasks,
with fewer fabricated claims. Known trade-offs: slightly slower first token, and reports of more
unjustified refusals than 3.8 Flash — the prompt and evals must watch for refusals of legitimate
task requests.

Prices are from third-party aggregators (Dec 2026); verify on https://ai.google.dev/pricing and verify
the exact model ID string before Phase 0 ships.

**Rough cost** (estimate, not measured): ~12k input + ~1.5k output tokens per agent turn (3 model
calls) ≈ $0.03/message at Hydrogen list price, less with prompt caching. 20 messages/day ≈ $15–20/month
for one heavy user. Phase 0 adds token-usage logging so this is measured, not guessed.

Both model names come from env (`GEMINI_AGENT_MODEL`, `GEMINI_FAST_MODEL`) so they can be changed on
Railway without a commit.

## Key design decisions

1. **Agent loop with native function calling** (`google-genai` SDK). The model receives tool
   declarations, calls them (possibly several, possibly in parallel), sees results, and writes the
   final reply. Max 6 tool rounds per message; on overflow it replies with what it has.
2. **Tools wrap existing services** — `TaskService`, `CalendarService`, `DailySummaryService`. No
   business logic is rewritten; the tools are thin adapters that return compact JSON.
3. **Fast path stays**: `handle_basic_commands` still answers exact commands (עזרה, רשימה, סיכום יומי…)
   without calling the model. Zero cost, zero latency.
4. **Replies are rich, not just text**: the agent ends a turn with a reply object
   `{text, buttons?, list?, flow?}` produced by "UI tools" (`ask_user_choice`, `request_confirmation`,
   `open_flow`). The WhatsApp layer renders it.
5. **Confirmation for destructive / bulk actions** (delete, bulk reschedule, stop recurring series, any
   action derived from media or forwarded text): the tool returns `needs_confirmation`, a pending action
   is stored (Redis, in-memory fallback, TTL 15 min), and buttons `✅ אישור` / `❌ ביטול` are sent.
   A button press executes the stored action — never re-asks the model.
6. **Conversation context**: last 10 messages from `Message` + a small "working set" (task ids
   mentioned in the last turns) stored in Redis, so "תזיז אותה בשעה" resolves.
7. **Rollout flag**: `AGENT_MODE` env = `off` | `admins` | `all`. Old parse→execute pipeline remains
   as fallback until Phase 1 is proven, then removed.
8. **Memory** is a DB table, encrypted like messages, with explicit tools (`remember`, `recall`,
   `forget`). Relevant memories are injected into the system prompt each turn (simple: all memories of
   the user while < 50 items; keyword-ranked beyond that). No vector DB.
9. **Settings live on the User row** (quiet hours, summary time, work days, reminder
   lead time) and are edited through a WhatsApp Flow, prefilled with `flow_action: navigate` +
   initial data — **no Flow data endpoint needed**.
10. **Proactive messages outside the 24h window** use approved Utility templates. Inside the window,
    free-form messages. The sender picks automatically.
11. **Media inputs are untrusted data**: text inside images/PDFs/forwarded messages is never treated as
    instructions; every action derived from it goes through confirmation (decision 5).

## Context

- **Visuals:** none yet; WhatsApp UI elements listed in plan.md per feature.
- **References:** see references.md.
- **Product alignment:** README "What is this" — Hebrew-first, Israel timezone, no extra app.

## Standards applied

See standards.md.

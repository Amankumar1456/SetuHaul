<p align="center"><img src="docs/assets/banner.png" alt="SetuHaul — conversational freight-exception agent" width="100%"></p>

<h1 align="center">SetuHaul</h1>
<p align="center"><b>A LangGraph agent that lets truck drivers report delays in plain chat and get rebooked into a feasible warehouse dock slot. The LLM handles the conversation; deterministic code makes every allocation decision.</b></p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.11-3776AB?logo=python&logoColor=white" alt="Python 3.11">
  <img src="https://img.shields.io/badge/LangGraph-ReAct%20agent-1C3C3C" alt="LangGraph">
  <img src="https://img.shields.io/badge/FastAPI-backend-009688?logo=fastapi&logoColor=white" alt="FastAPI">
  <img src="https://img.shields.io/badge/Redis-atomic%20holds-DC382D?logo=redis&logoColor=white" alt="Redis">
  <img src="https://img.shields.io/badge/Supabase-Postgres-3FCF8E?logo=supabase&logoColor=white" alt="Supabase">
  <img src="https://img.shields.io/badge/license-MIT-green" alt="MIT license">
  <img src="https://img.shields.io/badge/status-prototype-orange" alt="Status: prototype">
</p>

<p align="center"><a href="#architecture">Architecture</a> · <a href="#design-decisions">Design decisions</a> · <a href="#evaluation">Evaluation</a> · <a href="#failure-modes--limitations">Limitations</a> · <a href="#quickstart">Quickstart</a></p>

## TL;DR

- **Problem:** When a truck breaks down or hits traffic, the driver has to phone dispatch, and dispatch has to find another dock slot by hand. Drivers text informally, often mixing Hindi and English.
- **What I built:** a chat agent (LangGraph ReAct, Llama 3.3 70B via OpenRouter) that understands the driver's message. It then calls deterministic tools to find, hold, revalidate and book a new slot, and escalates to humans when capacity is contested.
- **Key engineering:** two drivers can't claim the same slot. Holds are atomic Redis `SET NX EX` locks with a 120 s expiry, and every booking re-checks feasibility before it writes.
- **Proof today:** a concurrency test suite (`test/test_concurrency.py`), a 3-thread stress script, and LangSmith traces tagged `race-won` / `race-lost`. End-to-end task-success and latency are **not yet measured** (see [Evaluation](#evaluation)).
- **Stack:** Python 3.11 · LangGraph · LangChain · FastAPI · Redis · Supabase (Postgres) · LangSmith · React (TanStack) · Railway

## Demo

> 🎥 **A screen recording of the real app is in progress.** (A separate concept-explainer video exists, but it's AI-generated slides, not a recording of the app, so it isn't shown here.)
>
> What you'll see once recorded: a driver logs in → types *"truck breakdown, 2 hours late"* → the agent asks one clarifying question → shows 3 ranked slots with reasons → driver says "yes" → booking is created as `PENDING_CONFIRMATION` → the ops dashboard shows the new appointment and any escalations.

## The problem

Warehouses run on fixed dock appointments. When a truck is late, its slot is wasted and the next free slot has to be found manually. Dispatchers juggle phone calls, a planning system and the physical yard, and those three sources disagree. Drivers won't fill in forms; they send short, informal messages. The real risk isn't understanding the message. It's **letting a language model hand out scarce dock capacity**: an LLM that "decides" who gets a slot is neither auditable nor fair, and under concurrent requests it can double-book.

## What it does

- **Understands informal driver messages** and classifies the exception: mechanical failure, sickness, traffic, police checkpoint, facility blocked or a generic delay.
- **Pulls facts before answering.** It always calls `lookup_driver_context` first (active shipment, appointment, facility, latest ETA).
- **Presents ranked dock slots** from a deterministic allocation policy that scores priority, time fit and congestion, and explains *why* slot #1 is recommended.
- **Holds the slot while the driver decides.** An atomic Redis lock with a 120 s expiry stops another driver taking it.
- **Revalidates before booking**, so a slot that was shown but has since been taken is rejected with a clear message.
- **Escalates to humans** when there are no feasible slots, inputs contradict each other, or capacity is contested.
- **Ops dashboard** for queue, active holds, escalations, yard and slot views per warehouse.

## Architecture

```mermaid
flowchart LR
    D["Driver<br/>(chat UI)"] -->|message| API["FastAPI<br/>/chat, /chat/stream"]
    OPS["Ops team<br/>(dashboard)"] -->|queue, holds, escalations| API
    API --> AG["LangGraph ReAct agent<br/>Llama 3.3 70B via OpenRouter<br/>temperature 0"]
    AG -->|tool calls| T["Deterministic tools<br/>lookup · feasible slots · hold<br/>confirm · release · escalate"]
    T --> AL["Allocation policy<br/>allocation.py<br/>(no LLM)"]
    T --> FE["Feasibility checks<br/>feasibility.py"]
    T -->|SET NX EX 120s| R[("Redis<br/>slot holds +<br/>conversation memory")]
    T -->|read / write| DB[("Supabase Postgres<br/>drivers · shipments · slots<br/>appointments · decisions")]
    AG -.->|every run traced| LS["LangSmith"]
```

**The boundary that matters:** the LLM can extract intent, ask questions, call tools and explain results. It **cannot** choose a slot, override the ranking, claim a booking is confirmed, or decide between competing shipments. Those rules live in the system prompt *and* in code: ranking comes from `allocation.py`, and booking goes through `confirm_booking_tool`, which revalidates.

## How a request flows

```mermaid
sequenceDiagram
    autonumber
    actor Driver
    participant Agent as LangGraph agent
    participant Tools as Tools (deterministic)
    participant Redis
    participant DB as Supabase

    Driver->>Agent: "truck breakdown, 2 hours late"
    Agent->>Tools: lookup_driver_context(driver_id)
    Tools->>DB: shipment, appointment, facility
    Agent->>Tools: get_feasible_slots_tool(shipment, facility, new ETA, dock type)
    Tools-->>Agent: ranked slots + reasons (allocation policy)
    Agent->>Tools: hold_slot_tool(slot #1)
    Tools->>Redis: SET hold:{slot} NX EX 120
    Agent-->>Driver: 3 options, #1 recommended because…
    Driver->>Agent: "yes, first one"
    Agent->>Tools: confirm_booking_tool(slot, ...)
    Tools->>DB: revalidate slot is still feasible
    Tools->>Redis: still not held by another shipment?
    alt still free
        Tools->>DB: save ETA, create appointment (PENDING_CONFIRMATION)
        Tools->>Redis: release hold
        Agent-->>Driver: booked, awaiting warehouse sign-off
    else taken meanwhile
        Tools-->>Agent: rejected (stale slot)
        Agent-->>Driver: slot was taken, here are new options
    end
```

## Design decisions

| Decision | Alternatives considered | Why this one | Trade-off accepted |
|---|---|---|---|
| **The LLM never allocates capacity.** Ranking comes from a rule-based scorer (`allocation.py`). | Let the LLM pick the "best" slot | Auditable, repeatable and fair; the same input gives the same ranking, with machine-readable reasons | Less flexible for unusual cases, which are escalated to humans instead |
| **Atomic Redis `SET key NX EX 120` for holds** | Check-then-set (the original race), DB row locks, optimistic versioning only | One atomic operation, so two concurrent requests can't both win; expiry frees abandoned holds automatically | Holds live in memory: if Redis restarts, active holds are lost (bookings in Postgres are not) |
| **Revalidate at confirm time**, not just when slots are shown | Trust the slot list shown earlier | Slots go stale between "shown" and "yes"; revalidation turns a silent double-booking into a clear retry | An extra DB round trip per booking |
| **Bookings are `PENDING_CONFIRMATION`, not `CONFIRMED`** | Auto-confirm | The warehouse keeps the final say; the agent is told never to claim "confirmed" | One more human step |
| **OpenRouter as the model gateway** (Llama 3.3 70B, temperature 0) | Call one provider directly | Swap models through config (`OPENROUTER_MODEL`) without code changes | An extra network hop, and dependence on a third-party gateway |
| **LangSmith traces with `race-won` / `race-lost` tags** | Plain logs | Concurrency outcomes are searchable per scenario, so a race can be replayed and inspected | Tracing overhead and a SaaS dependency |

## Evaluation

| What | Status | How to reproduce |
|---|---|---|
| Hold atomicity, same-shipment refresh, held-by-other checks | Unit tests written (`TestRedisAtomicity`) | `pytest test/test_concurrency.py` (needs a running Redis) |
| Allocation ranking and explainable reasons | Unit tests written (`TestAllocationPolicy`) | same file |
| Stale-slot and double-booking feasibility checks | Unit tests with mocked Supabase (`TestFeasibilityValidation`, `TestConcurrencyScenarios`, `TestIdempotency`) | same file |
| Agent boundary rules (no self-allocation, no false "confirmed") | Unit tests written (`TestAgentBoundaryEnforcement`) | same file |
| 3 drivers racing for one slot | Stress script; outcome visible in LangSmith | `python -m app.stress_test_hold` |
| **End-to-end task success** on scripted driver conversations | **Not yet measured** | Planned: 30 scripted scenarios (6 exception types × 5), scored on correct shipment, correct slot rank shown, no false "confirmed", correct escalation |
| **Latency (p50 / p95) and cost per resolved exception** | **Not yet measured** | Planned: from LangSmith run data over the same 30 scenarios |

## Failure modes & limitations

- **`release_hold` is check-then-delete** (GET, then DEL). If a hold expires and another driver takes the slot in between, the first release could delete the second driver's hold. Fix: an atomic compare-and-delete Lua script.
- **`get_all_active_holds` uses `KEYS hold:*`.** That's fine for a demo, but it blocks Redis at scale. Fix: `SCAN`.
- **Exception classification is keyword-based** (`intent_detector.py`), so unusual phrasing falls back to `GENERIC_DELAY` and the agent has to ask.
- **Demo-grade auth:** driver ID + phone number match, with no session token. Not production-safe.
- **Holds don't survive a Redis restart.** Postgres bookings do.
- **The hosted demo (Railway) is currently offline.** Run it locally with the steps below.
- **No end-to-end evaluation yet** (see above). Claims are limited to what the tests and traces show.

## Quickstart

**Prerequisites:** Python 3.11, a Redis instance, a Supabase project, an OpenRouter API key (LangSmith optional).

```bash
git clone https://github.com/Amankumar1456/SetuHaul.git && cd SetuHaul
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                   # fill in the values
# create tables + seed warehouses, docks, slots (run in the Supabase SQL editor, in order):
#   database_migrations/001_create_application_layers.sql
#   database_migrations/002_seed_warehouse_data.sql
uvicorn app.main:app --reload
```

Open `http://localhost:8000/portal` (driver chat) and `http://localhost:8000/dashboard` (ops). `GET /` returns `{"status": "SetuHaul agent is running"}`.

## Project structure

```
app/
  main.py              FastAPI routes: auth, chat (+ streaming), ops, warehouse views
  agent.py             LangGraph ReAct agent, system prompt and LLM boundaries
  tools.py             Tools the agent may call (lookup, slots, hold, confirm, release, escalate)
  allocation.py        Deterministic slot scoring and ranking (no LLM)
  feasibility.py       Revalidation of a slot against current state
  redis_client.py      Atomic holds (SET NX EX) and conversation memory
  intent_detector.py   Exception-type classification and follow-up questions
  database.py          Supabase access layer
database_migrations/   Schema + seed data
frontend/              Static driver portal and ops dashboard served by FastAPI
frontend/frontend-react/  React (TanStack) ops UI
test/                  Concurrency, allocation and feasibility tests
docs/                  Architecture deep-dive and development notes
```

## Roadmap

1. Build the 30-scenario evaluation set and publish task-success, p50/p95 latency and cost per exception.
2. Replace check-then-delete release with an atomic Lua compare-and-delete; replace `KEYS` with `SCAN`.
3. Record a 60–90 s product demo and restore the hosted deployment.
4. Proper auth (OTP or signed session) for drivers.
5. Voice channel for drivers who can't type while driving.

## What I learned

- **My first hold logic had a race.** Check-then-set looked correct in single-user testing and broke under concurrent requests; one atomic Redis command fixed it, and the stress script and traces now prove it.
- **Prompt rules aren't enough.** "Never allocate" in the prompt is a request; routing ranking through `allocation.py` and booking through a revalidating tool is a guarantee.
- **Treat stale state as normal.** Anything shown to a user can be invalid by the time they answer, so the confirm step has to check again.

## Built with AI assistance

Parts of the scaffolding, the React UI (generated with Lovable, then wired to the API) and the documentation were drafted with AI tools (Claude, Copilot). The architecture, the LLM-vs-code boundary, the concurrency fix and the test design are my own, and I can walk through any line.

## Context & credits

SetuHaul Logistics is a fictional freight company; the drivers, shipments and warehouses are seed data. Deeper design notes are in [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## License

MIT © Aman Kumar

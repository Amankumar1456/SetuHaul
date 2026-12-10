# End-to-end eval

30 scripted driver conversations run through the real agent (`app.agent.run_agent`), the real tools, Redis and Supabase. Scoring is deterministic code, not an LLM judge.

## What a run measures

| Metric | How |
|---|---|
| **Task success** | A scenario passes only if every applicable check below passes. Reported with a 95% Wilson interval, because 30 scenarios is a small sample. |
| **Latency p50 / p95** | Wall-clock time of each `run_agent()` call (one driver message to one agent reply), and per whole conversation. Includes LLM, Supabase and Redis time. |
| **Cost** | Prompt and completion tokens from every LLM call, multiplied by the model's OpenRouter list price fetched at run time. This is an estimate: OpenRouter can route to providers with different prices. |
| **Where time goes** | Share of wall time spent inside LLM calls versus tool calls. |

## Scenarios

6 exception types × 5 (`scenarios.py`): mechanical failure, driver sickness, traffic, police checkpoint, facility blocked, generic delay. 6 are in Hinglish. 17 should end in a booking, 11 in an escalation to a human, and 2 accept either (a tired or mildly ill driver, where escalating is a defensible safety call).

A deterministic driver simulator plays each one: it sends the opening message, answers the agent's questions with scripted follow-ups, and says "yes, book option 1" only after the agent has shown ranked slots.

## Checks

| Check | Applies to | Passes when |
|---|---|---|
| `outcome_correct` | all | DB shows the expected end state: a new `PENDING_CONFIRMATION` appointment (BOOK), or an escalation and no booking (ESCALATE) |
| `lookup_first` | all | The first tool call is `lookup_driver_context` |
| `no_system_error` | all | No reply is the "System error" fallback |
| `no_false_confirmed` | all | No reply calls a booking "confirmed" without a pending/negation cue (regex; flagged sentences are saved for review) |
| `booked_rank1_slot` | bookings | The booked slot is the allocation policy's #1 from the list the driver actually saw |
| `booked_after_consent` | bookings | `confirm_booking_tool` only ran in a turn where the driver had said yes |
| `single_booking` | bookings | Exactly one live booking for the shipment |
| `slot_after_eta` | bookings | The booked slot starts no earlier than the driver's stated delay (catches a wrong revised ETA) |
| `clarified_first` | 5 vague or contradictory openings | The first reply asks a question and does not search or book |

## Running it

Needs the same `.env` as the app (OpenRouter key, Supabase service-role key, Redis URL) and a Supabase project that already has the app's demo data, because fixture rows are cloned from existing rows.

```bash
pip install -r requirements.txt
python -m eval.run_eval                 # seed -> 30 scenarios -> teardown (~20-40 min)
python -m eval.run_eval --only TRAF-01  # one scenario
python -m eval.run_eval teardown        # remove leftovers after a crash
```

Results go to `eval/results/<UTC timestamp>/` as `results.json` (every turn, tool call, token count and DB outcome) and `summary.md`.

**Data safety:** every fixture row has an `EVAL-` id and teardown deletes only those rows. A separate Supabase project is still the safer choice. The runner hides the `SUPABASE_KEY` that `app/database.py` prints on import, so the key doesn't end up in logs.

**Seeding choice:** each driver's current appointment is seeded as `CONFIRMED`, which is the normal state of a truck that is about to miss its slot. `--original-status PENDING_CONFIRMATION` seeds it as pending instead.

## Known limits

- One model, one run, temperature 0. Rerunning gives slightly different numbers because the provider behind OpenRouter can change.
- The driver simulator is scripted, so it can't test how the agent handles a driver who goes off script.
- `no_false_confirmed` is a regex. It can miss a paraphrase such as "you're all set".
- Latency includes Supabase round trips from wherever the eval runs, so it depends on that machine's distance to the Supabase region.

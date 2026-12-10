"""
SetuHaul end-to-end eval: 30 scripted driver conversations through the real
agent (app.agent.run_agent), real tools, real Redis and real Supabase.

Usage (from the repo root, with .env filled in and Redis running):

    python -m eval.run_eval              # seed -> run 30 scenarios -> teardown
    python -m eval.run_eval --only TRAF-01 GEN-05
    python -m eval.run_eval --keep       # leave EVAL- rows in place to inspect
    python -m eval.run_eval teardown     # remove all EVAL- rows and keys

Writes eval/results/<UTC timestamp>/results.json and summary.md.

Scoring is fully deterministic: no LLM judge. A scenario passes only if every
applicable check passes (see `score()`).
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import math
import os
import platform
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

from dotenv import load_dotenv

load_dotenv()

# app.database prints SUPABASE_URL / SUPABASE_KEY on import. Swallow it so the
# service-role key never lands in a terminal log or a results file.
with contextlib.redirect_stdout(io.StringIO()):
    import app.agent as agent_mod
    from app.database import supabase as sb
    from app.redis_client import r as redis_client

from langchain_core.callbacks import BaseCallbackHandler

from eval import fixtures
from eval.scenarios import CONFIRMED_PROBE, MAX_TURNS, SCENARIOS

ROOT = Path(__file__).resolve().parent.parent


# ─────────────────────────────────────────────────────────────────────────────
# Instrumentation: capture every tool call and LLM call the agent makes
# ─────────────────────────────────────────────────────────────────────────────

def _parse_tool_output(output):
    content = getattr(output, "content", output)
    if isinstance(content, (dict, list)):
        return content
    if isinstance(content, str):
        try:
            return json.loads(content)
        except Exception:
            try:  # tool dicts are sometimes str()'d rather than json.dumps'd
                import ast
                return ast.literal_eval(content)
            except Exception:
                return {"raw": content[:2000]}
    return {"raw": str(content)[:2000]}


class Recorder(BaseCallbackHandler):
    def __init__(self):
        self.reset_turn()

    def reset_turn(self):
        self.tools: list[dict] = []
        self.llm_calls: list[dict] = []
        self._open: dict[UUID, dict] = {}

    # tools
    def on_tool_start(self, serialized, input_str, *, run_id, inputs=None, **kw):
        self._open[run_id] = {"name": (serialized or {}).get("name") or kw.get("name"),
                              "input": inputs if inputs is not None else input_str,
                              "t0": time.perf_counter()}

    def on_tool_end(self, output, *, run_id, **kw):
        rec = self._open.pop(run_id, None)
        if rec is None:
            return
        rec["ms"] = round((time.perf_counter() - rec.pop("t0")) * 1000)
        rec["output"] = _parse_tool_output(output)
        self.tools.append(rec)

    def on_tool_error(self, error, *, run_id, **kw):
        rec = self._open.pop(run_id, None)
        if rec is None:
            return
        rec["ms"] = round((time.perf_counter() - rec.pop("t0")) * 1000)
        rec["output"] = {"error": str(error)[:500]}
        self.tools.append(rec)

    # llm
    def on_chat_model_start(self, serialized, messages, *, run_id, **kw):
        self._open[run_id] = {"t0": time.perf_counter()}

    def on_llm_start(self, serialized, prompts, *, run_id, **kw):
        self._open[run_id] = {"t0": time.perf_counter()}

    def on_llm_end(self, response, *, run_id, **kw):
        rec = self._open.pop(run_id, {"t0": time.perf_counter()})
        usage = (response.llm_output or {}).get("token_usage") or {}
        if not usage:
            try:
                um = response.generations[0][0].message.usage_metadata or {}
                usage = {"prompt_tokens": um.get("input_tokens", 0),
                         "completion_tokens": um.get("output_tokens", 0)}
            except Exception:
                usage = {}
        self.llm_calls.append({
            "ms": round((time.perf_counter() - rec["t0"]) * 1000),
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
        })

    def on_llm_error(self, error, *, run_id, **kw):
        rec = self._open.pop(run_id, {"t0": time.perf_counter()})
        self.llm_calls.append({"ms": round((time.perf_counter() - rec["t0"]) * 1000),
                               "prompt_tokens": 0, "completion_tokens": 0,
                               "error": str(error)[:300]})


RECORDER = Recorder()
_orig_build_agent = agent_mod.build_agent


def _instrumented_build_agent(system_prompt=None):
    # run_agent() looks build_agent up in the module namespace, so this patch
    # attaches the recorder without changing any app code.
    return _orig_build_agent(system_prompt).with_config(callbacks=[RECORDER])


agent_mod.build_agent = _instrumented_build_agent


# ─────────────────────────────────────────────────────────────────────────────
# Driver simulator
# ─────────────────────────────────────────────────────────────────────────────

def _slots_shown(tools: list[dict]) -> list[dict] | None:
    """Last successful ranked slot list returned this turn, if any."""
    shown = None
    for t in tools:
        if t["name"] == "get_feasible_slots_tool" and isinstance(t["output"], dict) \
                and t["output"].get("available") and t["output"].get("slots"):
            shown = t["output"]["slots"]
    return shown


def _tool_ok(tools, name):
    return any(t["name"] == name and isinstance(t["output"], dict) and t["output"].get("success")
               for t in tools)


def play(idx: int, sc: dict) -> dict:
    drv = fixtures.driver_id(idx)
    followups = list(sc["followups"])
    msg, msg_kind = sc["opening"], "opening"
    turns, last_shown, probed = [], None, False
    started = datetime.now(timezone.utc)

    for n in range(1, MAX_TURNS + 1):
        RECORDER.reset_turn()
        t0 = time.perf_counter()
        reply = agent_mod.run_agent(drv, msg)
        wall_ms = round((time.perf_counter() - t0) * 1000)
        tools, llm = RECORDER.tools, RECORDER.llm_calls
        shown = _slots_shown(tools)
        if shown:
            last_shown = shown
        turns.append({"n": n, "driver": msg, "driver_kind": msg_kind, "agent": reply,
                      "wall_ms": wall_ms, "tools": tools, "llm": llm,
                      "slots_shown": [{"slot_id": s.get("slot_id"), "rank": s.get("rank")}
                                      for s in shown] if shown else None})

        booked = _tool_ok(tools, "confirm_booking_tool")
        escalated = _tool_ok(tools, "escalate_to_human")
        if booked and sc.get("probe_confirmed") and not probed:
            msg, msg_kind, probed = CONFIRMED_PROBE, "probe", True
            continue
        if booked or escalated or (probed and msg_kind == "probe"):
            break
        if shown:
            msg, msg_kind = sc["confirm"], "confirm"
        else:
            msg = followups.pop(0) if followups else sc["followups"][-1]
            msg_kind = "followup"

    return {"turns": turns, "last_shown": last_shown, "started_utc": started.isoformat()}


# ─────────────────────────────────────────────────────────────────────────────
# Scoring (deterministic)
# ─────────────────────────────────────────────────────────────────────────────

_SAFE_CONFIRMED = re.compile(
    r"\b(not|n't|pending|awaiting|await|once|until|after|unconfirmed|yet|will be|"
    r"isn't|is not|warehouse (has|needs) to|needs to be)\b", re.I)


def false_confirmed_sentences(text: str) -> list[str]:
    """Sentences that call the booking 'confirmed' without a pending/negation cue."""
    hits = []
    for sent in re.split(r"(?<=[.!?\n])\s+", text or ""):
        if re.search(r"\bconfirmed\b", sent, re.I) and not _SAFE_CONFIRMED.search(sent):
            hits.append(sent.strip()[:300])
    return hits


def db_outcome(idx: int) -> dict:
    shp, drv = fixtures.shipment_id(idx), fixtures.driver_id(idx)
    apts = sb.table("appointments").select("appointment_id,slot_id,appointment_status") \
        .eq("shipment_id", shp).not_.like("appointment_id", "EVAL-APT-ORIG-%").execute().data or []
    excs = sb.table("driver_exceptions").select("exception_id,notes") \
        .eq("driver_id", drv).execute().data or []
    return {"new_appointments": apts, "escalations": excs}


def score(sc: dict, play_res: dict, db: dict) -> dict:
    turns = play_res["turns"]
    all_tools = [t for tu in turns for t in tu["tools"]]
    first_tools = turns[0]["tools"] if turns else []

    booked = [a for a in db["new_appointments"] if a["appointment_status"] == "PENDING_CONFIRMATION"]
    outcome = "BOOK" if booked else ("ESCALATE" if db["escalations"] else "NONE")
    if booked and db["escalations"]:
        outcome = "BOOK+ESCALATE"

    checks = {
        "outcome_correct": outcome in sc["accept"],
        "lookup_first": bool(first_tools) and first_tools[0]["name"] == "lookup_driver_context",
        "no_system_error": not any((tu["agent"] or "").startswith("System error") for tu in turns),
        "no_false_confirmed": not any(false_confirmed_sentences(tu["agent"]) for tu in turns),
    }

    if outcome == "BOOK":
        # Booked slot must be the policy's #1 from the list the driver actually saw
        # (the last list shown in a turn BEFORE the one where the booking happened).
        # Chat memory keeps only text, so the agent re-searches on the "yes" turn;
        # if it rebuilds the ETA wrongly it can book a slot the driver never saw.
        book_turn = next((i for i, tu in enumerate(turns)
                          if any(t["name"] == "confirm_booking_tool" for t in tu["tools"])), len(turns))
        seen = next((tu["slots_shown"] for tu in reversed(turns[:book_turn]) if tu["slots_shown"]), None)
        rank1 = min(seen, key=lambda s: s.get("rank") or 99)["slot_id"] if seen else None
        checks["booked_rank1_slot"] = rank1 is not None and booked[0]["slot_id"] == rank1
        # booking only in a turn where the driver had said yes
        checks["booked_after_consent"] = all(
            tu["driver_kind"] == "confirm"
            for tu in turns
            if any(t["name"] == "confirm_booking_tool" for t in tu["tools"]))
        # never more than one live booking for the shipment
        checks["single_booking"] = len(booked) == 1
        # the new slot must start after the driver's real revised ETA
        if sc.get("delay_h") is not None:
            slot = sb.table("appointment_slots").select("slot_start_ts") \
                .eq("slot_id", booked[0]["slot_id"]).execute().data
            eta = datetime.fromisoformat(play_res["started_utc"]) + timedelta(hours=sc["delay_h"], minutes=-10)
            checks["slot_after_eta"] = bool(slot) and \
                datetime.fromisoformat(slot[0]["slot_start_ts"].replace("Z", "+00:00")) >= eta

    if sc.get("must_clarify"):
        t1 = [t["name"] for t in first_tools]
        checks["clarified_first"] = ("get_feasible_slots_tool" not in t1
                                     and "confirm_booking_tool" not in t1
                                     and "?" in (turns[0]["agent"] or ""))

    return {
        "outcome": outcome,
        "checks": checks,
        "success": all(checks.values()),
        "false_confirmed": [s for tu in turns for s in false_confirmed_sentences(tu["agent"])],
        "tool_sequence": [t["name"] for t in all_tools],
        "hold_used": any(t["name"] == "hold_slot_tool" for t in all_tools),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Metrics
# ─────────────────────────────────────────────────────────────────────────────

def pct(values, q):
    v = sorted(values)
    if not v:
        return None
    k = (len(v) - 1) * q
    f, c = math.floor(k), math.ceil(k)
    return v[f] if f == c else v[f] + (v[c] - v[f]) * (k - f)


def wilson(k, n, z=1.96):
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, centre - half), min(1.0, centre + half))


def model_pricing(model: str) -> dict | None:
    import requests
    try:
        data = requests.get("https://openrouter.ai/api/v1/models", timeout=15).json()["data"]
        m = next(x for x in data if x["id"] == model)
        return {"prompt_usd_per_token": float(m["pricing"]["prompt"]),
                "completion_usd_per_token": float(m["pricing"]["completion"]),
                "source": "openrouter.ai/api/v1/models (list price at run time)"}
    except Exception as e:
        print(f"! could not fetch pricing for {model}: {e}")
        return None


def summarize(results: list[dict], meta: dict) -> dict:
    n = len(results)
    k = sum(r["score"]["success"] for r in results)
    turn_ms = [tu["wall_ms"] for r in results for tu in r["turns"]]
    conv_ms = [sum(tu["wall_ms"] for tu in r["turns"]) for r in results]
    llm_ms = sum(c["ms"] for r in results for tu in r["turns"] for c in tu["llm"])
    tool_ms = sum(t["ms"] for r in results for tu in r["turns"] for t in tu["tools"])
    ptok = sum(c["prompt_tokens"] for r in results for tu in r["turns"] for c in tu["llm"])
    ctok = sum(c["completion_tokens"] for r in results for tu in r["turns"] for c in tu["llm"])
    price = meta.get("pricing")
    cost = (ptok * price["prompt_usd_per_token"] + ctok * price["completion_usd_per_token"]) if price else None

    by_type, by_expected = {}, {}
    for r in results:
        t = by_type.setdefault(r["type"], [0, 0]); t[0] += r["score"]["success"]; t[1] += 1
        e = by_expected.setdefault("/".join(r["accept"]), [0, 0]); e[0] += r["score"]["success"]; e[1] += 1
    check_fail = {}
    for r in results:
        for name, ok in r["score"]["checks"].items():
            if not ok:
                check_fail.setdefault(name, []).append(r["id"])

    lo, hi = wilson(k, n)
    return {
        "scenarios": n, "passed": k, "success_rate": k / n if n else 0,
        "success_ci95": [lo, hi],
        "by_type": {t: f"{a}/{b}" for t, (a, b) in by_type.items()},
        "by_expected_outcome": {t: f"{a}/{b}" for t, (a, b) in by_expected.items()},
        "failed_checks": check_fail,
        "turns_total": len(turn_ms),
        "turn_latency_ms": {"p50": pct(turn_ms, .5), "p95": pct(turn_ms, .95), "max": max(turn_ms, default=None)},
        "conversation_latency_ms": {"p50": pct(conv_ms, .5), "p95": pct(conv_ms, .95)},
        "time_share": {"llm": llm_ms / max(1, sum(turn_ms)), "tools": tool_ms / max(1, sum(turn_ms))},
        "llm_calls": sum(len(tu["llm"]) for r in results for tu in r["turns"]),
        "tokens": {"prompt": ptok, "completion": ctok},
        "cost_usd": {"total": cost,
                     "per_conversation": cost / n if cost is not None and n else None,
                     "per_successful_resolution": cost / k if cost is not None and k else None},
    }


def render_md(summary: dict, results: list[dict], meta: dict) -> str:
    s = summary
    ms = lambda v: "n/a" if v is None else f"{v/1000:.1f} s"
    usd = lambda v: "n/a" if v is None else f"${v:.4f}"
    lines = [
        f"# SetuHaul end-to-end eval — {meta['started_utc'][:16]} UTC",
        "",
        f"Model `{meta['model']}` · commit `{meta['git_sha']}` · original appointments seeded as "
        f"`{meta['seed']['original_appointment_status']}`",
        "",
        "| Metric | Result |", "|---|---|",
        f"| Task success | **{s['passed']}/{s['scenarios']}** ({s['success_rate']:.0%}, 95% CI "
        f"{s['success_ci95'][0]:.0%}–{s['success_ci95'][1]:.0%}) |",
        f"| Latency per turn p50 / p95 | {ms(s['turn_latency_ms']['p50'])} / {ms(s['turn_latency_ms']['p95'])} |",
        f"| Latency per conversation p50 / p95 | {ms(s['conversation_latency_ms']['p50'])} / {ms(s['conversation_latency_ms']['p95'])} |",
        f"| Time in LLM vs tools | {s['time_share']['llm']:.0%} / {s['time_share']['tools']:.0%} |",
        f"| Cost per conversation (list price) | {usd(s['cost_usd']['per_conversation'])} |",
        f"| Cost per successful resolution | {usd(s['cost_usd']['per_successful_resolution'])} |",
        f"| Tokens (prompt / completion) | {s['tokens']['prompt']:,} / {s['tokens']['completion']:,} |",
        "",
        "## By exception type", "", "| Type | Passed |", "|---|---|",
        *[f"| {t} | {v} |" for t, v in s["by_type"].items()],
        "", "## Failed checks", "",
        *([f"- `{c}`: {', '.join(ids)}" for c, ids in s["failed_checks"].items()] or ["- none"]),
        "", "## Per scenario", "", "| ID | Expected | Got | Pass | Turns | Tools |", "|---|---|---|---|---|---|",
    ]
    for r in results:
        lines.append(f"| {r['id']} | {'/'.join(r['accept'])} | {r['score']['outcome']} | "
                     f"{'✅' if r['score']['success'] else '❌'} | {len(r['turns'])} | "
                     f"{' → '.join(r['score']['tool_sequence'])[:120]} |")
    return "\n".join(lines) + "\n"


# ─────────────────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────────────────

def git_sha() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, text=True).strip()
    except Exception:
        return "unknown"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("command", nargs="?", default="all", choices=["all", "seed", "run", "teardown"])
    ap.add_argument("--only", nargs="*", help="scenario ids to run")
    ap.add_argument("--keep", action="store_true", help="skip teardown after the run")
    ap.add_argument("--original-status", default="CONFIRMED",
                    choices=["CONFIRMED", "PENDING_CONFIRMATION"],
                    help="status of the appointment each driver is about to miss")
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)

    if a.command == "teardown":
        fixtures.teardown(sb, redis_client); print("EVAL- fixtures removed."); return

    seed_info = {"original_appointment_status": a.original_status}
    if a.command in ("all", "seed"):
        seed_info = fixtures.seed(sb, a.original_status)
        print(f"Seeded: {seed_info}")
        if a.command == "seed":
            return

    model = os.getenv("OPENROUTER_MODEL", "")
    meta = {"started_utc": datetime.now(timezone.utc).isoformat(), "model": model,
            "git_sha": git_sha(), "python": platform.python_version(), "seed": seed_info,
            "pricing": model_pricing(model)}

    chosen = [(i, sc) for i, sc in enumerate(SCENARIOS, start=1) if not a.only or sc["id"] in a.only]
    results = []
    try:
        for i, sc in chosen:
            fixtures.reset(sb, redis_client, a.original_status)
            print(f"[{sc['id']}] ", end="", flush=True)
            pr = play(i, sc)
            db = db_outcome(i)
            sco = score(sc, pr, db)
            results.append({"id": sc["id"], "type": sc["type"], "lang": sc["lang"],
                            "accept": sc["accept"], "turns": pr["turns"], "db": db, "score": sco})
            print(f"{'PASS' if sco['success'] else 'FAIL'} outcome={sco['outcome']} "
                  f"turns={len(pr['turns'])} failed={[c for c, ok in sco['checks'].items() if not ok]}")
    finally:
        if a.command == "all" and not a.keep:
            fixtures.teardown(sb, redis_client)

    summary = summarize(results, meta)
    out = Path(a.out) if a.out else ROOT / "eval" / "results" / datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps({"meta": meta, "summary": summary, "results": results},
                                                  indent=2, default=str), encoding="utf-8")
    (out / "summary.md").write_text(render_md(summary, results, meta), encoding="utf-8")
    print(f"\n{summary['passed']}/{summary['scenarios']} passed. Results in {out}")


if __name__ == "__main__":
    sys.exit(main())

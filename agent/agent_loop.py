"""The planning agent: a bounded function-calling loop over the case tools.

Turn structure:
  user(request) -> model(tool calls) -> user(tool results) -> ... -> model(submit_plan)
The model chooses the tools. The loop enforces a turn cap, forces the typed
submit_plan call on the last turn, refuses a plan made without the required evidence,
and feeds hard-constraint violations back for a bounded number of corrections.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from . import config, guardrails, llm
from .agent_tools import REQUIRED_BEFORE_PLANNING, TOOL_DECLARATIONS, CaseTools
from .evidence import baseline_allocation, compute_metrics
from .finalize import build_row, needs_llm_retry, repair_allocations
from .plan_checks import completeness_problems, selection_problems
from .plan_schema import SUBMIT_DECLARATION, SUBMIT_TOOL, normalize_plan
from .rationale import make_consistent, rationale_issues
from .render import render_baseline, render_request

MAX_TURNS = config.AGENT_MAX_TURNS
MAX_CORRECTIONS = 2
MAX_CALLS_PER_TURN = 12


class AgentFailed(RuntimeError):
    """The loop ended without a usable plan (turn cap, unparseable answer)."""


@dataclass
class AgentResult:
    plan: dict[str, Any]
    row: dict[str, Any]
    report: dict[str, Any]
    model: str
    turns: list[dict[str, Any]] = field(default_factory=list)
    stop_reason: str = "final_answer"


def system_prompt() -> str:
    text = (config.PROMPT_DIR / "agent_system.md").read_text(encoding="utf-8")
    return text.replace("{MAX_TURNS}", str(MAX_TURNS))


def _user(text: str) -> dict[str, Any]:
    return {"role": "user", "parts": [{"text": text}]}


def _first_message(pack: dict[str, Any]) -> str:
    return (render_request(pack) + "\n\nRetrieve the evidence you need with the tools (several in one turn), "
            f"then finish by calling {SUBMIT_TOOL} with the plan.")


def _tool_turn(tools: CaseTools, calls: list[dict[str, Any]], note: str = "") -> dict[str, Any]:
    """Execute the model's function calls and package the results as one functionResponse turn."""
    parts: list[dict[str, Any]] = []
    for call in calls[:MAX_CALLS_PER_TURN]:
        response: dict[str, Any] = {"name": call["name"], "response": {"result": tools.call(call["name"], call["args"])}}
        if call.get("id"):
            response["id"] = call["id"]
        parts.append({"functionResponse": response})
    for call in calls[MAX_CALLS_PER_TURN:]:
        parts.append({"functionResponse": {"name": call["name"], "response": {"result": "ERROR: too many tool calls in one turn; not executed."}}})
    if note:
        parts.append({"text": note})
    return {"role": "user", "parts": parts}


def _parse_plan(text: str) -> dict[str, Any]:
    try:
        plan = llm.parse_json(text)
    except (json.JSONDecodeError, ValueError) as exc:
        return {"_parse_error": str(exc)[:200]}
    return plan if isinstance(plan, dict) else {"_parse_error": "the answer is not a JSON object"}


def _drop_unseen_refs(plan: dict[str, Any], seen: set[str]) -> list[str]:
    """Remove evidence refs whose ID the model never received from a tool; return the dropped IDs."""
    refs = [r for r in plan.get("evidence_refs") or [] if isinstance(r, dict)]
    dropped = [str(r.get("source_id")) for r in refs if r.get("source_id") not in seen]
    plan["evidence_refs"] = [r for r in refs if r.get("source_id") in seen]
    return dropped


def _alloc_key(allocations: list[dict[str, Any]]) -> list[tuple[str, str, float]]:
    return sorted((a["ad_variant_id"], a["scope"]["scope_id"], round(float(a["allocation_usd"]), 2)) for a in allocations)


def reference_allocation(pack: dict[str, Any], plan: dict[str, Any], report: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Best-first allocation recomputed under the parameters the model supplied.

    The model's per-ad values, authoritative snapshots and shared caps are
    applied, then code ranks and fills exactly as the rule baseline does. With
    no such parameters this is the rule baseline itself.
    """
    metrics = compute_metrics(pack, report.get("overrides") or {}, report.get("values") or {})
    ranked = baseline_allocation(pack, metrics)
    order = [{"ad_variant_id": a["ad_variant_id"], "scope_id": a["scope"]["scope_id"], "fill_to_cap": True} for a in ranked["allocations"]]
    allocations, _ = repair_allocations(pack, order, plan.get("shared_caps"))
    return allocations, ranked


def _baseline_problem(pack: dict[str, Any], tools: CaseTools, plan: dict[str, Any], row: dict[str, Any], report: dict[str, Any]) -> list[str]:
    """Challenge a plan whose placements differ from the code-ranked reference: once always, again if no reason is given.

    The reference is right whenever the request adds no rule beyond the
    parameters the model already supplied, so a departure gets one forced second
    look with the ranking facts. The model keeps its plan by quoting the rule.
    """
    reference, ranked = reference_allocation(pack, plan, report)
    report["differs_from_baseline"] = _alloc_key(row["allocations_json"]) != _alloc_key(pack["baseline"]["allocations"])
    report["differs_from_reference"] = _alloc_key(row["allocations_json"]) != _alloc_key(reference)
    if not report["differs_from_reference"]:
        return []
    reason = str(plan.get("baseline_deviation") or "").strip()
    has_reason = reason.lower() not in ("", "none", "n/a", "null") and len(reason) >= 25
    if has_reason and tools.baseline_challenged:
        return []
    tools.baseline_challenged = True
    got = "; ".join(f"{a} in {s} ${v}" for a, s, v in _alloc_key(row["allocations_json"])) or "nothing"
    want = "; ".join(f"{a} in {s} ${v}" for a, s, v in _alloc_key(reference)) or "nothing"
    return [f"Second look. After cap checks your plan funds: {got}. Code ranked the fundable placements by the request objective, using the values, "
            f"snapshots and shared caps you supplied, and filled them best-first: {want}.\n{render_baseline(pack, ranked)}\n"
            "Both outcomes are acceptable. If a specific sentence in the request, a signed limit note or a creative condition requires your version "
            "(for example an indivisible block, a minimum outcome count, a worst-case test, a placement condition, a reserved amount), resubmit your "
            "plan unchanged and quote that sentence in baseline_deviation. If your version came only from a wish to spread money, use more ads or "
            "spend the whole budget, or from a ranking slip, resubmit with the code-ranked placements in that order, each with fill_to_cap true."]


def review_plan(pack: dict[str, Any], tools: CaseTools, plan: dict[str, Any]) -> tuple[dict | None, dict | None, list[str]]:
    """Validate a proposed plan. Returns (row, report, problems); problems are worth a correction turn."""
    if plan.get("_parse_error"):
        return None, None, ["Your answer was not a valid JSON object: " + plan["_parse_error"]]
    missing = [t for t in REQUIRED_BEFORE_PLANNING if t not in tools.called]
    if missing:
        return None, None, [f"You answered without retrieving required evidence. Call {', '.join(missing)} first, then answer."]
    unseen = _drop_unseen_refs(plan, tools.seen_ids | {pack["request"]["case_id"], pack["request"]["campaign_id"]})
    row, report = build_row(pack, plan)
    report["unseen_refs_dropped"] = unseen
    problems: list[str] = []
    hard = needs_llm_retry(report, plan)
    if hard:
        problems.append("These allocations break hard constraints and were removed:\n" + hard)
    problems += ["Rationale problem: " + issue for issue in rationale_issues(pack, row)]
    problems += _baseline_problem(pack, tools, plan, row, report)
    problems += completeness_problems(pack, tools.called, row)
    problems += selection_problems(pack, plan, row)
    return row, report, problems


def _turn_record(turn: int, rec: dict[str, Any], forced: bool) -> dict[str, Any]:
    return {"turn": turn, "purpose": "agent_turn", "model": rec["model"], "cache_key": rec["cache_key"],
            "served_from_cache": rec["cached"], "usage": rec["usage"], "forced_final": forced,
            "function_calls": [{"name": c["name"], "args": c["args"]} for c in rec["function_calls"]],
            "text": rec["text"]}


def _finish(pack: dict[str, Any], plan: dict, row: dict, report: dict, model: str, turns: list[dict], reason: str,
            system: str) -> AgentResult:
    repaired = bool(report.get("repairs"))
    report["rationale_appended"] = make_consistent(pack, row, repaired)
    report["output_guard"] = guardrails.check_output(row, system)
    if report["output_guard"]:
        raise AgentFailed("output guardrail: " + "; ".join(report["output_guard"]))
    return AgentResult(plan, row, report, model, turns, reason)


def _submitted(rec: dict[str, Any]) -> dict[str, Any] | None:
    """The submit_plan call in this turn, if any."""
    return next((c for c in rec["function_calls"] if c["name"] == SUBMIT_TOOL), None)


def _proposed_plan(rec: dict[str, Any]) -> dict[str, Any]:
    """Plan from the typed submit_plan call; a JSON text answer is accepted as a backstop."""
    call = _submitted(rec)
    if call is not None:
        return normalize_plan(call["args"]) if isinstance(call["args"], dict) else {"_parse_error": "submit_plan arguments missing"}
    plan = _parse_plan(rec["text"])
    return plan if plan.get("_parse_error") else normalize_plan(plan)


def _rejection(rec: dict[str, Any], problems: list[str]) -> dict[str, Any]:
    """Feed validation problems back: as the submit_plan result when it was a call, else as a user message."""
    text = "REJECTED by the validator.\n" + "\n".join(problems) + f"\nFix this and call {SUBMIT_TOOL} again with the full corrected plan."
    call = _submitted(rec)
    if call is None:
        return _user(text)
    response: dict[str, Any] = {"name": SUBMIT_TOOL, "response": {"result": text}}
    if call.get("id"):
        response["id"] = call["id"]
    return {"role": "user", "parts": [{"functionResponse": response}]}


def run_agent(pack: dict[str, Any], tools: CaseTools, models: list[str]) -> AgentResult:
    """Run the loop for one case. Raises AgentFailed or llm.LLMUnavailable when no plan can be produced."""
    system = system_prompt()
    declarations = TOOL_DECLARATIONS + [SUBMIT_DECLARATION]
    contents: list[dict[str, Any]] = [_user(_first_message(pack))]
    turns: list[dict[str, Any]] = []
    corrections = 0
    best: tuple[dict, dict, dict] | None = None
    chain = list(models)
    for turn in range(1, MAX_TURNS + 1):
        last = turn == MAX_TURNS
        rec = llm.chat(chain, system, contents, declarations, tool_mode="ANY" if last else "AUTO",
                       allowed_tools=[SUBMIT_TOOL], temperature=0.1, max_output_tokens=16000,
                       thinking_budget=config.PLANNER_THINKING_BUDGET, purpose="agent_turn")
        chain = [rec["model"]]  # stay on one model for the rest of the conversation
        turns.append(_turn_record(turn, rec, forced=last))
        contents.append(rec["content"])
        if rec["function_calls"] and _submitted(rec) is None:
            note = f"Tool budget is used up. Your next message must be the {SUBMIT_TOOL} call." if turn == MAX_TURNS - 1 else ""
            contents.append(_tool_turn(tools, rec["function_calls"], note))
            continue
        plan = _proposed_plan(rec)
        turns[-1]["plan_channel"] = "submit_plan" if _submitted(rec) else "text_json"
        row, report, problems = review_plan(pack, tools, plan)
        if row is not None and report is not None:
            best = (plan, row, report)
        if not problems:
            return _finish(pack, plan, row, report, rec["model"], turns, "final_answer", system)  # type: ignore[arg-type]
        turns[-1]["validator_problems"] = problems
        if last or corrections >= MAX_CORRECTIONS:
            break
        corrections += 1
        contents.append(_rejection(rec, problems))
    if best is None:
        raise AgentFailed("no valid plan within the turn cap")
    plan, row, report = best
    return _finish(pack, plan, row, report, chain[0], turns, "accepted_after_repairs", system)

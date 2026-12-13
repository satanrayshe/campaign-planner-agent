"""One request end to end: evidence -> agent loop (tools, plan, corrections) -> validated row -> trace."""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

from . import config, guardrails, llm
from .agent_loop import AgentFailed, AgentResult, run_agent
from .agent_tools import CaseTools
from .evidence import build_evidence
from .fallback import fallback_plan
from .finalize import build_row
from .render import render_evidence
from .tools import Toolbox

PIPELINE_VERSION = "2"
AGENT = "agent"
FALLBACK = "rule_fallback"


def request_hash(request: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(request, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def _models() -> list[str]:
    return [m.strip() for m in config.PLANNER_MODEL.split(",") if m.strip()]


def _try_agent(pack: dict[str, Any], tools: CaseTools) -> tuple[AgentResult | None, str]:
    """Run the agent loop; on failure return (None, reason) so the caller can fall back."""
    try:
        return run_agent(pack, tools, _models()), ""
    except llm.LLMUnavailable as exc:
        return None, f"no model available: {exc}"
    except AgentFailed as exc:
        return None, f"agent loop failed: {exc}"
    except Exception as exc:  # network or API failure after retries: keep the run alive, mark the case
        return None, f"agent call failed: {type(exc).__name__}"


def _creative_calls(tools: CaseTools) -> list[dict[str, Any]]:
    """Vision calls made by inspect_creatives, one per media asset."""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for res in tools.creatives.values():
        ref = res.get("llm")
        if ref and ref["cache_key"] not in seen:
            seen.add(ref["cache_key"])
            out.append(ref)
    return out


def _retrieved(pack: dict[str, Any]) -> dict[str, Any]:
    rows = pack["rows"]
    return {
        "brief_file": pack["brief"].get("brief_file"),
        "scope_ids": [s["scope_id"] for s in pack["scopes"]],
        "eligible_scope_ids": [s["scope_id"] for s in pack["scopes"] if s.get("eligible")],
        "delivery_ids": [r["delivery"]["delivery_id"] for r in rows],
        "outcome_report_ids": [o["report_id"] for r in rows for o in r["outcome_snapshots"] + r["other_reports"]],
        "secondary_report_ids": [s["report_id"] for r in rows for s in r["secondary_snapshots"] + r["other_secondary"]],
        "limit_ids": [lim["limit_id"] for lim in pack["limits"]],
        "limits_in_force": sorted({r["limit_in_force"]["limit_id"] for r in rows if r["limit_in_force"]}),
        "comparison_ids": sorted({a["comparison_id"] for a in pack["ab_rows"]}),
        "segment_ids": [g["segment_report_id"] for g in pack["segments"]],
        "peer_delivery_ids": [d["delivery_id"] for d in pack["peer"]["deliveries"]],
    }


def run_case(request: dict[str, Any], use_llm: bool = True) -> dict[str, Any]:
    """Run the agent for one request and return its trace (which contains the output row)."""
    t0 = time.time()
    toolbox = Toolbox(request)
    pack = build_evidence(request, toolbox)  # cutoff-filtered records; the model sees them only through tools
    tools = CaseTools(pack)
    input_flags = [f.as_dict() for f in guardrails.scan_case_inputs(pack)]
    result, reason = _try_agent(pack, tools) if use_llm else (None, "LLM disabled for this run")
    if result is not None:
        source, plan, row, report = AGENT, result.plan, result.row, result.report
    else:
        source = FALLBACK
        plan = fallback_plan(pack, reason)
        row, report = build_row(pack, plan)
    trace: dict[str, Any] = {
        "case_id": request["case_id"],
        "pipeline_version": PIPELINE_VERSION,
        "request_hash": request_hash(request),
        "request": request,
        "plan_source": source,
        "fallback_reason": reason or None,
        "models": {"planner_chain": config.PLANNER_MODEL, "vision_chain": config.VISION_MODEL,
                   "planner_used": result.model if result else None},
        "agent": {"turns": len(result.turns) if result else 0, "max_turns": config.AGENT_MAX_TURNS,
                  "stop_reason": result.stop_reason if result else "fallback",
                  "tools_called": [c["tool"] for c in tools.calls]},
        "guardrail": {"input_flags": input_flags, "tool_result_flags": tools.guard_events,
                      "output_flags": report.get("output_guard") or []},
        "tool_calls": tools.calls,
        "retrieval_log": toolbox.calls,
        "retrieved": _retrieved(pack),
        "baseline": pack["baseline"],
        "creative_analyses": {ad_id: {"status": res["status"], "media_cache_key": (res.get("llm") or {}).get("cache_key")}
                              for ad_id, res in tools.creatives.items()},
        "llm_calls": _creative_calls(tools) + (result.turns if result else []),
        "plan": plan,
        "finalize": report,
        "output_row": row,
        "elapsed_s": round(time.time() - t0, 2),
    }
    if source != AGENT:
        trace["evidence_text"] = render_evidence(pack, tools.creatives)
    return trace


def trace_path(case_id: str, trace_dir: Path | None = None) -> Path:
    return (trace_dir or config.TRACE_DIR) / f"{case_id}.json"


def save_trace(trace: dict[str, Any], trace_dir: Path | None = None) -> Path:
    p = trace_path(trace["case_id"], trace_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(trace, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")
    tmp.replace(p)
    return p


def load_trace(case_id: str, trace_dir: Path | None = None) -> dict[str, Any] | None:
    p = trace_path(case_id, trace_dir)
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None

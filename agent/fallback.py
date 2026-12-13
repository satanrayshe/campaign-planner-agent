"""Last-resort rule plan, used only when no model can be reached or the agent loop fails.

Rows produced this way are marked ``plan_source: rule_fallback`` in the trace.
"""
from __future__ import annotations

from typing import Any


def fallback_plan(pack: dict[str, Any], reason: str) -> dict[str, Any]:
    """Rule-only plan used when no model is reachable. Clearly marked in the trace."""
    base = pack["baseline"]
    req = pack["request"]
    allocs = [{"ad_variant_id": a["ad_variant_id"], "scope_id": a["scope"]["scope_id"],
               "allocation_usd": a["allocation_usd"], "why": "rule-based baseline"} for a in base["allocations"]]
    failing = [g for g in base["gates"] if not g["qualifies"]]
    if allocs:
        txt = "Fund " + "; ".join(f"{a['ad_variant_id']} in {a['scope_id']} with ${a['allocation_usd']}" for a in allocs) + "."
    else:
        txt = "Hold the budget: no placement has a confirmed qualifying outcome and a confirmed secondary result inside the limit in an eligible scope with spend room."
    if failing:
        txt += " Not funded: " + "; ".join(f"{g['ad_id']} in {g['scope_id']} ({g['reason']})" for g in failing[:4]) + "."
    txt += f" ${base['unallocated_budget_usd']} stays unallocated under the {req['secondary_metric']} {req['secondary_operator']} {req['secondary_limit_pct']}% limit and the placement caps."
    return {"analysis": f"Rule-based fallback ({reason}).", "authoritative_reports": [], "value_per_outcome_by_ad": {},
            "allocations": allocs, "projections": [], "creative_recommendations": [], "comparisons": [],
            "evidence_refs": [], "rationale": txt, "_fallback": reason}

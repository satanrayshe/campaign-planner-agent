"""Completeness checks on a submitted plan: does it answer what the request asked for?

These run in the agent loop next to the hard-constraint checks. Each problem is
sent back to the model once as validator feedback; none of them changes numbers.
"""
from __future__ import annotations

import re
from typing import Any

ASKS_TEST = re.compile(r"\b(propose|specify|design|draft|sketch|recommend|write|plan|price|assess|outline|suggest)\b[^.?!]{0,80}\b(test|tests|experiment|trial|follow-up)\b"
                       r"|\b(A/B|two-arm|controlled|follow-up|next) (\S+ )?(test|experiment)\b|\btestable\b|how would you test|\btest (slot|design|arm)", re.I)
PRICES_TEST = re.compile(r"\$\s?\d[\d,.]*[^.]{0,60}\b(per arm|each arm|per test arm|an arm)\b|\b(per arm|each arm)\b[^.]{0,60}\$\s?\d", re.I)
NEEDS_DATE = re.compile(r"\b(result|readout|answer)s?\b[^.]{0,60}\b(by|before|no later than)\b|\bin time for\b", re.I)


def _proposed(row: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for c in row["comparisons_json"] if c.get("status") == "proposed"]


def _test_problems(pack: dict[str, Any], row: dict[str, Any]) -> list[str]:
    question = pack["request"]["question"]
    proposed = _proposed(row)
    problems: list[str] = []
    if ASKS_TEST.search(question) and not proposed:
        problems.append("The request asks you to propose or specify a test, but `comparisons` has no entry with status 'proposed'. Add it: two arms, "
                        "the single thing varied, what is held fixed, and a decision rule on both metrics.")
    for c in proposed:
        missing = [k for k in ("arms", "varied", "held_fixed", "decision_rule") if not c.get(k)]
        if missing or len(c.get("arms") or []) < 2:
            problems.append(f"The proposed comparison is incomplete (missing or short: {', '.join(missing) or 'arms'}). Give two named arms, one varied "
                            "element, a list of what is held fixed, and a decision_rule that names the primary metric and the secondary limit.")
    if proposed and PRICES_TEST.search(question) and not any("estimated_cost_usd" in c for c in proposed):
        problems.append("The request prices the test per arm but the proposed comparison has no `test_cost` (arms, cost_per_arm_usd, one_time_fees_usd). "
                        "Add it so that code can compare the test cost with the budget left after rollout.")
    if proposed and not row["creative_recommendations_json"] and re.search(r"creative|copy|sentence|headline|video|image|opening|wording|message", question, re.I):
        problems.append("You propose a creative test but `creative_recommendations` is empty. Add the variant to produce: the element, the proposed change, "
                        "and the exact copy line, image detail or timestamp it refers to (call inspect_creatives if you have not looked at the ad).")
    return problems


def _comparison_problems(pack: dict[str, Any], called: set[str], row: dict[str, Any]) -> list[str]:
    completed = sorted({a["comparison_id"] for a in pack["ab_rows"]})
    if not completed:
        return []
    analyzed = {c.get("comparison_id") for c in row["comparisons_json"] if c.get("status") == "analyzed"}
    missing = [c for c in completed if c not in analyzed]
    if not missing:
        return []
    how = "" if "get_ab_tests" in called else " Call get_ab_tests first."
    return [f"A completed comparison exists for this case ({', '.join(missing)}) but the plan does not analyze it.{how} Add an 'analyzed' entry: both arms "
            "on the primary and secondary metric, which arm meets the limit, what the test isolated and what it cannot show, and its effect on the plan."]


SINGLE_CHOICE = re.compile(r"\b(at most one|only one|no more than one|exactly one|a single|choose one)\b[^.?!]{0,80}\b(block|booking|placement|ad|variant|option|delivery|creative)", re.I)
WHY_NOT_FUNDED = re.compile(r"can ?not be funded|can't be funded|(must|should|will) not be funded|is not funded|not fundable|is excluded", re.I)


def selection_problems(pack: dict[str, Any], plan: dict[str, Any], row: dict[str, Any]) -> list[str]:
    """Plans that fund more placements than the request's own wording allows, or fund one their own reason rules out."""
    problems: list[str] = []
    funded = row.get("allocations_json") or []
    limit = SINGLE_CHOICE.search(pack["request"].get("question") or "")
    if limit and len(funded) > 1:
        names = ", ".join(f"{a['ad_variant_id']} ${a['allocation_usd']}" for a in funded)
        problems.append(f"The request says \"{limit.group(0)}\" but your plan funds {len(funded)} placements ({names}). Keep only what that wording allows "
                        "(set allocation_usd for a fixed block, leave the rest unallocated), or state in `baseline_deviation` why the wording permits all of them.")
    funded_ids = {a["ad_variant_id"] for a in funded}
    for a in plan.get("allocations") or []:
        why = str(a.get("why") or "")
        other_ads = {"ad_" + n for n in re.findall(r"\bad[_ ]?(\d+)\b", why, re.I)} - {a.get("ad_variant_id")}
        if a.get("ad_variant_id") in funded_ids and not other_ads and WHY_NOT_FUNDED.search(why):
            problems.append(f"You listed {a['ad_variant_id']} in `allocations`, but its `why` says it is not to be funded. Remove it from `allocations` or correct the reason.")
    return problems


def completeness_problems(pack: dict[str, Any], called: set[str], row: dict[str, Any]) -> list[str]:
    """Things the request asked for that the plan leaves out (empty list when complete)."""
    return _comparison_problems(pack, called, row) + _test_problems(pack, row)

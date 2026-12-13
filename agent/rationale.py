"""Rationale quality checks shared by the agent loop and the evaluator.

A rationale must be specific to its case (name what is funded, with numbers)
and must never contradict the allocation in the same row.
"""
from __future__ import annotations

import re
from typing import Any

MIN_CHARS = 120
HOLD_WORDS = re.compile(r"unallocated|hold|held|no placement|not fund|nothing|withh|no spend|cannot be (funded|backed)|keep the", re.I)
EXCLUDED_WORDS = re.compile(r"\b(excluded?|can ?not be funded|can't be funded|not funded|unfunded|ineligible|not eligible|left out|skipped|disqualified)\b", re.I)
AD_MENTION = re.compile(r"\bad[_ ]?(\d+)\b", re.I)
FUND_ALL_WORDS = re.compile(r"\b(full|entire|whole|all of the) budget (is|was|goes|has been)? ?(allocated|spent|used|committed)", re.I)


def _region_names(pack: dict[str, Any], scope_id: str) -> list[str]:
    for s in pack["scopes"]:
        if s["scope_id"] == scope_id:
            return [str(s[k]) for k in ("region", "country") if s.get(k)]
    return []


def ads_called_excluded(text: str) -> dict[str, list[str]]:
    """Ad ids a text describes as excluded or not funded (the ad named closest before the wording), with the sentences."""
    out: dict[str, list[str]] = {}
    for sentence in re.split(r"(?<=[.!?;])\s+", text or ""):
        mentions = [(m.start(), "ad_" + m.group(1)) for m in AD_MENTION.finditer(sentence)]
        for hit in EXCLUDED_WORDS.finditer(sentence):
            before = [ad for pos, ad in mentions if pos < hit.start()]
            after = [ad for pos, ad in mentions if pos > hit.start()]
            if before or after:
                out.setdefault(before[-1] if before else after[0], []).append(sentence)
    return out


def _excluded_here(sentences: list[str], scope_id: str) -> bool:
    """True when an exclusion sentence is about this scope (it names no other scope)."""
    return any(not (set(re.findall(r"scope_\d+", s)) - {scope_id}) for s in sentences)


def rationale_issues(pack: dict[str, Any], row: dict[str, Any]) -> list[str]:
    """Reasons a rationale is generic or contradicts the row's allocation (empty list when it is fine)."""
    text = row.get("rationale") or ""
    allocations = row.get("allocations_json") or []
    issues: list[str] = []
    if len(text) < MIN_CHARS:
        issues.append(f"rationale is too short to be specific ({len(text)} characters)")
    if not re.search(r"\d", text):
        issues.append("rationale cites no number (metric value, limit or amount)")
    for a in allocations:
        names = [a["ad_variant_id"], a["scope"]["scope_id"]] + _region_names(pack, a["scope"]["scope_id"])
        if not any(n and n.lower() in text.lower() for n in names):
            issues.append(f"rationale does not name the funded placement {a['ad_variant_id']} in {a['scope']['scope_id']}")
    excluded = ads_called_excluded(text)
    scopes_of: dict[str, set[str]] = {}
    for m in row.get("decision_metrics_json") or []:
        scopes_of.setdefault(m.get("ad_variant_id"), set()).add((m.get("scope") or {}).get("scope_id"))
    for a in allocations:
        # An ad placed in several scopes can be funded in one and excluded in another; only a single-scope ad is a contradiction.
        if (a["ad_variant_id"] in excluded and len(scopes_of.get(a["ad_variant_id"], ())) <= 1
                and _excluded_here(excluded[a["ad_variant_id"]], a["scope"]["scope_id"])):
            issues.append(f"rationale says {a['ad_variant_id']} is excluded or not funded but the allocation funds it with ${a['allocation_usd']}")
    if not allocations and not HOLD_WORDS.search(text):
        issues.append("nothing is allocated but the rationale does not say the budget is held")
    if float(row.get("unallocated_budget_usd") or 0) > 0 and FUND_ALL_WORDS.search(text):
        issues.append("rationale says the whole budget is allocated but part of it is unallocated")
    return issues


def allocation_sentence(row: dict[str, Any]) -> str:
    """Deterministic one-line statement of the final allocation, used when repairs changed the plan."""
    allocations = row.get("allocations_json") or []
    if not allocations:
        return f"Final allocation after constraint checks: none; ${row['unallocated_budget_usd']} stays unallocated."
    parts = "; ".join(f"{a['ad_variant_id']} in {a['scope']['scope_id']} ${a['allocation_usd']}" for a in allocations)
    return f"Final allocation after constraint checks: {parts}; ${row['unallocated_budget_usd']} unallocated."


def make_consistent(pack: dict[str, Any], row: dict[str, Any], repaired: bool) -> bool:
    """Append the deterministic allocation sentence when code changed the allocation or the text omits it."""
    if not repaired and not rationale_issues(pack, row):
        return False
    row["rationale"] = (row.get("rationale") or "").rstrip() + " " + allocation_sentence(row)
    return True

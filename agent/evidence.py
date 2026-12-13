"""Deterministic evidence pack.

Runs the tools for one request, joins deliveries to ads, scopes, outcome and
secondary snapshots, applies the ``as_of`` cutoff, recomputes every metric from
the underlying counts, resolves which spend limits are in force, and proposes a
rule-based baseline allocation. The LLM planner reads this pack; the validator
and the evaluator recompute from the same functions.
"""
from __future__ import annotations

import math
from typing import Any

from .tools import Toolbox, _num


def r2(x: float | None) -> float | None:
    if x is None:
        return None
    y = round(float(x), 2)
    return int(y) if y == int(y) else y


def fnum(s: Any) -> float | None:
    try:
        if s is None or str(s).strip() == "":
            return None
        return float(s)
    except ValueError:
        return None


# --- metric arithmetic -----------------------------------------------------

def primary_metric(objective: str, spend: float | None, outcomes: int | None,
                   value_per_outcome: float | None = None, incentive: float | None = None) -> dict:
    """Value of the client's primary metric for one delivery."""
    unit = {"cost_per_outcome": "USD", "net_value": "USD", "max_confirmed_outcomes": "count"}.get(objective, "USD")
    out = {"name": objective, "value": None, "unit": unit}
    if outcomes is None or spend is None:
        return out
    if objective == "cost_per_outcome":
        out["value"] = r2(spend / outcomes) if outcomes > 0 else None
    elif objective == "max_confirmed_outcomes":
        out["value"] = outcomes
    elif objective == "net_value":
        if value_per_outcome is not None:
            out["value"] = r2((value_per_outcome - (incentive or 0.0)) * outcomes - spend)
    return out


def rate_pct(numerator: int | None, denominator: int | None) -> float | None:
    if numerator is None or not denominator:
        return None
    return r2(100.0 * numerator / denominator)


def meets(value: float | None, operator: str, limit: float | None) -> bool | None:
    if value is None or limit is None:
        return None
    if operator == "<=":
        return value <= limit + 1e-9
    if operator == ">=":
        return value >= limit - 1e-9
    if operator == "<":
        return value < limit
    if operator == ">":
        return value > limit
    return None


def exact_rate_meets(numerator: int | None, denominator: int | None, operator: str, limit: float | None) -> bool | None:
    """Limit check on the unrounded rate so a rounded display value cannot flip it."""
    if numerator is None or not denominator or limit is None:
        return None
    return meets(100.0 * numerator / denominator, operator, limit)


def pick_latest(reports: list[dict]) -> dict | None:
    """Default authoritative snapshot: the most recently published one at the cutoff."""
    if not reports:
        return None
    return sorted(reports, key=lambda r: (r["reported_on"], _num(r["report_id"])))[-1]


def limit_in_force(limits: list[dict], as_of: str) -> dict | None:
    """The ad limit that applies today: latest effective date not after the cutoff."""
    live = [l for l in limits if l["effective_on"] <= as_of and l["reported_on"] <= as_of]
    if not live:
        return None
    return sorted(live, key=lambda l: (l["effective_on"], l["reported_on"], _num(l["limit_id"])))[-1]


# --- evidence pack -----------------------------------------------------------

def build_evidence(request: dict, tb: Toolbox | None = None) -> dict:
    tb = tb or Toolbox(request)
    as_of = request["as_of"]
    objective = request["objective"]
    success_event = request["success_event"]
    sec_metric = request["secondary_metric"]
    sec_op = request["secondary_operator"]
    sec_limit = fnum(request["secondary_limit_pct"])
    budget = fnum(request["budget_usd"]) or 0.0
    value = fnum(request.get("outcome_value_usd"))
    incentive = fnum(request.get("incentive_cost_usd"))

    brief = tb.get_brief()
    scopes = tb.get_scopes()
    scope_by_id = {s["scope_id"]: s for s in scopes}
    ads = tb.get_ads()
    ad_by_id = {a["ad_id"]: a for a in ads}
    deliveries = tb.get_deliveries(list(scope_by_id))
    dids = [d["delivery_id"] for d in deliveries]
    outcomes = tb.get_outcome_reports(dids)
    secondaries = tb.get_secondary_reports(dids)
    limits = tb.get_ad_limits(list(scope_by_id))
    ab_rows = tb.get_ab_tests(dids)
    segments = tb.get_video_segments(dids)
    peer_ads = [a["ad_id"] for a in ads if a["ad_source"] == "peer"]
    peer_deliveries = tb.get_peer_deliveries(peer_ads)
    peer_dids = [d["delivery_id"] for d in peer_deliveries if d["delivery_id"] not in dids]
    peer_outcomes = tb.get_outcome_reports(peer_dids) if peer_dids else []
    peer_secondaries = tb.get_secondary_reports(peer_dids) if peer_dids else []

    rows = []
    for d in deliveries:
        ad = ad_by_id.get(d["ad_id"], {})
        sc = scope_by_id[d["scope_id"]]
        o_all = [o for o in outcomes if o["delivery_id"] == d["delivery_id"]]
        o_success = [o for o in o_all if o["event"] == success_event and o["stage"] == "outcome"]
        s_all = [s for s in secondaries if s["delivery_id"] == d["delivery_id"]]
        s_req = [s for s in s_all if s["metric"] == sec_metric]
        lim_all = [l for l in limits if l["scope_id"] == d["scope_id"] and l["ad_id"] == d["ad_id"]]
        rows.append({
            "delivery": d,
            "ad": ad,
            "scope": sc,
            "outcome_snapshots": sorted(o_success, key=lambda r: (r["reported_on"], _num(r["report_id"]))),
            "other_reports": sorted([o for o in o_all if o not in o_success], key=lambda r: _num(r["report_id"])),
            "secondary_snapshots": sorted(s_req, key=lambda r: (r["reported_on"], _num(r["report_id"]))),
            "other_secondary": [s for s in s_all if s["metric"] != sec_metric],
            "limits": lim_all,
            "limit_in_force": limit_in_force(lim_all, as_of),
            "segments": [g for g in segments if g["delivery_id"] == d["delivery_id"]],
        })

    pack = {
        "request": request,
        "budget": budget,
        "brief": brief,
        "scopes": scopes,
        "ads": ads,
        "rows": rows,
        "limits": limits,
        "ab_rows": ab_rows,
        "segments": segments,
        "peer": {"deliveries": [d for d in peer_deliveries if d["delivery_id"] not in dids],
                 "outcomes": peer_outcomes, "secondaries": peer_secondaries},
        "value_per_outcome": value,
        "incentive": incentive,
        "tool_calls": tb.calls,
    }
    pack["metrics"] = compute_metrics(pack)
    pack["baseline"] = baseline_allocation(pack, pack["metrics"])
    return pack


def compute_metrics(pack: dict, overrides: dict | None = None, values: dict | None = None) -> list[dict]:
    """One decision-metric record per delivery.

    ``overrides`` maps delivery_id -> {"outcome_report_id", "secondary_report_id"}
    when the planner judges that a snapshot other than the latest is authoritative.
    ``values`` maps ad_id -> value per outcome when the request states per-ad terms.
    """
    req = pack["request"]
    overrides = overrides or {}
    values = values or {}
    sec_limit = fnum(req["secondary_limit_pct"])
    out = []
    for row in pack["rows"]:
        d = row["delivery"]
        ov = overrides.get(d["delivery_id"], {})
        o = pick_latest(row["outcome_snapshots"])
        if ov.get("outcome_report_id"):
            cand = [x for x in row["outcome_snapshots"] if x["report_id"] == ov["outcome_report_id"]]
            o = cand[0] if cand else o
        s = pick_latest(row["secondary_snapshots"])
        if ov.get("secondary_report_id"):
            cand = [x for x in row["secondary_snapshots"] if x["report_id"] == ov["secondary_report_id"]]
            s = cand[0] if cand else s

        count = o["count"] if o else None
        vpo = values.get(d["ad_id"], pack["value_per_outcome"])
        prim = primary_metric(req["objective"], d["spend_usd"], count, vpo, pack["incentive"])
        if o is None:
            prim["status"] = "unavailable"
        elif count is None:
            prim["status"] = "pending"
        elif prim["value"] is None:
            prim["status"] = "unavailable"
        else:
            prim["status"] = "confirmed"

        sec = {"name": req["secondary_metric"], "value": None, "unit": "percent", "status": "unavailable",
               "numerator": None, "denominator": None,
               "operator": req["secondary_operator"], "limit": r2(sec_limit), "meets_limit": None}
        if s is not None:
            sec["numerator"], sec["denominator"] = s["numerator"], s["denominator"]
            if s["numerator"] is None:
                sec["status"] = "pending"
            elif not s["denominator"]:
                sec["status"] = "unavailable"
            else:
                sec["value"] = rate_pct(s["numerator"], s["denominator"])
                sec["status"] = "confirmed"
                sec["meets_limit"] = exact_rate_meets(s["numerator"], s["denominator"], req["secondary_operator"], sec_limit)

        out.append({
            "ad_variant_id": d["ad_id"],
            "scope": {"scope_id": d["scope_id"]},
            "delivery_id": d["delivery_id"],
            "spend_usd": r2(d["spend_usd"]),
            "qualifying_outcomes": count,
            "primary": prim,
            "secondary": sec,
            "_outcome_report_id": o["report_id"] if o else None,
            "_outcome_settles_on": o.get("settles_on") if o else None,
            "_secondary_report_id": s["report_id"] if s else None,
            "_secondary_settles_on": s.get("settles_on") if s else None,
            "_value_per_outcome": vpo,
        })
    return out


def _rank_key(objective: str, m: dict) -> float:
    """Higher is better."""
    v = m["primary"]["value"]
    if objective == "cost_per_outcome":
        return -v
    if objective == "net_value":
        return v / m["spend_usd"] if m["spend_usd"] else v
    return v


def qualifies(pack: dict, m: dict) -> tuple[bool, str]:
    """Rule-based funding gate for one delivery's ad and scope."""
    sc = next(s for s in pack["scopes"] if s["scope_id"] == m["scope"]["scope_id"])
    ad = next((a for a in pack["ads"] if a["ad_id"] == m["ad_variant_id"]), None)
    if not sc.get("eligible"):
        return False, "scope not eligible"
    if ad is None or ad.get("ad_source") != "campaign":
        return False, "not a client campaign ad"
    if m["primary"]["status"] != "confirmed":
        return False, f"primary {m['primary']['status']}"
    if m["secondary"]["status"] != "confirmed":
        return False, f"secondary {m['secondary']['status']}"
    if m["secondary"]["meets_limit"] is not True:
        return False, "secondary limit missed"
    if pack["request"]["objective"] == "net_value" and m["primary"]["value"] <= 0:
        return False, "net value not positive"
    return True, "qualifies"


def baseline_allocation(pack: dict, metrics: list[dict]) -> dict:
    """Greedy rule: fund qualifying placements best-first inside every cap."""
    objective = pack["request"]["objective"]
    budget_left = pack["budget"]
    scope_left = {s["scope_id"]: (s["max_spend_usd"] if s["max_spend_usd"] is not None else math.inf)
                  for s in pack["scopes"]}
    row_by_delivery = {r["delivery"]["delivery_id"]: r for r in pack["rows"]}
    cands, gates = [], []
    for m in metrics:
        ok, why = qualifies(pack, m)
        gates.append({"delivery_id": m["delivery_id"], "ad_id": m["ad_variant_id"],
                      "scope_id": m["scope"]["scope_id"], "qualifies": ok, "reason": why})
        if ok:
            cands.append(m)
    # one candidate per (ad, scope): keep the best-ranked delivery
    cands.sort(key=lambda m: (-_rank_key(objective, m), _num(m["delivery_id"])))
    seen, allocations = set(), []
    for m in cands:
        key = (m["ad_variant_id"], m["scope"]["scope_id"])
        if key in seen:
            continue
        seen.add(key)
        lim = row_by_delivery[m["delivery_id"]]["limit_in_force"]
        ad_cap = lim["max_spend_usd"] if lim and lim["max_spend_usd"] is not None else math.inf
        amount = min(budget_left, scope_left[key[1]], ad_cap)
        if amount <= 0 or math.isinf(amount):
            continue
        amount = r2(amount)
        allocations.append({"ad_variant_id": key[0], "scope": {"scope_id": key[1]}, "allocation_usd": amount,
                            "limit_id": lim["limit_id"] if lim else None})
        budget_left -= amount
        scope_left[key[1]] -= amount
    return {"allocations": allocations, "unallocated_budget_usd": r2(budget_left), "gates": gates}

"""Turn the planner's JSON into a contract-valid output row.

Everything numeric is recomputed here from retrieved records: decision metrics,
unallocated budget, projections, A/B arm results, test cost and test timing.
Hard constraints (eligibility, client ads only, scope caps, ad limits in force,
request budget) are enforced by repair, and every repair is recorded.
"""
from __future__ import annotations

import json
import math
import re
from datetime import date, timedelta

from .evidence import compute_metrics, fnum, primary_metric, r2, rate_pct, exact_rate_meets
from .tools import _num


def _clean(s, limit: int = 1200) -> str:
    if s is None:
        return ""
    t = re.sub(r"\s+", " ", str(s)).strip()
    return t[:limit]


def _strlist(x, limit: int = 12) -> list[str]:
    if x is None:
        return []
    if isinstance(x, str):
        x = [x]
    return [_clean(i, 300) for i in list(x)[:limit] if _clean(i, 300)]


def known_ids(pack: dict) -> set[str]:
    req = pack["request"]
    ids = {req["case_id"], req["campaign_id"]}
    ids |= {s["scope_id"] for s in pack["scopes"]}
    ids |= {a["ad_id"] for a in pack["ads"]}
    for row in pack["rows"]:
        ids.add(row["delivery"]["delivery_id"])
        ids |= {o["report_id"] for o in row["outcome_snapshots"] + row["other_reports"]}
        ids |= {s["report_id"] for s in row["secondary_snapshots"] + row["other_secondary"]}
        ids |= {l["limit_id"] for l in row["limits"]}
        ids |= {g["segment_report_id"] for g in row["segments"]}
    ids |= {l["limit_id"] for l in pack["limits"]}
    ids |= {a["comparison_id"] for a in pack["ab_rows"]}
    for d in pack["peer"]["deliveries"]:
        ids.add(d["delivery_id"])
        ids.add(d["scope_id"])
    ids |= {o["report_id"] for o in pack["peer"]["outcomes"]}
    ids |= {s["report_id"] for s in pack["peer"]["secondaries"]}
    return ids


def repair_allocations(pack: dict, raw_allocs, shared_caps=None) -> tuple[list[dict], list[dict]]:
    """Enforce eligibility, client ads, caps and budget. Returns (allocations, repairs).

    ``shared_caps`` are caps the request states in words for a group of ads
    (the planner extracts ad IDs and amount; the clamp is applied here).
    """
    repairs: list[dict] = []
    groups = []
    for g in shared_caps or []:
        if isinstance(g, dict) and fnum(g.get("cap_usd")) is not None and g.get("ad_ids"):
            groups.append({"ads": set(g["ad_ids"]), "left": fnum(g["cap_usd"]), "cap": fnum(g["cap_usd"])})
    scopes = {s["scope_id"]: s for s in pack["scopes"]}
    ads = {a["ad_id"]: a for a in pack["ads"]}
    limit_for: dict[tuple[str, str], dict] = {}
    for row in pack["rows"]:
        if row["limit_in_force"]:
            limit_for[(row["delivery"]["ad_id"], row["delivery"]["scope_id"])] = row["limit_in_force"]
    # limits for ad/scope pairs that have no delivery in the case
    from .evidence import limit_in_force
    pairs = {(l["ad_id"], l["scope_id"]) for l in pack["limits"]}
    for pair in pairs:
        if pair not in limit_for:
            lim = limit_in_force([l for l in pack["limits"] if (l["ad_id"], l["scope_id"]) == pair], pack["request"]["as_of"])
            if lim:
                limit_for[pair] = lim

    budget_left = pack["budget"]
    scope_left = {sid: (s["max_spend_usd"] if s["max_spend_usd"] is not None else math.inf) for sid, s in scopes.items()}
    pair_used: dict[tuple[str, str], float] = {}
    out: list[dict] = []
    for a in (raw_allocs or []):
        if not isinstance(a, dict):
            continue
        ad_id = a.get("ad_variant_id") or a.get("ad_id")
        sid = a.get("scope_id") or (a.get("scope") or {}).get("scope_id")
        amt = fnum(a.get("allocation_usd"))
        fill = amt is None or bool(a.get("fill_to_cap"))  # no amount given: code gives the placement all its room
        if fill:
            amt = math.inf
        tag = {"ad_variant_id": ad_id, "scope_id": sid, "requested_usd": None if fill else amt}
        if ad_id not in ads:
            repairs.append({**tag, "action": "dropped", "reason": "ad is not in this campaign's catalog"}); continue
        if ads[ad_id]["ad_source"] != "campaign":
            repairs.append({**tag, "action": "dropped", "reason": "peer ads cannot be funded"}); continue
        if sid not in scopes:
            repairs.append({**tag, "action": "dropped", "reason": "scope does not belong to this case"}); continue
        if not scopes[sid].get("eligible"):
            repairs.append({**tag, "action": "dropped", "reason": "scope is not eligible"}); continue
        if amt is None or amt <= 0:
            repairs.append({**tag, "action": "dropped", "reason": "non-positive amount"}); continue
        lim = limit_for.get((ad_id, sid))
        ad_cap = lim["max_spend_usd"] if lim and lim["max_spend_usd"] is not None else math.inf
        ad_room = ad_cap - pair_used.get((ad_id, sid), 0.0)
        group_room = min([g["left"] for g in groups if ad_id in g["ads"]] or [math.inf])
        room = min(budget_left, scope_left[sid], ad_room, group_room)
        final = min(amt, room)
        if final < amt - 1e-9 and not (fill and final > 0):
            which = ("request budget" if room == budget_left else "scope cap" if room == scope_left[sid]
                     else "shared cap stated in the request" if room == group_room else f"ad limit {lim['limit_id']}")
            reason = f"exceeds {which}" if not fill else f"no spend room left ({which})"
            repairs.append({**tag, "action": "clamped" if final > 0 else "dropped", "to_usd": r2(max(final, 0)), "reason": reason})
        if final <= 0:
            continue
        final = r2(final)
        budget_left -= final
        scope_left[sid] -= final
        for g in groups:
            if ad_id in g["ads"]:
                g["left"] -= final
        pair_used[(ad_id, sid)] = pair_used.get((ad_id, sid), 0.0) + final
        merged = next((o for o in out if o["ad_variant_id"] == ad_id and o["scope"]["scope_id"] == sid), None)
        if merged:
            merged["allocation_usd"] = r2(merged["allocation_usd"] + final)
        else:
            out.append({"ad_variant_id": ad_id, "scope": {"scope_id": sid}, "allocation_usd": final})
    return out, repairs


def _public_metric(m: dict) -> dict:
    out = {k: v for k, v in m.items() if not k.startswith("_")}
    return out


def _arm_results(pack: dict, metrics_by_delivery: dict, cid: str) -> list[dict]:
    req = pack["request"]
    arms: dict[str, list[str]] = {}
    for a in pack["ab_rows"]:
        if a["comparison_id"] == cid:
            arms.setdefault(a["arm_id"], []).append(a["delivery_id"])
    out = []
    for arm_id in sorted(arms):
        dels = arms[arm_id]
        ms = [metrics_by_delivery[d] for d in dels if d in metrics_by_delivery]
        entry: dict = {"arm_id": arm_id, "delivery_ids": dels}
        if len(ms) == 1:
            m = ms[0]
            entry.update({"ad_variant_id": m["ad_variant_id"], "scope_id": m["scope"]["scope_id"],
                          "spend_usd": m["spend_usd"], "qualifying_outcomes": m["qualifying_outcomes"],
                          "primary_value": m["primary"]["value"], "primary_status": m["primary"]["status"],
                          "secondary_value": m["secondary"]["value"], "secondary_numerator": m["secondary"]["numerator"],
                          "secondary_denominator": m["secondary"]["denominator"], "secondary_status": m["secondary"]["status"],
                          "meets_limit": m["secondary"]["meets_limit"]})
        elif ms:
            entry["per_delivery"] = [{"delivery_id": m["delivery_id"], "ad_variant_id": m["ad_variant_id"],
                                      "scope_id": m["scope"]["scope_id"], "spend_usd": m["spend_usd"],
                                      "qualifying_outcomes": m["qualifying_outcomes"], "primary_value": m["primary"]["value"],
                                      "secondary_value": m["secondary"]["value"], "meets_limit": m["secondary"]["meets_limit"]}
                                     for m in ms]
            if all(m["primary"]["status"] == "confirmed" for m in ms):
                spend = sum(m["spend_usd"] for m in ms)
                outc = sum(m["qualifying_outcomes"] for m in ms)
                vpo = ms[0]["_value_per_outcome"]
                pm = primary_metric(req["objective"], spend, outc, vpo, pack["incentive"])
                pooled = {"spend_usd": r2(spend), "qualifying_outcomes": outc, "primary_value": pm["value"],
                          "same_scope": len({m["scope"]["scope_id"] for m in ms}) == 1}
                if all(m["secondary"]["status"] == "confirmed" for m in ms):
                    n = sum(m["secondary"]["numerator"] for m in ms)
                    dn = sum(m["secondary"]["denominator"] for m in ms)
                    pooled.update({"secondary_value": rate_pct(n, dn), "secondary_numerator": n, "secondary_denominator": dn,
                                   "meets_limit": exact_rate_meets(n, dn, req["secondary_operator"], fnum(req["secondary_limit_pct"]))})
                entry["pooled_if_supported"] = pooled
        else:
            entry["note"] = "arm delivery is outside this case's visible records"
        out.append(entry)
    return out


def _parse_date(s) -> date | None:
    try:
        return date.fromisoformat(str(s)[:10])
    except (ValueError, TypeError):
        return None


def build_row(pack: dict, plan: dict) -> tuple[dict, dict]:
    """Return (output_row, finalize_report)."""
    req = pack["request"]
    ids = known_ids(pack)
    report: dict = {"repairs": [], "dropped_refs": [], "notes": []}

    # --- authoritative snapshots and per-ad values -------------------------
    overrides = {}
    for o in plan.get("authoritative_reports") or []:
        if isinstance(o, dict) and o.get("delivery_id"):
            overrides[o["delivery_id"]] = {"outcome_report_id": o.get("outcome_report_id"),
                                           "secondary_report_id": o.get("secondary_report_id")}
    values = {}
    for k, v in (plan.get("value_per_outcome_by_ad") or {}).items():
        if fnum(v) is not None and k in ids:
            values[k] = fnum(v)
    metrics = compute_metrics(pack, overrides, values)
    by_delivery = {m["delivery_id"]: m for m in metrics}

    # --- allocations ---------------------------------------------------------
    allocations, repairs = repair_allocations(pack, plan.get("allocations"), plan.get("shared_caps"))
    report["repairs"] = repairs
    # soft check: funded placement should have confirmed, limit-meeting evidence
    for a in allocations:
        ev = [m for m in metrics if m["ad_variant_id"] == a["ad_variant_id"] and m["scope"]["scope_id"] == a["scope"]["scope_id"]]
        if not ev:
            report["notes"].append(f"{a['ad_variant_id']} in {a['scope']['scope_id']} funded without its own delivery evidence in that scope")
        elif not any(m["primary"]["status"] == "confirmed" and m["secondary"]["meets_limit"] is True for m in ev):
            report["notes"].append(f"{a['ad_variant_id']} in {a['scope']['scope_id']} funded although no delivery there has a confirmed primary and a met secondary limit")
    unallocated = r2(pack["budget"] - sum(a["allocation_usd"] for a in allocations))

    # --- decision metrics ----------------------------------------------------
    eligible_scopes = {s["scope_id"] for s in pack["scopes"] if s.get("eligible")}
    ab_deliveries = {a["delivery_id"] for a in pack["ab_rows"]}
    cited = json.dumps(plan.get("evidence_refs") or []) + json.dumps(plan.get("comparisons") or [])
    keep = []
    for m in metrics:
        if (m["scope"]["scope_id"] in eligible_scopes or m["delivery_id"] in ab_deliveries
                or m["delivery_id"] in cited or (m["_outcome_report_id"] or "~") in cited):
            keep.append(m)
    proj = {}
    for p in plan.get("projections") or []:
        if isinstance(p, dict) and p.get("delivery_id") in by_delivery and fnum(p.get("planned_spend_usd")):
            proj[p["delivery_id"]] = fnum(p["planned_spend_usd"])
    bounds = {}
    for sb in plan.get("scenario_bounds") or []:
        if isinstance(sb, dict) and sb.get("delivery_id") in by_delivery:
            kn, un, dn = fnum(sb.get("known_numerator")), fnum(sb.get("unresolved_count")), fnum(sb.get("denominator"))
            if kn is not None and un is not None and dn:
                bounds[sb["delivery_id"]] = (int(kn), int(un), int(dn))
    sec_limit = fnum(req["secondary_limit_pct"])
    decision_metrics = []
    for m in keep:
        pm = _public_metric(m)
        if m["delivery_id"] in bounds and m["secondary"]["status"] != "confirmed":
            kn, un, dn = bounds[m["delivery_id"]]
            op = req["secondary_operator"]
            # for an upper limit the unresolved items are worst when they all count against it
            lo, hi = rate_pct(kn, dn), rate_pct(kn + un, dn)
            worst, best = (hi, lo) if op.startswith("<") else (lo, hi)
            worst_ok = exact_rate_meets(kn + un if op.startswith("<") else kn, dn, op, sec_limit)
            best_ok = exact_rate_meets(kn if op.startswith("<") else kn + un, dn, op, sec_limit)
            sec = dict(pm["secondary"])
            sec.update({"status": "partial_window", "value": lo, "numerator": kn, "denominator": dn,
                        "unresolved_count": un, "best_case_value": best, "worst_case_value": worst,
                        "worst_case_meets_limit": worst_ok,
                        "meets_limit": True if worst_ok else (False if best_ok is False else None)})
            if op.startswith("<") and sec_limit is not None:
                sec["additional_tolerated"] = max(math.floor(sec_limit * dn / 100.0 + 1e-9) - kn, 0)
            pm["secondary"] = sec
        if m["delivery_id"] in proj and m["qualifying_outcomes"] and m["spend_usd"]:
            planned = proj[m["delivery_id"]]
            n = math.floor(planned / m["spend_usd"] * m["qualifying_outcomes"] + 1e-9)
            fc = {"planned_spend_usd": r2(planned), "projected_outcomes": n, "status": "projected",
                  "method": "floor(planned spend / historical spend x historical qualifying outcomes)"}
            if req["objective"] == "net_value" and m["_value_per_outcome"] is not None:
                fc["projected_net_value_usd"] = r2((m["_value_per_outcome"] - (pack["incentive"] or 0.0)) * n - planned)
            pm["forecast"] = fc
        decision_metrics.append(pm)

    # --- creative recommendations ---------------------------------------------
    creative = []
    campaign_ads = {a["ad_id"] for a in pack["ads"]}
    for c in plan.get("creative_recommendations") or []:
        if not isinstance(c, dict) or not _clean(c.get("proposed_change")):
            continue
        ad_id = c.get("ad_variant_id")
        if ad_id not in campaign_ads:
            ad_id = None
        item = {"ad_variant_id": ad_id, "element": _clean(c.get("element"), 200) or "creative",
                "proposed_change": _clean(c.get("proposed_change"), 700)}
        if _clean(c.get("reference")):
            item["reference"] = _clean(c.get("reference"), 400)
        if _clean(c.get("reason")):
            item["reason"] = _clean(c.get("reason"), 500)
        sid = c.get("source_id")
        if sid in ids:
            item["source_id"] = sid
        elif sid:
            report["dropped_refs"].append(f"creative source_id {sid}")
        creative.append(item)

    # --- comparisons -----------------------------------------------------------
    comparisons = []
    ab_ids = {a["comparison_id"] for a in pack["ab_rows"]}
    for c in plan.get("comparisons") or []:
        if not isinstance(c, dict):
            continue
        status = c.get("status")
        if status == "analyzed":
            cid = c.get("comparison_id")
            if cid not in ab_ids:
                report["dropped_refs"].append(f"analyzed comparison {cid} is not a retrieved test")
                continue
            arm_ids = sorted({a["arm_id"] for a in pack["ab_rows"] if a["comparison_id"] == cid})
            comparisons.append({"status": "analyzed", "comparison_id": cid, "arms": arm_ids,
                                "varied": _strlist(c.get("varied")), "held_fixed": _strlist(c.get("held_fixed")),
                                "finding": _clean(c.get("finding"), 1200),
                                "arm_results": _arm_results(pack, by_delivery, cid)})
        elif status == "proposed":
            item = {"status": "proposed", "comparison_id": None, "arms": _strlist(c.get("arms"), 4),
                    "varied": _strlist(c.get("varied")), "held_fixed": _strlist(c.get("held_fixed")),
                    "decision_rule": _clean(c.get("decision_rule"), 700)}
            tc = c.get("test_cost")
            if isinstance(tc, dict) and fnum(tc.get("cost_per_arm_usd")) is not None:
                n_arms = int(fnum(tc.get("arms")) or max(len(item["arms"]), 2))
                per_arm = fnum(tc.get("cost_per_arm_usd"))
                fees = fnum(tc.get("one_time_fees_usd")) or 0.0
                est = r2(n_arms * per_arm + fees)
                item.update({"cost_per_arm_usd": r2(per_arm), "one_time_fees_usd": r2(fees),
                             "estimated_cost_usd": est, "available_for_test_usd": unallocated,
                             "fits_budget": bool(est <= unallocated + 1e-9)})
            tt = c.get("test_timing")
            if isinstance(tt, dict):
                start, need = _parse_date(tt.get("start_date")), _parse_date(tt.get("result_needed_by"))
                dd, rd = fnum(tt.get("delivery_days")), fnum(tt.get("review_days"))
                if start and need and dd is not None and rd is not None:
                    result = start + timedelta(days=int(math.ceil(dd)) + int(math.ceil(rd)))
                    item.update({"test_start_date": start.isoformat(), "delivery_days": int(math.ceil(dd)),
                                 "review_days": int(math.ceil(rd)), "expected_result_date": result.isoformat(),
                                 "result_needed_by": need.isoformat(), "fits_deadline": bool(result <= need)})
            if _clean(c.get("sample_note")):
                item["sample_note"] = _clean(c.get("sample_note"), 400)
            comparisons.append(item)

    # --- evidence refs -----------------------------------------------------------
    refs: list[dict] = []
    seen: set[str] = set()

    def add(sid: str, detail: str) -> None:
        if sid and sid in ids and sid not in seen and _clean(detail):
            seen.add(sid)
            refs.append({"source_id": sid, "detail": _clean(detail, 400)})

    lim_txt = f"{req['secondary_metric']} {req['secondary_operator']} {req['secondary_limit_pct']}%"
    add(req["case_id"], f"Budget ${r2(pack['budget'])}, objective {req['objective']} on {req['success_event']}, limit {lim_txt}, evidence cutoff {req['as_of']}.")
    for e in plan.get("evidence_refs") or []:
        if isinstance(e, dict):
            if e.get("source_id") in ids:
                add(e["source_id"], e.get("detail"))
            elif e.get("source_id"):
                report["dropped_refs"].append(f"evidence source_id {e.get('source_id')}")
    scopes = {s["scope_id"]: s for s in pack["scopes"]}
    rows = {r["delivery"]["delivery_id"]: r for r in pack["rows"]}
    funded = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in allocations}
    for a in allocations:
        s = scopes[a["scope"]["scope_id"]]
        cap = f"scope cap ${r2(s['max_spend_usd'])}" if s["max_spend_usd"] is not None else "no scope cap stated"
        add(s["scope_id"], f"Eligible placement in {s.get('region')}, {cap}.")
    for m in sorted(decision_metrics, key=lambda m: ((m["ad_variant_id"], m["scope"]["scope_id"]) not in funded, _num(m["delivery_id"]))):
        full = by_delivery[m["delivery_id"]]
        region = scopes[m["scope"]["scope_id"]].get("region")
        if full["_outcome_report_id"]:
            if m["primary"]["status"] == "pending":
                add(full["_outcome_report_id"], f"{m['ad_variant_id']} in {region}: qualifying outcome count still open, settles {full['_outcome_settles_on']}.")
            else:
                add(full["_outcome_report_id"], f"{m['ad_variant_id']} in {region}: {m['qualifying_outcomes']} qualifying outcomes on ${m['spend_usd']} spend.")
        if full["_secondary_report_id"]:
            sec = m["secondary"]
            if sec["status"] == "confirmed":
                add(full["_secondary_report_id"], f"{m['ad_variant_id']} in {region}: {sec['name']} {sec['numerator']} of {sec['denominator']} = {sec['value']}%, meets limit: {str(sec['meets_limit']).lower()}.")
            else:
                add(full["_secondary_report_id"], f"{m['ad_variant_id']} in {region}: {sec['name']} is {sec['status']}" + (f", settles {full['_secondary_settles_on']}." if full["_secondary_settles_on"] else "."))
        lim = rows[m["delivery_id"]]["limit_in_force"]
        if lim and (m["ad_variant_id"], m["scope"]["scope_id"]) in funded | {(l["ad_id"], l["scope_id"]) for l in pack["limits"] if l["max_spend_usd"] == 0}:
            add(lim["limit_id"], f"Limit in force for {lim['ad_id']} in {lim['scope_id']}: ${r2(lim['max_spend_usd'])} (effective {lim['effective_on']}).")
    for c in comparisons:
        if c["status"] == "analyzed":
            add(c["comparison_id"], "Completed comparison: " + "; ".join(c["varied"])[:300])
    for a in allocations:
        for m in decision_metrics:
            if m["ad_variant_id"] == a["ad_variant_id"] and m["scope"]["scope_id"] == a["scope"]["scope_id"]:
                d = rows[m["delivery_id"]]["delivery"]
                add(d["delivery_id"], f"{d['ad_id']} ran in {scopes[d['scope_id']].get('region')} on {d['delivery_date']}: ${r2(d['spend_usd'])} spent, {d['impressions']} impressions, {d['clicks']} clicks.")

    rationale = _clean(plan.get("rationale"), 1500)
    if not rationale:
        rationale = "No narrative returned by the planner; see allocations and decision metrics."
        report["notes"].append("empty rationale")

    row = {
        "case_id": req["case_id"],
        "allocations_json": allocations,
        "unallocated_budget_usd": unallocated,
        "decision_metrics_json": decision_metrics,
        "creative_recommendations_json": creative,
        "comparisons_json": comparisons,
        "evidence_refs_json": refs,
        "rationale": rationale,
    }
    report["overrides"] = overrides
    report["values"] = values
    return row, report


def needs_llm_retry(report: dict, plan: dict) -> str:
    """Describe semantic constraint breaks worth one planner retry ('' when none)."""
    if plan.get("_parse_error"):
        return "The answer was not valid JSON: " + plan["_parse_error"]
    bad = [r for r in report["repairs"] if r["action"] == "dropped" and r["reason"] in
           ("scope is not eligible", "peer ads cannot be funded", "scope does not belong to this case",
            "ad is not in this campaign's catalog")]
    if bad:
        return "\n".join(f"- allocation {b['ad_variant_id']} in {b['scope_id']}: {b['reason']}" for b in bad)
    return ""

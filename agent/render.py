"""Text views of the evidence pack. Each function renders one section that a tool returns.

All numbers shown here were computed by ``evidence.py`` from records visible at
the request's ``as_of`` date. The model never sees a record that the cutoff excludes.
"""
from __future__ import annotations

import json
import math
import re
from typing import Any

from .creative import compact_analysis
from .evidence import r2, rate_pct
from .tools import _num

Pack = dict[str, Any]


def md_to_text(md: str, limit: int = 1800) -> str:
    text = re.sub(r"[*`#]", "", md)
    return re.sub(r"\n{2,}", "\n", text).strip()[:limit]


def _pct(a: float | None, b: float | None) -> str:
    return f"{100.0 * a / b:.2f}%" if a is not None and b else "n/a"


def scope_line(s: dict) -> str:
    if s.get("eligible") is None:
        elig = "PEER SCOPE (not a client placement)"
    elif s["eligible"]:
        cap = f"scope cap ${r2(s['max_spend_usd'])}" if s["max_spend_usd"] is not None else "no scope cap stated"
        elig = f"ELIGIBLE, {cap}"
    else:
        elig = "NOT ELIGIBLE"
    bits = [s.get("country"), s.get("region"), f"audience: {s.get('audience')}", s.get("platform"), s.get("channel"),
            s.get("device"), s.get("os"), f"lang {s.get('language')}" if s.get("language") else None,
            f"age {s.get('age_band')}" if s.get("age_band") else None]
    return f"{s['scope_id']} [{elig}] " + " | ".join(str(b) for b in bits if b)


def render_request(pack: Pack) -> str:
    req = pack["request"]
    return "\n".join([
        f"REQUEST {req['case_id']} | {req['campaign_id']} | as_of {req['as_of']} | decision_deadline {req['decision_deadline']} | budget ${r2(pack['budget'])}",
        f"objective: {req['objective']} | qualifying outcome event: {req['success_event']}",
        f"value per qualifying outcome: {req.get('outcome_value_usd') or 'not given in request fields'} | incentive cost per outcome: {req.get('incentive_cost_usd') or 'none'}",
        f"secondary metric: {req['secondary_metric']} must be {req['secondary_operator']} {req['secondary_limit_pct']}%",
        f"QUESTION: {req['question']}",
    ])


def render_brief(pack: Pack) -> str:
    b = pack["brief"]
    return f"BRIEF ({b.get('brief_file')}, source id {pack['request']['campaign_id']}):\n" + md_to_text(b.get("text", ""))


def render_scopes(pack: Pack) -> str:
    return "SCOPES for this case\n" + "\n".join("  " + scope_line(s) for s in pack["scopes"])


def _outcome_lines(row: dict, m: dict, req: dict) -> list[str]:
    out: list[str] = []
    for o in row["other_reports"]:
        cnt = o["count"] if o["count"] is not None else f"pending, settles {o.get('settles_on')}"
        df = f" [definition: {o['measurement_definition']}]" if o.get("measurement_definition") else ""
        out.append(f"    {o['stage']} event {o['event']} = {cnt} ({o['report_id']}, reported {o['reported_on']}){df}")
    if not row["outcome_snapshots"]:
        out.append(f"    qualifying outcome {req['success_event']}: NO REPORT at as_of")
    for o in row["outcome_snapshots"]:
        cnt = o["count"] if o["count"] is not None else f"OPEN (no count yet, settles {o.get('settles_on')})"
        df = f" [definition: {o['measurement_definition']}]" if o.get("measurement_definition") else ""
        star = " <- default (latest)" if o["report_id"] == m["_outcome_report_id"] and len(row["outcome_snapshots"]) > 1 else ""
        out.append(f"    qualifying outcome snapshot {o['report_id']} reported {o['reported_on']}: {cnt}{df}{star}")
    p = m["primary"]
    extra = f" (value per outcome used: {m['_value_per_outcome']})" if req["objective"] == "net_value" else ""
    out.append(f"    PRIMARY {p['name']} = {p['value']} {p['unit']} [{p['status']}]{extra}")
    return out


def _secondary_lines(row: dict, m: dict, req: dict) -> list[str]:
    out: list[str] = []
    if not row["secondary_snapshots"]:
        out.append(f"    secondary {req['secondary_metric']}: NO REPORT at as_of")
    for s in row["secondary_snapshots"]:
        if s["numerator"] is None:
            val = f"OPEN (numerator not published, denominator {s['denominator']}, settles {s.get('settles_on')})"
        else:
            val = f"{s['numerator']}/{s['denominator']} = {rate_pct(s['numerator'], s['denominator'])}%"
        out.append(f"    secondary snapshot {s['report_id']} reported {s['reported_on']} (window {s['window_days']}d): {val}")
    s2 = m["secondary"]
    out.append(f"    SECONDARY {s2['name']} = {s2['value']} [{s2['status']}], limit {s2['operator']} {s2['limit']} -> meets_limit {json.dumps(s2['meets_limit'])}")
    for s in row["other_secondary"]:
        val = f"{s['numerator']}/{s['denominator']} = {rate_pct(s['numerator'], s['denominator'])}%" if s["numerator"] is not None else "open"
        out.append(f"    other metric (not the requested limit) {s['metric']}: {val} ({s['report_id']}, reported {s['reported_on']})")
    return out


def project_outcomes(spend: float, outcomes: int, planned: float) -> int:
    """Whole qualifying outcomes expected from ``planned`` dollars at the historical rate, rounded down."""
    return math.floor(planned / spend * outcomes + 1e-9)


def _projection_line(pack: Pack, row: dict, m: dict) -> str | None:
    d, sc = row["delivery"], row["scope"]
    if not (m["qualifying_outcomes"] and d["spend_usd"]):
        return None
    spends = {pack["budget"]}
    if sc.get("max_spend_usd") is not None:
        spends.add(sc["max_spend_usd"])
    spends |= {lim["max_spend_usd"] for lim in row["limits"] if lim["max_spend_usd"]}
    proj = ", ".join(f"${r2(x)} -> {project_outcomes(d['spend_usd'], m['qualifying_outcomes'], x)}" for x in sorted(spends) if x > 0)
    return f"    projection helper, floor(planned spend / historical spend x historical outcomes): {proj}"


def _delivery_block(pack: Pack, row: dict, m: dict, with_projection: bool) -> list[str]:
    req = pack["request"]
    d, sc, ad = row["delivery"], row["scope"], row["ad"]
    elig = "eligible scope" if sc.get("eligible") else "NOT ELIGIBLE scope"
    vs = f", video_starts {d['video_starts']}" if d.get("video_starts") is not None else ""
    out = [f"- {d['delivery_id']}: {d['ad_id']} ({ad.get('ad_source', 'unknown')} ad) in {d['scope_id']} ({elig}, {sc.get('region')}) on {d['delivery_date']}: "
           f"spend ${r2(d['spend_usd'])}, impressions {d['impressions']}, clicks {d['clicks']} (CTR {_pct(d['clicks'], d['impressions'])}), interactions {d.get('interactions')}{vs}"]
    out += _outcome_lines(row, m, req) + _secondary_lines(row, m, req)
    line = _projection_line(pack, row, m) if with_projection else None
    return out + ([line] if line else [])


def render_deliveries(pack: Pack, scope_ids: list[str] | None = None) -> str:
    """Per-delivery results with the primary and secondary metric recomputed by code."""
    req = pack["request"]
    metrics = {m["delivery_id"]: m for m in pack["metrics"]}
    want_projection = bool(re.search(r"project|forecast|estimate|round(ed|ing)? (the |it )?down|how many", req["question"], re.I))
    lines = ["DELIVERIES visible at as_of (metrics recomputed by code from the cited reports)"]
    for row in pack["rows"]:
        if scope_ids and row["delivery"]["scope_id"] not in scope_ids:
            continue
        lines += _delivery_block(pack, row, metrics[row["delivery"]["delivery_id"]], want_projection)
    if len(lines) == 1:
        lines.append("  (no delivery visible at as_of for these scopes)")
    return "\n".join(lines)


def _limit_state(row: dict, lim: dict, as_of: str) -> str:
    if row["limit_in_force"] is lim:
        return "IN FORCE"
    return "not in force (effective after as_of)" if lim["effective_on"] > as_of else "not in force (superseded by a later limit)"


def render_limits(pack: Pack) -> str:
    """Ad-specific spend limits with the one in force at as_of marked, plus their signed notes."""
    as_of = pack["request"]["as_of"]
    lines = ["AD SPEND LIMITS published by as_of (scope caps are in the scope list)"]
    for row in pack["rows"]:
        d = row["delivery"]
        for lim in sorted(row["limits"], key=lambda x: (x["effective_on"], _num(x["limit_id"]))):
            cap = f", remaining_capacity {lim['remaining_capacity']}" if lim.get("remaining_capacity") is not None else ""
            lines.append(f"- {lim['limit_id']} for {d['ad_id']} in {d['scope_id']} [{_limit_state(row, lim, as_of)}]: max_spend ${r2(lim['max_spend_usd'])}{cap}, "
                         f"effective {lim['effective_on']}, reported {lim['reported_on']}. Note: {lim['reason']}")
    if len(lines) == 1:
        lines.append("  (no ad-specific limit is published for this case; only scope caps and the request budget apply)")
    return "\n".join(lines)


def render_segments(pack: Pack, delivery_ids: list[str] | None = None) -> str:
    lines = ["VIDEO SEGMENT METRICS (windows measured from the start of the original video)"]
    for row in pack["rows"]:
        d = row["delivery"]
        if delivery_ids and d["delivery_id"] not in delivery_ids:
            continue
        for g in row["segments"]:
            per100 = f"{100.0 * (g['cta_clicks'] or 0) / g['playbacks_at_start']:.2f}" if g["playbacks_at_start"] else "n/a"
            lines.append(f"- {g['segment_report_id']} ({d['delivery_id']}, {d['ad_id']} in {d['scope_id']}) {g['segment_start_ms'] / 1000:g}s-{g['segment_end_ms'] / 1000:g}s: "
                         f"playbacks {g['playbacks_at_start']} -> {g['playbacks_at_end']}, cta_clicks {g['cta_clicks']} ({per100} per 100 playbacks at window start), reported {g['reported_on']}")
    if len(lines) == 1:
        lines.append("  (no video segment metrics for these deliveries)")
    return "\n".join(lines)


def case_ad_ids(pack: Pack) -> list[str]:
    """Ads that can bear on the case: delivered ads plus the campaign's peer ads."""
    used = {row["delivery"]["ad_id"] for row in pack["rows"]} | {d["ad_id"] for d in pack["peer"]["deliveries"]}
    return [a["ad_id"] for a in pack["ads"] if a["ad_id"] in used or a["ad_source"] == "peer"]


def render_ad(ad: dict, creative: dict | None) -> list[str]:
    copy = (ad.get("ad_copy") or "").replace("\n", " // ")
    media = (ad.get("media_path") or "none (text only)").replace("\n", ", ")
    out = [f"- {ad['ad_id']} [{ad['ad_source']}, brand {ad['brand']}] CTA: {ad.get('cta') or 'none'} | copy: '{copy}' | media: {media}"]
    if creative and creative.get("analysis"):
        out += ["    " + line for line in compact_analysis(creative["analysis"]).splitlines()]
    elif creative and ad.get("media_path"):
        out.append(f"    (creative analysis unavailable: {creative.get('status')})")
    return out


def render_ads(pack: Pack, creatives: dict[str, dict], ad_ids: list[str] | None = None) -> str:
    wanted = ad_ids or case_ad_ids(pack)
    lines = ["ADS (copy and CTA as catalogued; the indented analysis is what the vision model saw in the image or video)"]
    for ad in pack["ads"]:
        if ad["ad_id"] in wanted:
            lines += render_ad(ad, creatives.get(ad["ad_id"]))
    other = [a["ad_id"] for a in pack["ads"] if a["ad_id"] not in wanted and a["ad_source"] != "peer"]
    if other:
        lines.append(f"  (other campaign ads not shown: {', '.join(other)})")
    return "\n".join(lines)


def _arm_result(m: dict | None) -> str:
    if not m:
        return " RESULT: delivery not visible in this case's scopes at as_of"
    return (f" RESULT: {m['ad_variant_id']} in {m['scope']['scope_id']}, spend ${m['spend_usd']}, outcomes {m['qualifying_outcomes']}, "
            f"primary {m['primary']['value']} [{m['primary']['status']}], secondary {m['secondary']['value']} [{m['secondary']['status']}] "
            f"meets_limit {json.dumps(m['secondary']['meets_limit'])}")


def render_comparisons(pack: Pack) -> str:
    if not pack["ab_rows"]:
        return "COMPLETED COMPARISONS: none reported by as_of for this case."
    metrics = {m["delivery_id"]: m for m in pack["metrics"]}
    by_c: dict[str, list[dict]] = {}
    for a in pack["ab_rows"]:
        by_c.setdefault(a["comparison_id"], []).append(a)
    lines = ["COMPLETED COMPARISONS reported by as_of"]
    for cid, arms in by_c.items():
        lines.append(f"- {cid} (reported {arms[0]['reported_on']})")
        for a in arms:
            lines += [f"    {a['arm_id']} / {a['delivery_id']}:{_arm_result(metrics.get(a['delivery_id']))}",
                      f"      assignment: {a['assignment_method']}", f"      changed: {a['changed_element']}",
                      f"      held fixed: {a['held_fixed']}"]
    return "\n".join(lines)


def render_peers(pack: Pack) -> str:
    peer = pack["peer"]
    if not peer["deliveries"]:
        return "PEER DELIVERIES: none for this campaign."
    lines = ["PEER DELIVERIES (other brands; context only, never fundable)"]
    for d in peer["deliveries"][:6]:
        sc = d.get("scope") or {}
        lines.append(f"- {d['delivery_id']}: {d['ad_id']} on {d['delivery_date']} in {scope_line(sc) if sc else d['scope_id']}: "
                     f"spend ${r2(d['spend_usd'])}, impressions {d['impressions']}, clicks {d['clicks']}, interactions {d.get('interactions')}")
        for o in peer["outcomes"]:
            if o["delivery_id"] == d["delivery_id"]:
                df = f" [definition: {o['measurement_definition']}]" if o.get("measurement_definition") else ""
                lines.append(f"    {o['stage']} event {o['event']} = {o['count']} ({o['report_id']}, reported {o['reported_on']}){df}")
        for s in peer["secondaries"]:
            if s["delivery_id"] == d["delivery_id"]:
                lines.append(f"    metric {s['metric']}: {s['numerator']}/{s['denominator']} (window {s['window_days']}d, {s['report_id']}, reported {s['reported_on']})")
    return "\n".join(lines)


def render_baseline(pack: Pack, base: dict | None = None) -> str:
    """The default-rule allocation; ``base`` overrides the pack's baseline (used for the re-ranked reference)."""
    base = base or pack["baseline"]
    lines = ["RULE-BASED BASELINE (default rules only; it cannot read special instructions, limit notes or creatives)"]
    if any("primary unavailable" in g["reason"] for g in base["gates"]) and pack["request"]["objective"] == "net_value":
        lines.append("  NOTE: the request fields give no value per outcome, so the baseline could not compute net value. If the request text or a "
                     "signed limit note states a value or contribution per qualifying outcome for each ad, pass it in value_per_outcome_by_ad; "
                     "code then computes net value and re-ranks. In that situation this baseline is not the answer.")
    for g in base["gates"]:
        lines.append(f"  {g['delivery_id']} {g['ad_id']} in {g['scope_id']}: {'FUNDABLE' if g['qualifies'] else 'not fundable'} ({g['reason']})")
    for a in base["allocations"]:
        lines.append(f"  baseline allocation: {a['ad_variant_id']} in {a['scope']['scope_id']} ${a['allocation_usd']}")
    if not base["allocations"]:
        lines.append("  baseline allocation: none")
    lines.append(f"  baseline unallocated: ${base['unallocated_budget_usd']}")
    return "\n".join(lines)


def render_evidence(pack: Pack, creatives: dict[str, dict]) -> str:
    """Whole pack as one text (used in traces of rule-fallback cases and by the evaluator's judge)."""
    parts = [render_request(pack), render_brief(pack), render_scopes(pack), render_deliveries(pack), render_limits(pack),
             render_segments(pack), render_ads(pack, creatives), render_comparisons(pack), render_peers(pack), render_baseline(pack)]
    return "\n\n".join(parts)

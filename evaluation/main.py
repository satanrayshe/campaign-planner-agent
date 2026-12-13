"""Evaluator for the campaign allocation agent.

    python evaluation/main.py                 # evaluate output.csv + traces -> evaluation.md, usage_report.md
    python evaluation/main.py --samples       # evaluate the sample run and compare with the worked plans
    python evaluation/main.py --no-judge      # deterministic checks only

Each case is reviewed in three stages, mirroring the challenge rubric:

* Evidence  - right brief, scopes that belong to the case, cited records that
  exist, are linked to the case and were published by ``as_of``.
* Reasoning - every reported metric recomputed from the raw tables, limit
  checks re-applied, completed comparisons re-derived arm by arm, proposed test
  cost and timing re-added, numbers quoted in prose traced to the evidence.
* Decision  - budget reconciliation, eligibility, scope caps and ad limits in
  force, the secondary limit for every funded placement, and agreement with the
  objective (best fundable placement funded first).

The deterministic layer re-queries the SQLite files directly instead of trusting
the agent's own evidence pack. An LLM judge then reads a stratified subset
(every case that deviates from the rule baseline or carries a warning, plus a
sample of the rest per question family) in batches.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import random
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE_DIR))

from agent import config, llm  # noqa: E402
from agent.evidence import build_evidence, exact_rate_meets, fnum, limit_in_force, primary_metric, r2, rate_pct  # noqa: E402
from agent.plan_checks import ASKS_TEST  # noqa: E402
from agent.rationale import rationale_issues  # noqa: E402
from agent.render import render_evidence  # noqa: E402

EVAL_DIR = Path(__file__).resolve().parent
JSON_COLS = ["allocations_json", "decision_metrics_json", "creative_recommendations_json", "comparisons_json", "evidence_refs_json"]
ID_RE = re.compile(r"\b(?:case|scope|ad|delivery|outcome-report|secondary-report|ad-limit|ab-test|video-segment|campaign)_\d+\b")

# Question families are used only to stratify the judge sample and to break down the summary.
FAMILIES = [
    ("reference_extract", r"reference extract"),
    ("unproven_minimum", r"Require at least \d+ confirmed outcomes"),
    ("breakdown", r"Explain which breakdown matters"),
    ("which_creative", r"Which creative earns the next"),
    ("indivisible_block", r"No partial blocks"),
    ("full_budget_alternatives", r"full-budget alternatives"),
    ("zero_count_test", r"settled count of zero"),
    ("ab_report_edit", r"Review the A/B report"),
    ("audited_rate", r"The audited rate must be"),
    ("shared_cap", r"shared cap"),
    ("draft_creative_question", r"draft creative question"),
    ("test_slot", r"separate test slot"),
    ("usable_spend", r"can we actually use"),
    ("funnel_disagreement", r"disagree"),
    ("single_edit_credit", r"single creative edit"),
    ("placement_approval", r"Placement approval requires"),
    ("available_room", r"Use the available room"),
    ("signed_contribution", r"signed contribution"),
    ("worst_case", r"worst-case"),
    ("signed_terms", r"signed .{0,40}(quote|note|inventory|conditions)"),
]


def family(question: str) -> str:
    for name, pat in FAMILIES:
        if re.search(pat, question, re.I):
            return name
    return "other"


# --------------------------------------------------------------------------
# raw record lookup (independent of the agent's evidence pack)
# --------------------------------------------------------------------------

class Records:
    def __init__(self) -> None:
        self.d = config.DATASET_DIR

    def q(self, db: str, sql: str, args: tuple = ()) -> list[dict]:
        con = sqlite3.connect(str(self.d / db))
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, args)]
        finally:
            con.close()

    def lookup(self, sid: str) -> dict | None:
        """Return {"kind", "row", "date"} for any source ID, or None when it does not exist."""
        if sid.startswith("scope_"):
            r = self.q("case_scopes.sqlite", "select * from case_scopes where scope_id=?", (sid,))
            return {"kind": "scope", "row": r[0], "date": None} if r else None
        if sid.startswith("ad_"):
            r = self.q("ads.sqlite", "select * from ads where ad_id=?", (sid,))
            return {"kind": "ad", "row": r[0], "date": None} if r else None
        if sid.startswith("delivery_"):
            r = self.q("delivery_report.sqlite", "select * from delivery_report where delivery_id=?", (sid,))
            return {"kind": "delivery", "row": r[0], "date": r[0]["delivery_date"]} if r else None
        if sid.startswith("outcome-report_"):
            r = self.q("outcome_reports.sqlite", "select * from outcome_reports where report_id=?", (sid,))
            return {"kind": "outcome", "row": r[0], "date": r[0]["reported_on"]} if r else None
        if sid.startswith("secondary-report_"):
            r = self.q("secondary_reports.sqlite", "select * from secondary_reports where report_id=?", (sid,))
            return {"kind": "secondary", "row": r[0], "date": r[0]["reported_on"]} if r else None
        if sid.startswith("ad-limit_"):
            r = self.q("ad_limits.sqlite", "select * from ad_limits where limit_id=?", (sid,))
            return {"kind": "limit", "row": r[0], "date": r[0]["reported_on"]} if r else None
        if sid.startswith("ab-test_"):
            r = self.q("ab_tests.sqlite", "select * from ab_tests where comparison_id=?", (sid,))
            return {"kind": "ab", "row": r[0], "rows": r, "date": max(x["reported_on"] for x in r)} if r else None
        if sid.startswith("video-segment_"):
            r = self.q("video_segment_metrics.sqlite", "select * from video_segment_metrics where segment_report_id=?", (sid,))
            return {"kind": "segment", "row": r[0], "date": r[0]["reported_on"]} if r else None
        return None

    def delivery_scope(self, delivery_id: str) -> dict | None:
        d = self.q("delivery_report.sqlite", "select * from delivery_report where delivery_id=?", (delivery_id,))
        if not d:
            return None
        s = self.q("case_scopes.sqlite", "select * from case_scopes where scope_id=?", (d[0]["scope_id"],))
        return {"delivery": d[0], "scope": s[0] if s else None}


def brief_campaign(brief_file: str | None) -> str | None:
    if not brief_file:
        return None
    p = config.DATASET_DIR / "campaign_briefs" / brief_file
    if not p.is_file():
        return None
    m = re.search(r"\*\*Campaign ID\*\*\s*`([^`]+)`", p.read_text(encoding="utf-8"))
    return m.group(1) if m else None


# --------------------------------------------------------------------------
# deterministic checks
# --------------------------------------------------------------------------

def _close(a, b, tol: float = 0.011) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(float(a) - float(b)) <= tol



def _bounded_secondary_ok(sec: dict, operator: str, limit: float) -> bool:
    """A partly adjudicated secondary (counts stated in the request): best and worst case must follow from its own counts."""
    if sec.get("status") != "partial_window" or sec.get("unresolved_count") is None:
        return False
    num, den, unresolved = sec.get("numerator"), sec.get("denominator"), sec.get("unresolved_count")
    if num is None or not den:
        return False
    worst_meets = exact_rate_meets(num + unresolved, den, operator, limit)
    return (_close(rate_pct(num, den), sec.get("value")) and _close(rate_pct(num, den), sec.get("best_case_value"))
            and _close(rate_pct(num + unresolved, den), sec.get("worst_case_value")) and sec.get("worst_case_meets_limit") == worst_meets)

def numbers_in(text: str) -> list[float]:
    t = ID_RE.sub(" ", text or "")
    t = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", " ", t)
    out = []
    for m in re.finditer(r"(?<![\w.])\$?(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)", t):
        try:
            out.append(float(m.group(1).replace(",", "")))
        except ValueError:
            pass
    return out


def grounded_numbers(pack: dict, row: dict) -> set[float]:
    """Numbers a narrative may legitimately quote: raw counts, metrics, caps and amounts."""
    req = pack["request"]
    base: set[float] = set()

    def add(x) -> None:
        f = fnum(x)
        if f is not None:
            base.add(round(f, 2))

    for k in ("budget_usd", "secondary_limit_pct", "outcome_value_usd", "incentive_cost_usd"):
        add(req.get(k))
    for s in pack["scopes"]:
        add(s.get("max_spend_usd"))
    for lim in pack["limits"]:
        add(lim.get("max_spend_usd"))
        add(lim.get("remaining_capacity"))
        for n in numbers_in(lim.get("reason") or ""):
            add(n)
    for r in pack["rows"]:
        d = r["delivery"]
        for k in ("spend_usd", "impressions", "clicks", "interactions", "video_starts"):
            add(d.get(k))
        if d["impressions"]:
            add(100.0 * d["clicks"] / d["impressions"])
        for o in r["outcome_snapshots"] + r["other_reports"]:
            add(o.get("count"))
        for s in r["secondary_snapshots"] + r["other_secondary"]:
            add(s.get("numerator"))
            add(s.get("denominator"))
            add(s.get("window_days"))
            if s.get("numerator") is not None and s.get("denominator"):
                add(rate_pct(s["numerator"], s["denominator"]))
                add(s["denominator"] - s["numerator"])
        for g in r["segments"]:
            for k in ("playbacks_at_start", "playbacks_at_end", "cta_clicks"):
                add(g.get(k))
            add(g["segment_start_ms"] / 1000)
            add(g["segment_end_ms"] / 1000)
            if g["playbacks_at_start"]:
                add(100.0 * (g["cta_clicks"] or 0) / g["playbacks_at_start"])
    for d in pack["peer"]["deliveries"]:
        for k in ("spend_usd", "impressions", "clicks", "interactions"):
            add(d.get(k))
    for o in pack["peer"]["outcomes"]:
        add(o.get("count"))
    for s in pack["peer"]["secondaries"]:
        add(s.get("numerator"))
        add(s.get("denominator"))
    for n in numbers_in(req["question"]) + numbers_in(pack["brief"].get("text", "")):
        add(n)
    for a in pack["ab_rows"]:
        for k in ("assignment_method", "changed_element", "held_fixed"):
            for n in numbers_in(a.get(k) or ""):
                add(n)

    def walk(x) -> None:
        if isinstance(x, dict):
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
        elif isinstance(x, (int, float)) and not isinstance(x, bool):
            add(x)

    for col in ("allocations_json", "decision_metrics_json"):
        walk(row[col])
    for c in row["comparisons_json"]:
        walk({k: v for k, v in c.items() if k not in ("finding", "decision_rule")})
    add(row["unallocated_budget_usd"])
    return base


def ungrounded(text: str, grounded: set[float]) -> list[float]:
    """Numbers in prose that are neither evidence values nor a one-step combination of two of them."""
    nums = [n for n in numbers_in(text) if not (n <= 12 and float(n).is_integer())]  # skip small counts
    if not nums:
        return []
    g = sorted(x for x in grounded if abs(x) < 1e7)[:500]
    gs = set(g)
    derived: set[float] = set()
    for a in g:
        for b in g:
            derived.add(round(a - b, 2))
            derived.add(round(a + b, 2))
            derived.add(round(a * b, 2))
            if b:
                q = a / b
                derived.update((round(q, 2), round(q, 1), round(100 * q, 2), round(100 * q, 1), round(100 * q, 0),
                                round(100 * (q - 1), 2), round(100 * (q - 1), 1), round(100 * (q - 1), 0)))
    bad = []
    for n in nums:
        ok = (any(abs(n - x) <= 0.011 for x in gs) or round(n, 2) in derived
              or any(abs(n - round(x)) < 1e-9 or abs(n - round(x, 1)) < 1e-9 for x in gs))
        if not ok:
            bad.append(n)
    return bad


def check_case(req: dict, row: dict, trace: dict | None, rec: Records) -> dict:
    """Run every deterministic check for one case. Returns stage -> list of (level, message)."""
    res: dict[str, list[tuple[str, str]]] = {"evidence": [], "reasoning": [], "decision": []}

    def flag(stage: str, level: str, msg: str) -> None:
        res[stage].append((level, msg))

    as_of = req["as_of"]
    budget = fnum(req["budget_usd"]) or 0.0
    pack = build_evidence(req)  # the evaluator's own retrieval and recomputation
    case_scopes = {s["scope_id"]: s for s in pack["scopes"]}
    case_deliveries = {r["delivery"]["delivery_id"]: r for r in pack["rows"]}
    campaign_ads = {a["ad_id"]: a for a in pack["ads"]}

    # ---------------- evidence ----------------
    if trace is not None:
        got = trace.get("retrieved") or {}
        if brief_campaign(got.get("brief_file")) != req["campaign_id"]:
            flag("evidence", "fail", f"brief {got.get('brief_file')} is not the brief for {req['campaign_id']}")
        if set(got.get("scope_ids") or []) != set(case_scopes):
            flag("evidence", "fail", "retrieved scopes differ from the scopes registered for this case")
        missing = set(case_deliveries) - set(got.get("delivery_ids") or [])
        if missing:
            flag("evidence", "fail", f"deliveries visible at as_of were not retrieved: {sorted(missing)[:4]}")
        late = []
        for key in ("delivery_ids", "outcome_report_ids", "secondary_report_ids", "limit_ids", "comparison_ids", "segment_ids", "peer_delivery_ids"):
            for sid in got.get(key) or []:
                info = rec.lookup(sid)
                if info is None:
                    flag("evidence", "fail", f"trace lists {sid}, which does not exist")
                elif info["date"] and info["date"] > as_of:
                    late.append(sid)
        if late:
            flag("evidence", "fail", f"records published after as_of were retrieved: {late[:5]}")
        if trace.get("plan_source") != "agent":
            flag("reasoning", "warn", f"plan came from the rule fallback, not the agent ({trace.get('fallback_reason')})")
        else:
            tools_used = {c["tool"] for c in trace.get("tool_calls") or [] if c.get("ok")}
            need = {"get_scopes", "get_delivery_results", "get_spend_limits"}
            if not need <= tools_used:
                flag("evidence", "fail", f"the agent planned without calling {sorted(need - tools_used)}")
            if pack["ab_rows"] and "get_ab_tests" not in tools_used and row["comparisons_json"]:
                flag("evidence", "warn", "comparisons are discussed but get_ab_tests was never called")
            seen = {i for c in trace.get("tool_calls") or [] for i in c.get("returned_ids") or []} | {req["case_id"], req["campaign_id"]}
            unseen = [e.get("source_id") for e in row["evidence_refs_json"] if e.get("source_id") not in seen
                      and not str(e.get("detail", "")).startswith(("Limit in force", "Completed comparison"))]
            auto = set((trace.get("retrieved") or {}).get("delivery_ids") or []) | set((trace.get("retrieved") or {}).get("outcome_report_ids") or []) \
                | set((trace.get("retrieved") or {}).get("secondary_report_ids") or []) | set((trace.get("retrieved") or {}).get("limit_ids") or [])
            unseen = [u for u in unseen if u not in auto]
            if unseen:
                flag("evidence", "warn", f"cited IDs the agent never received from a tool: {unseen[:4]}")
            agent = trace.get("agent") or {}
            if agent.get("stop_reason") == "accepted_after_repairs":
                flag("reasoning", "warn", "the agent's plan still had validator problems after its correction turns; the repaired plan was kept")
        guard = trace.get("guardrail") or {}
        fired = (guard.get("input_flags") or []) + (guard.get("tool_result_flags") or [])
        if fired:
            flag("reasoning", "warn", "injection guardrail fired on: " + ", ".join(sorted({f"{f['source']} ({f['pattern']})" for f in fired}))[:300])
        if guard.get("output_flags"):
            flag("decision", "fail", f"output guardrail: {guard['output_flags']}")
    for issue in rationale_issues(pack, row):
        flag("reasoning", "fail" if "nothing is allocated but" in issue or "whole budget" in issue or "is excluded or not funded" in issue else "warn", issue)

    cited: list[str] = [e.get("source_id") for e in row["evidence_refs_json"] if isinstance(e, dict)]
    for c in row["creative_recommendations_json"]:
        if c.get("source_id"):
            cited.append(c["source_id"])
    for c in row["comparisons_json"]:
        if c.get("comparison_id"):
            cited.append(c["comparison_id"])
    prose = " ".join([row["rationale"]]
                     + [str(c.get("finding", "")) + " " + str(c.get("decision_rule", "")) for c in row["comparisons_json"]]
                     + [str(e.get("detail", "")) for e in row["evidence_refs_json"]]
                     + [str(c.get("reference", "")) + " " + str(c.get("reason", "")) for c in row["creative_recommendations_json"]])
    cited += ID_RE.findall(prose)
    n_checked = 0
    for sid in dict.fromkeys(x for x in cited if x):
        if sid in (req["case_id"], req["campaign_id"]):
            continue
        if sid.startswith("case_") or sid.startswith("campaign_"):
            flag("evidence", "fail", f"cites {sid}, which is a different case or campaign")
            continue
        info = rec.lookup(sid)
        n_checked += 1
        if info is None:
            flag("evidence", "fail", f"cited source {sid} does not exist")
            continue
        if info["date"] and info["date"] > as_of:
            flag("evidence", "fail", f"cited source {sid} is dated {info['date']}, after the {as_of} cutoff")
        kind, r = info["kind"], info["row"]
        linked = True
        if kind == "scope":
            linked = r["case_id"] in (req["case_id"], None)
        elif kind == "ad":
            linked = r["campaign_id"] == req["campaign_id"]
        elif kind == "delivery":
            sc = rec.delivery_scope(sid)
            linked = sid in case_deliveries or bool(sc and sc["scope"] and sc["scope"]["case_id"] is None and r["ad_id"] in campaign_ads)
        elif kind in ("outcome", "secondary", "segment"):
            did = r["delivery_id"]
            sc = rec.delivery_scope(did)
            linked = did in case_deliveries or bool(sc and sc["scope"] and sc["scope"]["case_id"] is None and sc["delivery"]["ad_id"] in campaign_ads)
        elif kind == "limit":
            linked = r["scope_id"] in case_scopes
        elif kind == "ab":
            linked = any(x["delivery_id"] in case_deliveries for x in info["rows"])
        if not linked:
            flag("evidence", "fail", f"cited source {sid} is not linked to this case's scopes or campaign")
    if not row["evidence_refs_json"]:
        flag("evidence", "fail", "no evidence references")
    funded_pairs = {(a.get("ad_variant_id"), (a.get("scope") or {}).get("scope_id")) for a in row["allocations_json"]}
    cited_set = set(cited)
    for m in pack["metrics"]:
        if (m["ad_variant_id"], m["scope"]["scope_id"]) in funded_pairs:
            for key, label in (("_outcome_report_id", "outcome"), ("_secondary_report_id", "secondary")):
                snaps = case_deliveries[m["delivery_id"]]["outcome_snapshots" if label == "outcome" else "secondary_snapshots"]
                if snaps and not any(s["report_id"] in cited_set for s in snaps):
                    flag("evidence", "warn", f"funded {m['ad_variant_id']} in {m['scope']['scope_id']}: its {label} report is not cited")

    # ---------------- reasoning: metrics ----------------
    sec_limit = fnum(req["secondary_limit_pct"])
    for m in row["decision_metrics_json"]:
        ad_id, sid = m.get("ad_variant_id"), (m.get("scope") or {}).get("scope_id")
        cands = [r for r in pack["rows"] if r["delivery"]["ad_id"] == ad_id and r["delivery"]["scope_id"] == sid]
        if m.get("delivery_id"):
            cands = [r for r in cands if r["delivery"]["delivery_id"] == m["delivery_id"]]
        if not cands:
            flag("reasoning", "fail", f"decision metric for {ad_id} in {sid} has no delivery visible at as_of")
            continue
        prim, sec = m.get("primary") or {}, m.get("secondary") or {}
        matched, used_latest = False, True
        vals: list[float | None] = [pack["value_per_outcome"]] if pack["value_per_outcome"] is not None else []
        if req["objective"] == "net_value":
            vals += [fnum(v) for v in (((trace or {}).get("finalize") or {}).get("values") or {}).values()]
            vals += numbers_in(req["question"])
            for lim in pack["limits"]:
                vals += numbers_in(lim.get("reason") or "")
        for r in cands:
            spend = r["delivery"]["spend_usd"]
            snaps = r["outcome_snapshots"]
            for o in (list(reversed(snaps)) or [None]):  # latest snapshot first
                count = o["count"] if o else None
                for vpo in (vals or [None]):
                    exp = primary_metric(req["objective"], spend, count, vpo, pack["incentive"])
                    if _close(exp["value"], prim.get("value")) and ("qualifying_outcomes" not in m or m["qualifying_outcomes"] == count):
                        matched = True
                        used_latest = o is None or o is snaps[-1]
                        break
                if matched:
                    break
            if matched:
                break
        if not matched and prim.get("value") is None and prim.get("status") == "unavailable" and req["objective"] == "net_value" \
                and pack["value_per_outcome"] is None:
            flag("reasoning", "warn", f"net value for {ad_id} in {sid} was left unavailable: the per-ad contribution terms stated in the request or limit notes were not applied")
        elif not matched:
            flag("reasoning", "fail", f"primary metric for {ad_id} in {sid} ({prim.get('value')}) does not recompute from the records")
        else:
            if not used_latest:
                flag("reasoning", "warn", f"primary metric for {ad_id} in {sid} uses an earlier snapshot than the latest at as_of")
            if prim.get("value") is not None and prim.get("status") not in ("confirmed", "partial_window", "projected"):
                flag("reasoning", "fail", f"primary for {ad_id} in {sid} has a value but status {prim.get('status')}")
            if prim.get("value") is None and prim.get("status") == "confirmed":
                flag("reasoning", "fail", f"primary for {ad_id} in {sid} is marked confirmed without a value")
        s_ok = _bounded_secondary_ok(sec, req["secondary_operator"], sec_limit)
        for r in ([] if s_ok else cands):
            for s in (list(reversed(r["secondary_snapshots"])) or [None]):  # latest snapshot first
                if s is None:
                    s_ok = sec.get("value") is None and sec.get("status") == "unavailable" and sec.get("meets_limit") is None
                elif s["numerator"] is None:
                    s_ok = sec.get("value") is None and sec.get("status") == "pending" and sec.get("meets_limit") is None
                elif not s["denominator"]:
                    s_ok = sec.get("value") is None and sec.get("status") == "unavailable"
                else:
                    ev = rate_pct(s["numerator"], s["denominator"])
                    em = exact_rate_meets(s["numerator"], s["denominator"], req["secondary_operator"], sec_limit)
                    s_ok = _close(ev, sec.get("value")) and sec.get("meets_limit") == em and sec.get("status") == "confirmed"
                if s_ok:
                    if s is not None and s is not r["secondary_snapshots"][-1]:
                        flag("reasoning", "warn", f"secondary for {ad_id} in {sid} uses an earlier snapshot than the latest at as_of")
                    break
            if s_ok:
                break
        if not s_ok:
            flag("reasoning", "fail", f"secondary metric for {ad_id} in {sid} ({sec.get('value')}, {sec.get('status')}, meets={sec.get('meets_limit')}) does not recompute")
        if sec.get("operator") != req["secondary_operator"] or not _close(sec.get("limit"), sec_limit):
            flag("reasoning", "fail", f"secondary limit for {ad_id} in {sid} does not match the request")
        if sec.get("name") != req["secondary_metric"] or prim.get("name") != req["objective"]:
            flag("reasoning", "warn", f"metric names for {ad_id} in {sid} differ from the request")
        fc = m.get("forecast")
        if fc and m.get("qualifying_outcomes") and m.get("spend_usd"):
            exp_n = math.floor(fc["planned_spend_usd"] / m["spend_usd"] * m["qualifying_outcomes"] + 1e-9)
            if exp_n != fc.get("projected_outcomes"):
                flag("reasoning", "fail", f"projected outcomes for {ad_id} in {sid} should be {exp_n}")

    # ---------------- reasoning: comparisons, creative, prose ----------------
    ab_by_id: dict[str, list[dict]] = defaultdict(list)
    for a in pack["ab_rows"]:
        ab_by_id[a["comparison_id"]].append(a)
    metrics_by_delivery = {m["delivery_id"]: m for m in pack["metrics"]}
    for c in row["comparisons_json"]:
        if c.get("status") == "analyzed":
            cid = c.get("comparison_id")
            if cid not in ab_by_id:
                flag("reasoning", "fail", f"analyzed comparison {cid} is not a completed test visible at as_of for this case")
                continue
            if sorted(c.get("arms") or []) != sorted({a["arm_id"] for a in ab_by_id[cid]}):
                flag("reasoning", "fail", f"{cid} arms do not match the recorded arm IDs")
            if not c.get("varied") or not c.get("finding"):
                flag("reasoning", "warn", f"{cid} lacks a varied element or a finding")
            for ar in c.get("arm_results") or []:
                if "primary_value" in ar and len(ar.get("delivery_ids") or []) == 1:
                    em = metrics_by_delivery.get(ar["delivery_ids"][0])
                    if em and (not _close(em["primary"]["value"], ar.get("primary_value")) or not _close(em["secondary"]["value"], ar.get("secondary_value"))):
                        flag("reasoning", "warn", f"{cid} {ar['arm_id']} result differs from the latest-snapshot recomputation")
            if len({a["delivery_id"] for a in ab_by_id[cid]}) >= 2 and not re.search(r"\d", str(c.get("finding", ""))):
                flag("reasoning", "warn", f"{cid} finding quotes no numbers for the arms")
        elif c.get("status") == "proposed":
            if c.get("comparison_id") is not None:
                flag("reasoning", "fail", "proposed comparison must have a null comparison_id")
            if len(c.get("arms") or []) < 2 or not c.get("varied") or not c.get("held_fixed") or not c.get("decision_rule"):
                flag("reasoning", "warn", "proposed comparison is missing arms, varied, held_fixed or decision_rule")
            if "estimated_cost_usd" in c:
                per_arm, fees = fnum(c.get("cost_per_arm_usd")), fnum(c.get("one_time_fees_usd")) or 0.0
                if per_arm:
                    k = (c["estimated_cost_usd"] - fees) / per_arm
                    if abs(k - round(k)) > 1e-6 or round(k) < 2:
                        flag("reasoning", "fail", "test cost is not (arms x per-arm media) + one-time fees")
                if not _close(c.get("available_for_test_usd"), row["unallocated_budget_usd"]):
                    flag("reasoning", "fail", "available_for_test_usd is not the budget left after the rollout")
                if c.get("fits_budget") != (c["estimated_cost_usd"] <= (fnum(c.get("available_for_test_usd")) or 0) + 1e-9):
                    flag("reasoning", "fail", "fits_budget contradicts the cost and the balance")
            if "fits_deadline" in c:
                try:
                    st = date.fromisoformat(c["test_start_date"])
                    need_by = date.fromisoformat(c["result_needed_by"])
                    exp = st + timedelta(days=int(c["delivery_days"]) + int(c["review_days"]))
                    if exp.isoformat() != c.get("expected_result_date") or c["fits_deadline"] != (exp <= need_by):
                        flag("reasoning", "fail", "test timing arithmetic does not reproduce")
                except (KeyError, ValueError, TypeError):
                    flag("reasoning", "warn", "fits_deadline given without reproducible dates")
        else:
            flag("reasoning", "fail", f"comparison has an unknown status {c.get('status')}")
    asks_test = bool(ASKS_TEST.search(req["question"]))
    if asks_test and not row["comparisons_json"]:
        flag("reasoning", "warn", "the request mentions a test or comparison but the plan has no comparison entry")
    if pack["ab_rows"] and not any(c.get("status") == "analyzed" for c in row["comparisons_json"]):
        flag("reasoning", "warn", "a completed comparison exists for this case but was not analyzed")
    price_given = bool(re.search(r"\$\d+ (of media )?(per|for each|each) arm|per arm|setup fee|media floor", req["question"], re.I))
    if price_given and not any("estimated_cost_usd" in c for c in row["comparisons_json"]):
        flag("reasoning", "warn", "the request prices a test but no comparison carries a cost estimate")
    for c in row["creative_recommendations_json"]:
        if c.get("ad_variant_id") is not None and c["ad_variant_id"] not in campaign_ads:
            flag("reasoning", "fail", f"creative recommendation names {c['ad_variant_id']}, which is not in the campaign catalog")
        ad = campaign_ads.get(c.get("ad_variant_id") or "")
        ref = str(c.get("reference") or "")
        m = re.search(r"(\d{1,2}):(\d{2})", ref)
        if ad and m and not (ad.get("media_path") or "").lower().endswith((".mp4", ".mov", ".webm")):
            flag("reasoning", "warn", f"creative reference for {ad['ad_id']} gives a timestamp but the ad has no video")
    asks_creative = bool(re.search(r"creative|artwork|copy|caption|opening|visual|image|video|headline|cue|callout|line", req["question"], re.I))
    grounded = grounded_numbers(pack, row)
    bad = ungrounded(row["rationale"], grounded)
    if bad:
        flag("reasoning", "warn", f"numbers in the rationale not traced to evidence: {bad[:5]}")
    bad_f: list[float] = []
    for c in row["comparisons_json"]:
        bad_f += ungrounded(str(c.get("finding", "")), grounded)
    if bad_f:
        flag("reasoning", "warn", f"numbers in comparison findings not traced to evidence: {bad_f[:5]}")

    # ---------------- decision ----------------
    allocs = row["allocations_json"]
    total = sum(fnum(a.get("allocation_usd")) or 0 for a in allocs)
    unalloc = fnum(row["unallocated_budget_usd"])
    if unalloc is None or not _close(total + unalloc, budget):
        flag("decision", "fail", f"allocations {r2(total)} + unallocated {unalloc} do not reconcile to the budget {r2(budget)}")
    if unalloc is not None and unalloc < -1e-9:
        flag("decision", "fail", "unallocated budget is negative")
    by_scope: dict[str, float] = defaultdict(float)
    by_pair: dict[tuple[str, str], float] = defaultdict(float)
    for a in allocs:
        ad_id, sid, amt = a.get("ad_variant_id"), (a.get("scope") or {}).get("scope_id"), fnum(a.get("allocation_usd")) or 0
        if amt <= 0:
            flag("decision", "fail", f"non-positive allocation for {ad_id}")
        if sid not in case_scopes:
            flag("decision", "fail", f"{sid} is not a scope of this case")
            continue
        if not case_scopes[sid].get("eligible"):
            flag("decision", "fail", f"{sid} is not eligible")
        if ad_id not in campaign_ads:
            flag("decision", "fail", f"{ad_id} is not in the campaign catalog")
            continue
        if campaign_ads[ad_id]["ad_source"] != "campaign":
            flag("decision", "fail", f"{ad_id} is a peer ad")
        by_scope[sid] += amt
        by_pair[(ad_id, sid)] += amt
        ev = [m for m in pack["metrics"] if m["ad_variant_id"] == ad_id and m["scope"]["scope_id"] == sid]
        reported = [m for m in row["decision_metrics_json"] if m.get("ad_variant_id") == ad_id and (m.get("scope") or {}).get("scope_id") == sid]
        if not ev:
            flag("decision", "warn", f"{ad_id} in {sid} is funded without a delivery of that ad in that scope")
        else:
            sec_pass = any(m["secondary"]["meets_limit"] is True for m in ev) or any((m.get("secondary") or {}).get("meets_limit") is True for m in reported)
            prim_ok = any(m["primary"]["status"] == "confirmed" for m in ev) or any((m.get("primary") or {}).get("status") == "confirmed" for m in reported)
            if not sec_pass:
                flag("decision", "fail", f"{ad_id} in {sid} is funded but its {req['secondary_metric']} result does not confirm the limit")
            if not prim_ok:
                flag("decision", "fail", f"{ad_id} in {sid} is funded without a confirmed qualifying outcome")
    for sid, amt in by_scope.items():
        cap = case_scopes[sid].get("max_spend_usd")
        if cap is not None and amt > cap + 0.011:
            flag("decision", "fail", f"{sid} receives {r2(amt)}, above its cap {r2(cap)}")
    for (ad_id, sid), amt in by_pair.items():
        lim = limit_in_force([x for x in pack["limits"] if x["ad_id"] == ad_id and x["scope_id"] == sid], as_of)
        if lim and lim["max_spend_usd"] is not None and amt > lim["max_spend_usd"] + 0.011:
            flag("decision", "fail", f"{ad_id} in {sid} receives {r2(amt)}, above the limit in force {lim['limit_id']} ({r2(lim['max_spend_usd'])})")

    base = pack["baseline"]
    b_set = {(a["ad_variant_id"], a["scope"]["scope_id"]): a["allocation_usd"] for a in base["allocations"]}
    p_set = {(a.get("ad_variant_id"), (a.get("scope") or {}).get("scope_id")): fnum(a.get("allocation_usd")) for a in allocs}
    deviation = ""
    if set(b_set) != set(p_set):
        deviation = f"funded placements {sorted(p_set)} differ from the rule baseline {sorted(b_set)}"
    elif any(not _close(b_set[k], p_set[k]) for k in b_set):
        deviation = "amounts differ from the rule baseline: " + ", ".join(f"{k[0]}/{k[1]} {p_set[k]} vs {b_set[k]}" for k in b_set if not _close(b_set[k], p_set[k]))
    if not row["rationale"] or len(row["rationale"]) < 40:
        flag("decision", "warn", "rationale is missing or too short to explain the plan")
    if asks_creative and re.search(r"what (exact|visual)? ?cue|keep visible|must be displayed|suggest one idea|new creative|recommend a .*edit", req["question"], re.I) \
            and not row["creative_recommendations_json"]:
        flag("reasoning", "warn", "the request asks for a creative cue or idea but there is no creative recommendation")

    return {"checks": res, "deviation": deviation, "family": family(req["question"]),
            "n_metrics": len(row["decision_metrics_json"]), "n_refs_checked": n_checked, "pack": pack}


# --------------------------------------------------------------------------
# LLM judge
# --------------------------------------------------------------------------

JUDGE_SYSTEM = """You are reviewing campaign budget plans written by an AI planning agent. For each case you get the client's request, the evidence the agent had (already cut off at the as_of date, with metrics recomputed by code), the agent's plan, and the findings of automated checks. Judge three things per case:
- evidence: did the plan rely on the right records for this request (right scope, the qualifying outcome and not a funnel event, the authoritative snapshot, nothing unavailable at the cutoff)?
- reasoning: do the claims follow from the evidence (comparison claims limited to what the test isolates, creative claims tied to a cited timestamp, image detail or copy line, a test design that answers the client's question, cost and timing addressed when the request gives them)?
- decision: does the allocation follow the client's objective and every explicit instruction in the request, stay inside eligibility, caps and budget, and respect the secondary limit? When the plan departs from the rule baseline, is the departure required by the request or the evidence? When it follows the baseline, did it miss an instruction the baseline cannot read?
Be strict but fair: leaving money unallocated is correct when the evidence does not support spending. Return JSON only:
{"verdicts":[{"case_id":"...","evidence":"pass|warn|fail","reasoning":"pass|warn|fail","decision":"pass|warn|fail","reason":"one sentence naming the most important issue, or why the plan holds"}]}"""


def judge_payload(req: dict, row: dict, det: dict) -> str:
    ev = render_evidence(det["pack"], {})[:9000]
    plan = {
        "allocations": [(a["ad_variant_id"], a["scope"]["scope_id"], a["allocation_usd"]) for a in row["allocations_json"]],
        "unallocated": row["unallocated_budget_usd"],
        "creative_recommendations": row["creative_recommendations_json"],
        "comparisons": [{k: v for k, v in c.items() if k != "arm_results"} for c in row["comparisons_json"]],
        "evidence_ids": [e["source_id"] for e in row["evidence_refs_json"]],
        "rationale": row["rationale"],
    }
    auto = [f"{stage}:{lvl}: {msg}" for stage, items in det["checks"].items() for lvl, msg in items]
    if det["deviation"]:
        auto.append("decision:note: " + det["deviation"])
    return (f"=== CASE {req['case_id']} ===\n{ev}\n--- AGENT PLAN ---\n{json.dumps(plan, ensure_ascii=False)}\n"
            "--- AUTOMATED FINDINGS ---\n" + ("\n".join(auto) or "none"))


def run_judge(selected: list[tuple[dict, dict, dict]], batch: int) -> tuple[dict, list[dict]]:
    verdicts: dict[str, dict] = {}
    calls: list[dict] = []
    models = [m.strip() for m in config.JUDGE_MODEL.split(",") if m.strip()]
    for i in range(0, len(selected), batch):
        chunk = selected[i:i + batch]
        prompt = "\n\n".join(judge_payload(req, row, det) for req, row, det in chunk)
        prompt += "\n\nReturn one verdict object per case, in the same order."
        try:
            rec = llm.generate(models, JUDGE_SYSTEM, prompt, json_mode=True, temperature=0.0,
                               max_output_tokens=4000, thinking_budget=config.JUDGE_THINKING_BUDGET, purpose="judge")
        except llm.LLMUnavailable as exc:
            print(f"judge unavailable: {exc}")
            break
        except Exception as exc:  # keep the deterministic results if a judge call fails
            print(f"judge batch failed: {type(exc).__name__}")
            continue
        calls.append({"purpose": "judge", "model": rec["model"], "cache_key": rec["cache_key"],
                      "served_from_cache": rec["cached"], "usage": rec["usage"], "cases": [c[0]["case_id"] for c in chunk]})
        try:
            data = llm.parse_json(rec["text"])
            for v in data.get("verdicts", []):
                if isinstance(v, dict) and v.get("case_id"):
                    verdicts[v["case_id"]] = v
        except (json.JSONDecodeError, ValueError, AttributeError):
            pass
        print(f"judged {min(i + batch, len(selected))}/{len(selected)}", flush=True)
    return verdicts, calls


# --------------------------------------------------------------------------
# reports
# --------------------------------------------------------------------------

def stage_verdict(items: list[tuple[str, str]], judge: str | None) -> str:
    levels = [lvl for lvl, _ in items]
    if "fail" in levels or judge == "fail":
        return "fail"
    if "warn" in levels or judge == "warn":
        return "warn"
    return "pass"


def overall(stages: dict[str, str]) -> str:
    vals = list(stages.values())
    return "FAIL" if "fail" in vals else ("WARN" if "warn" in vals else "PASS")


def load_output(path: Path, strict: bool = True) -> tuple[list[str], dict[str, dict], list[str]]:
    problems: list[str] = []
    raw = path.read_bytes()
    if strict and b"\r\n" in raw:
        problems.append("file contains CRLF line endings")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        problems.append("file is not UTF-8")
        text = raw.decode("utf-8", "replace")
    rd = csv.reader(text.splitlines(keepends=True))
    header = next(rd)
    rows: dict[str, dict] = {}
    for rec_ in rd:
        if not rec_:
            continue
        if len(rec_) != len(header):
            problems.append(f"row with {len(rec_)} cells")
            continue
        r = dict(zip(header, rec_))
        for col in JSON_COLS:
            try:
                v = json.loads(r[col])
                if not isinstance(v, list) or not all(isinstance(x, dict) for x in v):
                    problems.append(f"{r['case_id']} {col} is not an array of objects")
                    v = []
                elif strict and ("\n" in r[col] or json.dumps(v, ensure_ascii=False, separators=(",", ":")) != r[col]):
                    problems.append(f"{r['case_id']} {col} is not compact single-line JSON")
            except (json.JSONDecodeError, KeyError):
                problems.append(f"{r.get('case_id')} {col} is not valid JSON")
                v = []
            r[col] = v
        if fnum(r.get("unallocated_budget_usd")) is None:
            problems.append(f"{r['case_id']} unallocated_budget_usd is not a number")
        if r["case_id"] in rows:
            problems.append(f"duplicate case_id {r['case_id']}")
        rows[r["case_id"]] = r
    return header, rows, problems


def usage_report(trace_dir: Path, judge_calls: list[dict], n_requests: int, out: Path) -> dict:
    """Token and cost report for the run that produced the evaluated output."""
    prices = json.loads((CODE_DIR / "pricing.json").read_text(encoding="utf-8"))
    agg: dict[tuple[str, str], dict] = defaultdict(lambda: {"calls": 0, "input": 0, "output": 0, "thinking": 0})
    seen: set[str] = set()
    n_traces = fallbacks = 0

    def take(purpose: str, c: dict) -> None:
        if c["cache_key"] in seen:
            return  # e.g. a creative analysis is paid for once and reused by later cases
        seen.add(c["cache_key"])
        a = agg[(purpose, c["model"])]
        u = c["usage"]
        a["calls"] += 1
        a["input"] += u.get("input_tokens", 0)
        a["output"] += u.get("output_tokens", 0)
        a["thinking"] += u.get("thinking_tokens", 0)

    names = {"creative_analysis": "agent: creative analysis (image/video)", "agent_turn": "agent: planning loop turns"}
    for p in sorted(trace_dir.glob("case_*.json")):
        tr = json.loads(p.read_text(encoding="utf-8"))
        n_traces += 1
        fallbacks += tr.get("plan_source") != "agent"
        for c in tr.get("llm_calls") or []:
            take(names.get(c["purpose"], c["purpose"]), c)
    for c in judge_calls:
        take("evaluator: LLM judge", c)

    def cost(model: str, a: dict) -> float:
        pr = prices["models"].get(model) or prices["models"]["default"]
        return a["input"] / 1e6 * pr["input_per_mtok"] + (a["output"] + a["thinking"]) / 1e6 * pr["output_per_mtok"]

    zero = lambda: {"calls": 0, "input": 0, "output": 0, "thinking": 0, "cost": 0.0}  # noqa: E731
    tot, agent_tot = zero(), zero()
    per_model: dict[str, dict] = defaultdict(zero)
    L = ["# Token usage and cost report", ""]
    L.append(f"Run covered: the full scored run that produced `output.csv` ({n_traces} requests, {fallbacks} of them answered by the rule fallback without a model plan), plus the evaluator's LLM judge calls on that run.")
    L.append("")
    L.append("Counts come from the `usageMetadata` object the Gemini API returns with every response; it is stored with the response and copied into each case trace. A response replayed from the on-disk cache during a resumed chunk is counted once, at the tokens of the original call. Each creative (image, carousel or video) was analysed once and reused by every case that cites it, so its tokens are counted once.")
    L.append("")
    L.append("Provider: Google Gemini API (AI Studio endpoint `generativelanguage.googleapis.com`).")
    L.append("")
    L.append("| Step | Model | Calls | Input tokens | Output tokens | Thinking tokens | Total tokens | Est. cost (USD) |")
    L.append("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for (purpose, model), a in sorted(agg.items()):
        c = cost(model, a)
        L.append(f"| {purpose} | {model} | {a['calls']} | {a['input']:,} | {a['output']:,} | {a['thinking']:,} | {a['input'] + a['output'] + a['thinking']:,} | {c:.4f} |")
        targets = [tot, per_model[model]] + ([agent_tot] if purpose.startswith("agent") else [])
        for t in targets:
            t["calls"] += a["calls"]
            t["input"] += a["input"]
            t["output"] += a["output"]
            t["thinking"] += a["thinking"]
            t["cost"] += c
    L.append(f"| **All steps** | | **{tot['calls']}** | **{tot['input']:,}** | **{tot['output']:,}** | **{tot['thinking']:,}** | **{tot['input'] + tot['output'] + tot['thinking']:,}** | **{tot['cost']:.4f}** |")
    L.append("")
    L.append("## Per-model totals")
    L.append("")
    L.append("| Model | Calls | Input tokens | Output tokens | Thinking tokens | Total tokens | Est. cost (USD) |")
    L.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for model, t in sorted(per_model.items()):
        L.append(f"| {model} | {t['calls']} | {t['input']:,} | {t['output']:,} | {t['thinking']:,} | {t['input'] + t['output'] + t['thinking']:,} | {t['cost']:.4f} |")
    L.append("")
    n = max(n_requests, 1)
    at = agent_tot["input"] + agent_tot["output"] + agent_tot["thinking"]
    tt = tot["input"] + tot["output"] + tot["thinking"]
    L.append("## Totals and averages per request")
    L.append("")
    L.append(f"Requests in the run: {n_requests}.")
    L.append("")
    L.append("| Scope | Calls | Input tokens | Output + thinking tokens | Total tokens | Avg calls / request | Avg input tokens / request | Avg output + thinking tokens / request | Avg total tokens / request | Est. total cost (USD) | Est. cost / request (USD) |")
    L.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for label, t, tk in (("Agent (creative analysis + planning loop)", agent_tot, at), ("Agent + evaluator judge", tot, tt)):
        L.append(f"| {label} | {t['calls']} | {t['input']:,} | {t['output'] + t['thinking']:,} | {tk:,} | {t['calls'] / n:.2f} | {t['input'] / n:,.0f} | {(t['output'] + t['thinking']) / n:,.0f} | {tk / n:,.0f} | {t['cost']:.4f} | {t['cost'] / n:.5f} |")
    L.append("")
    L.append("## Prices used for the estimate")
    L.append("")
    L.append(prices["note"])
    L.append("")
    L.append("| Model | Input USD per 1M tokens | Output USD per 1M tokens (thinking tokens billed as output) |")
    L.append("| --- | ---: | ---: |")
    for model in sorted(per_model):
        pr = prices["models"].get(model) or prices["models"]["default"]
        L.append(f"| {model} | {pr['input_per_mtok']} | {pr['output_per_mtok']} |")
    L.append("")
    L.append("The run used the free tier, so the amount actually billed was $0. The estimate applies the paid-tier list prices above to the measured token counts.")
    out.write_text("\n".join(L) + "\n", encoding="utf-8", newline="\n")
    return {"calls": tot["calls"], "total_tokens": tt, "total_cost": round(tot["cost"], 4),
            "agent_calls": agent_tot["calls"], "agent_tokens": at, "agent_cost": round(agent_tot["cost"], 4)}


def compare_with_gold(rows: dict[str, dict], gold_path: Path) -> list[str]:
    _, gold, _ = load_output(gold_path, strict=False)
    n = alloc = unal = mt = mok = comp = creat = 0
    diffs = []
    for cid, g in gold.items():
        r = rows.get(cid)
        if not r:
            continue
        n += 1
        ga = sorted((a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"])) for a in g["allocations_json"])
        ra = sorted((a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"])) for a in r["allocations_json"])
        alloc += ga == ra
        unal += abs(float(g["unallocated_budget_usd"]) - float(r["unallocated_budget_usd"])) < 0.011
        if ga != ra:
            diffs.append(f"{cid}: worked plan {ga} vs agent {ra}")
        rm = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in r["decision_metrics_json"]}
        for m in g["decision_metrics_json"]:
            mt += 1
            x = rm.get((m["ad_variant_id"], m["scope"]["scope_id"]))
            mok += bool(x and _close(x["primary"]["value"], m["primary"]["value"]) and _close(x["secondary"]["value"], m["secondary"]["value"])
                        and x["secondary"]["meets_limit"] == m["secondary"]["meets_limit"] and x["secondary"]["status"] == m["secondary"]["status"])
        comp += sorted(c["status"] for c in g["comparisons_json"]) == sorted(c["status"] for c in r["comparisons_json"])
        creat += bool(g["creative_recommendations_json"]) == bool(r["creative_recommendations_json"])
    L = [f"- Cases compared with worked plans: {n}",
         f"- Allocation records identical (ad, scope, amount): {alloc}/{n}",
         f"- Unallocated budget identical: {unal}/{n}",
         f"- Decision-metric rows of the worked plans reproduced (primary value, secondary value, status, limit check): {mok}/{mt}",
         f"- Same comparison statuses (analyzed/proposed) as the worked plan: {comp}/{n}",
         f"- Creative recommendation present exactly when the worked plan has one: {creat}/{n}"]
    L += [f"  - difference: {d}" for d in diffs[:12]]
    return L


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--samples", action="store_true", help="evaluate the sample run and compare with the worked plans")
    ap.add_argument("--gold", action="store_true", help="run the deterministic checks on the worked sample plans themselves")
    ap.add_argument("--output", type=Path, default=None)
    ap.add_argument("--traces", type=Path, default=None)
    ap.add_argument("--requests", type=Path, default=None)
    ap.add_argument("--report", type=Path, default=None)
    ap.add_argument("--no-judge", action="store_true")
    ap.add_argument("--judge-share", type=float, default=0.12, help="share of clean cases per family sent to the judge")
    ap.add_argument("--judge-max", type=int, default=160)
    ap.add_argument("--judge-batch", type=int, default=4)
    args = ap.parse_args(argv)

    strict = True
    if args.gold:
        req_path = config.DATASET_DIR / "sample_marketing_requests.csv"
        out_path = config.DATASET_DIR / "sample_output.csv"
        trace_dir = config.CACHE_DIR / "no_traces"
        report_path = args.report or (config.CACHE_DIR / "sample_run" / "gold_evaluation.md")
        args.no_judge = True
        strict = False
    elif args.samples:
        req_path = config.DATASET_DIR / "sample_marketing_requests.csv"
        out_path = args.output or (config.CACHE_DIR / "sample_run" / "output.csv")
        trace_dir = args.traces or (config.CACHE_DIR / "sample_run" / "traces")
        report_path = args.report or (config.CACHE_DIR / "sample_run" / "evaluation.md")
    else:
        req_path = args.requests or (config.DATASET_DIR / "marketing_requests.csv")
        out_path = args.output or config.OUTPUT_CSV
        trace_dir = args.traces or config.TRACE_DIR
        report_path = args.report or (EVAL_DIR / "evaluation.md")

    with open(req_path, encoding="utf-8", newline="") as fh:
        reqs = list(csv.DictReader(fh))
    header, rows, problems = load_output(out_path, strict=strict)
    if header != config.OUTPUT_HEADER:
        problems.append("header does not match the output contract")
    req_ids = {r["case_id"] for r in reqs}
    missing = [r["case_id"] for r in reqs if r["case_id"] not in rows]
    extra = [c for c in rows if c not in req_ids]
    if missing:
        problems.append(f"{len(missing)} scored case_ids missing (first {missing[:3]})")
    if extra:
        problems.append(f"{len(extra)} unknown case_ids (first {extra[:3]})")

    rec = Records()
    results: dict[str, dict] = {}
    for req in reqs:
        row = rows.get(req["case_id"])
        if row is None:
            continue
        tp = trace_dir / f"{req['case_id']}.json"
        trace = json.loads(tp.read_text(encoding="utf-8")) if tp.is_file() else None
        det = check_case(req, row, trace, rec)
        det["trace"] = trace
        results[req["case_id"]] = det
    print(f"deterministic checks done for {len(results)} cases")

    # ---- judge selection: flagged or deviating cases first, then a stratified sample of clean ones
    judge_verdicts: dict[str, dict] = {}
    judge_calls: list[dict] = []
    if not args.no_judge and llm.available():
        rng = random.Random(20261213)
        flagged, clean_by_family = [], defaultdict(list)
        for req in reqs:
            det = results.get(req["case_id"])
            if not det:
                continue
            if any(det["checks"].values()) or det["deviation"]:
                flagged.append(req["case_id"])
            else:
                clean_by_family[det["family"]].append(req["case_id"])
        sample: list[str] = []
        for fam, ids in sorted(clean_by_family.items()):
            k = max(1, round(len(ids) * args.judge_share))
            sample += rng.sample(ids, min(k, len(ids)))

        def severity(cid: str) -> int:
            lv = [lvl for items in results[cid]["checks"].values() for lvl, _ in items]
            return 0 if "fail" in lv else (1 if results[cid]["deviation"] else 2)

        flagged.sort(key=severity)
        n_flag = min(len(flagged), max(args.judge_max - len(sample), 0))
        selected_ids = flagged[:n_flag] + sample
        by_id = {r["case_id"]: r for r in reqs}
        judge_verdicts, judge_calls = run_judge([(by_id[c], rows[c], results[c]) for c in selected_ids], args.judge_batch)

    # ---- verdicts
    counts: Counter = Counter()
    stage_counts = {s: Counter() for s in ("evidence", "reasoning", "decision")}
    fam_counts: dict[str, Counter] = defaultdict(Counter)
    lines = []
    for req in reqs:
        cid = req["case_id"]
        det = results.get(cid)
        if det is None:
            lines.append(f"| {cid} | FAIL | - | - | - | no | no output row for this case | - |")
            counts["FAIL"] += 1
            continue
        jv = judge_verdicts.get(cid) or {}
        stages = {s: stage_verdict(det["checks"][s], jv.get(s)) for s in ("evidence", "reasoning", "decision")}
        v = overall(stages)
        counts[v] += 1
        fam_counts[det["family"]][v] += 1
        for s in stages:
            stage_counts[s][stages[s]] += 1
        msgs = [f"{s}: {m}" for lvl_want in ("fail", "warn") for s in ("evidence", "reasoning", "decision")
                for lvl, m in det["checks"][s] if lvl == lvl_want]
        if jv.get("reason"):
            msgs.append("judge: " + str(jv["reason"]))
        if det["deviation"]:
            msgs.append("note: " + det["deviation"])
        if not msgs:
            msgs = ["all automated checks passed"]
        tr = det["trace"] or {}
        got = tr.get("retrieved") or {}
        fin = tr.get("finalize") or {}
        if tr:
            steps = (f"{len(tr.get('tool_calls') or [])} tool calls; {len(got.get('delivery_ids') or [])} deliveries, "
                     f"{len(got.get('outcome_report_ids') or [])} outcome and {len(got.get('secondary_report_ids') or [])} secondary reports, "
                     f"{len(got.get('limit_ids') or [])} limits, {len(got.get('comparison_ids') or [])} tests retrieved at cutoff; "
                     f"{det['n_metrics']} metric rows recomputed; {det['n_refs_checked']} cited IDs verified; "
                     f"{len(fin.get('repairs') or [])} allocation repairs; plan by {tr.get('plan_source', 'n/a')}"
                     f" in {(tr.get('agent') or {}).get('turns', 0)} model turns ({(tr.get('models') or {}).get('planner_used') or 'no model'})")
        else:
            steps = f"{det['n_metrics']} metric rows recomputed; {det['n_refs_checked']} cited IDs verified"
        reason = "; ".join(msgs)[:700].replace("|", "/")
        lines.append(f"| {cid} | {v} | {stages['evidence']} | {stages['reasoning']} | {stages['decision']} | {'yes' if cid in judge_verdicts else 'no'} | {reason} | {steps} |")

    L = ["# Evaluation report", ""]
    L.append(f"Evaluated `{out_path.name}` ({len(rows)} rows) against `{req_path.name}` ({len(reqs)} requests)" + (f", with agent traces from `{trace_dir.name}/`." if not args.gold else " (worked sample plans, no agent traces)."))
    L.append("")
    L.append("## Summary")
    L.append("")
    L.append(f"| Verdict | Cases |\n| --- | ---: |\n| PASS | {counts['PASS']} |\n| WARN | {counts['WARN']} |\n| FAIL | {counts['FAIL']} |")
    L.append("")
    L.append("| Stage | pass | warn | fail |\n| --- | ---: | ---: | ---: |")
    for s in ("evidence", "reasoning", "decision"):
        L.append(f"| {s} | {stage_counts[s]['pass']} | {stage_counts[s]['warn']} | {stage_counts[s]['fail']} |")
    L.append("")
    L.append(f"Output contract (header, case coverage, JSON arrays, UTF-8, LF, compact JSON): {'no problems found' if not problems else '; '.join(problems[:8])}.")
    n_dev = sum(1 for d in results.values() if d["deviation"])
    n_fb = sum(1 for d in results.values() if (d["trace"] or {}).get("plan_source") not in (None, "agent"))
    n_rep = sum(1 for d in results.values() if ((d["trace"] or {}).get("finalize") or {}).get("repairs"))
    L.append("")
    L.append(f"Plans that depart from the rule baseline: {n_dev}. Plans whose allocation needed a deterministic repair: {n_rep}. Plans produced by the rule fallback instead of the LLM planner: {n_fb}.")
    L.append("")
    traces = [d["trace"] for d in results.values() if d["trace"]]
    if traces:
        turns = [(t.get("agent") or {}).get("turns", 0) for t in traces if t.get("plan_source") == "agent"]
        fired = [t["case_id"] for t in traces if any((t.get("guardrail") or {}).get(k) for k in ("input_flags", "tool_result_flags", "output_flags"))]
        used = Counter((t.get("models") or {}).get("planner_used") or "rule fallback" for t in traces)
        appended = sum(1 for t in traces if (t.get("finalize") or {}).get("rationale_appended"))
        if turns:
            L.append(f"Agent loop: {len(turns)} cases planned by the model, {sum(turns) / len(turns):.2f} model turns per case on average (cap {traces[0].get('agent', {}).get('max_turns')}), "
                     f"longest {max(turns)}. Planner model per case: {', '.join(f'{m} {n}' for m, n in used.most_common())}.")
            L.append("")
        L.append(f"Injection guardrail: fired on {len(fired)} case(s)" + (f": {', '.join(fired[:20])}" if fired else "") +
                 f". Rationales that had the deterministic allocation sentence appended (after a repair or an omission): {appended}.")
        L.append("")
    if judge_calls:
        jc = Counter()
        for v in judge_verdicts.values():
            jc[overall({s: v.get(s, "pass") for s in ("evidence", "reasoning", "decision")})] += 1
        L.append(f"LLM judge: {len(judge_verdicts)} cases judged in {len(judge_calls)} batched calls (model `{config.JUDGE_MODEL}`, {args.judge_batch} cases per call). Selection: cases with a failed check, a warning or a baseline deviation (hard failures first, up to the cap of {args.judge_max}), plus a {args.judge_share:.0%} random sample of clean cases from every question family. Judge-only verdicts on that subset: PASS {jc['PASS']}, WARN {jc['WARN']}, FAIL {jc['FAIL']}.")
    else:
        L.append("LLM judge: not run for this report (deterministic checks only).")
    L.append("")
    L.append("### By question family")
    L.append("")
    L.append("| Family | Cases | PASS | WARN | FAIL |\n| --- | ---: | ---: | ---: | ---: |")
    for fam, c in sorted(fam_counts.items(), key=lambda kv: -sum(kv[1].values())):
        L.append(f"| {fam} | {sum(c.values())} | {c['PASS']} | {c['WARN']} | {c['FAIL']} |")
    L.append("")
    L.append("## How to read a verdict")
    L.append("")
    L.append("- **PASS**: every deterministic check passed and the judge, when the case was sampled, raised nothing.")
    L.append("- **WARN**: no hard constraint is broken, but something needs a human look: a number in prose not traced to evidence, a missing comparison or creative cue, a rule-fallback plan, or a judge concern.")
    L.append("- **FAIL**: a hard check failed (budget does not reconcile, ineligible or over-cap spend, a funded placement whose secondary result does not confirm the limit, a metric that does not recompute, a citation after the cutoff or outside the case) or the judge found a wrong claim or decision.")
    L.append("- Stage columns: evidence (brief, scope, records, cutoff), reasoning (metrics recomputed, comparison claims, test cost and timing), decision (objective, eligibility, budget, caps, secondary limit).")
    L.append("- A baseline deviation is a note, not an error. The rule baseline cannot read request-specific instructions, so those cases go to the judge.")
    L.append("- The judge is a model and can be wrong in both directions; its sentence is quoted so a reader can check it.")
    L.append("")
    if args.samples:
        L.append("## Agreement with the worked sample plans")
        L.append("")
        L += compare_with_gold(rows, config.DATASET_DIR / "sample_output.csv")
        L.append("")
    L.append("## Verdict per case")
    L.append("")
    L.append("| case_id | verdict | evidence | reasoning | decision | judged | reason | relevant steps |")
    L.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    L += lines
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(L) + "\n", encoding="utf-8", newline="\n")
    print(f"verdicts: {dict(counts)}; stages: { {s: dict(c) for s, c in stage_counts.items()} }")
    print(f"contract problems: {len(problems)} {problems[:4]}; report: {report_path}")

    if not args.samples and not args.gold and trace_dir.resolve() == config.TRACE_DIR.resolve():
        stats = usage_report(trace_dir, judge_calls, len(reqs), EVAL_DIR / "usage_report.md")
        print(f"usage: {stats}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

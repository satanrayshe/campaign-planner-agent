"""Validate output.csv against the published output contract.

    python validate_output.py [path/to/output.csv] [path/to/requests.csv]

Checks: exact header, UTF-8, LF line endings, one parsed record per scored
case_id and no extras, every *_json cell a compact single-line JSON array of
objects, required fields per column, null/0 conventions, and budgets that add up
(allocations + unallocated = request budget, no negative amounts).
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent import config  # noqa: E402

STATUSES = {"confirmed", "pending", "unavailable", "partial_window", "projected"}


def validate(out_path: Path, req_path: Path) -> list[str]:
    errs: list[str] = []
    raw = out_path.read_bytes()
    if b"\r" in raw:
        errs.append("CR characters found: line endings must be LF")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [f"not UTF-8: {exc}"]
    if text.startswith("﻿"):
        errs.append("file starts with a BOM")
    rows = list(csv.reader(text.splitlines(keepends=True)))
    if not rows or rows[0] != config.OUTPUT_HEADER:
        errs.append(f"header mismatch: {rows[0] if rows else None}")
        return errs
    with open(req_path, encoding="utf-8", newline="") as fh:
        reqs = {r["case_id"]: r for r in csv.DictReader(fh)}
    seen: set[str] = set()
    for i, rec in enumerate(rows[1:], start=2):
        if len(rec) != len(config.OUTPUT_HEADER):
            errs.append(f"line {i}: {len(rec)} cells")
            continue
        r = dict(zip(config.OUTPUT_HEADER, rec))
        cid = r["case_id"]
        if cid in seen:
            errs.append(f"{cid}: duplicate row")
        seen.add(cid)
        if cid not in reqs:
            errs.append(f"{cid}: not a scored case_id")
            continue
        parsed = {}
        for col in config.OUTPUT_HEADER:
            if not col.endswith("_json"):
                continue
            try:
                v = json.loads(r[col])
            except json.JSONDecodeError:
                errs.append(f"{cid}: {col} is not valid JSON")
                v = []
            if not isinstance(v, list) or not all(isinstance(x, dict) for x in v):
                errs.append(f"{cid}: {col} is not an array of objects")
                v = []
            elif json.dumps(v, ensure_ascii=False, separators=(",", ":")) != r[col]:
                errs.append(f"{cid}: {col} is not compact single-line JSON")
            parsed[col] = v
        try:
            unalloc = float(r["unallocated_budget_usd"])
        except ValueError:
            errs.append(f"{cid}: unallocated_budget_usd is not a number")
            continue
        total = 0.0
        for a in parsed["allocations_json"]:
            if not a.get("ad_variant_id") or not (a.get("scope") or {}).get("scope_id") or not isinstance(a.get("allocation_usd"), (int, float)):
                errs.append(f"{cid}: allocation record lacks ad_variant_id, scope.scope_id or allocation_usd")
                continue
            if a["allocation_usd"] <= 0:
                errs.append(f"{cid}: non-positive allocation")
            total += a["allocation_usd"]
        budget = float(reqs[cid]["budget_usd"])
        if abs(total + unalloc - budget) > 0.011:
            errs.append(f"{cid}: allocations {total} + unallocated {unalloc} != budget {budget}")
        if unalloc < 0:
            errs.append(f"{cid}: negative unallocated budget")
        for m in parsed["decision_metrics_json"]:
            for part in ("primary", "secondary"):
                x = m.get(part)
                if not isinstance(x, dict) or not {"name", "value", "unit", "status"} <= set(x):
                    errs.append(f"{cid}: decision metric {part} lacks name/value/unit/status")
                elif x["status"] not in STATUSES:
                    errs.append(f"{cid}: unknown status {x['status']}")
                elif x["status"] in ("pending", "unavailable") and x["value"] is not None:
                    errs.append(f"{cid}: {part} is {x['status']} but carries a value")
            s = m.get("secondary") or {}
            if not {"operator", "limit", "meets_limit"} <= set(s):
                errs.append(f"{cid}: secondary lacks operator/limit/meets_limit")
            elif s["meets_limit"] not in (True, False, None):
                errs.append(f"{cid}: meets_limit must be true, false or null")
        for c in parsed["comparisons_json"]:
            if c.get("status") not in ("analyzed", "proposed"):
                errs.append(f"{cid}: comparison status must be analyzed or proposed")
            for k in ("arms", "varied", "held_fixed"):
                if not isinstance(c.get(k), list) or not all(isinstance(x, str) for x in c.get(k) or []):
                    errs.append(f"{cid}: comparison {k} must be a list of strings")
            if c.get("status") == "proposed" and c.get("comparison_id") is not None:
                errs.append(f"{cid}: proposed comparison needs a null comparison_id")
            if c.get("status") == "analyzed" and not c.get("comparison_id"):
                errs.append(f"{cid}: analyzed comparison needs its recorded comparison_id")
        for c in parsed["creative_recommendations_json"]:
            if "ad_variant_id" not in c or not c.get("element") or not c.get("proposed_change"):
                errs.append(f"{cid}: creative recommendation lacks ad_variant_id, element or proposed_change")
        for e in parsed["evidence_refs_json"]:
            if not e.get("source_id") or not e.get("detail"):
                errs.append(f"{cid}: evidence ref lacks source_id or detail")
        if not r["rationale"].strip():
            errs.append(f"{cid}: empty rationale")
        if "\n" in r["rationale"]:
            errs.append(f"{cid}: rationale spans several lines")
    missing = [c for c in reqs if c not in seen]
    if missing:
        errs.append(f"{len(missing)} scored case_ids missing, first: {missing[:5]}")
    return errs


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else config.OUTPUT_CSV
    req = Path(sys.argv[2]) if len(sys.argv) > 2 else config.DATASET_DIR / "marketing_requests.csv"
    errs = validate(out, req)
    n = sum(1 for _ in csv.reader(open(out, encoding="utf-8", newline=""))) - 1
    print(f"{out}: {n} data rows, {len(errs)} problems")
    for e in errs[:40]:
        print("  " + e)
    return 1 if errs else 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Campaign allocation agent - command line entry point.

    python main.py                      # all scored requests -> output.csv (resumable)
    python main.py --start 0 --end 100  # one chunk; finished cases are skipped
    python main.py --samples            # the 37 worked samples -> .cache/sample_output.csv

The run is resumable: each finished case is stored as a trace in traces/,
and every model response is cached on disk, so a stopped run continues where it
left off without repeating calls. output.csv is only written from complete traces.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent import config, llm, pipeline, tools  # noqa: E402


def cell(v) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def num(v) -> str:
    f = float(v)
    return str(int(f)) if f == int(f) else repr(round(f, 2))


def write_csv(rows: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
        w.writerow(config.OUTPUT_HEADER)
        for r in rows:
            w.writerow([
                r["case_id"],
                cell(r["allocations_json"]),
                num(r["unallocated_budget_usd"]),
                cell(r["decision_metrics_json"]),
                cell(r["creative_recommendations_json"]),
                cell(r["comparisons_json"]),
                cell(r["evidence_refs_json"]),
                " ".join(str(r["rationale"]).split()),
            ])


def export_creative_analyses(trace_dir: Path, case_ids: list[str]) -> int:
    """Write every creative analysis used by the run into the trace folder (one entry per media asset)."""
    out: dict[str, dict] = {}
    for cid in case_ids:
        tr = pipeline.load_trace(cid, trace_dir)
        for c in (tr or {}).get("llm_calls") or []:
            if c.get("purpose") != "creative_analysis" or c["media_path"] in out:
                continue
            rec = llm.cache_get(c["cache_key"])
            if not rec:
                continue
            try:
                analysis = llm.parse_json(rec["text"])
            except ValueError:
                analysis = {"raw": rec["text"]}
            out[c["media_path"]] = {"model": rec["model"], "cache_key": c["cache_key"], "usage": rec["usage"], "analysis": analysis}
    if out:
        (trace_dir / "creative_analyses.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")
    return len(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--requests", type=Path, default=None, help="request CSV (default: dataset/marketing_requests.csv)")
    ap.add_argument("--out", type=Path, default=None, help="output CSV (default: output.csv at the repo root)")
    ap.add_argument("--traces", type=Path, default=None, help="trace directory (default: traces)")
    ap.add_argument("--samples", action="store_true", help="run the sample requests into the cache directory")
    ap.add_argument("--start", type=int, default=0)
    ap.add_argument("--end", type=int, default=None)
    ap.add_argument("--cases", default="", help="comma-separated case IDs to run")
    ap.add_argument("--force", action="store_true", help="re-run cases that already have a trace")
    ap.add_argument("--retry-fallbacks", action="store_true", help="re-run cases whose trace used the rule fallback")
    ap.add_argument("--no-llm", action="store_true", help="rule-based baseline only (no model calls)")
    ap.add_argument("--max-seconds", type=float, default=0, help="stop starting new cases after this many seconds")
    ap.add_argument("--write-only", action="store_true", help="only assemble the CSV from existing traces")
    ap.add_argument("--allow-partial", action="store_true", help="write the CSV even if some cases are missing")
    args = ap.parse_args(argv)

    if args.samples:
        req_path = config.DATASET_DIR / "sample_marketing_requests.csv"
        out_path = args.out or (config.CACHE_DIR / "sample_run" / "output.csv")
        trace_dir = args.traces or (config.CACHE_DIR / "sample_run" / "traces")
    else:
        req_path = args.requests or (config.DATASET_DIR / "marketing_requests.csv")
        out_path = args.out or config.OUTPUT_CSV
        trace_dir = args.traces or config.TRACE_DIR

    requests_ = tools.load_requests(req_path)
    todo = requests_[args.start:args.end]
    if args.cases:
        want = {c.strip() for c in args.cases.split(",") if c.strip()}
        todo = [r for r in requests_ if r["case_id"] in want]

    use_llm = not args.no_llm
    if use_llm and not args.write_only and not llm.available():
        print("No Gemini key found (set GEMINI_API_KEY or GEMINI_API_KEY_FILE). Use --no-llm for the rule baseline.")
        return 2

    t0 = time.time()
    done = skipped = fallbacks = 0
    if not args.write_only:
        for r in todo:
            if args.max_seconds and time.time() - t0 > args.max_seconds:
                print(f"time budget reached after {done} new cases; rerun to continue")
                break
            old = pipeline.load_trace(r["case_id"], trace_dir)
            fresh = old is not None and old.get("request_hash") == pipeline.request_hash(r)
            if fresh and not args.force and not (args.retry_fallbacks and old.get("plan_source") != "agent"):
                if use_llm and old.get("plan_source") != "agent" and not args.retry_fallbacks:
                    pass
                skipped += 1
                continue
            trace = pipeline.run_case(r, use_llm=use_llm)
            pipeline.save_trace(trace, trace_dir)
            done += 1
            if trace["plan_source"] != "agent":
                fallbacks += 1
            a = trace["output_row"]["allocations_json"]
            print(f"{r['case_id']}: {trace['plan_source']} alloc={[(x['ad_variant_id'], x['scope']['scope_id'], x['allocation_usd']) for x in a]} "
                  f"unalloc={trace['output_row']['unallocated_budget_usd']} repairs={len(trace['finalize']['repairs'])} {trace['elapsed_s']}s", flush=True)
            if use_llm and str(trace.get("fallback_reason") or "").startswith("no model available"):
                print(f"no model has quota left ({trace['fallback_reason']}); stopping this chunk. {llm.last_quota_note}")
                break

    rows, missing, fb = [], [], []
    for r in requests_:
        tr = pipeline.load_trace(r["case_id"], trace_dir)
        if tr is None or tr.get("request_hash") != pipeline.request_hash(r):
            missing.append(r["case_id"])
            continue
        if tr.get("plan_source") != "agent":
            fb.append(r["case_id"])
        rows.append(tr["output_row"])
    print(f"ran {done}, skipped {skipped}, fallbacks this chunk {fallbacks}; traces {len(rows)}/{len(requests_)}, "
          f"missing {len(missing)}, rule-fallback traces {len(fb)}")
    if missing and not args.allow_partial:
        print(f"output not written: {len(missing)} cases have no trace yet (first: {missing[:5]})")
        return 1
    n_creative = export_creative_analyses(trace_dir, [r["case_id"] for r in requests_])
    print(f"creative analyses exported: {n_creative}")
    write_csv(rows, out_path)
    print(f"wrote {len(rows)} rows to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

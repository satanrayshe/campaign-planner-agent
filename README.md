# Campaign planner agent

A bounded tool-calling agent that reads one marketing request at a time and returns a campaign plan: which ads to fund, in which scope, for how much, what to keep or change in the creative, and which comparison to trust or run next.

Built in 24 hours for HackerRank Orchestrate December 2026 ("Are the Campaigns Working?").

## The problem

Each request names a campaign, a cutoff date (`as_of`), a budget, an objective and a client question written in free text. The evidence sits in campaign briefs, eight SQLite tables (scopes, ads, deliveries, outcome and secondary reports, spend limits, A/B tests, video segments) and the creative files themselves. The answer is one CSV row per request with allocations, the unallocated budget, decision metrics, creative recommendations, comparisons, evidence references and a rationale, and every number in it has to hold up against the database as it stood on the cutoff date.

## Architecture

```
request row
   |
   v
evidence layer (agent/tools.py, agent/evidence.py)
   |   SQL lookups cut off at as_of, joins, metric arithmetic, limit in force, rule baseline
   v
agent loop (agent/agent_loop.py)  <---->  declared tools (agent/agent_tools.py)
   |   Gemini function calling. The model picks tools, reads results, and ends by
   |   calling submit_plan (typed schema, agent/plan_schema.py). Turn cap 6; on the
   |   last turn only submit_plan is accepted.
   v
validator (agent/finalize.py, agent/plan_checks.py, agent/rationale.py, agent/guardrails.py)
   |   recomputes every number, fills amounts to caps, drops or clamps anything that
   |   breaks a hard constraint, checks the rationale against the allocation, and sends
   |   problems back to the model (at most 2 correction turns)
   v
trace (traces/case_XXX.json)  ->  output.csv
```

### What code decides

Joins and the `as_of` cutoff. Cost per outcome, net value, outcome counts and secondary rates, with the limit check done on the unrounded rate. Which ad limit is in force. Eligibility. Budget, scope caps, ad limits and shared caps. The allocation amounts: each placement, in the model's priority order, gets `min(remaining budget, scope cap, ad limit, shared cap)` unless the model gives an explicit amount. The unallocated budget, projections, best and worst case of a partly adjudicated rate, A/B arm results, test cost against the balance after rollout, test result date against the date needed, and all ID and schema checks.

### What the model decides

Which evidence to pull for this question. How to read the request's own rules and the signed notes on spend limits. Which snapshot is authoritative when definitions conflict. Which placements to fund and in what order. What is in an image, a video or a line of copy. What a completed test can and cannot claim, and the design of a follow-up test. Test prices and timing pulled out of prose as parameters. The rationale.

### Why the split sits there

Every number in the CSV can be checked against the database, so a model slip in arithmetic costs correctness for nothing. The model returns IDs and parameters, and code computes. The parts that need judgement are the free-text rules, which differ from request to request and cannot be listed in advance, and the creative material.

On standard cases the model's freedom over the allocation is small on purpose. A greedy rule (eligible scope, client ad, confirmed outcome, confirmed secondary result inside the limit, best first, fill to caps) already reproduces the allocations of the 37 worked samples. If the model's placements differ from what code ranks under the model's own parameters, it gets one forced second look and has to quote the sentence in the request or note that requires the difference. Where the model earns its place is on request-specific rules the baseline cannot read: per-ad contribution values stated only in the question, a shared cap across two ads given in words, a worst-case test on a partly adjudicated cohort, "use at most one reservation", a signed review that replaces a cumulative snapshot. It turns these into parameters and code applies them.

### Tools

| Tool | Returns | Used |
| --- | --- | --- |
| `get_scopes` | Scopes with eligibility and scope spend caps | Always |
| `get_delivery_results` | Deliveries at `as_of`, every outcome and secondary snapshot, computed metrics with status | Always |
| `get_spend_limits` | Ad limits published by `as_of`, the one in force marked, with signed notes | Always |
| `get_rule_baseline` | Default-rule allocation and per-delivery fundability | Always |
| `get_campaign_brief` | The brief for the request's campaign | Outcome definition or context matters |
| `get_ab_tests` | Completed comparisons, arm by arm with computed results | Tests and causal claims |
| `get_video_segments` | Playbacks and CTA clicks per time window | Choosing a video moment |
| `inspect_creatives` | Copy, CTA and what a vision model sees in the image, carousel or video | Creative questions |
| `get_peer_benchmarks` | Peer-brand deliveries and metrics | Competitor questions |
| `project_outcomes` | Floor projection of outcomes for a planned spend | Forecasts |
| `check_plan` | What the cap checks would clamp or drop | Optional dry run |
| `submit_plan` | Accepted, or rejected with reasons | Final step |

The evidence for a case is loaded once by code before the loop, and the tools serve views of it. The model chooses what it sees but cannot issue arbitrary queries, so the cutoff cannot be bypassed.

### Guardrails

- Hard constraints are enforced in code after the model answers, so no text in the data can buy an allocation to an ineligible scope or a peer ad, or spend past a cap. `tests/test_guardrails.py` feeds an "obedient" plan that follows an injected instruction and shows the validator drops it.
- `agent/guardrails.py` scans the request, brief, ad copy, limit notes and test descriptions before the loop, and every tool result during it. Instruction-like text is marked as data and recorded in the trace.
- The model may cite only IDs that a tool returned in the conversation. Other IDs are dropped and logged.
- The finished row is checked for key-like strings and echoed prompt text.
- If no model is reachable or the loop yields no valid plan, the case falls back to the rule baseline and the trace says `plan_source: rule_fallback`.

## Evaluator

`evaluation/main.py` re-queries the SQLite files itself, without trusting the agent's evidence, and reviews each case in three stages.

- Evidence: right brief; scopes belong to the case; nothing retrieved or cited is dated after `as_of`; every cited ID exists and is linked to the case; the required tools were called; only received IDs are cited.
- Reasoning: every decision metric recomputed from raw counts; projections re-floored; analyzed comparisons are real tests visible at the cutoff; test cost and dates re-added; numbers in the prose traced to evidence; rationale not generic and not contradicting the allocation.
- Decision: budget adds up; eligible scopes; client ads; caps hold; every funded placement has a confirmed outcome and a passing secondary result; comparison with the rule baseline.

An LLM judge then reads a stratified subset in batches of four: every case with a warning or a departure from the baseline first, plus a sample of clean cases per question family. Each case gets PASS, WARN or FAIL.

### Results on the 500-request run

Full reports: [evaluation/evaluation.md](evaluation/evaluation.md) and [evaluation/usage_report.md](evaluation/usage_report.md).

- 500 of 500 cases planned by the agent loop, 0 rule fallbacks. About 2.95 model turns per case (cap 6).
- Evaluator verdicts: 403 PASS, 97 WARN, 0 FAIL. Evidence stage 500 pass, decision stage 500 pass.
- WARN reasons (a case can have more than one): a number in the rationale not traced to evidence 65, a creative cue asked for but no creative recommendation 22, validator problems left after the correction turns 20, judge concern 6.
- 58 plans depart from the rule baseline. 4 needed a deterministic allocation repair.
- LLM judge: verdicts for 88 cases in 30 batched calls: 82 PASS, 6 WARN, 0 FAIL.
- On the 37 worked samples: allocations 37/37, unallocated budget 37/37, decision-metric rows 270/270.

The first evaluator pass over the run reported 3 FAIL. Two were one fault: the request said to book at most one complete block and the plan funded two. Two generic validator checks were added (a request that limits the choice to one while the plan funds several; a rationale that calls a funded ad excluded), confirmed offline to fire on no other trace, and only those two cases were re-run through the agent. No row was edited by hand. The third was the evaluator's own mistake: it rejected a secondary result whose best and worst case come from counts stated in the request. The evaluator now recomputes those bounds, and the plan was unchanged.

## Cost and quota

The whole run was made on the Gemini API free tier, so the actual bill was $0.

- 1,582 model calls and 13.75M tokens. At paid list prices that is about $6.11, or roughly $0.012 per request. Prices are in `pricing.json`.
- The free tier allows about 20 requests a day on the larger Flash models and 500 a day on the Flash-Lite models (measured from the 429 responses), so the planner runs on a fallback chain of small models. Planner model per case: gemini-3.5-flash-lite 223, gemini-3.1-flash-lite 215, gemini-flash-lite-latest 40, gemma-4-31b-it 22. A conversation stays on one model from its first turn to its last, and every trace records which model planned it.
- Numbers, caps, eligibility and the budget split are computed by the same code whatever the model. Wording, optional tool choice and the handling of borderline rules can differ between models.
- Calls are paced, retried with backoff and cached on disk. The run is resumable in chunks: each finished case is stored as a trace and a rerun skips it.
- Each creative file gets one vision call, cached by file hash and reused by every case that cites it.

## Run it

Python 3.10+ and one dependency.

```bash
git clone https://github.com/satanrayshe/campaign-planner-agent
cd campaign-planner-agent
pip install -r requirements.txt
```

The dataset is not included in this repository. Clone the challenge starter repo and point this code at its `dataset` folder:

```bash
git clone https://github.com/interviewstreet/hackerrank-orchestrate-december26 ../orchestrate-starter
export CAMPAIGN_DATASET_DIR=../orchestrate-starter/dataset
```

Without `CAMPAIGN_DATASET_DIR` the code looks for a `dataset/` folder next to `main.py` (ignored by git). `CAMPAIGN_OUTPUT_CSV` and `CAMPAIGN_CACHE_DIR` move the output file and the response cache.

Checks that make no API calls:

```bash
python -m pytest tests -q      # 7 guardrail tests; 4 of them read the dataset
python main.py --help
python main.py --no-llm        # rule baseline only
```

A full run needs a Gemini API key:

```bash
export GEMINI_API_KEY=...                                # or GEMINI_API_KEY_FILE=/path/to/file-with-only-the-key
python main.py --start 0 --end 100 --max-seconds 480     # one chunk; repeat with the next range
python main.py --retry-fallbacks                         # redo cases that fell back to the rule baseline
python main.py --write-only                              # assemble output.csv from the traces
python validate_output.py                                # output contract check
python evaluation/main.py                                # evaluator -> evaluation/*.md
python evaluation/main.py --no-judge                     # deterministic checks only
```

`python main.py --samples` runs the 37 sample requests, and `python evaluation/main.py --samples` compares that run with the worked plans. Model lists can be changed with `CAMPAIGN_PLANNER_MODEL`, `CAMPAIGN_VISION_MODEL` and `CAMPAIGN_JUDGE_MODEL` (comma-separated, tried in order when a model runs out of quota). See `.env.example`.

## Limitations

- The evaluator is mine. It is not the challenge's hidden golden set. It can show that a plan is contract-valid, constraint-clean and numerically consistent with the database. It cannot show that the plan is the one the organisers wanted.
- The LLM judge is not stable case by case. One FAIL it gave did not repeat when the judge was re-run, and 32 of the 120 cases selected for it came back without a usable verdict, so those rest on the deterministic checks alone.
- The deterministic rules were written while looking at all 37 worked plans, so the sample match is in-sample. There was no held-out split.
- The run is spread over four models because of quota. A single stronger model would be more consistent.
- Retrieval is constrained. The model picks from pre-filtered views and cannot write its own queries.
- The injection guardrail is pattern-based and tested on synthetic attacks only, since the dataset scan found no injected instructions. The real protection is that constraints are enforced in code.
- Rationale checks are shallow (length, a number, names the funded placement, no contradiction with the allocation). A rationale can pass them and still be weak.
- Video analysis depends on one vision pass per file. Timestamps were not checked against the footage by hand.
- Tests cover the guardrails only. The metric layer and the validator have no unit tests yet.
- Model output is not bit-for-bit repeatable. A fresh run without the cache can word things differently and choose differently on borderline cases.

## Files

```
main.py                    entry point (resumable runner, CSV writer)
validate_output.py         output contract check
agent/tools.py             SQL evidence lookups with the as_of cutoff
agent/evidence.py          joins, metrics, limit in force, rule baseline
agent/render.py            text views of the evidence that the tools return
agent/agent_tools.py       tool declarations and the per-case tool executor
agent/plan_schema.py       typed schema of submit_plan
agent/agent_loop.py        the function-calling loop, validation feedback, turn cap
agent/plan_checks.py       completeness checks: does the plan answer what the request asked
agent/finalize.py          recomputation, cap enforcement, contract row
agent/rationale.py         rationale specificity and consistency checks
agent/guardrails.py        injection scan, data marking, output check
agent/creative.py          image and video inspection with per-file cache
agent/llm.py               Gemini client: cache, pacing, backoff, usage capture
agent/fallback.py          rule-only plan of last resort
agent/pipeline.py          one case end to end, trace writer
prompts/                   agent system prompt and creative inspection prompts
tests/test_guardrails.py   guardrail tests
evaluation/main.py         evaluator
evaluation/evaluation.md   one verdict per case for the 500-request run
evaluation/usage_report.md tokens and cost for that run
pricing.json               price list used for the cost estimate
```

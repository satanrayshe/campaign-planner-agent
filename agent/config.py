"""Paths and runtime settings. No secrets live here; the API key is read at call time."""
from __future__ import annotations

import os
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
DATASET_DIR = Path(os.environ.get("CAMPAIGN_DATASET_DIR", CODE_DIR / "dataset"))
OUTPUT_CSV = Path(os.environ.get("CAMPAIGN_OUTPUT_CSV", CODE_DIR / "output.csv"))
CACHE_DIR = Path(os.environ.get("CAMPAIGN_CACHE_DIR", CODE_DIR / ".cache"))
TRACE_DIR = CODE_DIR / "traces"
PROMPT_DIR = CODE_DIR / "prompts"

OUTPUT_HEADER = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]

# Model choices can be overridden from the environment without touching code.
PLANNER_MODEL = os.environ.get("CAMPAIGN_PLANNER_MODEL", "gemini-3.5-flash,gemini-3-flash-preview,gemini-3.1-flash-lite,gemini-3.5-flash-lite")
VISION_MODEL = os.environ.get("CAMPAIGN_VISION_MODEL", "gemini-3.5-flash,gemini-3-flash-preview,gemini-3.1-flash-lite,gemini-3.5-flash-lite")
JUDGE_MODEL = os.environ.get("CAMPAIGN_JUDGE_MODEL", "gemini-3.1-flash-lite,gemini-3.5-flash-lite")

# Seconds to wait between calls to the same model (free-tier pacing).
MIN_CALL_INTERVAL_S = float(os.environ.get("CAMPAIGN_MIN_CALL_INTERVAL_S", "6.5"))
MAX_RETRIES = int(os.environ.get("CAMPAIGN_MAX_RETRIES", "6"))

# Thinking budget for the planner call ("auto" leaves the model default).
_tb = os.environ.get("CAMPAIGN_PLANNER_THINKING_BUDGET", "4096")
PLANNER_THINKING_BUDGET = None if _tb == "auto" else int(_tb)
_jb = os.environ.get("CAMPAIGN_JUDGE_THINKING_BUDGET", "1024")
JUDGE_THINKING_BUDGET = None if _jb == "auto" else int(_jb)

# Hard cap on model turns per case in the agent loop; tools are switched off on the last turn.
AGENT_MAX_TURNS = int(os.environ.get("CAMPAIGN_AGENT_MAX_TURNS", "6"))

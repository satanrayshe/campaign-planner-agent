"""Creative inspection tool: copy from the catalog, image/video analysis by Gemini.

Each media asset is analysed at most once: results are cached on disk by the
hash of the file bytes (plus prompt), and reused by every case that cites it.
"""
from __future__ import annotations

import json
import sqlite3
from functools import lru_cache
from pathlib import Path

from . import config, llm
from .tools import media_files


def _fmt_s(ms: int) -> str:
    return f"{ms / 1000:g}"


@lru_cache(maxsize=None)
def segment_windows_for_media(media_path: str) -> tuple[tuple[int, int], ...]:
    """All distinct reporting windows recorded for any delivery of ads using this video."""
    con = sqlite3.connect(str(config.DATASET_DIR / "ads.sqlite"))
    ad_ids = [r[0] for r in con.execute("select ad_id from ads where media_path=?", (media_path,))]
    con.close()
    if not ad_ids:
        return ()
    con = sqlite3.connect(str(config.DATASET_DIR / "delivery_report.sqlite"))
    q = ",".join("?" * len(ad_ids))
    dids = [r[0] for r in con.execute(f"select delivery_id from delivery_report where ad_id in ({q})", ad_ids)]
    con.close()
    if not dids:
        return ()
    con = sqlite3.connect(str(config.DATASET_DIR / "video_segment_metrics.sqlite"))
    wins = set()
    for i in range(0, len(dids), 500):
        chunk = dids[i:i + 500]
        q = ",".join("?" * len(chunk))
        for a, b in con.execute(
                f"select distinct segment_start_ms, segment_end_ms from video_segment_metrics where delivery_id in ({q})", chunk):
            wins.add((a, b))
    con.close()
    return tuple(sorted(wins))


def analyze_media(media_path: str) -> dict:
    """Return {"analysis": {...}|None, "llm": call-record|None, "status": str} for one catalog media_path."""
    files = media_files(media_path)
    if not files:
        return {"analysis": None, "llm": None, "status": "no media (text-only ad)" if not media_path else "media file missing"}
    is_video = files[0].suffix.lower() in (".mp4", ".mov", ".webm")
    if is_video:
        wins = segment_windows_for_media(media_path)
        wtxt = "; ".join(f"{_fmt_s(a)}-{_fmt_s(b)}" for a, b in wins) or "none recorded"
        prompt = (config.PROMPT_DIR / "creative_video.md").read_text(encoding="utf-8").replace("{WINDOWS}", wtxt)
    else:
        prompt = (config.PROMPT_DIR / "creative_image.md").read_text(encoding="utf-8")
    models = [m.strip() for m in config.VISION_MODEL.split(",") if m.strip()]
    try:
        rec = llm.generate(models, "", prompt, media=files, json_mode=True, temperature=0.0,
                           max_output_tokens=6000, thinking_budget=0, purpose="creative_analysis")
    except llm.LLMUnavailable as exc:
        return {"analysis": None, "llm": None, "status": f"vision model unavailable: {exc}"}
    try:
        analysis = llm.parse_json(rec["text"])
    except (json.JSONDecodeError, ValueError):
        analysis = {"raw": rec["text"][:3000]}
    if isinstance(analysis, list):  # some responses wrap the object, or return one object per frame
        dicts = [x for x in analysis if isinstance(x, dict)]
        analysis = dicts[0] if len(dicts) == 1 else {"kind": "carousel", "summary": None, "frames": dicts}
    if not isinstance(analysis, dict):
        analysis = {"raw": rec["text"][:3000]}
    return {"analysis": analysis, "llm": _call_ref(rec, media_path), "status": "ok"}


def _call_ref(rec: dict, media_path: str) -> dict:
    return {"purpose": "creative_analysis", "media_path": media_path, "model": rec["model"],
            "cache_key": rec["cache_key"], "served_from_cache": rec["cached"], "usage": rec["usage"]}


def compact_analysis(a: dict | None, limit: int = 2200) -> str:
    """Short text form of a creative analysis for the planner prompt."""
    if not a:
        return ""
    try:
        return _compact(a, limit)
    except (AttributeError, TypeError, KeyError):  # unexpected shape: pass the JSON through
        return json.dumps(a, ensure_ascii=False)[:limit]


def _compact(a: dict, limit: int) -> str:
    if "raw" in a:
        return a["raw"][:limit]
    lines = []
    if a.get("kind") == "video":
        lines.append(f"video {a.get('duration_s')}s: {a.get('summary')}")
        for s in a.get("scenes", [])[:14]:
            txt = " | text: " + "; ".join(s.get("on_screen_text") or []) if s.get("on_screen_text") else ""
            aud = f" | audio: {s.get('audio')}" if s.get("audio") else ""
            lines.append(f"  {s.get('start')}-{s.get('end')}: {s.get('visual')}{txt}{aud}")
        fp = a.get("first_product_or_demo") or {}
        if fp:
            lines.append(f"  first product/demo at {fp.get('at')}: {fp.get('what')}")
        cta = a.get("cta_or_offer") or {}
        if cta:
            lines.append(f"  CTA/offer at {cta.get('at')}: {cta.get('what')}")
        for w in a.get("windows", [])[:12]:
            lines.append(f"  window {w.get('window')}s: {w.get('what')}")
    else:
        lines.append(f"{a.get('kind', 'image')}: {a.get('summary')}")
        for f in a.get("frames", [])[:8]:
            lines.append(f"  frame {f.get('frame')}: {f.get('scene')}")
            if f.get("on_image_text"):
                lines.append("    text: " + " / ".join(str(t) for t in f["on_image_text"]))
            els = [f"{e.get('what')} [{'-'.join(str(x) for x in (e.get('vertical_band_pct') or []))}%]"
                   for e in (f.get("elements") or [])[:10]]
            if els:
                lines.append("    layout (top-bottom % of height): " + "; ".join(els))
            if f.get("offer_or_cta_in_image"):
                lines.append(f"    offer/CTA in image: {f['offer_or_cta_in_image']}")
    names = a.get("brand_or_place_names") or [n for f in a.get("frames", []) for n in (f.get("brand_or_place_names") or [])]
    if names:
        lines.append("  names shown: " + ", ".join(dict.fromkeys(str(n) for n in names)))
    for d in (a.get("notable_details") or [])[:5]:
        lines.append(f"  detail: {d}")
    return "\n".join(lines)[:limit]

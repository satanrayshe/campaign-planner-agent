"""Evidence tools.

Every tool takes the request's ``as_of`` date and never returns a record that
was published after it. Each call is appended to the per-case trace so the
evaluator can replay which records the agent actually saw.
"""
from __future__ import annotations

import csv
import re
import sqlite3
from pathlib import Path
from typing import Any

from . import config


def _rows(db: str, sql: str, args: tuple = ()) -> list[dict]:
    con = sqlite3.connect(str(config.DATASET_DIR / db))
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, args)]
    finally:
        con.close()


def _in(n: int) -> str:
    return ",".join("?" * n)


def _num(i: str) -> int:
    m = re.search(r"(\d+)$", i or "")
    return int(m.group(1)) if m else 0


def load_requests(path: Path | None = None) -> list[dict]:
    path = path or (config.DATASET_DIR / "marketing_requests.csv")
    with open(path, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


class Toolbox:
    """Tools bound to one request. ``calls`` is the tool-call trace."""

    def __init__(self, request: dict):
        self.request = request
        self.case_id = request["case_id"]
        self.campaign_id = request["campaign_id"]
        self.as_of = request["as_of"]
        self.calls: list[dict] = []

    def _log(self, tool: str, args: dict, ids: list[str], note: str = "") -> None:
        self.calls.append({"tool": tool, "args": args, "returned_ids": ids, "note": note})

    # --- brief -----------------------------------------------------------
    def get_brief(self) -> dict:
        """Find the brief whose Campaign ID line matches the request."""
        found = None
        for p in sorted((config.DATASET_DIR / "campaign_briefs").glob("*.md")):
            text = p.read_text(encoding="utf-8")
            m = re.search(r"\*\*Campaign ID\*\*\s*`([^`]+)`", text)
            if m and m.group(1) == self.campaign_id:
                found = {"brief_file": p.name, "campaign_id": self.campaign_id, "text": text}
                break
        self._log("get_brief", {"campaign_id": self.campaign_id},
                  [found["brief_file"]] if found else [], "" if found else "no brief matched")
        return found or {"brief_file": None, "campaign_id": self.campaign_id, "text": ""}

    # --- scopes ----------------------------------------------------------
    def get_scopes(self) -> list[dict]:
        rows = _rows("case_scopes.sqlite", "select * from case_scopes where case_id=?", (self.case_id,))
        rows.sort(key=lambda r: _num(r["scope_id"]))
        self._log("get_scopes", {"case_id": self.case_id}, [r["scope_id"] for r in rows])
        return rows

    # --- ads ---------------------------------------------------------------
    def get_ads(self) -> list[dict]:
        rows = _rows("ads.sqlite", "select * from ads where campaign_id=?", (self.campaign_id,))
        rows.sort(key=lambda r: _num(r["ad_id"]))
        self._log("get_ads", {"campaign_id": self.campaign_id}, [r["ad_id"] for r in rows])
        return rows

    # --- deliveries --------------------------------------------------------
    def get_deliveries(self, scope_ids: list[str]) -> list[dict]:
        if not scope_ids:
            return []
        rows = _rows("delivery_report.sqlite",
                     f"select * from delivery_report where scope_id in ({_in(len(scope_ids))}) and delivery_date<=?",
                     (*scope_ids, self.as_of))
        rows.sort(key=lambda r: _num(r["delivery_id"]))
        excluded = _rows("delivery_report.sqlite",
                         f"select delivery_id from delivery_report where scope_id in ({_in(len(scope_ids))}) and delivery_date>?",
                         (*scope_ids, self.as_of))
        self._log("get_deliveries", {"scope_ids": scope_ids, "as_of": self.as_of},
                  [r["delivery_id"] for r in rows],
                  f"{len(excluded)} deliveries dated after as_of were excluded" if excluded else "")
        return rows

    def get_peer_deliveries(self, peer_ad_ids: list[str]) -> list[dict]:
        """Peer-ad deliveries (benchmark context only), joined to their scope."""
        if not peer_ad_ids:
            return []
        rows = _rows("delivery_report.sqlite",
                     f"select * from delivery_report where ad_id in ({_in(len(peer_ad_ids))}) and delivery_date<=?",
                     (*peer_ad_ids, self.as_of))
        scopes = {}
        if rows:
            sids = sorted({r["scope_id"] for r in rows})
            for s in _rows("case_scopes.sqlite", f"select * from case_scopes where scope_id in ({_in(len(sids))})", tuple(sids)):
                scopes[s["scope_id"]] = s
        out = []
        for r in rows:
            s = scopes.get(r["scope_id"], {})
            # A peer delivery belongs to this request's context only when its scope is
            # a shared peer scope (no case) or one of this case's own scopes.
            if s.get("case_id") not in (None, self.case_id):
                continue
            r = dict(r)
            r["scope"] = s
            out.append(r)
        out.sort(key=lambda r: _num(r["delivery_id"]))
        self._log("get_peer_deliveries", {"ad_ids": peer_ad_ids, "as_of": self.as_of}, [r["delivery_id"] for r in out])
        return out

    # --- outcomes ----------------------------------------------------------
    def get_outcome_reports(self, delivery_ids: list[str]) -> list[dict]:
        if not delivery_ids:
            return []
        q = f"select * from outcome_reports where delivery_id in ({_in(len(delivery_ids))})"
        allrows = _rows("outcome_reports.sqlite", q, tuple(delivery_ids))
        rows = [r for r in allrows if r["reported_on"] <= self.as_of]
        late = [r["report_id"] for r in allrows if r["reported_on"] > self.as_of]
        rows.sort(key=lambda r: _num(r["report_id"]))
        self._log("get_outcome_reports", {"delivery_ids": delivery_ids, "as_of": self.as_of},
                  [r["report_id"] for r in rows],
                  f"{len(late)} reports published after as_of were excluded" if late else "")
        return rows

    def get_secondary_reports(self, delivery_ids: list[str]) -> list[dict]:
        if not delivery_ids:
            return []
        q = f"select * from secondary_reports where delivery_id in ({_in(len(delivery_ids))})"
        allrows = _rows("secondary_reports.sqlite", q, tuple(delivery_ids))
        rows = [r for r in allrows if r["reported_on"] <= self.as_of]
        late = [r["report_id"] for r in allrows if r["reported_on"] > self.as_of]
        rows.sort(key=lambda r: _num(r["report_id"]))
        self._log("get_secondary_reports", {"delivery_ids": delivery_ids, "as_of": self.as_of},
                  [r["report_id"] for r in rows],
                  f"{len(late)} reports published after as_of were excluded" if late else "")
        return rows

    # --- limits ------------------------------------------------------------
    def get_ad_limits(self, scope_ids: list[str]) -> list[dict]:
        if not scope_ids:
            return []
        allrows = _rows("ad_limits.sqlite",
                        f"select * from ad_limits where scope_id in ({_in(len(scope_ids))})", tuple(scope_ids))
        rows = [r for r in allrows if r["reported_on"] <= self.as_of]
        late = [r["limit_id"] for r in allrows if r["reported_on"] > self.as_of]
        rows.sort(key=lambda r: _num(r["limit_id"]))
        self._log("get_ad_limits", {"scope_ids": scope_ids, "as_of": self.as_of}, [r["limit_id"] for r in rows],
                  f"{len(late)} limits published after as_of were excluded" if late else "")
        return rows

    # --- A/B tests ---------------------------------------------------------
    def get_ab_tests(self, delivery_ids: list[str]) -> list[dict]:
        if not delivery_ids:
            return []
        hit = _rows("ab_tests.sqlite",
                    f"select distinct comparison_id from ab_tests where delivery_id in ({_in(len(delivery_ids))})",
                    tuple(delivery_ids))
        cids = [h["comparison_id"] for h in hit]
        if not cids:
            self._log("get_ab_tests", {"delivery_ids": delivery_ids, "as_of": self.as_of}, [])
            return []
        allrows = _rows("ab_tests.sqlite", f"select * from ab_tests where comparison_id in ({_in(len(cids))})", tuple(cids))
        rows = [r for r in allrows if r["reported_on"] <= self.as_of]
        late = sorted({r["comparison_id"] for r in allrows if r["reported_on"] > self.as_of})
        rows.sort(key=lambda r: (_num(r["comparison_id"]), r["arm_id"], _num(r["delivery_id"])))
        self._log("get_ab_tests", {"delivery_ids": delivery_ids, "as_of": self.as_of},
                  sorted({r["comparison_id"] for r in rows}, key=_num),
                  f"comparisons reported after as_of were excluded: {late}" if late else "")
        return rows

    # --- video segments ----------------------------------------------------
    def get_video_segments(self, delivery_ids: list[str]) -> list[dict]:
        if not delivery_ids:
            return []
        allrows = _rows("video_segment_metrics.sqlite",
                        f"select * from video_segment_metrics where delivery_id in ({_in(len(delivery_ids))})",
                        tuple(delivery_ids))
        rows = [r for r in allrows if r["reported_on"] <= self.as_of]
        rows.sort(key=lambda r: (_num(r["delivery_id"]), r["segment_start_ms"]))
        self._log("get_video_segments", {"delivery_ids": delivery_ids, "as_of": self.as_of},
                  [r["segment_report_id"] for r in rows],
                  f"{len(allrows) - len(rows)} segment reports after as_of were excluded" if len(allrows) != len(rows) else "")
        return rows


def media_files(media_path: str) -> list[Path]:
    """Resolve an ad's media_path (one file, or newline-separated carousel frames)."""
    out = []
    for part in (media_path or "").splitlines():
        part = part.strip()
        if part:
            p = config.DATASET_DIR / part
            if p.is_file():
                out.append(p)
    return out

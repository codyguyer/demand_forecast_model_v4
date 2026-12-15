"""Shared preflight / orchestration helpers for the v4 forecast pipeline (Phase B
of the Codex-portability work).

This mirrors the DPC ``ops_lib`` so any agent (Codex or Claude) drives the v4
pipeline through one identical, self-guarding code path instead of re-deriving the
orchestration from slash-command prose. The key job here is STREAMING: run each
long stage foreground+unbuffered and tee it to a log, so an agent WITHOUT a
Monitor tool (Codex) still sees live progress and a machine-readable status line.

Design rules (identical to the DPC module):
- No side effects on import; pure helpers.
- Never print environment variables or secrets (agent logs can capture inherited
  env vars). Callers pass explicit commands; this module adds nothing.
- Stdlib only, so it runs under whatever interpreter drives the pipeline.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Sequence

# Lines the v4 stages emit routinely that must NOT be read as failures. Matched
# case-insensitively as substrings. The Stage-1 Smart View / Excel COM startup
# race is a known transient the command prose documents; it is only benign as a
# WARN-and-retry, so we down-rank it but the caller still gates on the exit code.
BENIGN_PATTERNS = (
    "still running after Quit(); forcing termination",
    "Warning: failed to close",
    "forcing termination",
    "[WARN] Failed to load stage metrics",
)


class ProcResult:
    """Exit code + tail of a teed subprocess run."""

    __slots__ = ("returncode", "tail", "log_path", "seconds")

    def __init__(self, returncode: int, tail: List[str], log_path: Optional[str], seconds: float):
        self.returncode = returncode
        self.tail = tail
        self.log_path = log_path
        self.seconds = seconds


def is_benign(line: str) -> bool:
    low = line.lower()
    return any(p.lower() in low for p in BENIGN_PATTERNS)


def excel_processes() -> List[int]:
    """Return PIDs of any running EXCEL.EXE (Windows). Empty on non-Windows / none."""
    if not sys.platform.startswith("win"):
        return []
    try:
        out = subprocess.run(
            [
                "powershell", "-NoProfile", "-Command",
                "Get-Process EXCEL -ErrorAction SilentlyContinue | "
                "Select-Object -ExpandProperty Id",
            ],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return [int(x.strip()) for x in out.stdout.splitlines() if x.strip().isdigit()]


def assert_no_excel() -> None:
    """Raise RuntimeError with a clear instruction if Excel is running.

    Only call this for stages that drive Excel (the Essbase refresh). Forecast-only
    or ``--skip-essbase-refresh`` runs do NOT touch Excel and must not be gated on it.
    """
    pids = excel_processes()
    if pids:
        raise RuntimeError(
            "EXCEL.EXE is running (PIDs: " + ", ".join(str(p) for p in pids)
            + "). Close all Excel windows before running an Essbase-refresh stage "
            "(or use a --skip-essbase-refresh / forecast-only mode)."
        )


def _new_log_path(log_dir: Path, workflow: str) -> Path:
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return log_dir / f"{workflow}_{stamp}.log"


def run_and_tee(
    cmd: Sequence[str],
    log_dir: Path,
    workflow: str,
    *,
    cwd: Optional[Path] = None,
    tail_lines: int = 60,
    echo: bool = True,
) -> ProcResult:
    """Run ``cmd`` unbuffered, streaming stdout+stderr to the console and a log file.

    Returns exit code, the last ``tail_lines`` non-empty lines, the log path, and
    wall-clock seconds. Adds nothing to the child environment (no injected secrets).
    Uses a monotonic-free elapsed measure via the log timestamps is unnecessary; we
    just diff datetimes (Date.now-style calls are fine in a normal process).
    """
    log_path = _new_log_path(log_dir, workflow)
    tail: List[str] = []
    header = "$ " + " ".join(str(c) for c in cmd)
    if echo:
        print(header, flush=True)
    start = datetime.now()
    with open(log_path, "w", encoding="utf-8", errors="replace") as log:
        log.write(header + "\n")
        proc = subprocess.Popen(
            list(cmd),
            cwd=str(cwd) if cwd else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.rstrip("\n")
            log.write(raw)
            if echo:
                print(line, flush=True)
            if line.strip():
                tail.append(line)
                if len(tail) > tail_lines:
                    tail.pop(0)
        proc.wait()
    seconds = round((datetime.now() - start).total_seconds(), 1)
    return ProcResult(proc.returncode, tail, str(log_path), seconds)


def emit_status(status: dict) -> None:
    """Print one machine-readable ``OPS_STATUS_JSON={...}`` line for the agent."""
    print("OPS_STATUS_JSON=" + json.dumps(status, default=str), flush=True)


def confirm_destructive(flag_label: str, *, assume_yes: bool = False) -> bool:
    """Gate a destructive action (e.g. ``--actuals-mode replace_all``).

    Returns True only if explicitly confirmed. In a non-interactive/agent context
    (no TTY) returns False unless ``assume_yes`` is set, so an agent must pass an
    explicit opt-in rather than silently proceeding.
    """
    if assume_yes:
        return True
    if not sys.stdin or not sys.stdin.isatty():
        return False
    try:
        reply = input(
            f"About to run a DESTRUCTIVE operation ({flag_label}). Type 'yes' to proceed: "
        )
    except (EOFError, OSError):
        # No real interactive input (agent / piped context): fail closed -> STOP.
        return False
    return reply.strip().lower() == "yes"


# --- v4 output scrapers: pull the useful signals out of a stage's captured tail ---

_RUN_ID_RE = re.compile(r"Pipeline run_id:\s*(RUN_\S+)")
_COMPLETED_RE = re.compile(r"Completed pipeline run_id=(RUN_\S+)")
_CONTRACT_RE = re.compile(r"\[contract\]\s*(.+?):\s*(.+?)\s*rows for run_id=(\S+?):\s*(\d+)")
_GATE_RE = re.compile(r"\[GATE\]\s*(.+)")
# run_full_pipeline_sql.py suffixes its completion line when the forecast loaded but
# was deliberately NOT published (spike-screen hold, or the screen did not run).
_PUBLISH_HELD_RE = re.compile(r"Completed pipeline run_id=RUN_\S+ -- PUBLISH HELD")
_NOT_PUBLISHED_RE = re.compile(r"Completed pipeline run_id=RUN_\S+ -- NOT PUBLISHED")
# Any skipped publish (test target, spike hold, unscreened run) logs this line.
_EXPORT_SKIPPED_RE = re.compile(r"SKIPPING export_forecast_upload_csv")
# Flag-only stats-vs-marketing gap review (never a gate): its one summary line.
_GAP_REVIEW_RE = re.compile(
    r"\[gap-review\] SUMMARY run_id=(\S+) flagged=(\d+) compared=(\d+) snapshot=(\S+) "
    r"covered_months=(\d+)/(\d+) review=(.*)"
)


def scrape_pipeline_signals(lines: Sequence[str]) -> dict:
    """Extract run_id, completion, [contract] row counts, [GATE] breaches and the
    publish outcome from captured pipeline output. Best-effort; missing signals
    return None/empty."""
    text = "\n".join(lines)
    run_id = None
    m = _COMPLETED_RE.search(text) or _RUN_ID_RE.search(text)
    if m:
        run_id = m.group(1)
    completed = bool(_COMPLETED_RE.search(text))
    contracts = [
        {"stage": s.strip(), "object": o.strip(), "run_id": rid, "rows": int(n)}
        for (s, o, rid, n) in _CONTRACT_RE.findall(text)
    ]
    gates = [g.strip() for g in _GATE_RE.findall(text)]
    gap = None
    gm = _GAP_REVIEW_RE.search(text)
    if gm:
        gap = {
            "flagged": int(gm.group(2)),
            "compared": int(gm.group(3)),
            "snapshot": None if gm.group(4) == "none" else gm.group(4),
            "covered_months": int(gm.group(5)),
            "forecast_months": int(gm.group(6)),
            "review": gm.group(7).strip(),
        }
    return {
        "run_id": run_id,
        "completed": completed,
        "contracts": contracts,
        "gate_breaches": gates,
        "publish_held": bool(_PUBLISH_HELD_RE.search(text)),
        "not_published": bool(_NOT_PUBLISHED_RE.search(text)),
        "export_skipped": bool(_EXPORT_SKIPPED_RE.search(text)),
        "gap_review": gap,
    }

"""Lightweight append-only timing journal, with no credentials or raw output.

One suite runs sequentially against its dedicated drive. Stage wall time is
authoritative (including monitors/direct subprocesses); command totals cover
the instrumented helper calls and do not pretend to be exhaustive.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

_active = None
_SAFE_FLAGS = {
    "--sync", "--monitor", "--resync", "--resync-auth", "--single-directory",
    "--download-only", "--upload-only", "--dry-run", "--force", "--force-sync",
    "--display-running-config", "--display-sync-status", "--no-remote-delete",
    "--local-first", "--verbose",
}
_download = re.compile(r"^.*Downloading file: .* \.\.\. done\s*$", re.MULTILINE)
_upload = re.compile(r"^.*Uploading (?:new|modified) file: .* \.\.\. done\s*$", re.MULTILINE)


class TimingJournal:
    def __init__(self, context):
        global _active
        self.context = context
        self.path = context.logs_dir / "timing.jsonl"
        self.partial_path = context.logs_dir / "partial-results.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("", encoding="utf-8")
        self.partial_path.write_text("", encoding="utf-8")
        self.started = time.monotonic()
        self.stage = None
        self.stage_started = None
        self.stages = []
        self.command_count = 0
        self.retry_count = 0
        self.downloads = 0
        self.uploads = 0
        _active = self
        self._append(self.path, {"event": "suite_start", "target": context.e2e_target,
                                "run_label": context.run_label, "debug": context.debug_enabled})

    @staticmethod
    def _append(path: Path, event: dict):
        # Closing each append flushes completed events even if Actions kills
        # the suite later; do not publish an incomplete run as results.json.
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event, ensure_ascii=True, separators=(",", ":")) + "\n")

    def begin(self, stage):
        self.stage = stage
        self.stage_started = time.monotonic()
        self._append(self.path, {"event": "stage_start", "stage": stage,
                                "elapsed_seconds": round(self.stage_started - self.started, 3)})

    def finish(self, status):
        if self.stage is None:
            return None
        elapsed = round(time.monotonic() - self.stage_started, 3)
        event = {"event": "stage_end", "stage": self.stage, "status": status,
                 "duration_seconds": elapsed}
        self._append(self.path, event)
        self.stages.append(event)
        self.context.log(f"Timing {self.stage}: {elapsed:.2f}s ({status})")
        self.stage = None
        return elapsed

    def finish_case(self, case):
        if case is None:
            self.finish("interrupted")
            return
        elapsed = self.finish(case["status"])
        case.setdefault("details", {})["wall_duration_seconds"] = elapsed
        self._append(self.partial_path, {
            "id": case["id"], "name": case["name"], "status": case["status"],
            "duration_seconds": elapsed,
            "failed_scenario_ids": case.get("details", {}).get("failed_scenario_ids", []),
            "executed_scenario_ids": case.get("details", {}).get("executed_scenario_ids", []),
        })

    def command(self, command, duration, response, *, attempt=1, retry=False, label=None):
        flags = [arg for arg in command if arg in _SAFE_FLAGS]
        output = (response.stdout or "") + "\n" + (response.stderr or "")
        # A dry run can log intended operations; don't count those as transfers.
        downloads = 0 if "--dry-run" in flags else len(_download.findall(output))
        uploads = 0 if "--dry-run" in flags else len(_upload.findall(output))
        event = {
            "event": "command_end", "stage": self.stage,
            "duration_seconds": round(duration, 3), "flags": flags,
            "attempt": attempt, "retry_scheduled": retry,
            "returncode": response.returncode, "successful_download_log_entries": downloads,
            "successful_upload_log_entries": uploads,
            "timeout_diagnostics": output.count("Connection timeout") + output.count("Operation timed out"),
            "http_429_diagnostics": output.count("HTTP request returned status code 429"),
        }
        if label is not None:
            event["phase"] = label
        self._append(self.path, event)
        self.command_count += 1
        self.retry_count += int(retry)
        self.downloads += downloads
        self.uploads += uploads

    def summary(self):
        slowest = sorted(self.stages, key=lambda event: event["duration_seconds"], reverse=True)[:15]
        return {
            "suite_wall_seconds": round(time.monotonic() - self.started, 3),
            "instrumented_command_attempts": self.command_count,
            "instrumented_startup_retries": self.retry_count,
            "instrumented_successful_download_log_entries": self.downloads,
            "instrumented_successful_upload_log_entries": self.uploads,
            "slowest_stages": slowest,
            "stages": self.stages,
            "journal": str(self.path),
            "partial_case_results": str(self.partial_path),
        }


def record_command(command, duration, response, **kwargs):
    if _active is not None:
        _active.command(command, duration, response, **kwargs)

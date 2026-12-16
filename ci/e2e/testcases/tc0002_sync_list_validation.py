from __future__ import annotations

from testcases.dotfile_scenario_support import (
    HIDDEN, RESYNC, VISIBLE, expected_payload, run_with_dotfile_scenarios,
)

import hashlib
import json
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from framework.base import E2ETestCase
from framework.context import E2EContext
from framework.manifest import build_manifest, write_manifest
from framework.result import TestResult
from framework.utils import command_to_string, reset_directory, run_command, write_onedrive_config, write_text_file


FIXTURE_ROOT_NAME = "ZZ_E2E_SYNC_LIST"
CONFIG_FILE_NAME = "config"


@dataclass
class ParsedEvent:
    event_type: str
    raw_path: str
    normalised_path: str
    line: str


@dataclass
class SyncListScenario:
    scenario_id: str
    description: str
    sync_list: list[str]

    # Standard policy validation rules
    allowed_exact: list[str] = field(default_factory=list)
    allowed_prefixes: list[str] = field(default_factory=list)
    forbidden_exact: list[str] = field(default_factory=list)
    forbidden_prefixes: list[str] = field(default_factory=list)
    required_processed: list[str] = field(default_factory=list)
    required_processed_exact: list[str] = field(default_factory=list)
    required_skipped: list[str] = field(default_factory=list)
    required_skipped_exact: list[str] = field(default_factory=list)
    # Exact-path assertions: descendant rules must never reject an ancestor.
    required_non_skipped_exact: list[str] = field(default_factory=list)
    forbidden_skipped_exact: list[str] = field(default_factory=list)

    # Execution mode
    execution_mode: str = "single"

    # Phase-specific config overrides
    phase1_config_overrides: list[str] = field(default_factory=list)
    phase2_config_overrides: list[str] = field(default_factory=list)

    # Cleanup regression expectations
    expected_present_after: list[str] = field(default_factory=list)
    expected_absent_after: list[str] = field(default_factory=list)
    required_removed: list[str] = field(default_factory=list)
    forbidden_removed: list[str] = field(default_factory=list)

    def path_matches_prefix(self, path: str, prefix: str) -> bool:
        prefix = prefix.strip("/")
        if not prefix:
            return False
        return path == prefix or path.startswith(prefix + "/")

    def is_forbidden(self, path: str) -> bool:
        path = path.strip("/")

        if path in [item.strip("/") for item in self.forbidden_exact]:
            return True

        for prefix in self.forbidden_prefixes:
            if self.path_matches_prefix(path, prefix):
                return True

        return False

    def is_allowed_non_skip(self, path: str) -> bool:
        path = path.strip("/")

        if self.is_forbidden(path):
            return False

        if path in [item.strip("/") for item in self.allowed_exact]:
            return True

        for prefix in self.allowed_prefixes:
            if self.path_matches_prefix(path, prefix):
                return True

        return False

    def is_allowed_container(self, path: str) -> bool:
        path = path.strip("/")

        if path == FIXTURE_ROOT_NAME:
            return True

        for item in self.allowed_exact:
            item = item.strip("/")
            if item.startswith(path + "/"):
                return True

        for prefix in self.allowed_prefixes:
            prefix = prefix.strip("/")
            if prefix.startswith(path + "/"):
                return True

        return False


class TestCase0002SyncListValidation(E2ETestCase):
    """
    Test Case 0002: sync_list inclusion/exclusion and rule-order conformance.

    PRIMARY OBJECTIVE: Given each scenario's exact, ordered sync_list rules,
    confirm that the client applies inclusion, exclusion, precedence, and path
    matching as configured. Included files/directories must be selected for
    synchronisation; excluded ones must not be synchronised merely because an
    ancestor or another rule is included. Ancestors needed to reach an included
    descendant may still be traversed. Each scenario specifies the expected
    path-level decisions, including rule-order, wildcard and trailing-slash
    edge cases where applicable.

    The --resync and --resync-auth flags provide a deterministic execution
    baseline. TC0002 is NOT a database-lifecycle or resync-requirement test;
    the presence of those flags is not a failure of this test's objective.
    The download_only + cleanup_local_files scenarios test the consequences of
    sync_list scope for local preservation/removal, not a separate policy that
    overrides sync_list inclusion or exclusion.

    ASSERTION / EVIDENCE SCOPE:
      * single: verify actual client processing and skip decisions for named
        fixture paths through emitted events; these are selection-policy
        assertions, not independent remote-content verification.
      * cleanup_regression: seed without selection rules, then apply ordered
        restrictions; validate client decisions and pre/post local state,
        including protection of excluded paths and removal where required.
        The Issue #3655 cases reproduce the reported trailing-slash problem.
      * root_files_contract: verify selection effects with real upload and
        fresh-download content checks for sync_root_files on/off.

    An audit must evaluate each scenario's configured rules, effective options,
    observed client decisions, and the outcome evidence that mode captures.
    Do not treat a PASS from a log-based policy scenario as proof of an
    independent remote readback; do not grade TC0002 against unrelated
    persistent-database lifecycle requirements.
    """

    case_id = "0002"
    name = "sync_list validation"
    description = "Validate ordered sync_list inclusion/exclusion rules and selected-path outcomes"


    EVENT_PATTERNS = [
        (
            "skip",
            re.compile(r"^(?:DEBUG:\s+)?Skipping path - excluded by sync_list config: (.+)$"),
        ),
        (
            "skip",
            re.compile(r"^(?:DEBUG:\s+)?Skipping file - excluded by sync_list config: (.+)$"),
        ),
        (
            "include_dir",
            re.compile(r"^(?:DEBUG:\s+)?Including path - included by sync_list config: (.+)$"),
        ),
        (
            "include_file",
            re.compile(r"^(?:DEBUG:\s+)?Including file - included by sync_list config: (.+)$"),
        ),
        (
            "retain_existing",
            re.compile(r"^(?:DEBUG:\s+)?Path already marked for retention - retaining path: (.+)$"),
        ),
        # Cleanup retention reports a protection/decision, not affirmative
        # sync_list processing. Match current production messages but do not
        # let them satisfy required_processed assertions.
        *[
            ("retain_cleanup", re.compile(r"^(?:DEBUG:\s+)?" + re.escape(prefix) + r" (.+)$"))
            for prefix in (
                "Retaining local child tracked in database during cleanup:",
                "Retaining local symbolic link during cleanup:",
                "Retaining local child excluded by client-side filtering during cleanup:",
                "Path retained outside cleanup scope:",
                "Parent path retained outside cleanup scope:",
                "Parent path found in database - retain path:",
                "Parent path retained because child path is retained:",
                "Retaining local synchronisation root; never a cleanup target:",
            )
        ],
        (
            "retain_sync_root_file",
            re.compile(
                r"^(?:DEBUG:\s+)?Path retained due to 'sync_root_files' override for logical root file: (.+)$"
            ),
        ),
        (
            "upload_file",
            re.compile(r"^(?:DEBUG:\s+)?Uploading new file: (.+?) \.\.\."),
        ),
        (
            "create_remote_dir",
            re.compile(
                r"^(?:DEBUG:\s+)?OneDrive Client requested to create this directory online: (.+)$"
            ),
        ),
    ]

    # The cleanup walker can report an earlier retention decision again.
    # This is not affirmative sync_list processing (or evidence of deletion).
    NON_PROCESSING_EVENTS = frozenset({"skip", "retain_existing", "retain_cleanup"})

    REMOVAL_PATTERNS = [
        (
            "remove_local_file",
            re.compile(r"^(?:DEBUG:\s+)?Removing local file: (.+)$"),
        ),
        (
            "remove_local_dir",
            re.compile(r"^(?:DEBUG:\s+)?Removing local directory: (.+)$"),
        ),
        (
            "attempt_remove_local_file",
            re.compile(r"^(?:DEBUG:\s+)?Attempting removal of local file: (.+)$"),
        ),
        (
            "attempt_remove_local_dir",
            re.compile(r"^(?:DEBUG:\s+)?Attempting removal of local directory: (.+)$"),
        ),
        (
            "removed_local_file",
            re.compile(r"^(?:DEBUG:\s+)?Removed local file: (.+)$"),
        ),
        (
            "removed_local_dir",
            re.compile(r"^(?:DEBUG:\s+)?Removed local directory: (.+)$"),
        ),
        (
            "remove_parent_local_dir",
            re.compile(r"^(?:DEBUG:\s+)?Removing parental local directory: (.+)$"),
        ),
    ]

    def _refresh_tree_mtimes(self, root: Path) -> None:
        now = None
        for path in sorted(root.rglob("*"), reverse=True):
            os.utime(path, now)
        os.utime(root, now)

    def run(self, context: E2EContext) -> TestResult:
        return run_with_dotfile_scenarios(
            self, context, self._run_original,
            {"SL-0050": ("Broad sync_list inclusion respects skip_dotfiles", self._dotfiles_sync_list),
                 "SL-0051": ("Explicit directory exclusion and skip_dotfiles remain independent", self._dotfiles_explicit_exclusion)},
        )

    def _dotfiles_sync_list(self, f):
        self._dotfiles_selection(f, explicit_exclusion=False)

    def _dotfiles_explicit_exclusion(self, f):
        self._dotfiles_selection(f, explicit_exclusion=True)

    def _dotfiles_selection(self, f, *, explicit_exclusion):
        """A broad selection must not override skip_dotfiles. Explicit excludes
        are a control, not a proposed policy for explicitly included dot paths."""
        f.configure("subject", skip=True)
        if explicit_exclusion:
            write_text_file(f.conf("subject") / "sync_list",
                            f"!.dotdir/*\n/{f.name}\n")
        files = {**VISIBLE, **HIDDEN}
        f.populate("subject", files)
        f.assert_payload(f.snapshot("before"), files, "local baseline")
        f.sync("subject_initial", "subject", *RESYNC)
        f.assert_payload(f.snapshot("after"), files, "local data preserved")
        f.assert_tracked(f.database("after"), VISIBLE, "selected records")
        remote, _ = f.verify("after")
        f.assert_payload(remote, VISIBLE, "remote selected data only")

    def _run_original(self, context: E2EContext) -> TestResult:
        layout = self.prepare_case_layout(
            context,
            case_dir_name=f"tc{self.case_id}",
            ensure_refresh_token=False,
        )
        case_work_dir = layout.work_dir
        case_log_dir = layout.log_dir
        state_dir = layout.state_dir

        fixture_root = case_work_dir / "fixture"
        sync_root = case_work_dir / "syncroot"

        context.ensure_refresh_token_available()
        self._create_fixture_tree(fixture_root)

        scenarios = [
            scenario for scenario in self._build_scenarios()
            if context.should_run_scenario(self.case_id, scenario.scenario_id)
        ]

        failures: list[str] = []
        all_artifacts: list[str] = []

        for scenario in scenarios:
            context.log(
                f"Running Test Case {self.case_id} scenario {scenario.scenario_id}: "
                f"{scenario.description}"
            )

            scenario_dir = state_dir / scenario.scenario_id
            scenario_log_dir = case_log_dir / scenario.scenario_id
            config_dir = case_work_dir / f"config-{scenario.scenario_id}"

            reset_directory(scenario_dir)
            reset_directory(scenario_log_dir)
            reset_directory(config_dir)
            reset_directory(sync_root)

            copied_refresh_token = context.bootstrap_config_dir(config_dir)

            config_path = config_dir / CONFIG_FILE_NAME
            existing_config_text = (
                config_path.read_text(encoding="utf-8") if config_path.exists() else ""
            )
            base_config_text = self._build_base_config_text(existing_config_text)
            write_text_file(config_path, base_config_text)

            context.log(
                f"Scenario {scenario.scenario_id} bootstrapped config dir: {config_dir}"
            )
            context.log(
                f"Scenario {scenario.scenario_id} wrote tc0002 base config: {config_path}"
            )

            shutil.copytree(fixture_root, sync_root, dirs_exist_ok=True)
            
            self._refresh_tree_mtimes(sync_root)

            sync_list_path = config_dir / "sync_list"
            metadata_file = scenario_dir / "metadata.txt"
            actual_manifest_file = scenario_dir / "actual_manifest.txt"
            diff_file = scenario_dir / "diff.txt"

            metadata_lines = [
                f"scenario_id={scenario.scenario_id}",
                f"description={scenario.description}",
                f"config_dir={config_dir}",
                f"config_path={config_path}",
                f"refresh_token_path={copied_refresh_token}",
                f"execution_mode={scenario.execution_mode}",
            ]

            all_artifacts.extend(
                [
                    str(config_path),
                    str(sync_list_path),
                    str(metadata_file),
                    str(actual_manifest_file),
                ]
            )

            if scenario.execution_mode == "root_files_contract":
                diffs, artifacts, extra_metadata = self._run_root_files_contract(
                    context, scenario, sync_root, config_dir, config_path,
                    base_config_text, sync_list_path, scenario_dir, scenario_log_dir,
                )
            elif scenario.execution_mode == "cleanup_regression":
                diffs, artifacts, extra_metadata = self._run_cleanup_regression_scenario(
                    context=context,
                    scenario=scenario,
                    sync_root=sync_root,
                    config_dir=config_dir,
                    config_path=config_path,
                    base_config_text=base_config_text,
                    sync_list_path=sync_list_path,
                    scenario_dir=scenario_dir,
                    scenario_log_dir=scenario_log_dir,
                )
            else:
                diffs, artifacts, extra_metadata = self._run_standard_scenario(
                    context=context,
                    scenario=scenario,
                    sync_root=sync_root,
                    config_dir=config_dir,
                    config_path=config_path,
                    base_config_text=base_config_text,
                    sync_list_path=sync_list_path,
                    scenario_dir=scenario_dir,
                    scenario_log_dir=scenario_log_dir,
                )

            all_artifacts.extend(artifacts)
            metadata_lines.extend(extra_metadata)
            write_text_file(metadata_file, "\n".join(metadata_lines) + "\n")

            actual_manifest = build_manifest(sync_root)
            write_manifest(actual_manifest_file, actual_manifest)

            if diffs:
                write_text_file(diff_file, "\n".join(diffs) + "\n")
                all_artifacts.append(str(diff_file))

                failure_message = f"{scenario.scenario_id}: " + "; ".join(diffs)
                failures.append(failure_message)
                context.log(f"Scenario {scenario.scenario_id} FAILED: {failure_message}")
            else:
                context.log(f"Scenario {scenario.scenario_id} PASSED")

        details = {
            "scenario_count": len(scenarios),
            "executed_scenario_ids": [scenario.scenario_id for scenario in scenarios],
            "failed_scenarios": len(failures),
            "failed_scenario_ids": [failure.split(":", 1)[0] for failure in failures],
        }

        if failures:
            reason = (
                f"{len(failures)} of {len(scenarios)} sync_list scenarios failed: "
                + ", ".join(failure.split(":")[0] for failure in failures)
            )
            details["failures"] = failures
            return self.fail_result(
                case_id=self.case_id,
                name=self.name,
                reason=reason,
                artifacts=all_artifacts,
                details=details,
            )

        return self.pass_result(
            case_id=self.case_id,
            name=self.name,
            artifacts=all_artifacts,
            details=details,
        )

    def _build_base_config_text(self, existing_config_text: str = "") -> str:
        sections: list[str] = []

        existing_config_text = existing_config_text.strip("\n")
        if existing_config_text.strip():
            sections.append(existing_config_text)

        sections.append(
            "\n".join(
                [
                    "# tc0002 base config",
                    'bypass_data_preservation = "true"',
                    'skip_file = "~*|.~*|*.tmp|*.swp|*.partial|*-safeBackup-*"',
                ]
            )
        )

        return "\n\n".join(sections).rstrip("\n") + "\n"

    def _run_root_files_contract(
        self,
        context: E2EContext,
        scenario: SyncListScenario,
        sync_root: Path,
        config_dir: Path,
        config_path: Path,
        base_config_text: str,
        sync_list_path: Path,
        scenario_dir: Path,
        scenario_log_dir: Path,
    ) -> tuple[list[str], list[str], list[str]]:
        """Real upload/download checks with a clean client DB for each policy."""
        artifacts: list[str] = []
        metadata: list[str] = []
        diffs: list[str] = []
        # Unique names prevent old E2E data from satisfying an assertion.
        marker = uuid.uuid4().hex[:12]
        root_allowed = f"tc0002-root-allowed-{marker}.txt"
        root_excluded = f"tc0002-root-excluded-{marker}.txt"
        selected = f"TC0002_Selected_{marker}"
        unselected = f"TC0002_Unselected_{marker}"
        selected_allowed = f"{selected}/included.txt"
        selected_excluded = f"{selected}/excluded.txt"
        unselected_file = f"{unselected}/excluded.txt"
        paths = [root_allowed, root_excluded, selected_allowed,
                 selected_excluded, unselected_file]

        # Seed only our isolated dataset; avoid the general TC0002 fixture.
        reset_directory(sync_root)
        for rel in paths:
            target = sync_root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            write_text_file(target, f"TC0002 root-file contract {marker}: {rel}\n")
        write_text_file(sync_list_path, "")
        self._write_config_with_overrides(config_path, base_config_text, [])
        seed_command = self._build_sync_command(context, sync_root, config_dir)
        seed_result = run_command(seed_command, cwd=context.repo_root)
        for name, data in (("seed_stdout.log", seed_result.stdout),
                           ("seed_stderr.log", seed_result.stderr)):
            target = scenario_log_dir / name
            write_text_file(target, data)
            artifacts.append(str(target))
        metadata.append(f"seed_returncode={seed_result.returncode}")
        metadata.append(f"dataset_marker={marker}")
        if seed_result.returncode != 0:
            return [f"Unfiltered remote seed failed with status {seed_result.returncode}"], artifacts, metadata

        rules = [f"!/{root_excluded}", f"!/{selected_excluded}", f"/{selected}/"]
        for enabled in (True, False):
            label = "enabled" if enabled else "disabled"
            # Independent config/DB and empty local tree are essential:
            # otherwise previously seeded local files could masquerade as downloads.
            reset_directory(sync_root)
            # Keep per-policy auth and DB outside ci/e2e/out/state.
            # scenario_dir is published as a CI artifact.
            phase_config_dir = config_dir.parent / f"config-{scenario.scenario_id}-{label}"
            reset_directory(phase_config_dir)
            context.bootstrap_config_dir(phase_config_dir)
            phase_config_path = phase_config_dir / CONFIG_FILE_NAME
            previous = phase_config_path.read_text(encoding="utf-8") if phase_config_path.exists() else ""
            phase_base = self._build_base_config_text(previous)
            self._write_config_with_overrides(
                phase_config_path, phase_base,
                ['download_only = "true"',
                 f'sync_root_files = "{str(enabled).lower()}"'],
            )
            self._write_sync_list(phase_config_dir / "sync_list", rules)
            command = self._build_sync_command(context, sync_root, phase_config_dir)
            result = run_command(command, cwd=context.repo_root)
            for name, data in ((f"{label}_stdout.log", result.stdout),
                               (f"{label}_stderr.log", result.stderr)):
                target = scenario_log_dir / name
                write_text_file(target, data)
                artifacts.append(str(target))
            manifest_path = scenario_dir / f"{label}_manifest.txt"
            write_manifest(manifest_path, build_manifest(sync_root))
            artifacts.append(str(manifest_path))
            metadata.append(f"{label}_returncode={result.returncode}")
            if result.returncode != 0:
                diffs.append(f"{label}: download-only sync failed with status {result.returncode}")
                continue
            present = [root_allowed, root_excluded, selected_allowed] if enabled else [selected_allowed]
            absent = [selected_excluded, unselected_file] if enabled else [root_allowed, root_excluded, selected_excluded, unselected_file]
            for rel in present:
                if not (sync_root / rel).is_file():
                    diffs.append(f"{label}: expected downloaded file missing: {rel}")
            for rel in absent:
                if (sync_root / rel).exists():
                    diffs.append(f"{label}: excluded file unexpectedly downloaded: {rel}")

        # Keep the remote test dataset for post-failure inspection; its random
        # suffix ensures it cannot produce a false pass in later runs.
        return diffs, artifacts, metadata

    def _run_standard_scenario(
        self,
        context: E2EContext,
        scenario: SyncListScenario,
        sync_root: Path,
        config_dir: Path,
        config_path: Path,
        base_config_text: str,
        sync_list_path: Path,
        scenario_dir: Path,
        scenario_log_dir: Path,
    ) -> tuple[list[str], list[str], list[str]]:
        artifacts: list[str] = []
        metadata: list[str] = []

        self._write_config_with_overrides(config_path, base_config_text, scenario.phase2_config_overrides)
        self._write_sync_list(sync_list_path, scenario.sync_list)

        stdout_file = scenario_log_dir / "stdout.log"
        stderr_file = scenario_log_dir / "stderr.log"
        events_file = scenario_dir / "events.json"

        command = self._build_sync_command(context, sync_root, config_dir)
        initial_manifest = build_manifest(sync_root) if scenario.execution_mode == "invalid_rule_order" else None
        initial_local_state = {
            p.relative_to(sync_root).as_posix(): (
                p.stat().st_mode, p.stat().st_mtime_ns,
                hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None,
            )
            for p in sync_root.rglob("*")
        } if scenario.execution_mode == "invalid_rule_order" else None
        result = run_command(command, cwd=context.repo_root)

        write_text_file(stdout_file, result.stdout)
        write_text_file(stderr_file, result.stderr)
        artifacts.extend([str(stdout_file), str(stderr_file), str(events_file)])
        metadata.extend(
            [
                f"command={command_to_string(command)}",
                f"returncode={result.returncode}",
            ]
        )

        if scenario.execution_mode == "invalid_rule_order":
            write_text_file(events_file, "[]\n")
            output = result.stdout + "\n" + result.stderr
            expected_rule = scenario.sync_list[-1]
            expected_line = len(scenario.sync_list)
            diffs = []
            if result.returncode != 1:
                diffs.append(f"Expected EXIT_FAILURE (1), got {result.returncode}")
            if f"ERROR: Invalid 'sync_list' rule ordering at line {expected_line}: {expected_rule}" not in output:
                diffs.append("Missing specific invalid rule ordering diagnostic")
            if build_manifest(sync_root) != initial_manifest:
                diffs.append("Local filesystem paths changed after rejected sync_list")
            current_local_state = {
                p.relative_to(sync_root).as_posix(): (
                    p.stat().st_mode, p.stat().st_mtime_ns,
                    hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None,
                )
                for p in sync_root.rglob("*")
            }
            if current_local_state != initial_local_state:
                diffs.append("Local content or metadata changed after rejected sync_list")
            if sync_list_path.read_text(encoding="utf-8") != "\n".join(scenario.sync_list) + "\n":
                diffs.append("sync_list was modified after rejection")
            if (config_dir / "items.sqlite3").exists():
                diffs.append("Database created after rejected sync_list")
            return diffs, artifacts, metadata

        if result.returncode != 0:
            return [
                f"onedrive exited with non-zero status {result.returncode}"
            ], artifacts, metadata

        events = self._parse_events(result.stdout)
        fixture_events = [event for event in events if self._is_fixture_path(event.normalised_path)]

        write_text_file(
            events_file,
            json.dumps(
                [
                    {
                        "event_type": event.event_type,
                        "raw_path": event.raw_path,
                        "normalised_path": event.normalised_path,
                        "line": event.line,
                    }
                    for event in fixture_events
                ],
                indent=2,
            )
            + "\n",
        )

        diffs = self._validate_scenario(scenario, fixture_events)
        return diffs, artifacts, metadata

    def _is_retryable_cleanup_seed_failure(self, stdout: str, stderr: str) -> bool:
        content = f"{stdout}\n{stderr}"
        retryable_markers = (
            "HTTP request returned status code 408",
            "HTTP request returned status code 429",
            "HTTP request returned status code 500",
            "HTTP request returned status code 502",
            "HTTP request returned status code 503",
            "HTTP request returned status code 504",
            "Failed items to upload",
            "Parent path is not in the database or online",
            "Unable to upload this file",
            "std.json.JSONException",
        )
        return any(marker in content for marker in retryable_markers)

    def _run_cleanup_seed_command_with_retry(
        self,
        context: E2EContext,
        command: list[str],
        *,
        max_attempts: int = 2,
        retry_sleep_seconds: float = 3.0,
    ) -> tuple[object, int, list[str], str, str]:
        attempts = 0
        retry_reasons: list[str] = []
        stdout_segments: list[str] = []
        stderr_segments: list[str] = []
        last_result = None

        for attempt in range(1, max_attempts + 1):
            attempts = attempt
            result = run_command(command, cwd=context.repo_root)
            last_result = result
            stdout_segments.append(f"\n===== cleanup seed attempt {attempt} stdout =====\n{result.stdout}")
            stderr_segments.append(f"\n===== cleanup seed attempt {attempt} stderr =====\n{result.stderr}")

            if result.returncode == 0:
                break

            if attempt >= max_attempts or not self._is_retryable_cleanup_seed_failure(result.stdout, result.stderr):
                break

            retry_reasons.append(f"attempt {attempt} returned {result.returncode}; retryable seed failure marker observed")
            context.log(
                f"Scenario cleanup seed returned {result.returncode}; retrying attempt {attempt + 1}/{max_attempts}"
            )
            time.sleep(retry_sleep_seconds)

        assert last_result is not None
        return last_result, attempts, retry_reasons, "".join(stdout_segments).lstrip("\n"), "".join(stderr_segments).lstrip("\n")

    def _run_cleanup_regression_scenario(
        self,
        context: E2EContext,
        scenario: SyncListScenario,
        sync_root: Path,
        config_dir: Path,
        config_path: Path,
        base_config_text: str,
        sync_list_path: Path,
        scenario_dir: Path,
        scenario_log_dir: Path,
    ) -> tuple[list[str], list[str], list[str]]:
        artifacts: list[str] = []
        metadata: list[str] = []
        diffs: list[str] = []

        phase1_stdout = scenario_log_dir / "phase1_stdout.log"
        phase1_stderr = scenario_log_dir / "phase1_stderr.log"
        phase1_manifest = scenario_dir / "phase1_manifest.txt"
        phase2_stdout = scenario_log_dir / "phase2_stdout.log"
        phase2_stderr = scenario_log_dir / "phase2_stderr.log"
        phase2_events_file = scenario_dir / "phase2_events.json"
        phase2_removals_file = scenario_dir / "phase2_removals.json"
        pre_cleanup_manifest = scenario_dir / "pre_cleanup_manifest.txt"
        post_cleanup_manifest = scenario_dir / "post_cleanup_manifest.txt"

        artifacts.extend(
            [
                str(phase1_stdout),
                str(phase1_stderr),
                str(phase1_manifest),
                str(phase2_stdout),
                str(phase2_stderr),
                str(phase2_events_file),
                str(phase2_removals_file),
                str(pre_cleanup_manifest),
                str(post_cleanup_manifest),
            ]
        )

        # Phase 1: unrestricted seed to create the full remote dataset.
        self._write_config_with_overrides(config_path, base_config_text, scenario.phase1_config_overrides)
        if sync_list_path.exists():
            sync_list_path.unlink()

        phase1_command = self._build_sync_command(context, sync_root, config_dir)
        (
            phase1_result,
            phase1_attempts,
            phase1_retry_reasons,
            phase1_stdout_text,
            phase1_stderr_text,
        ) = self._run_cleanup_seed_command_with_retry(context, phase1_command)
        write_text_file(phase1_stdout, phase1_stdout_text)
        write_text_file(phase1_stderr, phase1_stderr_text)
        metadata.extend(
            [
                f"phase1_command={command_to_string(phase1_command)}",
                f"phase1_returncode={phase1_result.returncode}",
                f"phase1_attempts={phase1_attempts}",
                f"phase1_retry_reasons={phase1_retry_reasons!r}",
            ]
        )

        if phase1_result.returncode != 0:
            diffs.append(f"Phase 1 unrestricted seed failed with status {phase1_result.returncode}")
            return diffs, artifacts, metadata

        write_manifest(phase1_manifest, build_manifest(sync_root))

        # SL-0037 specifically tests that sync_list *inclusion* is not a
        # retention override. Introduce an extra local-only file inside the
        # selected subtree AFTER the unrestricted online seed; it has never
        # been uploaded. An in-scope cleanup must delete this file while
        # preserving the explicitly excluded sibling subtree.
        allowed_local_only_removals: set[str] = set()
        if scenario.scenario_id == "SL-0037":
            extra = f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/local-only-during-cleanup.txt"
            write_text_file(sync_root / extra, "local-only cleanup fixture\n")
            allowed_local_only_removals.add(extra)

            # Two DB-unknown siblings beneath a DB-unknown parent. One is
            # specifically excluded by sync_list; the other is in scope and
            # must be removed. This exercises directory evaluation and the
            # reason-specific excluded-child retention log in the actual walker.
            log_parent = f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/cleanup-log-parent"
            log_protected = f"{log_parent}/protected.txt"
            log_stale = f"{log_parent}/stale.txt"
            write_text_file(sync_root / log_protected, "excluded local sibling\n")
            write_text_file(sync_root / log_stale, "included local stale sibling\n")
            allowed_local_only_removals.add(log_stale)
        write_manifest(pre_cleanup_manifest, build_manifest(sync_root))

        # Phase 2: issue-style restrictive cleanup.
        self._write_config_with_overrides(config_path, base_config_text, scenario.phase2_config_overrides)
        self._write_sync_list(sync_list_path, scenario.sync_list)

        phase2_command = self._build_sync_command(context, sync_root, config_dir)
        phase2_result = run_command(phase2_command, cwd=context.repo_root)
        write_text_file(phase2_stdout, phase2_result.stdout)
        write_text_file(phase2_stderr, phase2_result.stderr)
        metadata.extend(
            [
                f"phase2_command={command_to_string(phase2_command)}",
                f"phase2_returncode={phase2_result.returncode}",
            ]
        )

        if phase2_result.returncode != 0:
            diffs.append(f"Phase 2 cleanup validation failed with status {phase2_result.returncode}")
            return diffs, artifacts, metadata

        phase2_events = self._parse_events(phase2_result.stdout)
        fixture_events = [event for event in phase2_events if self._is_fixture_path(event.normalised_path)]
        removals = self._parse_removals(phase2_result.stdout)
        fixture_removals = [event for event in removals if self._is_fixture_path(event.normalised_path)]

        write_text_file(
            phase2_events_file,
            json.dumps(
                [
                    {
                        "event_type": event.event_type,
                        "raw_path": event.raw_path,
                        "normalised_path": event.normalised_path,
                        "line": event.line,
                    }
                    for event in fixture_events
                ],
                indent=2,
            )
            + "\n",
        )
        write_text_file(
            phase2_removals_file,
            json.dumps(
                [
                    {
                        "event_type": event.event_type,
                        "raw_path": event.raw_path,
                        "normalised_path": event.normalised_path,
                        "line": event.line,
                    }
                    for event in fixture_removals
                ],
                indent=2,
            )
            + "\n",
        )
        post_manifest = build_manifest(sync_root)
        write_manifest(post_cleanup_manifest, post_manifest)
        before = set(pre_cleanup_manifest.read_text(encoding="utf-8").splitlines())
        after = set(post_manifest)
        disappeared = sorted(before - after)
        appeared = sorted(after - before)
        unexpected_disappeared = sorted(set(disappeared) - allowed_local_only_removals)
        missing_cleanup = sorted(allowed_local_only_removals - set(disappeared))
        if unexpected_disappeared:
            diffs.append("Online-backed local paths removed solely due to sync_list scope change: " + ", ".join(unexpected_disappeared))
        if missing_cleanup:
            diffs.append("In-scope local-only files were retained despite cleanup: " + ", ".join(missing_cleanup))
        if appeared:
            diffs.append("Unexpected local paths appeared during scope-only configuration change: " + ", ".join(appeared))

        if scenario.scenario_id == "SL-0037":
            log_parent = f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/cleanup-log-parent"
            log_protected = f"{log_parent}/protected.txt"
            log_stale = f"{log_parent}/stale.txt"
            if not (sync_root / log_parent).is_dir():
                diffs.append("Excluded sibling's parent directory was removed")
            if not (sync_root / log_protected).is_file() or (sync_root / log_protected).read_bytes() != b"excluded local sibling\n":
                diffs.append("Explicitly excluded local-only sibling was deleted or modified")
            if (sync_root / log_stale).exists():
                diffs.append("In-scope local-only sibling was not removed")

            # Logs are evidence of the *reason* and operation; the filesystem
            # assertions above independently establish the resulting state.
            for marker, rel_path in (
                ("Evaluating untracked local directory for cleanup due to --download-only --cleanup-local-files operation:", log_parent),
                ("Retaining local child excluded by client-side filtering during cleanup:", log_protected),
                ("Attempting removal of local file:", log_stale),
                ("Removed local file:", log_stale),
            ):
                pattern = re.compile(r"(?:^|\n)(?:DEBUG:\s+)?" + re.escape(marker)
                                     + r"\s+(?:\./)?" + re.escape(rel_path) + r"(?:\s|$)")
                if pattern.search(phase2_result.stdout + "\n" + phase2_result.stderr) is None:
                    diffs.append(f"Expected cleanup decision/outcome log absent: {marker} {rel_path}")

        diffs.extend(self._validate_scenario(scenario, fixture_events))
        diffs.extend(
            self._validate_cleanup_required_skipped(
                scenario,
                sync_root,
                fixture_events,
                fixture_removals,
            )
        )
        diffs.extend(self._validate_cleanup_expectations(scenario, sync_root, fixture_removals))

        return diffs, artifacts, metadata

    def _build_sync_command(self, context: E2EContext, sync_root: Path, config_dir: Path) -> list[str]:
        return [
            context.onedrive_bin, "--display-running-config",
            "--sync",
            "--verbose",
            "--resync",
            "--resync-auth",
            "--syncdir",
            str(sync_root),
            "--confdir",
            str(config_dir),
        ]

    def _write_config_with_overrides(
        self,
        config_path: Path,
        base_config_text: str,
        overrides: list[str],
    ) -> None:
        text = base_config_text.rstrip("\n")
        if overrides:
            text += "\n\n# tc0002 scenario overrides\n" + "\n".join(overrides)
        if text and not text.endswith("\n"):
            text += "\n"
        write_text_file(config_path, text)

    def _write_sync_list(self, sync_list_path: Path, sync_list: list[str]) -> None:
        write_text_file(sync_list_path, "\n".join(sync_list) + "\n")

    def _normalise_log_path(self, raw_path: str) -> str:
        path = raw_path.strip()
        if path.startswith("./"):
            path = path[2:]
        path = path.replace("\\", "/")
        path = re.sub(r"/+", "/", path)
        path = path.rstrip("/")
        return path

    def _parse_events(self, stdout: str) -> list[ParsedEvent]:
        events: list[ParsedEvent] = []

        for line in stdout.splitlines():
            stripped = line.strip()

            for event_type, pattern in self.EVENT_PATTERNS:
                match = pattern.match(stripped)
                if not match:
                    continue

                raw_path = match.group(1).strip()
                normalised_path = self._normalise_log_path(raw_path)

                events.append(
                    ParsedEvent(
                        event_type=event_type,
                        raw_path=raw_path,
                        normalised_path=normalised_path,
                        line=stripped,
                    )
                )
                break

        return events

    def _parse_removals(self, stdout: str) -> list[ParsedEvent]:
        removals: list[ParsedEvent] = []

        for line in stdout.splitlines():
            stripped = line.strip()

            for event_type, pattern in self.REMOVAL_PATTERNS:
                match = pattern.match(stripped)
                if not match:
                    continue

                raw_path = match.group(1).strip()
                normalised_path = self._normalise_log_path(raw_path)
                removals.append(
                    ParsedEvent(
                        event_type=event_type,
                        raw_path=raw_path,
                        normalised_path=normalised_path,
                        line=stripped,
                    )
                )
                break

        return removals

    def _is_fixture_path(self, path: str) -> bool:
        return path == FIXTURE_ROOT_NAME or path.startswith(FIXTURE_ROOT_NAME + "/")

    def _path_matches(self, path: str, prefix: str) -> bool:
        prefix = prefix.strip("/")
        if not prefix:
            return False
        return path == prefix or path.startswith(prefix + "/")

    def _find_matching_events(
        self,
        events: list[ParsedEvent],
        wanted_path: str,
        event_type: str | None = None,
        non_skip_only: bool = False,
    ) -> list[ParsedEvent]:
        matches: list[ParsedEvent] = []

        for event in events:
            if event_type and event.event_type != event_type:
                continue
            if non_skip_only and event.event_type in self.NON_PROCESSING_EVENTS:
                continue
            if self._path_matches(event.normalised_path, wanted_path):
                matches.append(event)

        return matches


    def _validate_scenario(
        self,
        scenario: SyncListScenario,
        events: list[ParsedEvent],
    ) -> list[str]:
        diffs: list[str] = []

        if not events:
            diffs.append("No fixture-related sync_list events were captured")
            return diffs

        for event in events:
            path = event.normalised_path

            if event.event_type in self.NON_PROCESSING_EVENTS:
                continue

            if scenario.is_forbidden(path):
                diffs.append(
                    f"Forbidden path was processed by sync_list: {path} "
                    f"(line: {event.line})"
                )
                continue

            if not scenario.is_allowed_non_skip(path) and not scenario.is_allowed_container(path):
                diffs.append(
                    f"Unexpected path was processed by sync_list: {path} "
                    f"(line: {event.line})"
                )

        for required in scenario.required_processed:
            matches = self._find_matching_events(events, required, non_skip_only=True)
            if not matches:
                diffs.append(
                    f"Expected allowed processing was not observed for: {required}"
                )

        # Unlike required_processed, these checks do not accept events for
        # descendants. A parent may be incorrectly skipped and subsequently
        # reconstructed for included children, masking the filtering defect.
        for required in scenario.required_non_skipped_exact:
            matches = [
                event for event in events
                if event.normalised_path == required and event.event_type not in self.NON_PROCESSING_EVENTS
            ]
            if not matches:
                diffs.append(
                    f"Expected ancestor inclusion was not observed for: {required}"
                )

        for forbidden in scenario.forbidden_skipped_exact:
            matches = [
                event for event in events
                if event.normalised_path == forbidden and event.event_type == "skip"
            ]
            for event in matches:
                diffs.append(
                    f"Ancestor incorrectly excluded by descendant sync_list rule: "
                    f"{forbidden} (line: {event.line})"
                )


        # Exact-path guards prevent an unrelated child event from satisfying an
        # assertion about a specific file. Keep the older subtree assertions.
        for required in scenario.required_processed_exact:
            if not any(e.normalised_path.strip("/") == required.strip("/")
                       and e.event_type not in self.NON_PROCESSING_EVENTS for e in events):
                diffs.append(f"Expected exact allowed item was not processed: {required}")
        for required in scenario.required_skipped_exact:
            if not any(e.normalised_path.strip("/") == required.strip("/")
                       and e.event_type == "skip" for e in events):
                diffs.append(f"Expected exact excluded item was not skipped: {required}")

        if scenario.execution_mode != "cleanup_regression":
            for required in scenario.required_skipped:
                matches = self._find_matching_events(events, required, event_type="skip")
                if not matches:
                    diffs.append(
                        f"Expected excluded skip was not observed for: {required}"
                    )

        return diffs


    def _cleanup_path_absent(self, sync_root: Path, rel_path: str) -> bool:
        return not (sync_root / rel_path).exists()


    def _validate_cleanup_required_skipped(
        self,
        scenario: SyncListScenario,
        sync_root: Path,
        events: list[ParsedEvent],
        removals: list[ParsedEvent],
    ) -> list[str]:
        diffs: list[str] = []

        for rel_path in scenario.required_skipped:
            if self._cleanup_path_absent(sync_root, rel_path):
                diffs.append(f"Out-of-scope path was deleted: {rel_path}")
            removal_matches = self._find_matching_events(removals, rel_path)
            if removal_matches:
                diffs.append(f"Unexpected removal of sync_list-excluded path: {rel_path}")
            if not self._find_matching_events(events, rel_path, event_type="skip"):
                diffs.append(f"Expected excluded JSON selection skip was not observed for: {rel_path}")

        return diffs



    def _validate_cleanup_expectations(
        self,
        scenario: SyncListScenario,
        sync_root: Path,
        removals: list[ParsedEvent],
    ) -> list[str]:
        diffs: list[str] = []

        for rel_path in scenario.expected_present_after:
            if not (sync_root / rel_path).exists():
                diffs.append(f"Expected path missing after cleanup: {rel_path}")

        for rel_path in scenario.expected_absent_after:
            if (sync_root / rel_path).exists():
                diffs.append(f"Expected in-scope deletion did not occur: {rel_path}")

        for rel_path in scenario.required_removed:
            matches = self._find_matching_events(removals, rel_path)
            if not matches and (sync_root / rel_path).exists():
                diffs.append(f"Expected local removal not observed for: {rel_path}")

        for rel_path in scenario.forbidden_removed:
            matches = self._find_matching_events(removals, rel_path)
            if matches:
                diffs.append(f"Unexpected local removal observed for: {rel_path}")

        return diffs


    def _safe_name_fragment(self, value: str) -> str:
        return re.sub(r"[^A-Za-z0-9]+", "_", value).strip("_").lower() or "root"

    def _dummy_filename_for_dir(self, rel_dir: str) -> str:
        fragment = self._safe_name_fragment(rel_dir.replace("/", "_"))
        extensions = [".bin", ".dat", ".cache", ".blob"]
        ext = extensions[len(fragment) % len(extensions)]
        return f"zz_e2e_{fragment}{ext}"

    def _write_random_file(self, path: Path, size_bytes: int = 50 * 1024) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(os.urandom(size_bytes))

    def _ensure_every_directory_has_direct_file(
        self,
        root: Path,
        dirs: list[str],
        existing_files: dict[str, str],
    ) -> None:
        dirs_set = {d.strip("/") for d in dirs}

        dirs_with_direct_files: set[str] = set()
        for rel_file in existing_files.keys():
            rel_file = rel_file.strip("/")
            parent = str(Path(rel_file).parent).replace("\\", "/")
            if parent == ".":
                parent = ""
            dirs_with_direct_files.add(parent)

        for rel_dir in sorted(dirs_set):
            if rel_dir in dirs_with_direct_files:
                continue

            dummy_name = self._dummy_filename_for_dir(rel_dir)
            dummy_path = root / rel_dir / dummy_name
            self._write_random_file(dummy_path)

    def _create_fixture_tree(self, root: Path) -> None:
        reset_directory(root)

        dirs = [
            FIXTURE_ROOT_NAME,
            f"{FIXTURE_ROOT_NAME}/Backup",
            f"{FIXTURE_ROOT_NAME}/Blender",
            f"{FIXTURE_ROOT_NAME}/Documents",
            f"{FIXTURE_ROOT_NAME}/Documents/.Libraries",
            f"{FIXTURE_ROOT_NAME}/Documents/.Templates",
            f"{FIXTURE_ROOT_NAME}/Documents/Notes",
            f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config",
            f"{FIXTURE_ROOT_NAME}/Documents/Notes/.trash",
            f"{FIXTURE_ROOT_NAME}/Documents/Notes/temp123",
            f"{FIXTURE_ROOT_NAME}/Work",
            f"{FIXTURE_ROOT_NAME}/Work/ProjectA",
            f"{FIXTURE_ROOT_NAME}/Work/ProjectA/.gradle",
            f"{FIXTURE_ROOT_NAME}/Work/ProjectB",
            f"{FIXTURE_ROOT_NAME}/Secret_data",
            f"{FIXTURE_ROOT_NAME}/Random",
            f"{FIXTURE_ROOT_NAME}/Random/Backup",
            f"{FIXTURE_ROOT_NAME}/Wallpapers",
            f"{FIXTURE_ROOT_NAME}/0.1.Backups",
            f"{FIXTURE_ROOT_NAME}/1.0.Resources",
            f"{FIXTURE_ROOT_NAME}/Projects",
            f"{FIXTURE_ROOT_NAME}/Projects/Audio",
            f"{FIXTURE_ROOT_NAME}/Projects/Audio/Samples",
            f"{FIXTURE_ROOT_NAME}/Projects/Video",
            f"{FIXTURE_ROOT_NAME}/Projects/Video/Renders",
            f"{FIXTURE_ROOT_NAME}/Projects/Code",
            f"{FIXTURE_ROOT_NAME}/Projects/Code-Archive",
            f"{FIXTURE_ROOT_NAME}/Projects/Codecs",
            f"{FIXTURE_ROOT_NAME}/Projects/Coder",
            f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ",
            f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports",
            f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Source",
            f"{FIXTURE_ROOT_NAME}/Programming",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/build",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/build/intermediates",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/.cxx",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/.cxx/tmp",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/src",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/build",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/.cxx",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/src",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/build",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/build/assets",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/src",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site2",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site2/build",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site2/src",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/.venv",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/.venv/bin",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/venv",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/venv/bin",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/__pycache__",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/src",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/.gradle",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/build",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/build/kotlin",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/src",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Node",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Node/App1",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Node/App1/node_modules",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Node/App1/node_modules/pkg",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Node/App1/src",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Next",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Next/App1",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Next/App1/.next",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Next/App1/src",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/.idea",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/.idea/libraries",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/.idea/caches",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/src",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Misc",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Misc/App1",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Misc/App1/.cache",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Misc/App1/src",
            f"{FIXTURE_ROOT_NAME}/RuleLab",
            f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard",
            f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET",
            f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET_15",
            f"{FIXTURE_ROOT_NAME}/RuleLab/Trees",
            f"{FIXTURE_ROOT_NAME}/RuleLab/Trees/TreeA",
            f"{FIXTURE_ROOT_NAME}/RuleLab/Trees/TreeA/A",
            f"{FIXTURE_ROOT_NAME}/RuleLab/Trees/TreeA/A/B",
            f"{FIXTURE_ROOT_NAME}/RuleLab/Trees/TreeA/A/B/C",
            f"{FIXTURE_ROOT_NAME}/RuleLab/Trees/TreeB",
            f"{FIXTURE_ROOT_NAME}/RuleLab/Trees/TreeB/A",
            f"{FIXTURE_ROOT_NAME}/RuleLab/Trees/TreeB/A/B",
            f"{FIXTURE_ROOT_NAME}/RuleLab/Trees/TreeB/A/B/C",
            f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific",
            f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE",
            f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files",
            f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/temp",
            f"{FIXTURE_ROOT_NAME}/RuleLab/With Spaces",
            f"{FIXTURE_ROOT_NAME}/RuleLab/With Spaces/Family pictures",
            f"{FIXTURE_ROOT_NAME}/RuleLab/With Spaces/Family pictures/Annas pictures",
            f"{FIXTURE_ROOT_NAME}/RuleLab/With Spaces/Family pictures/Bens pictures",
        ]

        for rel in dirs:
            (root / rel).mkdir(parents=True, exist_ok=True)

        files = {
            f"{FIXTURE_ROOT_NAME}/Backup/root-backup.txt": "backup-root\n",
            f"{FIXTURE_ROOT_NAME}/Blender/scene.blend": "blend-scene\n",
            f"{FIXTURE_ROOT_NAME}/Documents/latest_report.docx": "latest report\n",
            f"{FIXTURE_ROOT_NAME}/Documents/report.pdf": "report pdf\n",
            f"{FIXTURE_ROOT_NAME}/Documents/.Libraries/library-index.txt": "libraries\n",
            f"{FIXTURE_ROOT_NAME}/Documents/.Templates/base-template.dotx": "template\n",
            f"{FIXTURE_ROOT_NAME}/Documents/Notes/keep.txt": "keep\n",
            f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config/app.json": '{"ok": true}\n',
            f"{FIXTURE_ROOT_NAME}/Documents/Notes/.trash/old.txt": "old\n",
            f"{FIXTURE_ROOT_NAME}/Documents/Notes/temp123/ignored.txt": "ignored\n",
            f"{FIXTURE_ROOT_NAME}/Work/ProjectA/keep.txt": "project a\n",
            f"{FIXTURE_ROOT_NAME}/Work/ProjectA/.gradle/state.bin": "gradle\n",
            f"{FIXTURE_ROOT_NAME}/Work/ProjectB/latest_report.docx": "project b report\n",
            f"{FIXTURE_ROOT_NAME}/Secret_data/secret.txt": "secret\n",
            f"{FIXTURE_ROOT_NAME}/Random/Backup/nested-backup.txt": "nested backup\n",
            f"{FIXTURE_ROOT_NAME}/Wallpapers/wallpaper1.jpg": "wallpaper\n",
            f"{FIXTURE_ROOT_NAME}/0.1.Backups/archive1.bin": "archive\n",
            f"{FIXTURE_ROOT_NAME}/1.0.Resources/resource1.dat": "resource\n",
            f"{FIXTURE_ROOT_NAME}/Projects/Audio/song.wav": "audio\n",
            f"{FIXTURE_ROOT_NAME}/Projects/Audio/Samples/sample.wav": "sample\n",
            f"{FIXTURE_ROOT_NAME}/Projects/Video/movie.mp4": "video\n",
            f"{FIXTURE_ROOT_NAME}/Projects/Video/Renders/render.mov": "render\n",
            f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports/file.wav": "export wav\n",
            f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Source/main.txt": "source\n",
            f"{FIXTURE_ROOT_NAME}/Projects/Code-Archive/archive.txt": "archived code\n",
            f"{FIXTURE_ROOT_NAME}/Projects/Codecs/readme.txt": "codecs info\n",
            f"{FIXTURE_ROOT_NAME}/Projects/Coder/profile.txt": "coder profile\n",
            f"{FIXTURE_ROOT_NAME}/README.txt": "fixture readme\n",
            f"{FIXTURE_ROOT_NAME}/loose.bin": "fixture loose data\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/build/output.apk": "android app1 build\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/build/intermediates/classes.dex": "classes dex\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/.cxx/tmp/native.o": "native object\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/src/main.kt": "fun main() {}\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/build/obj.o": "android app2 build\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/.cxx/state.bin": "android app2 cxx\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/src/app.kt": "class App\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/build/bundle.js": "bundle\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/build/assets/chunk.js": "chunk\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/src/index.ts": "console.log('site1');\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site2/build/app.js": "site2 build\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site2/src/app.ts": "console.log('site2');\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/.venv/bin/python": "venv python\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/venv/bin/python": "venv python 2\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/__pycache__/main.pyc": "pyc\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/src/main.py": "print('tool1')\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/.gradle/cache.bin": "gradle cache\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/build/kotlin/output.class": "class bytes\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/src/Main.java": "class Main {}\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Node/App1/node_modules/pkg/index.js": "module.exports = {};\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Node/App1/src/index.js": "console.log('node');\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Next/App1/.next/cache.dat": "next cache\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Next/App1/src/page.tsx": "export default function Page() {}\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/.idea/libraries/lib.xml": "<xml />\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/.idea/caches/cache.db": "cache db\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/src/App.kt": "class IdeaApp\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Misc/App1/.cache/tool.cache": "misc cache\n",
            f"{FIXTURE_ROOT_NAME}/Programming/Projects/Misc/App1/src/readme.txt": "misc src\n",
            f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET/file00.txt": "wide set file 00\n",
            f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET/file01.txt": "wide set file 01\n",
            f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET/file02.txt": "wide set file 02\n",
            f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET_15/file00.txt": "wide set 15 file 00\n",
            f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET_15/file01.txt": "wide set 15 file 01\n",
            f"{FIXTURE_ROOT_NAME}/RuleLab/Trees/TreeA/A/B/C/tree.txt": "tree a\n",
            f"{FIXTURE_ROOT_NAME}/RuleLab/Trees/TreeB/A/B/C/tree.txt": "tree b\n",
            f"{FIXTURE_ROOT_NAME}/RuleLab/Trees/TreeB/A/B/C/other.txt": "tree b other\n",
            f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/data.txt": "core data\n",
            f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/image0.png": "image zero\n",
            f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/image1.png": "image one\n",
            f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/temp/transient.tmp": "temporary\n",
            f"{FIXTURE_ROOT_NAME}/RuleLab/With Spaces/Family pictures/Annas pictures/image0.png": "anna image\n",
            f"{FIXTURE_ROOT_NAME}/RuleLab/With Spaces/Family pictures/Bens pictures/image0.png": "ben image\n",
        }

        for rel, content in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

        self._ensure_every_directory_has_direct_file(root, dirs, files)

    def _build_scenarios(self) -> list[SyncListScenario]:
        return [
            SyncListScenario(
                scenario_id="SL-0001",
                description="root directory include with trailing slash",
                sync_list=[f"/{FIXTURE_ROOT_NAME}/Backup/"],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Backup"],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Backup",
                    f"{FIXTURE_ROOT_NAME}/Backup/root-backup.txt",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Blender",
                    f"{FIXTURE_ROOT_NAME}/Documents",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0002",
                description="root include without trailing slash",
                sync_list=[f"/{FIXTURE_ROOT_NAME}/Blender"],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Blender"],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Blender",
                    f"{FIXTURE_ROOT_NAME}/Blender/scene.blend",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Backup",
                    f"{FIXTURE_ROOT_NAME}/Documents",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0003",
                description="non-root include by name",
                sync_list=["Backup"],
                allowed_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Backup",
                    f"{FIXTURE_ROOT_NAME}/Random/Backup",
                    f"{FIXTURE_ROOT_NAME}/0.1.Backups",
                ],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Backup",
                    f"{FIXTURE_ROOT_NAME}/Backup/root-backup.txt",
                    f"{FIXTURE_ROOT_NAME}/Random/Backup",
                    f"{FIXTURE_ROOT_NAME}/Random/Backup/nested-backup.txt",
                    f"{FIXTURE_ROOT_NAME}/0.1.Backups",
                    f"{FIXTURE_ROOT_NAME}/0.1.Backups/archive1.bin",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Blender",
                    f"{FIXTURE_ROOT_NAME}/Documents",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0004",
                description="include tree with nested exclusion",
                execution_mode="cleanup_regression",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/Documents/Notes/.config/*",
                    f"/{FIXTURE_ROOT_NAME}/Documents/",
                ],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Documents"],
                forbidden_prefixes=[f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config"],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Documents/latest_report.docx",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/keep.txt",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config",
                    f"{FIXTURE_ROOT_NAME}/Backup",
                ],
                phase1_config_overrides=[
                    'download_only = "false"',
                    'cleanup_local_files = "false"',
                ],
                phase2_config_overrides=[
                    'download_only = "true"',
                    'cleanup_local_files = "false"',
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0005",
                description="included tree with hidden directory excluded",
                sync_list=["!.gradle/*", f"/{FIXTURE_ROOT_NAME}/Work/"],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Work"],
                forbidden_prefixes=[f"{FIXTURE_ROOT_NAME}/Work/ProjectA/.gradle"],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Work/ProjectA/keep.txt",
                    f"{FIXTURE_ROOT_NAME}/Work/ProjectB/latest_report.docx",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Work/ProjectA/.gradle",
                    f"{FIXTURE_ROOT_NAME}/Backup",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0006",
                description="file-specific include inside named directory",
                sync_list=[f"{FIXTURE_ROOT_NAME}/Documents/latest_report.docx"],
                allowed_exact=[f"{FIXTURE_ROOT_NAME}/Documents/latest_report.docx"],
                required_processed=[f"{FIXTURE_ROOT_NAME}/Documents/latest_report.docx"],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes",
                    f"{FIXTURE_ROOT_NAME}/Backup",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0007",
                description="rooted include of Programming tree",
                sync_list=[f"/{FIXTURE_ROOT_NAME}/Programming"],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Programming"],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/src/main.kt",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/src/index.ts",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/src/main.py",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Backup",
                    f"{FIXTURE_ROOT_NAME}/Documents",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0008",
                description="exclude Android recursive build output and include Programming",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/Programming/Projects/Android/**/build/*",
                    f"/{FIXTURE_ROOT_NAME}/Programming",
                ],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Programming"],
                forbidden_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/build",
                ],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/src/main.kt",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/src/app.kt",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/build",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0009",
                description="exclude Android recursive .cxx content and include Programming",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/Programming/Projects/Android/**/.cxx/*",
                    f"/{FIXTURE_ROOT_NAME}/Programming",
                ],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Programming"],
                forbidden_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/.cxx",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/.cxx",
                ],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/src/main.kt",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/src/app.kt",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/.cxx",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/.cxx",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0010",
                description="exclude Web recursive build output and include Programming",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/Programming/Projects/Web/**/build/*",
                    f"/{FIXTURE_ROOT_NAME}/Programming",
                ],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Programming"],
                forbidden_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site2/build",
                ],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/src/index.ts",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site2/src/app.ts",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site2/build",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0011",
                description="exclude .gradle anywhere and include Programming",
                sync_list=["!.gradle/*", f"/{FIXTURE_ROOT_NAME}/Programming"],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Programming"],
                forbidden_prefixes=[f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/.gradle"],
                required_processed=[f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/src/Main.java"],
                required_skipped=[f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/.gradle"],
            ),
            SyncListScenario(
                scenario_id="SL-0012",
                description="exclude build/kotlin anywhere and include Programming",
                sync_list=["!build/kotlin/*", f"/{FIXTURE_ROOT_NAME}/Programming"],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Programming"],
                forbidden_prefixes=[f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/build/kotlin"],
                required_processed=[f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/src/Main.java"],
                required_skipped=[f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/build/kotlin"],
            ),
            SyncListScenario(
                scenario_id="SL-0013",
                description="exclude .venv and venv anywhere and include Programming",
                sync_list=["!.venv/*", "!venv/*", f"/{FIXTURE_ROOT_NAME}/Programming"],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Programming"],
                forbidden_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/.venv",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/venv",
                ],
                required_processed=[f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/src/main.py"],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/.venv",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/venv",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0014",
                description="exclude common cache and vendor directories and include Programming",
                sync_list=[
                    "!__pycache__/*",
                    "!node_modules/*",
                    "!.next/*",
                    "!.idea/libraries/*",
                    "!.idea/caches/*",
                    "!.cache/*",
                    f"/{FIXTURE_ROOT_NAME}/Programming",
                ],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Programming"],
                forbidden_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/__pycache__",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Node/App1/node_modules",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Next/App1/.next",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/.idea/libraries",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/.idea/caches",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Misc/App1/.cache",
                ],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/src/main.py",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Node/App1/src/index.js",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Next/App1/src/page.tsx",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/src/App.kt",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Misc/App1/src/readme.txt",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/__pycache__",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Node/App1/node_modules",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Next/App1/.next",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/.idea/libraries",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/.idea/caches",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Misc/App1/.cache",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0015",
                description="complex style Programming ruleset",
                sync_list=[
                    "!build/kotlin/*",
                    "!.kotlin/*",
                    "!venv/*",
                    "!.venv/*",
                    "!.gradle/*",
                    "!.idea/libraries/*",
                    "!.idea/caches/*",
                    "!.cache/*",
                    "!__pycache__/*",
                    "!node_modules/*",
                    "!.next/*",
                    f"!/{FIXTURE_ROOT_NAME}/Programming/Projects/Android/**/build/*",
                    f"!/{FIXTURE_ROOT_NAME}/Programming/Projects/Android/**/.cxx/*",
                    f"!/{FIXTURE_ROOT_NAME}/Programming/Projects/Web/**/build/*",
                    f"/{FIXTURE_ROOT_NAME}/Programming",
                ],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Programming"],
                forbidden_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/.cxx",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/.cxx",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site2/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/venv",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/.venv",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/.gradle",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Node/App1/node_modules",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Next/App1/.next",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/.idea/libraries",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/.idea/caches",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Misc/App1/.cache",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/__pycache__",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/build/kotlin",
                ],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/src/main.kt",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/src/app.kt",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/src/index.ts",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site2/src/app.ts",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/src/main.py",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/src/Main.java",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Node/App1/src/index.js",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Next/App1/src/page.tsx",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/src/App.kt",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Misc/App1/src/readme.txt",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/.cxx",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/.venv",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/venv",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/.gradle",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/build/kotlin",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Node/App1/node_modules",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Next/App1/.next",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/.idea/libraries",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/.idea/caches",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Misc/App1/.cache",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/__pycache__",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0016",
                description="massive mixed rule set across Programming Documents and Work",
                execution_mode="cleanup_regression",
                sync_list=[
                    "!build/kotlin/*",
                    "!.gradle/*",
                    "!.cache/*",
                    "!__pycache__/*",
                    "!node_modules/*",
                    "!.next/*",
                    f"!/{FIXTURE_ROOT_NAME}/Programming/Projects/Android/**/build/*",
                    f"!/{FIXTURE_ROOT_NAME}/Programming/Projects/Android/**/.cxx/*",
                    f"!/{FIXTURE_ROOT_NAME}/Programming/Projects/Web/**/build/*",
                    f"!/{FIXTURE_ROOT_NAME}/Documents/Notes/.config/*",
                    f"!/{FIXTURE_ROOT_NAME}/Work/ProjectA/.gradle/*",
                    f"/{FIXTURE_ROOT_NAME}/Programming",
                    f"/{FIXTURE_ROOT_NAME}/Documents/",
                    f"/{FIXTURE_ROOT_NAME}/Work/",
                ],
                allowed_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Programming",
                    f"{FIXTURE_ROOT_NAME}/Documents",
                    f"{FIXTURE_ROOT_NAME}/Work",
                ],
                forbidden_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/.cxx",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/.gradle",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/build/kotlin",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Node/App1/node_modules",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Next/App1/.next",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Misc/App1/.cache",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/__pycache__",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config",
                    f"{FIXTURE_ROOT_NAME}/Work/ProjectA/.gradle",
                ],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Documents/latest_report.docx",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/keep.txt",
                    f"{FIXTURE_ROOT_NAME}/Work/ProjectA/keep.txt",
                    f"{FIXTURE_ROOT_NAME}/Work/ProjectB/latest_report.docx",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/src/main.kt",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/src/index.ts",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/src/Main.java",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config",
                    f"{FIXTURE_ROOT_NAME}/Work/ProjectA/.gradle",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/.cxx",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/.gradle",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/build/kotlin",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Node/App1/node_modules",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Next/App1/.next",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Misc/App1/.cache",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/__pycache__",
                ],
                phase1_config_overrides=[
                    'download_only = "false"',
                    'cleanup_local_files = "false"',
                ],
                phase2_config_overrides=[
                    'download_only = "true"',
                    'cleanup_local_files = "false"',
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0017",
                description="stress test kitchen sink rule set with broad include and targeted file include",
                sync_list=[
                    "!build/kotlin/*",
                    "!.kotlin/*",
                    "!venv/*",
                    "!.venv/*",
                    "!.gradle/*",
                    "!.idea/libraries/*",
                    "!.idea/caches/*",
                    "!.cache/*",
                    "!__pycache__/*",
                    "!node_modules/*",
                    "!.next/*",
                    f"!/{FIXTURE_ROOT_NAME}/Programming/Projects/Android/**/build/*",
                    f"!/{FIXTURE_ROOT_NAME}/Programming/Projects/Android/**/.cxx/*",
                    f"!/{FIXTURE_ROOT_NAME}/Programming/Projects/Web/**/build/*",
                    f"!/{FIXTURE_ROOT_NAME}/Documents/Notes/.config/*",
                    f"!/{FIXTURE_ROOT_NAME}/Work/ProjectA/.gradle/*",
                    f"/{FIXTURE_ROOT_NAME}/Programming",
                    f"/{FIXTURE_ROOT_NAME}/Documents/",
                    f"/{FIXTURE_ROOT_NAME}/Work/",
                    f"/{FIXTURE_ROOT_NAME}/Backup/",
                    f"{FIXTURE_ROOT_NAME}/Blender/scene.blend",
                ],
                allowed_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Programming",
                    f"{FIXTURE_ROOT_NAME}/Documents",
                    f"{FIXTURE_ROOT_NAME}/Work",
                    f"{FIXTURE_ROOT_NAME}/Backup",
                ],
                allowed_exact=[f"{FIXTURE_ROOT_NAME}/Blender/scene.blend"],
                forbidden_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/.cxx",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/.cxx",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site2/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/venv",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/.venv",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/__pycache__",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/.gradle",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/build/kotlin",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Node/App1/node_modules",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Next/App1/.next",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/.idea/libraries",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/.idea/caches",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Misc/App1/.cache",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config",
                    f"{FIXTURE_ROOT_NAME}/Work/ProjectA/.gradle",
                    f"{FIXTURE_ROOT_NAME}/Secret_data",
                ],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Backup/root-backup.txt",
                    f"{FIXTURE_ROOT_NAME}/Blender/scene.blend",
                    f"{FIXTURE_ROOT_NAME}/Documents/latest_report.docx",
                    f"{FIXTURE_ROOT_NAME}/Work/ProjectB/latest_report.docx",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/src/main.kt",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/src/index.ts",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/src/main.py",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/src/Main.java",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config",
                    f"{FIXTURE_ROOT_NAME}/Work/ProjectA/.gradle",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/.cxx",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/.venv",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/venv",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/__pycache__",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/.gradle",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/build/kotlin",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Node/App1/node_modules",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Next/App1/.next",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/.idea/libraries",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/.idea/caches",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Misc/App1/.cache",
                    f"{FIXTURE_ROOT_NAME}/Secret_data",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0018",
                description="Issue #3655 exact trailing slash configuration with cleanup validation",
                execution_mode="cleanup_regression",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/Documents/Notes/.config/",
                    f"!/{FIXTURE_ROOT_NAME}/Documents/Notes/.trash/",
                    f"!/{FIXTURE_ROOT_NAME}/Projects/Audio/",
                    f"!/{FIXTURE_ROOT_NAME}/Projects/Video/",
                    f"/{FIXTURE_ROOT_NAME}/Projects/",
                    f"/{FIXTURE_ROOT_NAME}/Documents/.Libraries/",
                    f"/{FIXTURE_ROOT_NAME}/Documents/.Templates/",
                    f"/{FIXTURE_ROOT_NAME}/Documents/Notes/",
                    f"/{FIXTURE_ROOT_NAME}/Wallpapers/",
                    f"/{FIXTURE_ROOT_NAME}/0.1.Backups/",
                    f"/{FIXTURE_ROOT_NAME}/1.0.Resources/",
                ],
                allowed_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Projects",
                    f"{FIXTURE_ROOT_NAME}/Documents/.Libraries",
                    f"{FIXTURE_ROOT_NAME}/Documents/.Templates",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes",
                    f"{FIXTURE_ROOT_NAME}/Wallpapers",
                    f"{FIXTURE_ROOT_NAME}/0.1.Backups",
                    f"{FIXTURE_ROOT_NAME}/1.0.Resources",
                ],
                forbidden_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.trash",
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                ],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports/file.wav",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Source/main.txt",
                    f"{FIXTURE_ROOT_NAME}/Documents/.Libraries/library-index.txt",
                    f"{FIXTURE_ROOT_NAME}/Documents/.Templates/base-template.dotx",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/keep.txt",
                    f"{FIXTURE_ROOT_NAME}/Wallpapers/wallpaper1.jpg",
                    f"{FIXTURE_ROOT_NAME}/0.1.Backups/archive1.bin",
                    f"{FIXTURE_ROOT_NAME}/1.0.Resources/resource1.dat",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.trash",
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                ],
                phase1_config_overrides=[
                    'download_only = "false"',
                    'cleanup_local_files = "false"',
                ],
                phase2_config_overrides=[
                    'download_only = "true"',
                    'cleanup_local_files = "true"',
                ],
                expected_present_after=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports/file.wav",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Source/main.txt",
                    f"{FIXTURE_ROOT_NAME}/Documents/.Libraries/library-index.txt",
                    f"{FIXTURE_ROOT_NAME}/Documents/.Templates/base-template.dotx",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/keep.txt",
                    f"{FIXTURE_ROOT_NAME}/Wallpapers/wallpaper1.jpg",
                    f"{FIXTURE_ROOT_NAME}/0.1.Backups/archive1.bin",
                    f"{FIXTURE_ROOT_NAME}/1.0.Resources/resource1.dat",
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio/song.wav",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video/movie.mp4",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config/app.json",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.trash",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.trash/old.txt",
                ],
                expected_absent_after=[],
                required_removed=[],
                forbidden_removed=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports/file.wav",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Source/main.txt",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/keep.txt",
                    f"{FIXTURE_ROOT_NAME}/Wallpapers/wallpaper1.jpg",
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.trash",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0019",
                description="Issue #3655 no trailing slash workaround with cleanup validation",
                execution_mode="cleanup_regression",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/Documents/Notes/.config",
                    f"!/{FIXTURE_ROOT_NAME}/Documents/Notes/.trash",
                    f"!/{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"!/{FIXTURE_ROOT_NAME}/Projects/Video",
                    f"/{FIXTURE_ROOT_NAME}/Projects",
                    f"/{FIXTURE_ROOT_NAME}/Documents/.Libraries",
                    f"/{FIXTURE_ROOT_NAME}/Documents/.Templates",
                    f"/{FIXTURE_ROOT_NAME}/Documents/Notes",
                    f"/{FIXTURE_ROOT_NAME}/Wallpapers",
                    f"/{FIXTURE_ROOT_NAME}/0.1.Backups",
                    f"/{FIXTURE_ROOT_NAME}/1.0.Resources",
                ],
                allowed_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Projects",
                    f"{FIXTURE_ROOT_NAME}/Documents/.Libraries",
                    f"{FIXTURE_ROOT_NAME}/Documents/.Templates",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes",
                    f"{FIXTURE_ROOT_NAME}/Wallpapers",
                    f"{FIXTURE_ROOT_NAME}/0.1.Backups",
                    f"{FIXTURE_ROOT_NAME}/1.0.Resources",
                ],
                forbidden_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.trash",
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                ],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports/file.wav",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Source/main.txt",
                    f"{FIXTURE_ROOT_NAME}/Documents/.Libraries/library-index.txt",
                    f"{FIXTURE_ROOT_NAME}/Documents/.Templates/base-template.dotx",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/keep.txt",
                    f"{FIXTURE_ROOT_NAME}/Wallpapers/wallpaper1.jpg",
                    f"{FIXTURE_ROOT_NAME}/0.1.Backups/archive1.bin",
                    f"{FIXTURE_ROOT_NAME}/1.0.Resources/resource1.dat",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.trash",
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                ],
                phase1_config_overrides=[
                    'download_only = "false"',
                    'cleanup_local_files = "false"',
                ],
                phase2_config_overrides=[
                    'download_only = "true"',
                    'cleanup_local_files = "true"',
                ],
                expected_present_after=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports/file.wav",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Source/main.txt",
                    f"{FIXTURE_ROOT_NAME}/Documents/.Libraries/library-index.txt",
                    f"{FIXTURE_ROOT_NAME}/Documents/.Templates/base-template.dotx",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/keep.txt",
                    f"{FIXTURE_ROOT_NAME}/Wallpapers/wallpaper1.jpg",
                    f"{FIXTURE_ROOT_NAME}/0.1.Backups/archive1.bin",
                    f"{FIXTURE_ROOT_NAME}/1.0.Resources/resource1.dat",
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio/song.wav",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video/movie.mp4",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config/app.json",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.trash",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.trash/old.txt",
                ],
                expected_absent_after=[],
                required_removed=[],
                forbidden_removed=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports/file.wav",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Source/main.txt",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/keep.txt",
                    f"{FIXTURE_ROOT_NAME}/Wallpapers/wallpaper1.jpg",
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config",
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.trash",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0020",
                description="Focused trailing slash Projects regression for sibling path survival",
                execution_mode="cleanup_regression",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/Projects/Audio/",
                    f"!/{FIXTURE_ROOT_NAME}/Projects/Video/",
                    f"/{FIXTURE_ROOT_NAME}/Projects/",
                ],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Projects"],
                forbidden_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                ],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports/file.wav",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Source/main.txt",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                ],
                phase1_config_overrides=[
                    'download_only = "false"',
                    'cleanup_local_files = "false"',
                ],
                phase2_config_overrides=[
                    'download_only = "true"',
                    'cleanup_local_files = "true"',
                ],
                expected_present_after=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports/file.wav",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Source/main.txt",
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                ],
                expected_absent_after=[],
                required_removed=[],
                forbidden_removed=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports/file.wav",
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0021",
                description="Focused no trailing slash Projects regression for sibling path survival",
                execution_mode="cleanup_regression",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"!/{FIXTURE_ROOT_NAME}/Projects/Video",
                    f"/{FIXTURE_ROOT_NAME}/Projects",
                ],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Projects"],
                forbidden_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                ],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports/file.wav",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Source/main.txt",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                ],
                phase1_config_overrides=[
                    'download_only = "false"',
                    'cleanup_local_files = "false"',
                ],
                phase2_config_overrides=[
                    'download_only = "true"',
                    'cleanup_local_files = "true"',
                ],
                expected_present_after=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports/file.wav",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Source/main.txt",
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                ],
                expected_absent_after=[],
                required_removed=[],
                forbidden_removed=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports/file.wav",
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0022",
                description="root file exact include only",
                sync_list=[f"{FIXTURE_ROOT_NAME}/README.txt"],
                allowed_exact=[f"{FIXTURE_ROOT_NAME}/README.txt"],
                required_processed=[f"{FIXTURE_ROOT_NAME}/README.txt"],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Backup",
                    f"{FIXTURE_ROOT_NAME}/Documents",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0023",
                description="sync_root_files true does not override filtering for nested sibling files",
                execution_mode="cleanup_regression",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"!/{FIXTURE_ROOT_NAME}/Projects/Video",
                    f"/{FIXTURE_ROOT_NAME}/Projects",
                ],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Projects"],
                forbidden_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                ],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports/file.wav",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Source/main.txt",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                    f"{FIXTURE_ROOT_NAME}/Backup",
                ],
                phase1_config_overrides=[
                    'download_only = "false"',
                    'cleanup_local_files = "false"',
                    'sync_root_files = "true"',
                ],
                phase2_config_overrides=[
                    'download_only = "true"',
                    'cleanup_local_files = "false"',
                    'sync_root_files = "true"',
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0024",
                description="cleanup scope regression: sync_root_files must not delete excluded local sibling files or Projects subtrees",
                execution_mode="cleanup_regression",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"!/{FIXTURE_ROOT_NAME}/Projects/Video",
                    f"/{FIXTURE_ROOT_NAME}/Projects",
                ],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Projects"],
                forbidden_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                ],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports/file.wav",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Source/main.txt",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/README.txt",
                    f"{FIXTURE_ROOT_NAME}/loose.bin",
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                ],
                phase1_config_overrides=[
                    'download_only = "false"',
                    'cleanup_local_files = "false"',
                    'sync_root_files = "true"',
                ],
                phase2_config_overrides=[
                    'download_only = "true"',
                    'cleanup_local_files = "true"',
                    'sync_root_files = "true"',
                ],
                expected_present_after=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports/file.wav",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Source/main.txt",
                    f"{FIXTURE_ROOT_NAME}/README.txt",
                    f"{FIXTURE_ROOT_NAME}/loose.bin",
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                ],
                expected_absent_after=[],
                required_removed=[],
                forbidden_removed=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports/file.wav",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Source/main.txt",
                    f"{FIXTURE_ROOT_NAME}/README.txt",
                    f"{FIXTURE_ROOT_NAME}/loose.bin",
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0025",
                description="prefix collision safety for Projects Code versus similarly named siblings",
                sync_list=[f"/{FIXTURE_ROOT_NAME}/Projects/Code"],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Projects/Code"],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports/file.wav",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Source/main.txt",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code-Archive",
                    f"{FIXTURE_ROOT_NAME}/Projects/Codecs",
                    f"{FIXTURE_ROOT_NAME}/Projects/Coder",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0026",
                description="mixed rooted subtree include plus exact root file include",
                sync_list=[
                    f"/{FIXTURE_ROOT_NAME}/Projects",
                    f"{FIXTURE_ROOT_NAME}/README.txt",
                ],
                allowed_exact=[f"{FIXTURE_ROOT_NAME}/README.txt"],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Projects"],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/README.txt",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports/file.wav",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Source/main.txt",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Backup",
                    f"{FIXTURE_ROOT_NAME}/Documents",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0027",
                description="wildcard directory include across similarly named Project Code folders",
                sync_list=[f"/{FIXTURE_ROOT_NAME}/Projects/Code*"],
                allowed_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code-Archive",
                    f"{FIXTURE_ROOT_NAME}/Projects/Codecs",
                    f"{FIXTURE_ROOT_NAME}/Projects/Coder",
                ],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports/file.wav",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Source/main.txt",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code-Archive/archive.txt",
                    f"{FIXTURE_ROOT_NAME}/Projects/Codecs/readme.txt",
                    f"{FIXTURE_ROOT_NAME}/Projects/Coder/profile.txt",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                    f"{FIXTURE_ROOT_NAME}/Projects/Video",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0028",
                description="globbing directory include for src directories across nested project depths",
                sync_list=[f"/{FIXTURE_ROOT_NAME}/Programming/Projects/**/src/"],
                allowed_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/src",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/src",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/src",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site2/src",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/src",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/src",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Node/App1/src",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Next/App1/src",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/src",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Misc/App1/src",
                ],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/src/main.kt",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/src/app.kt",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/src/index.ts",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site2/src/app.ts",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/src/main.py",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/src/Main.java",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Node/App1/src/index.js",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Next/App1/src/page.tsx",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/src/App.kt",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Misc/App1/src/readme.txt",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/.venv",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0029",
                description="wildcard directory include with deeper wildcard exclusion",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/Projects/Code*/JOBXYZ/Exports/*",
                    f"/{FIXTURE_ROOT_NAME}/Projects/Code*",
                ],
                allowed_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code-Archive",
                    f"{FIXTURE_ROOT_NAME}/Projects/Codecs",
                    f"{FIXTURE_ROOT_NAME}/Projects/Coder",
                ],
                forbidden_prefixes=[f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports"],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Source/main.txt",
                    f"{FIXTURE_ROOT_NAME}/Projects/Code-Archive/archive.txt",
                    f"{FIXTURE_ROOT_NAME}/Projects/Codecs/readme.txt",
                    f"{FIXTURE_ROOT_NAME}/Projects/Coder/profile.txt",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Projects/Code/JOBXYZ/Exports",
                    f"{FIXTURE_ROOT_NAME}/Projects/Audio",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0030",
                description="globbing directory include with recursive globbing exclusion",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/Programming/Projects/**/build/*",
                    f"/{FIXTURE_ROOT_NAME}/Programming/Projects/**/src/",
                ],
                allowed_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/src",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/src",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/src",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site2/src",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Python/Tool1/src",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/src",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Node/App1/src",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Next/App1/src",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Idea/App1/src",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Misc/App1/src",
                ],
                forbidden_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site2/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/build",
                ],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/src/main.kt",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/src/index.ts",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/src/Main.java",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Web/Site1/build",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Java/Project1/build",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0031",
                description="normal directory include with deeper wildcard exclusion must not exclude ancestor",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/Documents/Notes/.config/*",
                    f"/{FIXTURE_ROOT_NAME}/Documents/Notes/",
                ],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Documents/Notes"],
                forbidden_prefixes=[f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config"],
                required_processed=[f"{FIXTURE_ROOT_NAME}/Documents/Notes/keep.txt"],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config",
                    f"{FIXTURE_ROOT_NAME}/Documents/latest_report.docx",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0032",
                description="normal directory include with deeper globbing exclusion must not exclude ancestor",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/Programming/Projects/**/.cxx/*",
                    f"/{FIXTURE_ROOT_NAME}/Programming/Projects/Android/",
                ],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android"],
                forbidden_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/.cxx",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/.cxx",
                ],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/src/main.kt",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/src/app.kt",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App1/.cxx",
                    f"{FIXTURE_ROOT_NAME}/Programming/Projects/Android/App2/.cxx",
                ],
            ),

            SyncListScenario(
                scenario_id="SL-0033",
                description="generic wildcard include with per-matched-container child exclusion",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET_15/*",
                    f"/{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_*/",
                ],
                allowed_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET",
                ],
                allowed_exact=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET_15",
                ],
                forbidden_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET_15/file00.txt",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET_15/file01.txt",
                ],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET/file00.txt",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET/file02.txt",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET_15/file00.txt",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/Trees",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0034",
                description="generic globbing include traverses multiple seeded trees without premature pruning",
                sync_list=[f"/{FIXTURE_ROOT_NAME}/RuleLab/Trees/**/tree.txt"],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/RuleLab/Trees"],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/Trees/TreeA/A/B/C/tree.txt",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/Trees/TreeB/A/B/C/tree.txt",
                ],
                required_skipped=[f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard"],
            ),
            SyncListScenario(
                scenario_id="SL-0035",
                description="generic exact file include with sibling wildcard exclusion",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/image*",
                    f"/{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/data.txt",
                ],
                allowed_exact=[f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/data.txt"],
                forbidden_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/image0.png",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/image1.png",
                ],
                required_processed=[f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/data.txt"],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/image0.png",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0036",
                description="generic path with spaces using wildcard and globbing include",
                sync_list=[f"/{FIXTURE_ROOT_NAME}/RuleLab/With Spaces/Family pictures/* pictures/**"],
                allowed_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/With Spaces/Family pictures/Annas pictures",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/With Spaces/Family pictures/Bens pictures",
                ],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/With Spaces/Family pictures/Annas pictures/image0.png",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/With Spaces/Family pictures/Bens pictures/image0.png",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0037",
                description="cleanup scope regression: excluded subtree and local-only sibling retained, in-scope local-only siblings cleaned",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/cleanup-log-parent/protected.txt",
                    f"!/{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/temp/*",
                    f"/{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/",
                ],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE"],
                forbidden_prefixes=[f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/temp"],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/data.txt",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/temp",
                ],
                execution_mode="cleanup_regression",
                phase1_config_overrides=[
                    'download_only = "false"',
                    'cleanup_local_files = "false"',
                ],
                phase2_config_overrides=[
                    'download_only = "true"',
                    'cleanup_local_files = "true"',
                ],
                expected_present_after=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/data.txt",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/temp/transient.tmp",
                ],
                expected_absent_after=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/local-only-during-cleanup.txt",
                ],
                required_removed=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/local-only-during-cleanup.txt",
                ],
                forbidden_removed=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/data.txt",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/temp/transient.tmp",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0038",
                description="cleanup scope regression: excluded wildcard sibling contents remain untouched",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET_15/*",
                    f"/{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_*/",
                ],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET"],
                allowed_exact=[f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET_15"],
                forbidden_prefixes=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET_15/file00.txt",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET_15/file01.txt",
                ],
                required_processed=[f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET/file00.txt"],
                required_skipped=[f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET_15/file00.txt"],
                execution_mode="cleanup_regression",
                phase1_config_overrides=[
                    'download_only = "false"',
                    'cleanup_local_files = "false"',
                ],
                phase2_config_overrides=[
                    'download_only = "true"',
                    'cleanup_local_files = "true"',
                ],
                expected_present_after=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET/file00.txt",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET/file02.txt",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET_15/file00.txt",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET_15/file01.txt",
                ],
                expected_absent_after=[],
                required_removed=[],
                forbidden_removed=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET/file00.txt",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard/WIDE_SET_15/file00.txt",
                ],
            ),
            SyncListScenario(
                scenario_id="SL-0039",
                description="sync_root_files does not override nested paths while explicit file inclusion still works",
                sync_list=[f"/{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/data.txt"],
                allowed_exact=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/zz_e2e_zz_e2e_sync_list_rulelab.bin",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/zz_e2e_zz_e2e_sync_list_rulelab_filespecific.dat",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/zz_e2e_zz_e2e_sync_list_rulelab_filespecific_core.cache",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/data.txt",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/image0.png",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/image1.png",
                ],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/data.txt",
                ],
                required_skipped=[
                    f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/temp",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/Wildcard",
                ],
                phase2_config_overrides=['sync_root_files = "true"'],
            ),
            # Issue #3931: paired literal/wildcard descendant exclusions.
            # The root-level pair exercises a single-segment path, while the
            # Notes pair exercises the existing multi-segment matching branch.
            SyncListScenario(
                scenario_id="SL-0040",
                description="multi-segment directory include with literal descendant exclusion",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/Documents/Notes/.config/",
                    f"/{FIXTURE_ROOT_NAME}/Documents/Notes/",
                ],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Documents/Notes"],
                forbidden_prefixes=[f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config"],
                required_processed=[f"{FIXTURE_ROOT_NAME}/Documents/Notes/keep.txt"],
                required_skipped=[f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config"],
                required_non_skipped_exact=[FIXTURE_ROOT_NAME],
                forbidden_skipped_exact=[FIXTURE_ROOT_NAME],
            ),
            SyncListScenario(
                scenario_id="SL-0041",
                description="multi-segment directory include with wildcard descendant exclusion",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/Documents/Notes/.config/*",
                    f"/{FIXTURE_ROOT_NAME}/Documents/Notes/",
                ],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/Documents/Notes"],
                forbidden_prefixes=[f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config"],
                required_processed=[f"{FIXTURE_ROOT_NAME}/Documents/Notes/keep.txt"],
                required_skipped=[f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config"],
                required_non_skipped_exact=[FIXTURE_ROOT_NAME],
                forbidden_skipped_exact=[FIXTURE_ROOT_NAME],
            ),
            SyncListScenario(
                scenario_id="SL-0042",
                description="single-segment root directory include with literal descendant exclusion",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/Documents/Notes/.config/",
                    f"/{FIXTURE_ROOT_NAME}/",
                ],
                allowed_prefixes=[FIXTURE_ROOT_NAME],
                forbidden_prefixes=[f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config"],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/keep.txt",
                    f"{FIXTURE_ROOT_NAME}/Documents/latest_report.docx",
                ],
                required_skipped=[f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config"],
                required_non_skipped_exact=[FIXTURE_ROOT_NAME],
                forbidden_skipped_exact=[FIXTURE_ROOT_NAME],
            ),
            SyncListScenario(
                scenario_id="SL-0043",
                description="single-segment root directory include with wildcard descendant exclusion",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/Documents/Notes/.config/*",
                    f"/{FIXTURE_ROOT_NAME}/",
                ],
                allowed_prefixes=[FIXTURE_ROOT_NAME],
                forbidden_prefixes=[f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config"],
                required_processed=[
                    f"{FIXTURE_ROOT_NAME}/Documents/Notes/keep.txt",
                    f"{FIXTURE_ROOT_NAME}/Documents/latest_report.docx",
                ],
                required_skipped=[f"{FIXTURE_ROOT_NAME}/Documents/Notes/.config"],
                required_non_skipped_exact=[FIXTURE_ROOT_NAME],
                forbidden_skipped_exact=[FIXTURE_ROOT_NAME],
            ),
            SyncListScenario(
                scenario_id="SL-0044",
                description="isolated sync_root_files root-vs-nested download contract with disabled negative control",
                sync_list=[],
                execution_mode="root_files_contract",
            ),

            SyncListScenario(
                scenario_id="SL-0045",
                description="literal nested directory exclusion under included ancestor, exclusion first",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/temp/",
                    f"/{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/",
                ],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE"],
                forbidden_prefixes=[f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/temp"],
                required_processed_exact=[f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/data.txt"],
                required_skipped=[f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/temp"],
            ),
            SyncListScenario(
                scenario_id="SL-0046",
                description="reject exclusion after inclusion before synchronisation",
                sync_list=[
                    f"/{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/",
                    f"!/{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/temp/",
                ],
                execution_mode="invalid_rule_order",
            ),
            SyncListScenario(
                scenario_id="SL-0047",
                description="literal nested file exclusion retains included sibling files",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/image0.png",
                    f"/{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/",
                ],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files"],
                forbidden_exact=[f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/image0.png"],
                required_processed_exact=[f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/data.txt"],
                required_skipped=[f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/image0.png"],
            ),
            SyncListScenario(
                scenario_id="SL-0048",
                description="sync_root_files does not override a literal nested directory exclusion",
                sync_list=[
                    f"!/{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/temp/",
                    f"/{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/",
                ],
                allowed_prefixes=[f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE"],
                allowed_exact=[
                    f"{FIXTURE_ROOT_NAME}/README.txt",
                    f"{FIXTURE_ROOT_NAME}/loose.bin",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/zz_e2e_zz_e2e_sync_list_rulelab.bin",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/zz_e2e_zz_e2e_sync_list_rulelab_filespecific.dat",
                    f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/zz_e2e_zz_e2e_sync_list_rulelab_filespecific_core.cache",
                ],
                forbidden_prefixes=[f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/temp"],
                required_processed_exact=[f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/files/data.txt"],
                required_skipped=[f"{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/temp"],
                phase2_config_overrides=['sync_root_files = "true"'],
            ),
            SyncListScenario(
                scenario_id="SL-0049",
                description="reject dash exclusion after inclusion, ignoring comments and blank lines",
                sync_list=[
                    f"/{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/",
                    "# comment",
                    "",
                    f"-/{FIXTURE_ROOT_NAME}/RuleLab/FileSpecific/CORE/temp/",
                ],
                execution_mode="invalid_rule_order",
            ),
        ]
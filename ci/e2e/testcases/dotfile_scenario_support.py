"""Shared skip_dotfiles regression fixture/evidence helpers (issue #4001). Assertions live in the owning tests.

These are real-client E2E helpers, not a replacement filtering implementation.
All mutating clients use a uniquely named fixture and are scoped to it, except
for the explicitly unscoped upload-only/no-remote-delete control in TC0013.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import traceback

from framework.manifest import snapshot_tree, write_tree_snapshot
from framework.result import TestResult
from framework.utils import reset_directory, run_command, write_text_file
from testcases.monitor_case_base import MonitorModeTestCaseBase

VISIBLE = {"visible.txt": "visible payload\n", "normal/visible.txt": "nested visible payload\n"}
HIDDEN = {
    ".hidden.txt": "hidden payload\n",
    ".dotdir/inside.txt": "hidden parent payload\n",
    ".dotdir/nested/deep.txt": "deep hidden parent payload\n",
    "normal/.hidden.txt": "nested hidden payload\n",
}
RESYNC = ("--resync", "--resync-auth")
NATIVE_MARKER = "Fetching /delta response from the OneDrive API"
GENERATED_MARKER = "Generating a /delta response from the OneDrive API"


class ScenarioPrerequisiteError(RuntimeError):
    """A failed prerequisite makes downstream assertions unreliable."""


def hidden_path(path: str) -> bool:
    return any(part.startswith(".") and part not in (".", "..") for part in Path(path).parts)


def expected_payload(files: dict[str, str]) -> dict[str, tuple[str, str | None, str | None]]:
    entries = {}
    for relative, text in files.items():
        entries[relative] = ("file", hashlib.sha256(text.encode("utf-8")).hexdigest(), None)
        for parent in Path(relative).parents:
            if parent != Path("."):
                entries[parent.as_posix()] = ("directory", None, None)
    return entries


def payload(snapshot):
    return {path: (entry["type"], entry.get("sha256"), entry.get("target"))
            for path, entry in snapshot.items() if path != "."}


class _MonitorSupport(MonitorModeTestCaseBase):
    # Use the existing monitor helpers without invoking case-specific overrides.
    def run(self, context):
        raise NotImplementedError("Monitor helper only; not a registered test case")


class DotfileFixture:
    def __init__(self, case, context, scenario_id):
        self.case, self.context, self.scenario_id = case, context, scenario_id
        self.name = f"ZZ_E2E_TC{case.case_id}_{scenario_id.replace('-', '')}_{context.run_id}_{os.getpid()}"
        self.work = context.work_root / f"tc{case.case_id}" / scenario_id
        self.logs = context.logs_dir / f"tc{case.case_id}" / scenario_id
        self.state = context.state_dir / f"tc{case.case_id}" / scenario_id
        for directory in (self.work, self.logs, self.state):
            reset_directory(directory)
        self.errors = []
        self.configs = {}
        self.monitor_support = _MonitorSupport()
        self.monitor_support.case_id = case.case_id
        self.write_json("fixture.json", {"root": self.name, "case_id": case.case_id,
                                        "scenario_id": scenario_id, "target": context.e2e_target})

    def write_json(self, filename, value):
        write_text_file(self.state / filename, json.dumps(value, indent=2, sort_keys=True) + "\n")

    def check(self, condition, message):
        if not condition:
            self.errors.append(message)
        return bool(condition)

    def require(self, condition, message):
        if not condition:
            raise ScenarioPrerequisiteError(message)

    def root(self, label):
        return self.work / label / "syncroot"

    def conf(self, label):
        return self.work / label / "conf"

    def target(self, label):
        return self.root(label) / self.name

    def configure(self, label, *, skip, scoped=True, single=False, children=False, monitor=False):
        root, conf = self.root(label), self.conf(label)
        root.mkdir(parents=True, exist_ok=True)
        lines = [f'sync_dir = "{root}"', f'skip_dotfiles = "{str(skip).lower()}"',
                 'bypass_data_preservation = "false"',
                 f'force_children_scan = "{str(children).lower()}"']
        if monitor:
            app_logs = self.logs / label / "app-logs"
            app_logs.mkdir(parents=True, exist_ok=True)
            lines.extend(['enable_logging = "true"', f'log_dir = "{app_logs}"',
                          'monitor_interval = "300"', 'monitor_fullscan_frequency = "0"',
                          'disable_websocket_support = "true"'])
        self.context.prepare_minimal_config_dir(conf, "\n".join(lines) + "\n")
        if scoped:
            write_text_file(conf / "sync_list", f"/{self.name}\n")
        self.configs[label] = {"skip": skip, "scoped": scoped, "single": single, "children": children}
        self.write_json(f"{label}_settings.json", self.configs[label])

    def populate(self, label, files):
        self.target(label).mkdir(parents=True, exist_ok=True)
        for relative, text in files.items():
            write_text_file(self.target(label) / relative, text)

    def set_skip(self, label, skip):
        # Deliberately change only config, not its backup/hash: exercise the real
        # configuration-change policy and supported --resync path.
        config = self.conf(label) / "config"
        old = self.configs[label]["skip"]
        text = config.read_text(encoding="utf-8")
        before = f'skip_dotfiles = "{str(old).lower()}"'
        after = f'skip_dotfiles = "{str(skip).lower()}"'
        self.require(text.count(before) == 1, "cannot uniquely identify skip_dotfiles config line")
        write_text_file(config, text.replace(before, after))
        self.configs[label]["skip"] = skip
        self.write_json(f"{label}_changed_settings.json", self.configs[label])

    def command(self, label, mode, options):
        config = self.configs[label]
        if not config["scoped"] and not config["single"]:
            self.require("--upload-only" in options and "--no-remote-delete" in options,
                         "unsafe unscoped fixture command")
        command = [self.context.onedrive_bin, "--display-running-config", mode, "--verbose",
                   "--syncdir", str(self.root(label)), "--confdir", str(self.conf(label))]
        if config["single"]:
            command.extend(["--single-directory", self.name])
        return command + list(options)

    def effective(self, output, label, options=()):
        expected = str(self.configs[label]["skip"]).lower()
        self.check(re.search(r"Config option 'skip_dotfiles'\s*=\s*" + expected + r"(?:\s|$)", output),
                   f"{label}: effective skip_dotfiles={expected} not confirmed")
        scoped = str(self.configs[label]["scoped"]).lower()
        self.check(re.search(r"Selective sync 'sync_list' configured\s*=\s*" + scoped + r"(?:\s|$)", output),
                   f"{label}: effective sync_list={scoped} not confirmed")
        if self.configs[label]["scoped"]:
            self.check(f"/{self.name}" in output, f"{label}: fixture selection not displayed")
        if self.configs[label]["single"]:
            self.check(f"Syncing changes from this selected path: {self.name}" in output,
                       f"{label}: single-directory scope not confirmed")
        if self.configs[label]["children"]:
            self.check(re.search(r"Config option 'force_children_scan'\s*=\s*true(?:\s|$)", output),
                       f"{label}: force_children_scan not confirmed")
        for option in ("--download-only", "--upload-only", "--no-remote-delete", "--cleanup-local-files"):
            key = option[2:].replace("-", "_")
            expected_option = str(option in options).lower()
            self.check(re.search(r"Config option '" + key + r"'\s*=\s*" + expected_option + r"(?:\s|$)", output),
                       f"{label}: effective {key}={expected_option} not confirmed")

    def sync(self, phase, label="subject", *options, expected_exit=0, require_success=True):
        command = self.command(label, "--sync", options)
        self.write_json(f"{phase}_command.json", command)
        self.context.log(f"TC{self.case.case_id} {self.scenario_id} {phase}: {' '.join(command)}")
        result = run_command(command, cwd=self.context.repo_root)
        write_text_file(self.logs / f"{phase}_stdout.log", result.stdout)
        write_text_file(self.logs / f"{phase}_stderr.log", result.stderr)
        self.write_json(f"{phase}_exit.json", {"returncode": result.returncode})
        ok = result.returncode == expected_exit
        self.check(ok, f"{phase}: expected exit {expected_exit}, got {result.returncode}")
        if result.returncode == 0:
            self.effective(result.stdout + result.stderr, label, options)
        if require_success and not ok:
            # Capture state before aborting dependent operations.
            self.snapshot(f"{phase}_failed_local", label)
            if (self.conf(label) / "items.sqlite3").is_file():
                self.database(f"{phase}_failed", label)
            raise ScenarioPrerequisiteError(f"{phase}: client did not complete as expected")
        return result.stdout + result.stderr

    def enumeration(self, output, *, generated, phase):
        marker = GENERATED_MARKER if generated else NATIVE_MARKER
        self.check(marker in output, f"{phase}: intended enumeration route not observed: {marker}")

    def snapshot(self, phase, label="subject"):
        root = self.target(label)
        if not root.is_dir():
            self.write_json(f"{phase}_tree.json", {"missing_root": str(root)})
            return {}
        tree = snapshot_tree(root)
        write_tree_snapshot(self.state / f"{phase}_tree.json", tree)
        return payload(tree)

    def assert_payload(self, actual, files, phase):
        expected = expected_payload(files)
        missing = sorted(set(expected) - set(actual))
        extra = sorted(set(actual) - set(expected))
        changed = sorted(p for p in set(expected) & set(actual) if actual[p] != expected[p])
        self.check(not (missing or extra or changed),
                   f"{phase}: payload mismatch; missing={missing}; extra={extra}; changed={changed}")

    def assert_files(self, actual, files, phase):
        expected = expected_payload(files)
        different = sorted(p for p, value in expected.items() if actual.get(p) != value)
        self.check(not different, f"{phase}: missing or changed payload: {different}")

    def assert_no_hidden(self, actual, phase):
        paths = sorted(p for p in actual if hidden_path(p))
        self.check(not paths, f"{phase}: unexpected hidden paths: {paths}")

    def database(self, phase, label="subject"):
        path = self.conf(label) / "items.sqlite3"
        if not self.check(path.is_file(), f"{phase}: item database missing"):
            return {}
        # Capture a consistent SQLite snapshot (including WAL contents), then
        # query that snapshot. Never modify the subject database.
        backup = self.state / f"{phase}_items.sqlite3"
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(backup)) as destination:
                source.backup(destination)
        with closing(sqlite3.connect(backup)) as db:
            db.row_factory = sqlite3.Row
            integrity = [r[0] for r in db.execute("PRAGMA integrity_check")]
            foreign_keys = [list(r) for r in db.execute("PRAGMA foreign_key_check")]
            rows = [dict(r) for r in db.execute(
                "SELECT driveId,id,parentId,name,type,syncStatus FROM item ORDER BY driveId,id")]
        self.check(integrity == ["ok"], f"{phase}: database integrity: {integrity}")
        children = {}
        for row in rows:
            children.setdefault((row["driveId"], row["parentId"]), []).append(row)
        roots = [r for r in rows if r["name"] == self.name and r["type"] == "dir"]
        self.check(len(roots) == 1, f"{phase}: expected one fixture root in database, got {len(roots)}")
        pending = [(".", row) for row in roots]
        seen, records = set(), {}
        while pending:
            relative, row = pending.pop()
            identity = (row["driveId"], row["id"])
            if identity in seen:
                self.check(False, f"{phase}: duplicate/cyclic item identity: {identity}")
                continue
            seen.add(identity)
            self.check(relative not in records, f"{phase}: duplicate database path: {relative}")
            records[relative] = row
            pending.extend(((child["name"] if relative == "." else relative + "/" + child["name"]), child)
                           for child in children.get(identity, []))
        self.write_json(f"{phase}_db.json", {"integrity": integrity, "foreign_key_check": foreign_keys,
                        "records": records, "all_items": rows})
        return records

    def assert_tracked(self, records, files, phase, *, exclude_hidden=True, present=False):
        if exclude_hidden:
            self.assert_no_hidden(records, phase + " database")
        missing = sorted(p for p in expected_payload(files) if p not in records)
        self.check(not missing, f"{phase}: missing tracked paths: {missing}")
        if present:
            absent = sorted(p for p in expected_payload(files)
                            if p in records and records[p]["syncStatus"] != "Y")
            self.check(not absent, f"{phase}: present items have non-Y syncStatus: {absent}")

    def seed(self, files, *, monitor=False, single=False):
        self.configure("seed", skip=False, monitor=monitor, single=single)
        self.populate("seed", files)
        self.sync("seed", "seed", "--upload-only", "--no-remote-delete", *RESYNC)
        self.assert_payload(self.snapshot("seed_local", "seed"), files, "seed local")
        remote, records = self.verify("before")
        self.require(remote == expected_payload(files), "independent seed verification did not establish expected remote fixture")
        self.require(all(p in records for p in expected_payload(files)), "independent seed DB did not establish expected identities")
        return remote, records

    def verify(self, phase):
        # A new unfiltered receiver for every verification, without subject DB
        # or old local payload. Scope is selection of the fixture, not dotfiles.
        label = f"verify-{phase}"
        self.configure(label, skip=False)
        self.sync(f"remote_{phase}", label, "--download-only", *RESYNC)
        actual = self.snapshot(f"remote_{phase}", label)
        records = self.database(f"remote_{phase}", label)
        return actual, records

    def monitor(self, label, phase, mutate, required_patterns, *options):
        support = self.monitor_support
        command = self.command(label, "--monitor", options)
        self.write_json(f"{phase}_command.json", command)
        stdout = self.logs / label / f"{phase}_stdout.log"
        stderr = self.logs / label / f"{phase}_stderr.log"
        self.context.log(f"TC{self.case.case_id} {self.scenario_id} {phase}: {' '.join(command)}")
        process, ready = support._launch_monitor_process(self.context, command, stdout, stderr)
        details = {"initial_sync_complete": ready}
        try:
            self.require(ready, f"{phase}: initial monitor sync did not complete")
            self.effective(support._read_stdout(stdout) + "\n" + support._read_stdout(stderr), label, options)
            offset = support._prepare_monitor_for_local_mutation(process, stdout, details)
            self.require(details.get("monitor_ready_after_initial_sync"), f"{phase}: monitor not ready for mutation")
            mutate()
            observed, output = support._wait_for_stdout_growth_patterns(
                stdout, start_offset=offset, required_patterns=required_patterns, timeout_seconds=180)
            write_text_file(self.state / f"{phase}_mutation_output.txt", output)
            self.check(observed, f"{phase}: expected monitor event(s) not observed: {required_patterns}")
            self.check(support._wait_for_monitor_stdout_quiet(process, stdout, quiet_seconds=5,
                                                            timeout_seconds=30), f"{phase}: monitor did not settle")
            self.check(process.poll() is None, f"{phase}: monitor exited before shutdown")
        finally:
            support._shutdown_monitor_process(process, details)
            self.write_json(f"{phase}_monitor.json", details)
            self.check(details.get("monitor_returncode") in (0, 130), f"{phase}: monitor did not shut down cleanly")
            self.snapshot(f"{phase}_local", label)
            if (self.conf(label) / "items.sqlite3").is_file():
                self.database(f"{phase}_db", label)

    def finish(self):
        self.write_json("result.json", {"errors": self.errors, "status": "fail" if self.errors else "pass"})
        return [str(p) for folder in (self.logs, self.state) for p in sorted(folder.rglob("*")) if p.is_file()]


def run_with_dotfile_scenarios(case, context, original, scenarios):
    """Append isolated scenarios without changing the existing case's contract.

    A full run executes the original case and every new scenario even if one
    fails. A targeted dotfile rerun does not repeat the unrelated original case.
    If an original failure has no precise scenario IDs, force a whole-case
    debug rerun instead of silently dropping that failure.
    """
    selected = context.selected_scenarios_for_case(case.case_id)
    new_ids = set(scenarios)
    chosen = [sid for sid in scenarios if context.should_run_scenario(case.case_id, sid)]
    run_original = not selected or bool(selected - new_ids)
    original_result = None
    artifacts, errors, failed, executed, reports = [], [], [], [], {}
    details = {}
    if run_original:
        try:
            original_result = original(context)
        except Exception as exc:
            if not chosen:
                raise
            # An unrelated original-case exception must not suppress the dotfile scenarios.
            error_file = context.logs_dir / f"tc{case.case_id}" / "original_exception.log"
            write_text_file(error_file, traceback.format_exc())
            original_result = TestResult.fail_result(case.case_id, case.name,
                f"original case exception: {type(exc).__name__}: {exc}", [str(error_file)])
        artifacts.extend(original_result.artifacts)
        details.update(original_result.details)
        executed.extend(details.get("executed_scenario_ids", []))
        if original_result.status != "pass":
            errors.append(original_result.reason or "original scenario(s) failed")
            failed.extend(details.get("failed_scenario_ids", []))
    if chosen:
        context.ensure_refresh_token_available()
    for sid in chosen:
        description, scenario = scenarios[sid]
        context.log(f"Running Test Case {case.case_id} scenario {sid}: {description}")
        fixture = DotfileFixture(case, context, sid)
        executed.append(sid)
        try:
            scenario(fixture)
        except ScenarioPrerequisiteError as exc:
            fixture.errors.append(str(exc))
        except Exception as exc:
            fixture.errors.append(f"{type(exc).__name__}: {exc}")
            write_text_file(fixture.state / "exception.txt", traceback.format_exc())
        artifacts.extend(fixture.finish())
        reports[sid] = fixture.errors
        if fixture.errors:
            failed.append(sid)
            errors.append(f"{sid}: " + "; ".join(fixture.errors))
        context.log(f"Scenario {sid} {'FAILED' if fixture.errors else 'PASSED'}")
    if not chosen:
        return original_result
    # Preserve the original case metadata. Some legacy tests do not publish
    # executed_scenario_ids; don't invent their execution evidence. The runner
    # will still check their observed scenario candidates on mixed selection.
    if not run_original or "executed_scenario_ids" in details or not (selected - new_ids):
        details["executed_scenario_ids"] = executed
    details["dotfile_executed_scenario_ids"] = chosen
    details["dotfile_scenario_failures"] = reports
    # Keep the original counters intact and expose independent uplift counters.
    details["dotfile_scenario_count"] = len(chosen)
    details["dotfile_failed_scenario_ids"] = [sid for sid in chosen if reports[sid]]
    if original_result is not None and original_result.status != "pass" and not original_result.details.get("failed_scenario_ids"):
        details.pop("failed_scenario_ids", None)
    else:
        details["failed_scenario_ids"] = failed
    if errors:
        return TestResult.fail_result(case.case_id, case.name, " | ".join(errors), artifacts, details)
    return TestResult.pass_result(case.case_id, case.name, artifacts, details)

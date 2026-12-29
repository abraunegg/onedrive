#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import sys
import traceback

from framework.auth_preflight import run_auth_preflight
from framework.context import E2EContext
from framework.database_capture import capture_onedrive_databases
from framework.result import TestResult
from framework.timing import TimingJournal
from framework.shared_suite_cleanup import perform_shared_suite_cleanup
from framework.shared_folder_shortcut_cleanup import SharedFolderShortcutCleanupCase
from framework.shared_folder_delta_identity import SharedFolderDeltaIdentityCase
from framework.utils import write_text_file
from testcases_business_shared_folders.bsftc0001_clean_sync_pull_down import (
    BusinessSharedFolderTestCase0001CleanSyncPullDown,
)
from testcases_business_shared_folders.bsftc0002_clean_monitor_pull_down import (
    BusinessSharedFolderTestCase0002CleanMonitorPullDown,
)
from testcases_business_shared_folders.bsftc0003_sync_list_validation import (
    BusinessSharedFolderTestCase0003SyncListValidation,
)
from testcases_business_shared_folders.bsftc0004_shared_files_pull_down import (
    BusinessSharedFolderTestCase0004SharedFilesPullDown,
)
from testcases_business_shared_folders.bsftc0005_get_sharepoint_drive_id_while_monitoring import (
    BusinessSharedFolderTestCase0005GetSharePointDriveIdWhileMonitoring,
)
from testcases_business_shared_folders.bsftc0006_sharepoint_shared_folder_timestamp_replacement import (
    BusinessSharedFolderTestCase0006SharePointTimestampReplacement,
)
from testcases_business_shared_folders.bsftc0007_direct_shared_office_timestamp_replacement import (
    BusinessSharedFolderTestCase0007DirectSharedOfficeTimestampReplacement,
)

from testcases_business_shared_folders.bsftc0008_owner_path_collision import (
    BusinessSharedFolderTestCase0008OwnerPathCollision,
)
from testcases_business_shared_folders.bsftc0011_on_demand_namespace_validation import (
    BusinessSharedFolderTestCase0011OnDemandNamespaceValidation,
)


def build_test_suite() -> list:
    return [
        BusinessSharedFolderTestCase0001CleanSyncPullDown(),
        BusinessSharedFolderTestCase0002CleanMonitorPullDown(),
        BusinessSharedFolderTestCase0003SyncListValidation(),
        BusinessSharedFolderTestCase0004SharedFilesPullDown(),
        BusinessSharedFolderTestCase0005GetSharePointDriveIdWhileMonitoring(),
        BusinessSharedFolderTestCase0006SharePointTimestampReplacement(),
        BusinessSharedFolderTestCase0007DirectSharedOfficeTimestampReplacement(),
        BusinessSharedFolderTestCase0008OwnerPathCollision(),
        SharedFolderShortcutCleanupCase("bsftc0009"),
        SharedFolderDeltaIdentityCase("bsftc0010"),
        BusinessSharedFolderTestCase0011OnDemandNamespaceValidation(),
    ]


def _normalise_case_id(value: str) -> str:
    text = value.strip().lower()
    if not text:
        return ""
    if text.startswith("bsftc"):
        suffix = text[5:]
        if suffix.isdigit() and len(suffix) <= 4:
            return f"bsftc{suffix.zfill(4)}"
        return text
    if text.startswith("bsf"):
        suffix = text[3:]
        if suffix.isdigit() and len(suffix) <= 4:
            return f"bsftc{suffix.zfill(4)}"
        return text
    if text.isdigit() and len(text) <= 4:
        return f"bsftc{text.zfill(4)}"
    return text


def _apply_cli_overrides(args: argparse.Namespace) -> None:
    if args.debug:
        os.environ["E2E_DEBUG"] = "1"
    if args.output_subdir:
        os.environ["E2E_OUTPUT_SUBDIR"] = args.output_subdir
    if args.run_label:
        os.environ["E2E_RUN_LABEL"] = args.run_label

    if args.case_id:
        selected: list[str] = []
        for raw_value in args.case_id:
            for token in raw_value.split(","):
                case_id = _normalise_case_id(token)
                if case_id:
                    selected.append(case_id)
        if selected:
            os.environ["E2E_SELECTED_CASES"] = ",".join(sorted(set(selected)))


def _should_run_case(context: E2EContext, case_id: str) -> bool:
    if not context.selected_case_ids:
        return True
    return _normalise_case_id(case_id) in {_normalise_case_id(value) for value in context.selected_case_ids}


def result_to_actions_case(result: TestResult) -> dict:
    output = {
        "id": result.case_id,
        "name": result.name,
        "status": result.status,
    }
    if result.reason:
        output["reason"] = result.reason
    if result.artifacts:
        output["artifacts"] = result.artifacts
    if result.details:
        output["details"] = result.details
    return output


def _build_metadata(context: E2EContext, selected_case_ids: list[str], executed_case_ids: list[str]) -> dict:
    return {
        "target": context.e2e_target,
        "run_id": context.run_id,
        "run_label": context.run_label,
        "account_label": context.account_label,
        "debug_enabled": context.debug_enabled,
        "suite_cleanup_enabled": True,
        "selected_case_ids": selected_case_ids,
        "executed_case_ids": executed_case_ids,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run OneDrive Business Account Shared Folder E2E test cases")
    parser.add_argument("--case-id", action="append", help="Run only the specified Business shared-folder case id(s). Supports bsftc0001, bsf0001, or 0001.")
    parser.add_argument("--debug", action="store_true", help="Rerun with debug verbosity enabled")
    parser.add_argument("--output-subdir", help="Write results into ci/e2e/out/<subdir>")
    parser.add_argument("--run-label", help="Logical label for this run")
    args = parser.parse_args()

    _apply_cli_overrides(args)
    context = E2EContext.from_environment()
    context.prepare_runtime()
    # An interrupted rerun must never leave an older completed PASS in place.
    (context.out_dir / "results.json").unlink(missing_ok=True)

    if context.e2e_target != "business-shared-folders":
        raise RuntimeError(
            "run_business_shared_folders.py must be executed with E2E_TARGET=business-shared-folders"
        )

    selected_case_ids = sorted(context.selected_case_ids)
    cases_to_run = [testcase for testcase in build_test_suite() if _should_run_case(context, testcase.case_id)]
    executed_case_ids = [testcase.case_id for testcase in cases_to_run]

    suite_metadata = _build_metadata(context, selected_case_ids, executed_case_ids)
    timing = TimingJournal(context)
    timing.begin("auth_preflight")

    # Never report an empty or mismatched selection as successful coverage.
    available_case_ids = {testcase.case_id for testcase in build_test_suite()}
    unknown_cases = {_normalise_case_id(case_id) for case_id in context.selected_case_ids} - available_case_ids
    unknown_scenario_cases = set(context.selected_scenarios) - set(executed_case_ids)
    if unknown_cases or unknown_scenario_cases:
        problems = []
        if unknown_cases:
            problems.append("unknown case IDs: " + ", ".join(sorted(unknown_cases)))
        if unknown_scenario_cases:
            problems.append("scenario filters target unselected or unknown case IDs: "
                            + ", ".join(sorted(unknown_scenario_cases)))
        reason = "Invalid E2E selection: " + "; ".join(problems)
        context.log(reason)
        write_text_file(context.out_dir / "results.json", json.dumps({
            **suite_metadata,
            "cases": [result_to_actions_case(TestResult.fail_result(
                "0000", "E2E selection validation", reason))],
        }, indent=2))
        return 1

    auth_preflight_result = run_auth_preflight(context)
    timing.finish(auth_preflight_result.status)
    if auth_preflight_result.status != "pass":
        context.log(f"Auth preflight FAILED: {auth_preflight_result.reason}")
        results = {
            **suite_metadata,
            "cases": [result_to_actions_case(auth_preflight_result)],
        }
        results_file = context.out_dir / "results.json"
        write_text_file(results_file, json.dumps(results, indent=2, sort_keys=False))
        return 1

    context.log("Auth preflight completed successfully")

    context.log(
        f"Initialising Business Shared Folder E2E framework for target='{context.e2e_target}', "
        f"run_id='{context.run_id}', run_label='{context.run_label}', debug_enabled={context.debug_enabled}"
    )
    identity = (auth_preflight_result.details["drive_id"], auth_preflight_result.details["root_id"])

    def cleanup(stage: str) -> dict:
        context.log(f"Starting mandatory shared-folder {stage} cleanup")
        try:
            result = perform_shared_suite_cleanup(context, identity, stage)
        except Exception as exc:
            error_log = context.logs_dir / f"shared_cleanup_{stage}_exception.log"
            write_text_file(error_log, traceback.format_exc())
            result = {"status": "fail", "reason": str(exc), "artifacts": [str(error_log)], "details": {}}
        context.log(f"Shared-folder {stage} cleanup: {result['status']} {result.get('reason', '')}")
        return result

    timing.begin("startup_cleanup")
    startup = cleanup("startup")
    timing.finish(startup["status"])
    suite_metadata["startup_cleanup"] = startup
    if startup["status"] != "pass":
        write_text_file(context.out_dir / "results.json", json.dumps({
            **suite_metadata,
            "cases": [{"id": "0000", "name": "shared-folder startup cleanup", **startup}],
        }, indent=2))
        return 1

    cases = []
    failed = False

    try:
        for testcase in cases_to_run:
            timing.begin(testcase.case_id)
            context.log(f"Starting test case {testcase.case_id}: {testcase.name}")
            try:
                result = testcase.run(context)
                if result.case_id != testcase.case_id:
                    raise RuntimeError(
                        f"Test case returned mismatched case_id: expected '{testcase.case_id}', got '{result.case_id}'"
                    )
                requested_scenarios = context.selected_scenarios_for_case(testcase.case_id)
                if requested_scenarios:
                    observed_candidates = context.seen_scenario_candidates.get(testcase.case_id, set())
                    missing_scenarios = requested_scenarios - observed_candidates
                    reported_executed = result.details.get("executed_scenario_ids")
                    if isinstance(reported_executed, list):
                        missing_scenarios |= requested_scenarios - set(reported_executed)
                    if missing_scenarios:
                        result = TestResult.fail_result(
                            testcase.case_id, testcase.name,
                            "Requested E2E scenario(s) did not execute: "
                            + ", ".join(sorted(missing_scenarios)),
                            result.artifacts,
                            {**result.details,
                             "requested_scenarios": sorted(requested_scenarios),
                             "observed_scenario_candidates": sorted(observed_candidates),
                             "unexecuted_scenarios": sorted(missing_scenarios)},
                        )

                cases.append(result_to_actions_case(result))
                if result.status != "pass":
                    failed = True
                    captured_databases = capture_onedrive_databases(context, testcase.case_id, reason="failure")
                    if captured_databases:
                        result.artifacts.extend(captured_databases)
                        result.details.setdefault("captured_database_files", captured_databases)
                        cases[-1] = result_to_actions_case(result)
                    context.log(f"Test case {testcase.case_id} FAILED: {result.reason or 'no reason provided'}")
                else:
                    context.log(f"Test case {testcase.case_id} PASSED")
            except Exception as exc:
                failed = True
                tb = traceback.format_exc()
                context.log(f"Unhandled exception in test case {testcase.case_id}: {exc}")
                context.log(tb)
                error_log = context.logs_dir / f"{testcase.case_id}_exception.log"
                write_text_file(error_log, tb)
                failure_result = TestResult(
                    case_id=testcase.case_id,
                    name=testcase.name,
                    status="fail",
                    reason=f"Unhandled exception: {exc}",
                    artifacts=[str(error_log)],
                    details={"exception_type": type(exc).__name__},
                )
                captured_databases = capture_onedrive_databases(context, testcase.case_id, reason="failure")
                if captured_databases:
                    failure_result.artifacts.extend(captured_databases)
                    failure_result.details["captured_database_files"] = captured_databases
                cases.append(result_to_actions_case(failure_result))
            finally:
                timing.finish_case(cases[-1] if cases and cases[-1]["id"] == testcase.case_id else None)
    finally:
        # Run after PASS, testcase failure, exception and debug recovery alike.
        timing.begin("final_cleanup")
        final = cleanup("final")
        timing.finish(final["status"])
        suite_metadata["final_cleanup"] = final
        if final["status"] != "pass":
            failed = True
            cases.append({"id": "9999", "name": "shared-folder final cleanup", **final})

    suite_metadata["timing"] = timing.summary()
    results = {
        **suite_metadata,
        "cases": cases,
    }
    results_file = context.out_dir / "results.json"
    write_text_file(results_file, json.dumps(results, indent=2, sort_keys=False))
    context.log(f"Wrote results to {results_file}")

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

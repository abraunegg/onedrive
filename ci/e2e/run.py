#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import traceback
import time
from pathlib import Path

from framework.auth_preflight import run_auth_preflight
from framework.context import E2EContext
from framework.database_capture import capture_onedrive_databases
from framework.result import TestResult
from framework.timing import TimingJournal
from framework.suite_isolation import needs_checkpoint
from framework.utils import perform_full_account_cleanup, write_text_file
from testcases.tc0001_basic_resync import TestCase0001BasicResync
from testcases.tc0002_sync_list_validation import TestCase0002SyncListValidation
from testcases.tc0003_dry_run_validation import TestCase0003DryRunValidation
from testcases.tc0004_single_directory_sync import TestCase0004SingleDirectorySync
from testcases.tc0005_force_sync_override import TestCase0005ForceSyncOverride
from testcases.tc0006_download_only import TestCase0006DownloadOnly
from testcases.tc0007_download_only_cleanup_local_files import TestCase0007DownloadOnlyCleanupLocalFiles
from testcases.tc0008_upload_only import TestCase0008UploadOnly
from testcases.tc0009_upload_only_no_remote_delete import TestCase0009UploadOnlyNoRemoteDelete
from testcases.tc0010_upload_only_remove_source_files import TestCase0010UploadOnlyRemoveSourceFiles
from testcases.tc0011_skip_file_validation import TestCase0011SkipFileValidation
from testcases.tc0012_skip_dir_validation import TestCase0012SkipDirValidation
from testcases.tc0013_skip_dotfiles_validation import TestCase0013SkipDotfilesValidation
from testcases.tc0014_skip_size_validation import TestCase0014SkipSizeValidation
from testcases.tc0015_skip_symlinks_validation import TestCase0015SkipSymlinksValidation
from testcases.tc0016_check_nosync_validation import TestCase0016CheckNosyncValidation
from testcases.tc0017_check_nomount_validation import TestCase0017CheckNomountValidation
from testcases.tc0018_recycle_bin_validation import TestCase0018RecycleBinValidation
from testcases.tc0019_logging_and_running_config import TestCase0019LoggingAndRunningConfig
from testcases.tc0020_monitor_mode_validation import TestCase0020MonitorModeValidation
from testcases.tc0021_resumable_transfers_validation import TestCase0021ResumableTransfersValidation
from testcases.tc0022_local_first_validation import TestCase0022LocalFirstValidation
from testcases.tc0023_bypass_data_preservation_validation import TestCase0023BypassDataPreservationValidation
from testcases.tc0024_big_delete_safeguard_validation import TestCase0024BigDeleteSafeguardValidation
from testcases.tc0025_invalid_character_filename_validation import TestCase0025InvalidCharacterFilenameValidation
from testcases.tc0026_reserved_device_name_validation import TestCase0026ReservedDeviceNameValidation
from testcases.tc0027_whitespace_trailing_dot_validation import TestCase0027WhitespaceTrailingDotValidation
from testcases.tc0028_control_character_non_utf8_filename_validation import TestCase0028ControlCharacterNonUtf8FilenameValidation
from testcases.tc0029_local_first_upload_only_timestamp_preservation_validation import TestCase0029LocalFirstUploadOnlyTimestampPreservationValidation
from testcases.tc0030_local_rename_propagation_validation import TestCase0030LocalRenamePropagationValidation
from testcases.tc0031_local_directory_rename_propagation_validation import TestCase0031LocalDirectoryRenamePropagationValidation
from testcases.tc0032_remote_rename_reconciliation import TestCase0032RemoteRenameReconciliation
from testcases.tc0033_remote_directory_rename_reconciliation import TestCase0033RemoteDirectoryRenameReconciliation
from testcases.tc0034_local_move_between_directories_validation import TestCase0034LocalMoveBetweenDirectoriesValidation
from testcases.tc0035_remote_move_between_directories_reconciliation import TestCase0035RemoteMoveBetweenDirectoriesReconciliation
from testcases.tc0036_overwrite_replace_existing_file_content_validation import TestCase0036OverwriteReplaceExistingFileContentValidation
from testcases.tc0037_mtime_only_local_change_handling import TestCase0037MtimeOnlyLocalChangeHandling
from testcases.tc0038_delete_and_recreate_with_same_name_validation import TestCase0038DeleteAndRecreateWithSameNameValidation
from testcases.tc0039_empty_directory_handling_validation import TestCase0039EmptyDirectoryHandling
from testcases.tc0040_nested_tree_rename_and_delete_stress_validation import TestCase0040NestedTreeRenameAndDeleteStressValidation
from testcases.tc0041_monitor_mode_local_create_upload import TestCase0041MonitorModeLocalCreateUpload
from testcases.tc0042_monitor_mode_local_modify_upload import TestCase0042MonitorModeLocalModifyUpload
from testcases.tc0043_monitor_mode_local_delete_propagation import TestCase0043MonitorModeLocalDeletePropagation
from testcases.tc0044_monitor_mode_local_rename_propagation import TestCase0044MonitorModeLocalRenamePropagation
from testcases.tc0045_monitor_mode_local_directory_create_propagation import TestCase0045MonitorModeLocalDirectoryCreatePropagation
from testcases.tc0046_monitor_mode_local_directory_rename_propagation import TestCase0046MonitorModeLocalDirectoryRenamePropagation
from testcases.tc0047_monitor_mode_local_directory_delete_propagation import TestCase0047MonitorModeLocalDirectoryDeletePropagation
from testcases.tc0048_monitor_mode_burst_local_file_creates import TestCase0048MonitorModeBurstLocalFileCreates
from testcases.tc0049_monitor_mode_mixed_burst_operations import TestCase0049MonitorModeMixedBurstOperations
from testcases.tc0050_monitor_mode_nested_file_create_inside_new_directory import TestCase0050MonitorModeNestedFileCreateInsideNewDirectory
from testcases.tc0051_monitor_mode_mtime_only_local_change_handling import TestCase0051MonitorModeMtimeOnlyLocalChangeHandling
from testcases.tc0052_monitor_mode_large_file_create_session_upload import TestCase0052MonitorModeLargeFileCreateSessionUpload
from testcases.tc0053_monitor_mode_rename_then_modify import TestCase0053MonitorModeRenameThenModify
from testcases.tc0054_monitor_mode_atomic_save_editor_replace_workflow import TestCase0054MonitorModeAtomicSaveEditorReplaceWorkflow
from testcases.tc0055_upload_only_remove_source_folders import TestCase0055UploadOnlyRemoveSourceFolders
from testcases.tc0056_monitor_mode_create_then_delete_quickly import TestCase0056MonitorModeCreateThenDeleteQuickly
from testcases.tc0057_recycle_bin_delete_behaviour_validation import TestCase0057RecycleBinDeleteBehaviourValidation
from testcases.tc0058_monitor_download_only_cleanup_cadence import TestCase0058MonitorDownloadOnlyCleanupCadence
from testcases.tc0059_websocket_remote_upload_notification import TestCase0059WebSocketRemoteUploadNotification
from testcases.tc0060_monitor_mode_local_move_no_delete_reupload import TestCase0060MonitorModeLocalMoveNoDeleteReupload
from testcases.tc0061_remote_move_into_skip_dir_reconciliation import TestCase0061RemoteMoveIntoSkipDirReconciliation
from testcases.tc0062_transfer_metrics_validation import TestCase0062TransferMetricsValidation
from testcases.tc0063_local_parent_rename_during_download import TestCase0063LocalParentRenameDuringDownload
from testcases.tc0064_mirror_local_state_remote_cleanup import TestCase0064MirrorLocalStateRemoteCleanup
from testcases.tc0065_sync_list_remote_directory_move_reconciliation import TestCase0065SyncListRemoteDirectoryMoveReconciliation
from testcases.tc0066_safebackup_transactional_replacement_validation import TestCase0066SafeBackupTransactionalReplacementValidation
from testcases.tc0067_safebackup_interrupted_replacement_validation import TestCase0067SafeBackupInterruptedReplacementValidation
from testcases.tc0068_safebackup_upload_only_conflict_validation import TestCase0068SafeBackupUploadOnlyConflictValidation
from testcases.tc0069_safebackup_remote_move_destination_collision_validation import TestCase0069SafeBackupRemoteMoveDestinationCollisionValidation
from testcases.tc0070_safebackup_new_file_upload_collision_validation import TestCase0070SafeBackupNewFileUploadCollisionValidation
from testcases.tc0071_safebackup_metadata_only_identity_validation import TestCase0071SafeBackupMetadataOnlyIdentityValidation
from testcases.tc0072_safebackup_preservation_failure_aborts_replacement import TestCase0072SafeBackupPreservationFailureAbortsReplacement
from testcases.tc0073_safebackup_existing_preservation_reuse_validation import TestCase0073SafeBackupExistingPreservationReuseValidation
from testcases.tc0074_safebackup_clean_resync_no_conflict_validation import TestCase0074SafeBackupCleanResyncNoConflictValidation
from testcases.tc0075_safebackup_remote_delete_local_modify_validation import TestCase0075SafeBackupRemoteDeleteLocalModifyValidation
from testcases.tc0076_safebackup_resync_content_conflict_validation import TestCase0076SafeBackupResyncContentConflictValidation
from testcases.tc0077_timestamp_authority_validation import TestCase0077TimestampAuthorityValidation
from testcases.tc0078_monitor_mode_rename_to_invalid_name import TestCase0078MonitorModeRenameToInvalidName
from testcases.tc0079_display_sync_status_validation import TestCase0079DisplaySyncStatusValidation
from testcases.tc0080_monitor_remote_directory_rename_reconciliation import TestCase0080MonitorRemoteDirectoryRenameReconciliation
from testcases.tc0081_historical_database_upgrade_validation import TestCase0081HistoricalDatabaseUpgradeValidation
from testcases.tc0082_single_directory_delete_reconciliation import TestCase0082SingleDirectoryDeleteReconciliation
from testcases.tc0083_delta_children_reconciliation_parity import TestCase0083DeltaChildrenReconciliationParity
from testcases.tc0084_remote_batch_deletion_reconciliation import TestCase0084RemoteBatchDeletionReconciliation
from testcases.tc0085_websocket_wake_during_active_upload import TestCase0085WebSocketWakeDuringActiveUpload
from testcases.tc0086_https_credential_redaction import TestCase0086HTTPSCredentialRedaction
from testcases.tc0087_resync_monitor_working_directory_boundary import TestCase0087ResyncMonitorWorkingDirectoryBoundary
from testcases.tc0088_configuration_resync_policy import TestCase0088ConfigurationResyncPolicy
from testcases.tc0089_git_rsync_monitor_upload_identity import TestCase0089GitRsyncMonitorUploadIdentity
from testcases.tc0090_filesystem_lookup_error_preservation import TestCase0090FilesystemLookupErrorPreservation
from testcases.tc0091_monitor_runtime_telemetry import TestCase0091MonitorRuntimeTelemetry
from testcases.tc0092_upload_only_immutability_option_matrix import TestCase0092UploadOnlyImmutabilityOptionMatrix
from testcases.tc0093_local_first_timestamp_authority import TestCase0093LocalFirstTimestampAuthority
from testcases.tc0094_monitor_status_healthcheck_validation import TestCase0094MonitorStatusHealthcheckValidation
from testcases.tc0095_delta_link_cache_identity import TestCase0095DeltaLinkCacheIdentity
from testcases.tc0096_on_demand_namespace_validation import TestCase0096OnDemandNamespaceValidation


def build_test_suite() -> list:
    return [
        TestCase0001BasicResync(),
        #TestCase0002SyncListValidation(),
        #TestCase0003DryRunValidation(),
        #TestCase0004SingleDirectorySync(),
        #TestCase0005ForceSyncOverride(),
        #TestCase0006DownloadOnly(),
        #TestCase0007DownloadOnlyCleanupLocalFiles(),
        #TestCase0008UploadOnly(),
        #TestCase0009UploadOnlyNoRemoteDelete(),
        #TestCase0010UploadOnlyRemoveSourceFiles(),
        #TestCase0011SkipFileValidation(),
        #TestCase0012SkipDirValidation(),
        #TestCase0013SkipDotfilesValidation(),
        #TestCase0014SkipSizeValidation(),
        #TestCase0015SkipSymlinksValidation(),
        #TestCase0016CheckNosyncValidation(),
        #TestCase0017CheckNomountValidation(),
        #TestCase0018RecycleBinValidation(),
        #TestCase0019LoggingAndRunningConfig(),
        #TestCase0020MonitorModeValidation(),
        #TestCase0021ResumableTransfersValidation(),
        #TestCase0022LocalFirstValidation(),
        #TestCase0023BypassDataPreservationValidation(),
        #TestCase0024BigDeleteSafeguardValidation(),
        #TestCase0025InvalidCharacterFilenameValidation(),
        #TestCase0026ReservedDeviceNameValidation(),
        #TestCase0027WhitespaceTrailingDotValidation(),
        #TestCase0028ControlCharacterNonUtf8FilenameValidation(),
        #TestCase0029LocalFirstUploadOnlyTimestampPreservationValidation(),
        #TestCase0030LocalRenamePropagationValidation(),
        #TestCase0031LocalDirectoryRenamePropagationValidation(),
        #TestCase0032RemoteRenameReconciliation(),
        #TestCase0033RemoteDirectoryRenameReconciliation(),
        #TestCase0034LocalMoveBetweenDirectoriesValidation(),
        #TestCase0035RemoteMoveBetweenDirectoriesReconciliation(),
        #TestCase0036OverwriteReplaceExistingFileContentValidation(),
        #TestCase0037MtimeOnlyLocalChangeHandling(),
        #TestCase0038DeleteAndRecreateWithSameNameValidation(),
        #TestCase0039EmptyDirectoryHandling(),
        #TestCase0040NestedTreeRenameAndDeleteStressValidation(),
        #TestCase0041MonitorModeLocalCreateUpload(),
        #TestCase0042MonitorModeLocalModifyUpload(),
        #TestCase0043MonitorModeLocalDeletePropagation(),
        #TestCase0044MonitorModeLocalRenamePropagation(),
        #TestCase0045MonitorModeLocalDirectoryCreatePropagation(),
        #TestCase0046MonitorModeLocalDirectoryRenamePropagation(),
        #TestCase0047MonitorModeLocalDirectoryDeletePropagation(),
        #TestCase0048MonitorModeBurstLocalFileCreates(),
        #TestCase0049MonitorModeMixedBurstOperations(),
        #TestCase0050MonitorModeNestedFileCreateInsideNewDirectory(),
        #TestCase0051MonitorModeMtimeOnlyLocalChangeHandling(),
        #TestCase0052MonitorModeLargeFileCreateSessionUpload(),
        #TestCase0053MonitorModeRenameThenModify(),
        #TestCase0054MonitorModeAtomicSaveEditorReplaceWorkflow(),
        #TestCase0055UploadOnlyRemoveSourceFolders(),
        #TestCase0056MonitorModeCreateThenDeleteQuickly(),
        #TestCase0057RecycleBinDeleteBehaviourValidation(),
        #TestCase0058MonitorDownloadOnlyCleanupCadence(),
        #TestCase0059WebSocketRemoteUploadNotification(),
        #TestCase0060MonitorModeLocalMoveNoDeleteReupload(),
        #TestCase0061RemoteMoveIntoSkipDirReconciliation(),
        #TestCase0062TransferMetricsValidation(),
        #TestCase0063LocalParentRenameDuringDownload(),
        #TestCase0064MirrorLocalStateRemoteCleanup(),
        #TestCase0065SyncListRemoteDirectoryMoveReconciliation(),
        #TestCase0066SafeBackupTransactionalReplacementValidation(),
        #TestCase0067SafeBackupInterruptedReplacementValidation(),
        #TestCase0068SafeBackupUploadOnlyConflictValidation(),
        #TestCase0069SafeBackupRemoteMoveDestinationCollisionValidation(),
        #TestCase0070SafeBackupNewFileUploadCollisionValidation(),
        #TestCase0071SafeBackupMetadataOnlyIdentityValidation(),
        #TestCase0072SafeBackupPreservationFailureAbortsReplacement(),
        #TestCase0073SafeBackupExistingPreservationReuseValidation(),
        #TestCase0074SafeBackupCleanResyncNoConflictValidation(),
        #TestCase0075SafeBackupRemoteDeleteLocalModifyValidation(),
        #TestCase0076SafeBackupResyncContentConflictValidation(),
        #TestCase0077TimestampAuthorityValidation(),
        #TestCase0078MonitorModeRenameToInvalidName(),
        #TestCase0079DisplaySyncStatusValidation(),
        #TestCase0080MonitorRemoteDirectoryRenameReconciliation(),
        #TestCase0081HistoricalDatabaseUpgradeValidation(),
        #TestCase0082SingleDirectoryDeleteReconciliation(),
        #TestCase0083DeltaChildrenReconciliationParity(),
        #TestCase0084RemoteBatchDeletionReconciliation(),
        #TestCase0085WebSocketWakeDuringActiveUpload(),
        #TestCase0086HTTPSCredentialRedaction(),
        #TestCase0087ResyncMonitorWorkingDirectoryBoundary(),
        #TestCase0088ConfigurationResyncPolicy(),
        #TestCase0089GitRsyncMonitorUploadIdentity(),
        #TestCase0090FilesystemLookupErrorPreservation(),
        #TestCase0091MonitorRuntimeTelemetry(),
        #TestCase0092UploadOnlyImmutabilityOptionMatrix(),
        #TestCase0093LocalFirstTimestampAuthority(),
        #TestCase0094MonitorStatusHealthcheckValidation(),
        #TestCase0095DeltaLinkCacheIdentity(),
        TestCase0096OnDemandNamespaceValidation(),
    ]


def _normalise_case_id(value: str) -> str:
    text = value.strip()
    if not text:
        return ""
    if text.lower().startswith("tc"):
        text = text[2:]
    if text.isdigit() and len(text) <= 4:
        text = text.zfill(4)
    return text


def _apply_cli_overrides(args: argparse.Namespace) -> None:
    if args.debug:
        os.environ["E2E_DEBUG"] = "1"
    if args.skip_suite_cleanup:
        os.environ["E2E_SKIP_SUITE_CLEANUP"] = "1"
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

    if args.scenario:
        mapping: dict[str, set[str]] = {}
        for raw_value in args.scenario:
            case_part, separator, scenario_part = raw_value.partition(":")
            if separator != ":":
                raise RuntimeError(f"Invalid --scenario value '{raw_value}'. Expected CASE:SCENARIO[,SCENARIO]")
            case_id = _normalise_case_id(case_part)
            if not case_id:
                raise RuntimeError(f"Invalid case id in --scenario value '{raw_value}'")
            mapping.setdefault(case_id, set())
            for token in scenario_part.split(","):
                scenario_id = token.strip()
                if scenario_id:
                    mapping[case_id].add(scenario_id)
            if not mapping[case_id]:
                raise RuntimeError(f"No scenario IDs specified in --scenario value '{raw_value}'")
        if mapping:
            os.environ["E2E_SELECTED_SCENARIOS_JSON"] = json.dumps({key: sorted(value) for key, value in mapping.items()}, sort_keys=True)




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
        "skip_suite_cleanup": context.skip_suite_cleanup,
        "selected_case_ids": selected_case_ids,
        "selected_scenarios": {case_id: sorted(values) for case_id, values in sorted(context.selected_scenarios.items())},
        "executed_case_ids": executed_case_ids,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run OneDrive E2E test cases")
    parser.add_argument("--case-id", action="append", help="Run only the specified case id(s). Supports comma-separated values.")
    parser.add_argument("--scenario", action="append", help="Run only the specified scenario(s) for a case. Format: CASE:SCENARIO[,SCENARIO]")
    parser.add_argument("--debug", action="store_true", help="Rerun with debug verbosity enabled")
    parser.add_argument("--skip-suite-cleanup", action="store_true", help="Skip both suite cleanups (only for a controlled debug rerun followed by mandatory post-debug cleanup)")
    parser.add_argument("--output-subdir", help="Write results into ci/e2e/out/<subdir>")
    parser.add_argument("--run-label", help="Logical label for this run (for metadata/logging)")
    args = parser.parse_args()

    _apply_cli_overrides(args)
    context = E2EContext.from_environment()
    context.prepare_runtime()
    # An interrupted rerun must never leave an older completed PASS in place.
    (context.out_dir / "results.json").unlink(missing_ok=True)

    selected_case_ids = sorted(context.selected_case_ids)
    cases_to_run = [testcase for testcase in build_test_suite() if context.should_run_case(testcase.case_id)]
    executed_case_ids = [testcase.case_id for testcase in cases_to_run]

    suite_metadata = _build_metadata(context, selected_case_ids, executed_case_ids)
    timing = TimingJournal(context)
    timing.begin("auth_preflight")
    # Leave time before the GitHub six-hour job limit for final cleanup.
    # A budget stop is a failed/incomplete suite, never a reduced PASS.
    # The automatic debug rerun inherits the same deadline, not a new budget.
    deadline = float(os.environ.get("E2E_TEST_DEADLINE_MONOTONIC", "0"))
    if not deadline and os.environ.get("GITHUB_ACTIONS") == "true":
        budget_minutes = float(os.environ.get("E2E_PRIMARY_BUDGET_MINUTES", "270"))
        if budget_minutes <= 0:
            raise RuntimeError("E2E_PRIMARY_BUDGET_MINUTES must be positive")
        deadline = time.monotonic() + budget_minutes * 60
    suite_metadata["test_deadline_monotonic"] = deadline

    # A misspelled case/scenario filter must fail before authentication or
    # destructive suite setup, not produce a workflow with zero executed tests.
    available_case_ids = {testcase.case_id for testcase in build_test_suite()}
    unknown_cases = context.selected_case_ids - available_case_ids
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

    expected_drive_identity = (auth_preflight_result.details["drive_id"], auth_preflight_result.details["root_id"])

    if not context.skip_suite_cleanup:
        timing.begin("startup_cleanup")
        context.log("Starting suite-wide cleanup of local and remote OneDrive content")
        try:
            context.bootstrap_suite_cleanup_config_dir()
            cleanup_ok, cleanup_reason, cleanup_artifacts, cleanup_details = perform_full_account_cleanup(
                onedrive_bin=context.real_onedrive_bin,
                repo_root=context.repo_root,
                config_dir=context.suite_cleanup_config_dir,
                sync_dir=context.suite_cleanup_sync_dir,
                log_dir=context.suite_cleanup_log_dir,
                expected_drive_identity=expected_drive_identity,
            )
        except Exception as exc:
            cleanup_ok, cleanup_reason = False, f"Startup cleanup exception: {exc}"
            error_log = context.logs_dir / "startup_cleanup_exception.log"
            write_text_file(error_log, traceback.format_exc())
            cleanup_artifacts, cleanup_details = [str(error_log)], {}
        suite_metadata["startup_cleanup"] = {"status": "pass" if cleanup_ok else "fail",
                                              "details": cleanup_details, "artifacts": cleanup_artifacts}
        timing.finish("pass" if cleanup_ok else "fail")
        if not cleanup_ok:
            context.log(f"Suite cleanup FAILED: {cleanup_reason}")

            results = {
                **suite_metadata,
                "cases": [
                    {
                        "id": "0000",
                        "name": "suite cleanup",
                        "status": "fail",
                        "reason": cleanup_reason,
                        "artifacts": cleanup_artifacts,
                        "details": cleanup_details,
                    }
                ],
            }

            results_file = context.out_dir / "results.json"
            results_json = json.dumps(results, indent=2, sort_keys=False)
            write_text_file(results_file, results_json)
            return 1

        context.log("Suite-wide cleanup completed successfully")
    else:
        context.log("Skipping suite-wide cleanup because E2E_SKIP_SUITE_CLEANUP is enabled")

    context.log(
        f"Initialising E2E framework for target='{context.e2e_target}', "
        f"run_id='{context.run_id}', run_label='{context.run_label}', debug_enabled={context.debug_enabled}"
    )

    cases = []
    failed = False
    # Independent testcases must not repeatedly pull fixtures left by other
    # cases. These measured hot boundaries remove the preceding group once,
    # before the next group of unscoped/whole-root operations. TC0002,
    # TC0012 and TC0024 leave particularly large fixture collections.
    last_executed = None
    suite_metadata["checkpoint_cleanups"] = []

    try:
        for testcase in cases_to_run:
            if deadline and time.monotonic() >= deadline:
                failed = True
                reason = "E2E execution budget reached; stopping before the next case to reserve time for mandatory cleanup"
                context.log(reason)
                cases.append({"id": "0000", "name": "suite execution budget", "status": "fail",
                              "reason": reason, "details": {"non_rerunnable": True}})
                break
            current_id = testcase.case_id
            if not context.skip_suite_cleanup and needs_checkpoint(last_executed, current_id):
                stage = f"checkpoint_before_tc{testcase.case_id}"
                timing.begin(stage)
                context.log(f"Starting verified account-root isolation: {stage}")
                try:
                    context.bootstrap_suite_cleanup_config_dir()
                    ok, reason, artifacts, details = perform_full_account_cleanup(
                        onedrive_bin=context.real_onedrive_bin,
                        repo_root=context.repo_root,
                        config_dir=context.suite_cleanup_config_dir,
                        sync_dir=context.suite_cleanup_sync_dir,
                        log_dir=context.logs_dir / stage,
                        expected_drive_identity=expected_drive_identity,
                    )
                except Exception as exc:
                    ok, reason = False, f"Checkpoint cleanup exception: {exc}"
                    error_log = context.logs_dir / stage / "exception.log"
                    write_text_file(error_log, traceback.format_exc())
                    artifacts, details = [str(error_log)], {}
                timing.finish("pass" if ok else "fail")
                suite_metadata["checkpoint_cleanups"].append({
                    "before_case": testcase.case_id, "status": "pass" if ok else "fail",
                    "reason": reason, "artifacts": artifacts, "details": details,
                })
                if not ok:
                    failed = True
                    cases.append({"id": "0000", "name": stage, "status": "fail",
                                  "reason": reason, "artifacts": artifacts,
                                  "details": {**details, "non_rerunnable": True}})
                    context.log(f"Account-root isolation FAILED: {reason}")
                    break
                context.log(f"Account-root isolation verified: {stage}")
                if deadline and time.monotonic() >= deadline:
                    failed = True
                    reason = "E2E execution budget reached after checkpoint cleanup"
                    cases.append({"id": "0000", "name": "suite execution budget", "status": "fail",
                                  "reason": reason, "details": {"non_rerunnable": True}})
                    context.log(reason)
                    break
            last_executed = current_id
            timing.begin(f"tc{testcase.case_id}")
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
                        # An invalid filter cannot be counted as test coverage,
                        # even if the testcase itself returns PASS after no work.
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
        # Never destroy evidence during a debug rerun. Primary suites should
        # clean after tests even if one of them throws an exception.
        if not context.skip_suite_cleanup:
            timing.begin("final_cleanup")
            context.log("Starting end-of-suite permanent cleanup")
            try:
                # Fresh local and DB state: do not reuse the startup inventory.
                context.bootstrap_suite_cleanup_config_dir()
                cleanup_ok, cleanup_reason, cleanup_artifacts, cleanup_details = perform_full_account_cleanup(
                    onedrive_bin=context.real_onedrive_bin,
                    repo_root=context.repo_root,
                    config_dir=context.suite_cleanup_config_dir,
                    sync_dir=context.suite_cleanup_sync_dir,
                    log_dir=context.logs_dir / "_suite_cleanup_final",
                    expected_drive_identity=expected_drive_identity,
                )
                suite_metadata["final_cleanup"] = {"status": "pass" if cleanup_ok else "fail",
                                                   "details": cleanup_details, "artifacts": cleanup_artifacts}
                if not cleanup_ok:
                    failed = True
                    cases.append({
                        "id": "9999", "name": "final suite cleanup", "status": "fail",
                        "reason": cleanup_reason, "artifacts": cleanup_artifacts,
                        "details": cleanup_details,
                    })
                    context.log(f"Final suite cleanup FAILED: {cleanup_reason}")
                else:
                    context.log("Final suite cleanup completed and active remote state verified")
            except Exception as exc:
                failed = True
                error_log = context.logs_dir / "final_cleanup_exception.log"
                write_text_file(error_log, traceback.format_exc())
                cases.append({
                    "id": "9999", "name": "final suite cleanup", "status": "fail",
                    "reason": f"Exception during final cleanup: {exc}",
                    "artifacts": [str(error_log)],
                })
                suite_metadata["final_cleanup"] = {"status": "fail", "reason": str(exc)}
                context.log(f"Final suite cleanup threw an exception: {exc}")
            finally:
                shutil.rmtree(context.suite_cleanup_config_dir, ignore_errors=True)
                timing.finish(suite_metadata["final_cleanup"]["status"])

    suite_metadata["timing"] = timing.summary()
    results = {
        **suite_metadata,
        "cases": cases,
    }

    results_file = context.out_dir / "results.json"
    results_json = json.dumps(results, indent=2, sort_keys=False)
    write_text_file(results_file, results_json)

    context.log(f"Wrote results to {results_file}")

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

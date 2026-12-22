from __future__ import annotations

import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from framework.context import E2EContext
from framework.manifest import build_manifest, write_manifest
from framework.utils import command_to_string, run_command, write_text_file
from testcases.remote_move_identity import MonitoredRemoteMoveCase, snapshot_remote_identities


class TestCase0096ConditionalRemoteDeletion(MonitoredRemoteMoveCase):
    case_id = "0096"
    name = "conditional remote deletion eTag protection"
    description = (
        "Validate HTTP 412 and retained database identities after concurrent remote content changes, "
        "rename and relocation; matching file and recursive directory deletes must still succeed"
    )

    @staticmethod
    def _snapshot(config_dir: Path, root_name: str) -> dict[str, tuple[str, str, str]]:
        # Read only stopped test-owned databases. Never manufacture an eTag or
        # replace the historical baseline with freshly queried remote metadata.
        db_path = config_dir / "items.sqlite3"
        identities = snapshot_remote_identities(db_path, root_name)
        with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as db:
            tags = {
                (drive_id, item_id): tag
                for drive_id, item_id, tag in db.execute("SELECT driveId, id, eTag FROM item")
            }
            if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise RuntimeError("Conditional deletion test database integrity check failed")
        return {path: (*identity, tags[identity]) for path, identity in identities.items()}

    def run(self, context: E2EContext):
        layout = self.prepare_case_layout(context)
        work, logs, state = layout.work_dir, layout.log_dir, layout.state_dir
        root_name = f"ZZ_E2E_TC0096_{context.run_id}_{os.getpid()}"
        roots = {name: work / f"{name}-root" for name in ("actor", "subject", "before", "after")}
        configs = {name: work / f"conf-{name}" for name in roots}
        for name, root in roots.items():
            root.mkdir(parents=True, exist_ok=True)
            config = f'# tc0096 {name}\nsync_dir = "{root}"\n'
            if name == "actor":
                config = self._build_config_text(root, logs / "app-logs")
            context.prepare_minimal_config_dir(configs[name], config)

        modified = f"{root_name}/modified.txt"
        renamed = f"{root_name}/rename-me.txt"
        relocated = f"{root_name}/move-me.txt"
        renamed_target = f"{root_name}/renamed.txt"
        relocated_target = f"{root_name}/Destination/moved.txt"
        control_file = f"{root_name}/delete-me.txt"
        control_dir = f"{root_name}/DeleteTree"
        control_child = f"{control_dir}/Nested/child.txt"
        anchor = f"{root_name}/anchor.txt"
        contents = {
            modified: "TC0096 original content\n",
            renamed: "TC0096 renamed identity\n",
            relocated: "TC0096 relocated identity\n",
            control_file: "TC0096 matching file delete\n",
            control_child: "TC0096 matching recursive directory delete\n",
            anchor: "TC0096 retained anchor\n",
        }
        for path, content in contents.items():
            write_text_file(roots["actor"] / path, content)
        (roots["actor"] / root_name / "Destination").mkdir(parents=True)

        metadata = state / "metadata.txt"
        artifacts = [str(metadata)]
        details: dict[str, object] = {"root_name": root_name}

        def fail(reason: str):
            self.write_metadata(metadata, details)
            return self.fail_result(reason=reason, artifacts=artifacts, details=details)

        def phase(label: str, client: str, *options: str):
            command = [
                context.onedrive_bin, "--display-running-config", "--sync", "--verbose",
                "--single-directory", root_name, "--confdir", str(configs[client]), *options,
            ]
            context.log(f"Executing TC{self.case_id} {label}: {command_to_string(command)}")
            result = run_command(command, cwd=context.repo_root)
            for suffix, output in (("stdout", result.stdout), ("stderr", result.stderr)):
                path = logs / f"{label}_{suffix}.log"
                write_text_file(path, output)
                artifacts.append(str(path))
            details[f"{label}_returncode"] = result.returncode
            return result

        def snapshot(label: str, client: str):
            records = self._snapshot(configs[client], root_name)
            path = state / f"{label}_manifest.txt"
            write_manifest(path, build_manifest(roots[client]))
            artifacts.append(str(path))
            details[label] = records
            return records

        if phase("seed", "actor", "--upload-only", "--resync", "--resync-auth").returncode != 0:
            return fail("Fixture upload failed")
        if phase("baseline", "subject", "--download-only", "--resync", "--resync-auth").returncode != 0:
            return fail("Subject baseline download failed")
        baseline = snapshot("subject_before", "subject")
        for path, content in contents.items():
            local_path = roots["subject"] / path
            if not local_path.is_file() or local_path.read_text(encoding="utf-8") != content:
                return fail(f"Subject did not acquire original content: {path}")
        for path in (modified, renamed, relocated, control_file, control_dir, control_child):
            if not baseline.get(path) or not baseline[path][2]:
                return fail(f"No usable baseline eTag: {path}")

        # The actor changes real online state while the subject is stopped.
        # Rename/relocation MUST be an identity-preserving Graph move, not a
        # delete/reupload that would simply cause the subject to receive a 404.
        new_content = "TC0096 remotely modified content must survive a stale delete\n"
        write_text_file(roots["actor"] / modified, new_content)
        if phase("remote_modify", "actor", "--upload-only").returncode != 0:
            return fail("Independent actor modification failed")
        move_stdout, move_stderr = logs / "move_stdout.log", logs / "move_stderr.log"
        artifacts.extend((str(move_stdout), str(move_stderr)))
        move_error = self._move_existing_items_online(
            context, config_dir=configs["actor"], sync_root=roots["actor"], root_name=root_name,
            moves=[(renamed, renamed_target), (relocated, relocated_target)],
            stdout_file=move_stdout, stderr_file=move_stderr, details=details,
        )
        if move_error:
            return fail(move_error)

        # Independently confirm the actual DriveItems have new eTags while the
        # subject still has the old ones. Unchanged controls need matching tags.
        if phase("verify_before", "before", "--download-only", "--resync", "--resync-auth").returncode != 0:
            return fail("Independent pre-delete remote verification failed")
        before = snapshot("remote_before", "before")
        stale_paths = {modified: modified, renamed: renamed_target, relocated: relocated_target}
        expected_content = {
            modified: new_content, renamed_target: contents[renamed],
            relocated_target: contents[relocated], anchor: contents[anchor],
        }
        for old, current in stale_paths.items():
            if (current not in before or before[current][:2] != baseline[old][:2]
                    or not before[current][2] or before[current][2] == baseline[old][2]):
                return fail(f"Remote mutation did not establish a deliberately stale eTag for the same identity: {old}")
            if old != current and old in before:
                return fail(f"Remote move left the old path present: {old}")
        for path in (control_file, control_dir, control_child):
            if before.get(path) != baseline[path]:
                return fail(f"Matching-eTag control unexpectedly changed online: {path}")
        for path, content in expected_content.items():
            local_path = roots["before"] / path
            if not local_path.is_file() or local_path.read_text(encoding="utf-8") != content:
                return fail(f"Pre-delete remote content mismatch: {path}")

        for path in (*stale_paths, control_file):
            (roots["subject"] / path).unlink()
        shutil.rmtree(roots["subject"] / control_dir)

        # Upload-only processes local deletions against the untouched baseline
        # without first applying a remote delta or refreshing the target eTags.
        result = phase("conditional_delete", "subject", "--upload-only")
        output = result.stdout + "\n" + result.stderr
        if result.returncode != 0:
            return fail("Subject conditional deletion sync did not complete")
        if output.count("Conditional remote deletion rejected (HTTP 412 - Precondition Failed)") != len(stale_paths):
            return fail("Expected exactly one HTTP 412 rejection per stale DriveItem")
        for path in stale_paths:
            if not self._monitor_output_contains(
                output, f"Conditional remote deletion rejected (HTTP 412 - Precondition Failed): {path}"
            ):
                return fail(f"No path-specific HTTP 412 diagnostic for stale deletion: {path}")
            if not self._monitor_output_contains(
                output, f"Retaining local database entry because remote delete did not complete: {path}"
            ):
                return fail(f"No retained database-entry diagnostic for stale deletion: {path}")
        for path in (control_file, control_dir):
            if not self._monitor_output_contains(output, f"Successfully deleted item from Microsoft OneDrive: {path}"):
                return fail(f"No successful matching-eTag deletion for: {path}")

        subject_after = snapshot("subject_after", "subject")
        for path in stale_paths:
            if subject_after.get(path) != baseline[path]:
                return fail(f"Failed conditional delete changed the original database record: {path}")
        if any(path == control_file or path == control_dir or path.startswith(control_dir + "/")
               for path in subject_after):
            return fail("Successful delete left file or directory subtree database records")

        if phase("verify_after", "after", "--download-only", "--resync", "--resync-auth").returncode != 0:
            return fail("Independent post-delete remote verification failed")
        after = snapshot("remote_after", "after")
        for path, content in expected_content.items():
            verified = roots["after"] / path
            if (path not in after or after[path][:2] != before[path][:2]
                    or not verified.is_file() or verified.read_text(encoding="utf-8") != content):
                return fail(f"Remote survivor lost original identity or content: {path}")
        if any(path == control_file or path == control_dir or path.startswith(control_dir + "/")
               or path in (renamed, relocated) for path in after):
            return fail("Remote verification found a deleted control or obsolete moved path")

        self.write_metadata(metadata, details)
        return self.pass_result(artifacts=artifacts, details=details)

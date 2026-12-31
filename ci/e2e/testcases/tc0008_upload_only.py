from __future__ import annotations

import hashlib
import os
from pathlib import Path

from framework.base import E2ETestCase
from framework.context import E2EContext
from framework.manifest import build_manifest, write_manifest, snapshot_tree, diff_tree_snapshots, write_tree_snapshot
from framework.result import TestResult
from framework.utils import command_to_string, run_command, write_onedrive_config, write_text_file


class TestCase0008UploadOnly(E2ETestCase):
    case_id = "0008"
    name = "upload-only behaviour"
    description = (
        "Validate complete upload-only local trees, L10N/I18N pathnames, "
        "path-length boundaries, simple uploads and upload-session transfers"
    )

    LARGE_SIZE_BYTES = 6 * 1024 * 1024

    def _write_config(self, config_path: Path, sync_dir: Path) -> None:
        # Keep sync_dir in the config, matching the established multi-phase
        # upload tests. Passing --syncdir on every invocation changes the
        # effective configuration and requires --resync on every invocation.
        write_onedrive_config(
            config_path,
            '# tc0008 config\nbypass_data_preservation = "true"\n'
            + f'sync_dir = "{sync_dir}"\n',
        )

    @staticmethod
    def _write_large_file(path: Path, size_bytes: int) -> str:
        path.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        block = b"TC0008 deterministic upload-session payload 0123456789abcdef\n" * 4096
        remaining = size_bytes
        with path.open("wb") as handle:
            while remaining:
                payload = block[:min(len(block), remaining)]
                handle.write(payload)
                digest.update(payload)
                remaining -= len(payload)
        return digest.hexdigest()

    @staticmethod
    def _name_at_bytes(prefix: str, unit: str, size: int, suffix: str = ".txt") -> str:
        remaining = size - len((prefix + suffix).encode("utf-8"))
        if remaining < 0:
            raise AssertionError("TC0008 filename fixture cannot fit requested size")
        count, padding = divmod(remaining, len(unit.encode("utf-8")))
        result = prefix + unit * count + "x" * padding + suffix
        if len(result.encode("utf-8")) != size:
            raise AssertionError("TC0008 filename fixture has incorrect UTF-8 byte length")
        return result

    def _build_small_fixture(self, upload_root: Path, root_name: str) -> dict[str, str]:
        files: dict[str, str] = {
            f"{root_name}/Simple/small-simple-upload.txt": "TC0008 small simple-upload payload\n",
            f"{root_name}/Trees/Latin/de-DE/Projekt/README.txt": "German tree root\n",
            f"{root_name}/Trees/Latin/de-DE/Projekt/Daten/Überblick.txt": "German tree data overview\n",
            f"{root_name}/Trees/Latin/de-DE/Projekt/Daten/Unterordner/Änderungen.txt": "German nested change log\n",
            f"{root_name}/Trees/Latin/de-DE/Projekt/Notizen/Größe-und-Maße.txt": "German notes\n",
            f"{root_name}/Trees/RTL/ar-SA/مشروع/README.txt": "Arabic tree root\n",
            f"{root_name}/Trees/RTL/ar-SA/مشروع/بيانات/ملف-01.txt": "Arabic data one\n",
            f"{root_name}/Trees/RTL/ar-SA/مشروع/بيانات/ملف-02.txt": "Arabic data two\n",
            f"{root_name}/Trees/RTL/ar-SA/مشروع/ملاحظات/نهائي.txt": "Arabic nested notes\n",
            f"{root_name}/Trees/CJK/ja-JP/日本語/プロジェクト/README.txt": "Japanese tree root\n",
            f"{root_name}/Trees/CJK/ja-JP/日本語/プロジェクト/資料/最初.txt": "Japanese first document\n",
            f"{root_name}/Trees/CJK/ja-JP/日本語/プロジェクト/資料/二番目.txt": "Japanese second document\n",
            f"{root_name}/Trees/CJK/ja-JP/日本語/プロジェクト/深い/ファイル/終端.txt": "Japanese deep document\n",
            f"{root_name}/Trees/Indic/hi-IN/हिन्दी/परियोजना/README.txt": "Hindi tree root\n",
            f"{root_name}/Trees/Indic/hi-IN/हिन्दी/परियोजना/डेटा/फाइल-01.txt": "Hindi data one\n",
            f"{root_name}/Trees/Indic/hi-IN/हिन्दी/परियोजना/डेटा/फाइल-02.txt": "Hindi data two\n",
            f"{root_name}/Trees/Indic/hi-IN/हिन्दी/परियोजना/नोट्स/अंतिम.txt": "Hindi nested notes\n",
            f"{root_name}/Trees/Emoji/👨‍👩‍👧‍👦/📁/README.txt": "Emoji tree root\n",
            f"{root_name}/Trees/Emoji/👨‍👩‍👧‍👦/📁/資料/📄-one.txt": "Emoji tree document one\n",
            f"{root_name}/Trees/Emoji/👨‍👩‍👧‍👦/📁/資料/📄-two.txt": "Emoji tree document two\n",
            f"{root_name}/Trees/Emoji/👨‍👩‍👧‍👦/📁/深い/終端.txt": "Emoji tree deep document\n",
            f"{root_name}/L10N/en-US/hello-world.txt": "English baseline\n",
            f"{root_name}/L10N/de-DE/Grüße-und-Äpfel.txt": "German umlauts\n",
            f"{root_name}/L10N/fr-FR/éléphant-à-paris.txt": "French accents\n",
            f"{root_name}/L10N/es-ES/niño-año.txt": "Spanish accents\n",
            f"{root_name}/L10N/pt-BR/ação-coração.txt": "Portuguese accents\n",
            f"{root_name}/L10N/pl-PL/Zażółć-gęślą-jaźń.txt": "Polish extended Latin\n",
            f"{root_name}/L10N/cs-CZ/Příliš-žluťoučký.txt": "Czech extended Latin\n",
            f"{root_name}/L10N/hu-HU/árvíztűrő-tükörfúrógép.txt": "Hungarian extended Latin\n",
            f"{root_name}/L10N/ro-RO/șțăîâ-combinate.txt": "Romanian extended Latin\n",
            f"{root_name}/L10N/tr-TR/İstanbul-ışık.txt": "Turkish dotted and dotless I\n",
            f"{root_name}/L10N/el-GR/Καλημέρα-κόσμε.txt": "Greek pathname\n",
            f"{root_name}/L10N/ru-RU/Привет-мир.txt": "Russian pathname\n",
            f"{root_name}/L10N/uk-UA/Київ-дані.txt": "Ukrainian pathname\n",
            f"{root_name}/L10N/he-IL/שלום-עולם.txt": "Hebrew RTL pathname\n",
            f"{root_name}/L10N/ar-SA/مرحبا-بالعالم.txt": "Arabic RTL pathname\n",
            f"{root_name}/L10N/fa-IR/فارسی-آزمایش.txt": "Persian RTL pathname\n",
            f"{root_name}/L10N/hi-IN/नमस्ते-दुनिया.txt": "Devanagari pathname\n",
            f"{root_name}/L10N/bn-BD/বাংলা-পথ.txt": "Bengali pathname\n",
            f"{root_name}/L10N/th-TH/สวัสดี-โลก.txt": "Thai pathname\n",
            f"{root_name}/L10N/vi-VN/Tiếng-Việt.txt": "Vietnamese pathname\n",
            f"{root_name}/L10N/ko-KR/안녕하세요-세계.txt": "Korean pathname\n",
            f"{root_name}/L10N/ja-JP/こんにちは-世界.txt": "Japanese pathname\n",
            f"{root_name}/L10N/zh-CN/你好-世界.txt": "Simplified Chinese pathname\n",
            f"{root_name}/L10N/zh-TW/繁體-中文.txt": "Traditional Chinese pathname\n",
            f"{root_name}/I18N/Combining/Cafe\u0301-combining.txt": "Decomposed combining accent\n",
            f"{root_name}/I18N/Combining/na\u0303o-combining.txt": "Decomposed tilde accent\n",
            f"{root_name}/I18N/Emoji/emoji-👨‍👩‍👧‍👦.txt": "Emoji ZWJ sequence\n",
            f"{root_name}/I18N/Spaces/filename with spaces - v1.txt": "Spaces and punctuation\n",
            f"{root_name}/I18N/Punctuation/apostrophe's-(v1).txt": "Safe punctuation\n",
            f"{root_name}/I18N/Deep/Regional/Asia/日本語/深い/ファイル.txt": "Deep multilingual pathname\n",
        }
        for byte_length in (247, 248, 251, 254, 255):
            for label, unit in (("ascii", "a"), ("two-byte", "ä"), ("three-byte", "漢"), ("four-byte", "📁")):
                filename = self._name_at_bytes(f"{label}-{byte_length}-", unit, byte_length)
                files[f"{root_name}/Boundaries/{label}/{filename}"] = f"TC0008 {label} {byte_length}-byte filename\n"
        # Keep the successful seed comfortably inside the service's effective
        # full-path limit. The account/root prefix is part of the server path
        # evaluation, so a locally measured 380-400 character path is not a
        # safe upload fixture.
        deep_components = [f"level-{index:02d}-" + "p" * 40 for index in range(5)]
        near_path = f"{root_name}/" + "/".join(deep_components) + "/terminal.txt"
        near_sibling = f"{root_name}/" + "/".join(deep_components) + "/second.txt"
        if not 280 <= len(near_path) < 330:
            raise AssertionError(f"TC0008 full-path fixture is outside the safe range: {len(near_path)}")
        files[near_path] = f"TC0008 long valid full path ({len(near_path)} chars)\n"
        files[near_sibling] = "TC0008 second file in long valid tree\n"
        for relative, content in files.items():
            write_text_file(upload_root / relative, content)
        return files

    def run(self, context: E2EContext) -> TestResult:
        layout = self.prepare_case_layout(context, case_dir_name="tc0008", ensure_refresh_token=True)
        work_dir, log_dir, state_dir = layout.work_dir, layout.log_dir, layout.state_dir
        upload_root = work_dir / "uploadroot"
        upload_conf = work_dir / "conf-upload"
        verify_root = work_dir / "verifyroot"
        verify_conf = work_dir / "conf-verify"
        root_name = f"ZZ_E2E_TC0008_{context.run_id}_{os.getpid()}"
        context.bootstrap_config_dir(upload_conf)
        self._write_config(upload_conf / "config", upload_root)
        context.bootstrap_config_dir(verify_conf)
        self._write_config(verify_conf / "config", verify_root)

        small_payloads = self._build_small_fixture(upload_root, root_name)
        large_relative = f"{root_name}/Large/large-session-upload.bin"
        large_path = upload_root / large_relative
        first_stdout = log_dir / "upload_only_small_stdout.log"
        first_stderr = log_dir / "upload_only_small_stderr.log"
        second_stdout = log_dir / "upload_only_large_stdout.log"
        second_stderr = log_dir / "upload_only_large_stderr.log"
        verify_stdout = log_dir / "verify_stdout.log"
        verify_stderr = log_dir / "verify_stderr.log"
        remote_manifest_file = state_dir / "remote_verify_manifest.txt"
        metadata_file = state_dir / "upload_metadata.txt"
        artifacts = [str(path) for path in (first_stdout, first_stderr, second_stdout, second_stderr, verify_stdout, verify_stderr, remote_manifest_file, metadata_file)]
        details: dict[str, object] = {
            "root_name": root_name,
            "small_file_count": len(small_payloads),
            "small_upload_maximum_bytes": max(len(content.encode("utf-8")) for content in small_payloads.values()),
            "large_relative": large_relative,
            "large_size_bytes": self.LARGE_SIZE_BYTES,
            "boundary_component_bytes": [247, 248, 251, 254, 255],
            "boundary_utf8_widths": [1, 2, 3, 4],
        }

        def run_upload(phase: str, stdout_file: Path, stderr_file: Path, resync: bool):
            command = [context.onedrive_bin, "--display-running-config", "--sync", "--verbose", "--upload-only"]
            if resync:
                command.extend(("--resync", "--resync-auth"))
            command.extend(("--confdir", str(upload_conf),))
            context.log(f"Executing Test Case {self.case_id} {phase}: {command_to_string(command)}")
            result = run_command(command, cwd=context.repo_root)
            write_text_file(stdout_file, result.stdout)
            write_text_file(stderr_file, result.stderr)
            output = result.stdout + "\n" + result.stderr
            details[f"{phase}_command"] = command_to_string(command)
            details[f"{phase}_returncode"] = result.returncode
            # The normal --verbose output does not expose the internal upload
            # session URL marker. That marker appeared during debug reruns
            # only, which made a successful primary upload look like a test
            # failure. Follow TC0052's working pattern: prove the transfer by
            # observing the client progress and completion lines, then prove
            # the remote size and hash independently below.
            if phase == "large upload-session phase":
                large_progress = f"Uploading: ./{large_relative} ... 100%"
                large_completion = f"Uploading new file: ./{large_relative} ... done"
                details[f"{phase}_progress_observed"] = large_progress in output
                details[f"{phase}_completion_observed"] = large_completion in output
            return result

        before_small = snapshot_tree(upload_root)
        first_result = run_upload("small simple-upload phase", first_stdout, first_stderr, True)
        after_small = snapshot_tree(upload_root)
        small_differences = diff_tree_snapshots(before_small, after_small)
        write_tree_snapshot(state_dir / "local_before_small.json", before_small)
        write_tree_snapshot(state_dir / "local_after_small.json", after_small)
        write_text_file(state_dir / "local_small_differences.txt", "\n".join(small_differences) + ("\n" if small_differences else ""))
        artifacts.extend((str(state_dir / "local_before_small.json"), str(state_dir / "local_after_small.json"), str(state_dir / "local_small_differences.txt")))
        if small_differences:
            return self.fail_result(self.case_id, self.name, f"Small upload phase mutated local payload: {small_differences[0]}", artifacts, details)
        if first_result.returncode != 0:
            return self.fail_result(self.case_id, self.name, f"Small upload-only phase failed with status {first_result.returncode}", artifacts, details)

        large_hash = self._write_large_file(large_path, self.LARGE_SIZE_BYTES)
        details["large_sha256"] = large_hash
        before_large = snapshot_tree(upload_root)
        second_result = run_upload("large upload-session phase", second_stdout, second_stderr, False)
        after_large = snapshot_tree(upload_root)
        large_differences = diff_tree_snapshots(before_large, after_large)
        write_tree_snapshot(state_dir / "local_before_large.json", before_large)
        write_tree_snapshot(state_dir / "local_after_large.json", after_large)
        write_text_file(state_dir / "local_large_differences.txt", "\n".join(large_differences) + ("\n" if large_differences else ""))
        artifacts.extend((str(state_dir / "local_before_large.json"), str(state_dir / "local_after_large.json"), str(state_dir / "local_large_differences.txt")))
        if large_differences:
            return self.fail_result(self.case_id, self.name, f"Large upload phase mutated local payload: {large_differences[0]}", artifacts, details)
        if second_result.returncode != 0:
            return self.fail_result(self.case_id, self.name, f"Large upload-only phase failed with status {second_result.returncode}", artifacts, details)
        if not details["large upload-session phase_progress_observed"] or not details["large upload-session phase_completion_observed"]:
            return self.fail_result(
                self.case_id,
                self.name,
                "Large upload phase did not demonstrate the expected upload progress and completion",
                artifacts,
                details,
            )

        expected_manifest = build_manifest(upload_root)
        write_manifest(state_dir / "expected_local_manifest.txt", expected_manifest)
        artifacts.append(str(state_dir / "expected_local_manifest.txt"))
        verify_command = [context.onedrive_bin, "--display-running-config", "--sync", "--verbose", "--download-only", "--resync", "--resync-auth", "--single-directory", root_name, "--confdir", str(verify_conf)]
        context.log(f"Executing Test Case {self.case_id} verify: {command_to_string(verify_command)}")
        verify_result = run_command(verify_command, cwd=context.repo_root)
        write_text_file(verify_stdout, verify_result.stdout)
        write_text_file(verify_stderr, verify_result.stderr)
        remote_manifest = build_manifest(verify_root)
        write_manifest(remote_manifest_file, remote_manifest)
        details["verify_returncode"] = verify_result.returncode
        details["expected_manifest_entries"] = len(expected_manifest)
        details["remote_manifest_entries"] = len(remote_manifest)
        if verify_result.returncode != 0:
            return self.fail_result(self.case_id, self.name, f"Independent remote verification failed with status {verify_result.returncode}", artifacts, details)
        if remote_manifest != expected_manifest:
            return self.fail_result(self.case_id, self.name, "Remote manifest differs from the complete local upload-only tree", artifacts, details)
        for relative, expected_content in small_payloads.items():
            verified = verify_root / relative
            if not verified.is_file() or verified.read_text(encoding="utf-8") != expected_content:
                return self.fail_result(self.case_id, self.name, f"Verified small-file content mismatch: {relative}", artifacts, details)
        verified_large = verify_root / large_relative
        if not verified_large.is_file() or verified_large.stat().st_size != self.LARGE_SIZE_BYTES:
            return self.fail_result(self.case_id, self.name, "Verified large upload has the wrong size", artifacts, details)
        verified_digest = hashlib.sha256()
        with verified_large.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                verified_digest.update(block)
        if verified_digest.hexdigest() != large_hash:
            return self.fail_result(self.case_id, self.name, "Verified large upload content hash differs from the local source", artifacts, details)
        details["verified_large_sha256"] = verified_digest.hexdigest()
        write_text_file(metadata_file, "\n".join(f"{key}={value}" for key, value in details.items()) + "\n")
        return self.pass_result(self.case_id, self.name, artifacts, details)

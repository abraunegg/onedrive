from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path

from framework.base import E2ETestCase
from framework.context import E2EContext
from framework.utils import command_to_string, write_text_file
from framework.result import TestResult


class TestCase0086HTTPSCredentialRedaction(E2ETestCase):
    case_id = "0086"
    name = "HTTPS debug OAuth credential redaction"
    description = (
        "Ensure authenticated --debug-https output preserves HTTP diagnostics "
        "without revealing OAuth bearer, access, refresh, or legacy tempauth values "
        "during a real upload-session and independent download round trip"
    )

    # Match credential-bearing fields irrespective of HTTP/1.1, HTTP/2,
    # URL-encoded form, or JSON presentation. Keep matches out of artifacts.
    SENSITIVE_FIELDS = re.compile(
        r'(?i)((?:proxy-)?authorization\s*:\s*)(?!bearer\s+\[REDACTED\]|\[REDACTED\])(?:bearer\s+)?([^\s\]\r\n]+)'
        r'|((?:access_token|refresh_token)(?:\s*=\s*|\s*"\s*:\s*"?))(?!\[REDACTED\])([^\s&"\],}\r\n]+)'
    )
    BEARER = re.compile(r'(?i)\bbearer\s+(?!\[REDACTED\])([A-Za-z0-9._~+/-]{12,})')

    # Inspect URL parameters separately from OAuth form/JSON fields. Preserve
    # delimiters and reject malformed or partially redacted values as well.
    TRANSFER_QUERY = re.compile(
        r"(?i)([?&](?:tempauth|access_token)=)(\[REDACTED\][^\s&\"'\]#,}]*|[^\s&\"'\]#,}]*)"
    )
    LARGE_SIZE = 21 * 1024 * 1024  # Three fragments with a 10 MiB fragment size.

    @classmethod
    def _query_matches(cls, text: str):
        return cls.TRANSFER_QUERY.finditer(text)

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _diagnostic_phase(self, context, command, conf_dir, stdout_file, stderr_file):
        # Capture the pre-run token as well as any rotated token after the run.
        token_path = conf_dir / "refresh_token"
        tokens = {token_path.read_text(encoding="utf-8").strip()}
        context.log(f"Executing Test Case {self.case_id}: {command_to_string(command)}")
        details = {}
        try:
            result = subprocess.run(
                command, cwd=context.repo_root, capture_output=True, text=True,
                errors="replace", timeout=300, check=False,
            )
            raw_stdout, raw_stderr = result.stdout, result.stderr
            details["returncode"] = result.returncode
        except subprocess.TimeoutExpired:
            # Do not publish incomplete raw output on timeout.
            raw_stdout, raw_stderr = "", ""
            details["returncode"] = None
            details["timed_out"] = True
        if token_path.is_file():
            tokens.add(token_path.read_text(encoding="utf-8").strip())
        tokens = {token for token in tokens if len(token) >= 12}
        raw_combined = raw_stdout + "\n" + raw_stderr
        query_matches = list(self._query_matches(raw_combined))
        leaked_query = any(m.group(2) != "[REDACTED]" for m in query_matches)
        # Remove URL values first; the original OAuth-field regex also matches
        # access_token parameters but does not understand every URL delimiter.
        query_safe = self.TRANSFER_QUERY.sub(lambda m: m.group(1) + "[REDACTED]", raw_combined)
        leaked_field = bool(self.SENSITIVE_FIELDS.search(query_safe))
        leaked_bearer = bool(self.BEARER.search(raw_combined))
        leaked_refresh = any(token in raw_combined for token in tokens)

        def sanitize(value: str) -> str:
            value = self.TRANSFER_QUERY.sub(lambda m: m.group(1) + "[REDACTED]", value)
            value = self.SENSITIVE_FIELDS.sub(
                lambda match: (match.group(1) or match.group(3)) + "[REDACTED]", value,
            )
            value = self.BEARER.sub("Bearer [REDACTED]", value)
            for token in tokens:
                value = value.replace(token, "[REDACTED]")
            return value

        # Never persist a failing credential-bearing transcript: even an
        # unexpected representation of the same credential could escape a regex.
        if leaked_field or leaked_bearer or leaked_refresh or leaked_query:
            safe_stdout = safe_stderr = "Credential exposure detected; transcript withheld.\n"
        else:
            safe_stdout, safe_stderr = sanitize(raw_stdout), sanitize(raw_stderr)
        write_text_file(stdout_file, safe_stdout)
        write_text_file(stderr_file, safe_stderr)

        diagnostic_present = bool(re.search(
            r'(?im)(?:^\*\s+(?:Trying|Connected|SSL|ALPN|TLS)|^>\s*(?:GET|POST|PUT|HTTP/)|^<\s*HTTP/|HTTP Response Headers:)',
            raw_combined,
        ))
        authorization_redacted = bool(re.search(
            r'(?i)(?:proxy-)?authorization\s*:\s*\[REDACTED\]', raw_combined,
        ))
        tempauth = [m for m in query_matches if "tempauth=" in m.group(1).lower()]
        details.update({
            "https_diagnostic_present": diagnostic_present,
            "authorization_redacted": authorization_redacted,
            "credential_field_leak": leaked_field,
            "bare_bearer_leak": leaked_bearer,
            "bootstrap_refresh_token_leak": leaked_refresh,
            "transfer_query_credential_leak": leaked_query,
            "tempauth_observation": (
                "FAIL" if any(m.group(2) != "[REDACTED]" for m in tempauth)
                else "PASS" if tempauth else "NOT EXERCISED"
            ),
            "tempauth_application_log_observed": any(
                "HTTP " in line and " request to URL:" in line
                and re.search(r"(?i)[?&]tempauth=\[REDACTED\]", line)
                for line in raw_combined.splitlines()
            ),
            "sharepoint_resource_auth_observed": bool(re.search(
                r"SharePoint access token acquired(?: via SSO)? for https://", raw_combined
            )),
        })
        if leaked_field or leaked_bearer or leaked_refresh or leaked_query:
            return details, "OAuth or transfer URL credential exposure detected (transcript withheld)"
        if details["returncode"] != 0:
            return details, "Authenticated HTTPS diagnostic sync did not complete successfully"
        if not diagnostic_present:
            return details, "No HTTPS request/response diagnostic output was observed"
        if not authorization_redacted:
            return details, "No redacted Authorization header was observed in HTTPS debug output"
        if "Sync with Microsoft OneDrive is complete" not in raw_combined:
            return details, "Authenticated sync completion was not demonstrated"
        return details, ""

    def run(self, context: E2EContext) -> TestResult:
        layout = self.prepare_case_layout(context, case_dir_name="tc0086", ensure_refresh_token=True)
        root_name = f"ZZ_E2E_TC0086_{context.run_id}_{os.getpid()}"
        sync_root = layout.work_dir / "syncroot"
        verify_root = layout.work_dir / "verifyroot"
        conf_dir = layout.work_dir / "conf-main"
        verify_conf = layout.work_dir / "conf-verify"
        stdout_file = layout.log_dir / "debug_https_stdout.log"
        stderr_file = layout.log_dir / "debug_https_stderr.log"
        verify_stdout = layout.log_dir / "download_debug_https_stdout.log"
        verify_stderr = layout.log_dir / "download_debug_https_stderr.log"
        metadata_file = layout.state_dir / "metadata.txt"
        artifacts = [str(stdout_file), str(stderr_file), str(metadata_file)]

        context.prepare_minimal_config_dir(
            conf_dir,
            f'# tc0086 authenticated HTTPS diagnostics\nsync_dir = "{sync_root}"\n'
            'bypass_data_preservation = "true"\nfile_fragment_size = "10"\n',
        )
        write_text_file(sync_root / root_name / "probe.txt", "TC0086 real authenticated request\n")
        large_file = sync_root / root_name / "session-probe.bin"
        with large_file.open("wb") as handle:
            for _ in range(self.LARGE_SIZE // (1024 * 1024)):
                handle.write(os.urandom(1024 * 1024))
        expected = {name: self._sha256(sync_root / root_name / name)
                    for name in ("probe.txt", "session-probe.bin")}
        details: dict[str, object] = {"root_name": root_name, "expected_sha256": expected}
        common = [
            context.onedrive_bin, "--display-running-config", "--sync", "--verbose", "--verbose", "--debug-https",
            "--resync", "--resync-auth", "--single-directory", root_name,
        ]
        upload, error = self._diagnostic_phase(
            context, common + ["--confdir", str(conf_dir)], conf_dir, stdout_file, stderr_file,
        )
        details.update(upload)  # Retain the existing top-level upload diagnostics.
        details["upload"] = upload
        if not error:
            # Fresh config/database and empty directory: no local reuse can satisfy
            # the downloaded SHA-256 checks. The existing suite owns remote cleanup.
            (verify_root / root_name).mkdir(parents=True)
            context.prepare_minimal_config_dir(
                verify_conf, f'sync_dir = "{verify_root}"\ndownload_only = "true"\n',
            )
            artifacts.extend([str(verify_stdout), str(verify_stderr)])
            download, error = self._diagnostic_phase(
                context, common + ["--download-only", "--confdir", str(verify_conf)],
                verify_conf, verify_stdout, verify_stderr,
            )
            details["download"] = download
            if not error:
                observed = {name: self._sha256(verify_root / root_name / name)
                            if (verify_root / root_name / name).is_file() else None
                            for name in expected}
                details["downloaded_sha256"] = observed
                if observed != expected:
                    error = "Independent download SHA-256 verification failed"
                elif "entra" in context.account_label.lower() and not all(
                    phase["sharepoint_resource_auth_observed"] for phase in (upload, download)
                ):
                    error = "Entra profile did not exercise SharePoint resource authentication in both phases"
        self.write_metadata(metadata_file, details)
        if error:
            return self.fail_result(reason=error, artifacts=artifacts, details=details)
        return self.pass_result(artifacts=artifacts, details=details)

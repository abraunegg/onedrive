# E2E automatic failure rerun support

This folder now supports a two-pass CI model:

1. Run the primary E2E suite normally using `ci/e2e/run.py`
2. Parse `results.json` and automatically rerun only failed cases/scenarios with debug enabled using `ci/e2e/rerun_failures.py`

## Entra ID transfer authentication profiles

`e2e-business-entra.yaml` and `e2e-sharepoint-entra.yaml` run the same
`run.py` suite as Business and SharePoint respectively. They retain the
existing `E2E_TARGET` values (`business` and `sharepoint`) so account-specific
case assertions, debug reruns and cleanup remain unchanged. The existing
`E2E_ACCOUNT_LABEL` and PR-summary `--heading` distinguish the profiles.

Create the GitHub environments `e2e-business-entra` and `e2e-sharepoint-entra`.
Provide `APPLICATION_ID_ENTRA` and `REFRESH_TOKEN_BUSINESS_ENTRA` to both
(environments may hold the same dedicated account credentials). Provide
`SHAREPOINT_DRIVEID_ENTRA` to the SharePoint environment only. The refresh token
must be obtained using the designated application ID. Configure the tenant's
application-specific SharePoint pre-authentication Deny rule for that same ID.
Do not change the legacy profiles or their credentials. Use dedicated test data:
the harness permanently deletes content during account cleanup. The Business
profile must use a dedicated OneDrive and the SharePoint profile a dedicated
document library, not a library used by the existing SharePoint workflow.

The workflows reuse the existing `config.sharepoint` base-config seed, which
is prepended to generated configs regardless of `E2E_TARGET`. For Business it
contains only `application_id`; for SharePoint it also contains `drive_id`.
Both use the default Global authority to avoid overriding the independent Azure
configuration permutations in TC0019. No testcase is selected out or duplicated.

TC0081 builds and executes historical v2.5.5 against the online account to
create, mutate and settle an authentic historical database checkpoint. DB-0001
uses the current binary in an isolated fresh-client configuration to verify
remote content and item identities before upgrading the historical database.
This avoids requiring the historical binary to support the new SharePoint
transfer authentication mechanism under the Deny rule. The existing content,
identity, database upgrade, repeatability and recovery assertions remain
applicable to both legacy and Entra profiles; failures remain visible in the
normal gate. Live validation of the new profiles requires the configured
secrets and tenant policy.


## TC0002 — `sync_list` rule-processing contract

TC0002's **primary objective** is to establish that the client reads and applies
**the exact rules in each scenario's `sync_list`, in their declared order**, and
selects the included files/directories while excluding the specified paths.
This covers precedence, rooted versus unrooted rules, ancestors needed for
included descendants, wildcard matching, trailing slashes, and combinations
of inclusion and exclusion. The configured rules and each scenario's expected
path-level outcomes define the contract, not the presence or absence of a
particular resync flag.

The TC0002 command intentionally includes `--resync --resync-auth` to provide a
reproducible evaluation baseline. **Do not audit TC0002 as a database-lifecycle
or resync-required test.** Other tests cover persistent-database transitions.
The `--download-only --cleanup-local-files` scenarios additionally validate
that the same selection decisions preserve out-of-scope local data and remove
eligible in-scope local-only data where explicitly expected. `sync_list` is a
selection profile, not a general local-file retention override.

Evidence depends on the scenario mode:

- **Single pass:** compare the client's actual include/process/skip events with
  the scenario's exact expected and forbidden paths. These decisions validate
  rule processing; they do **not** independently verify remote file contents.
- **Cleanup regression:** run an unrestricted seed followed by restricted
  cleanup, compare before/after local manifests and expected removal/retention
  decisions. Issue [#3655](https://github.com/abraunegg/onedrive/issues/3655)
  is a relevant trailing-slash regression.
- **Root-file contract:** run upload and fresh-download checks with
  `sync_root_files` both enabled and disabled.

When auditing TC0002, inspect **every scenario**: ordered rule text, intended
selection, actual command and effective configuration, emitted decisions, and
whatever local/remote outcome that scenario really asserts. Do not equate a
zero exit or matching log with a remote readback that was not performed.
Historical `sync_list` issues also include [#3931](https://github.com/abraunegg/onedrive/issues/3931)
for shared-folder inclusion/exclusion ordering.

## TC0019 — option incompatibility and startup validation

TC0019 preserves the existing real logging and runtime-config synchronisation
scenario (`OC-0001`) and additionally stress-tests
`ApplicationConfig.checkForBasicOptionConflicts()` using isolated per-scenario
configurations (`OC-0002` onward). Three invalid configurations are deliberately
rejected by the config parser *before* the basic-conflict checker (OC-0002,
OC-0004 and OC-0034); these are explicitly marked as parser-stage tests.
The new checks cover invalid permissions,
conflicting operation modes, resync/query combinations, missing option
prerequisites, invalid argument values, the #3970 `mirror_local_state` rules,
CLI/config-file precedence, multi-error diagnostics, and accepted controls.
CLI-only commands are passed on the command line; they are not written as
unsupported config-file keys. OC-0033 confirms that an empty configured
`log_dir` falls back to the default instead of being rejected.

The option-validation scenarios execute the real client with
`--display-running-config --dry-run --logout`; unlike `--display-config`,
`--display-running-config` does not bypass option validation. The dry-run logout
provides a safe, successful early-exit path for positive controls. These
scenarios must not perform Microsoft Graph operations or modify the test's
local canary or protected config/database state. Each rejection must return
`EXIT_FAILURE` (`1`) with its **specific expected diagnostic**; an unrelated
error or resync-required exit (`78`) is not accepted. Validator-stage cases
require effective-option output; parser-stage rejection cases must terminate
before that display, with their actual parser diagnostic. OC-0033 is an
accepted parser-normalisation control (exit `0`), not a rejection.

Per-scenario stdout/stderr and a machine-readable result matrix are preserved
under `logs/tc0019/option_conflicts` and `state/tc0019/option_conflicts.json`.
The `failed_scenario_ids` and `executed_scenario_ids` results support targeted
automatic debug reruns. For example:

```bash
python3 -u ci/e2e/run.py --case-id 0019 \
  --scenario 0019:OC-0054,OC-0059,OC-0064 \
  --debug --output-subdir tc0019-options-debug
```

TC0019 checks that valid `local_first + mirror_local_state` configuration is
**accepted**; actual remote-only deletion functionality remains covered by
TC0064. This is distinct from TC0088, which validates mandatory resync
transitions and exit status `78` rather than incompatible startup options.

### Azure and National Cloud configuration resolution

OC-0075–OC-0091 extend TC0019 to 91 scenarios. They exercise global defaults
(omitted and empty options), explicit global tenant selection, USL4, USL5,
DE and CN with a synthetic tenant ID, all four National Clouds with omitted
or empty tenant IDs, and the existing unsupported-endpoint global fallback.
Each scenario checks both effective Azure configuration values and exactly
one instance of each resolved Azure authentication endpoint and SharePoint
DNS suffix against independent expected values. Rejections must report the
specific missing-tenant diagnostic. The existing startup-only execution and
local-state checks apply; the new scenarios additionally verify that the
isolated refresh token is unchanged. The result matrix records expected and
observed values. These are configuration checks, not live sovereign-cloud
authentication, OAuth scope issuance or transfer tests. The harness retains
its ordinary authentication preflight requirements.

## Primary run

```bash
python3 -u ci/e2e/run.py
```

## Automatic debug rerun

```bash
python3 -u ci/e2e/rerun_failures.py   --results ci/e2e/out/results.json   --output-subdir debug-rerun   --run-label debug-rerun
```

This will:
- read the failed cases from the primary `results.json`
- narrow the rerun to only failed case IDs
- narrow scenario-based cases to only failed scenario IDs when available
- rerun with debug verbosity enabled
- write rerun outputs into `ci/e2e/out/debug-rerun/`

## Direct filtered reruns

### Rerun one case

```bash
python3 -u ci/e2e/run.py --case-id 0024 --debug --output-subdir tc0024-debug
```

### Rerun multiple cases

```bash
python3 -u ci/e2e/run.py --case-id 0002,0021,0024 --debug --output-subdir targeted-debug
```

### Rerun only selected scenarios

```bash
python3 -u ci/e2e/run.py   --case-id 0002,0021   --scenario 0002:SL-0004,SL-0018   --scenario 0021:RT-0001   --debug   --output-subdir targeted-scenarios-debug
```

## Environment-driven controls

These are also supported if you prefer using workflow env vars:
- `E2E_DEBUG=1`
- `E2E_OUTPUT_SUBDIR=<subdir>`
- `E2E_RUN_LABEL=<label>`
- `E2E_SKIP_SUITE_CLEANUP=1`
- `E2E_SELECTED_CASES=0002,0021`
- `E2E_SELECTED_SCENARIOS_JSON={"0002": ["SL-0004"], "0021": ["RT-0001"]}`

## CI artifact credential boundary

The GitHub E2E workflows upload `ci/e2e/out` for diagnostics. Authentication
configuration directories, including every `refresh_token`, must remain in the
private runner work tree (`E2EContext.work_root`) and must **never** be created
beneath `ci/e2e/out`. The final `artifact_safety.py` check runs even if the test
suite fails. If a refresh token or symbolic link is found in the artifact tree,
the upload is blocked; the workflow also explicitly excludes `refresh_token`
filenames as a separate safeguard. Do not add a test that writes authentication
files under the published logs/state directories.

## TC0086 — HTTPS transfer credential redaction

TC0086 retains the authenticated text probe and adds a 21 MiB upload with
10 MiB fragments, followed by an independent download-only sync with a fresh
configuration and database. Both files must match their original SHA-256
hashes. Both phases capture HTTPS diagnostics in memory and check the existing
OAuth assertions plus URL `tempauth` and `access_token` parameters before
publishing artifacts. If exposure is detected, the phase transcript is withheld;
metadata and failure messages contain no credential values.

The upload and download metadata each record `tempauth_observation` as PASS,
FAIL or NOT EXERCISED, and whether an application-level redacted URL was seen.
Absence of a legacy URL credential is not evidence of legacy redaction; review
these observations across the legacy Business and SharePoint profiles. Entra
profiles additionally require SharePoint resource authentication in both phases.
The existing Authorization and HTTPS diagnostic assertions apply to both phases.
No new testcase, account profile or credential is required.

## Issue #3970 — upload-only local filesystem immutability (Phase A)

**This test uplift intentionally precedes the application fix.** The existing
`master` client is expected to fail some of these assertions. A red outcome
with a local `safeBackup` in the differences file is evidence of the bug, not a
reason to relax the testcase. Do not run the five-hour suite to establish this.

The existing TC0068 (tracked conflict) and TC0070 (untracked collision) retain
their real TXT/XLSX/PDF/PNG/JPEG fixtures and independent download-only remote
verification. Their old requirement for exactly one local and remote
`safeBackup` has been replaced by **zero local payload changes** and **zero
remote safeBackup files**. An unchanged second upload-only run is attempted
only if the first pass has not already demonstrated a mutation. TC0008,
TC0009 and TC0029 also enforce complete local-tree immutability, retaining
their existing upload/timestamp/remote-verification assertions.

The test-root snapshot is in `framework.manifest.snapshot_tree` (alongside the
harness's existing path manifests), capturing relative paths including the
sync-root itself; file types, SHA-256, sizes, mtime_ns, ctime_ns, permissions,
and symlink targets. It intentionally excludes atime because reading files to
hash them can update atime. Evidence is written under the testcase's
`state` directory, not inside the synchronised tree or a credential directory.
This comparison observes **net state**; it does not claim to detect transient
create-and-delete activity that leaves no observable difference.

TC0092 adds a lightweight 8-way matrix for previously **untracked** online-name
collisions. All options are set through valid config-file keys and every test
uses `--upload-only`, never source-removal options:

| Scenario | local_first | disable_upload_validation | bypass_data_preservation |
| --- | --- | --- | --- |
| UP-0001 | false | false | false |
| UP-0002 | false | false | true |
| UP-0003 | false | true | false |
| UP-0004 | false | true | true |
| UP-0005 | true | false | false |
| UP-0006 | true | false | true |
| UP-0007 | true | true | false |
| UP-0008 | true | true | true |

Each case includes an older local TXT conflict versus a newer online TXT,
identical TXT, matching zero-byte TXT, a local-only upload and an online-only
file. The client must not mutate the local tree. With `local_first=false`, the
online conflicting bytes must remain authoritative. With `local_first=true`,
the older local conflicting bytes must become authoritative **online**, without
changing local files. A fresh, isolated download-only client verifies remote
canonical bytes and absence of uploaded safeBackup files. Repeated sync runs
catch non-converging state; the repeat is skipped on an already-red first pass.
Remote fixtures are scoped using `--single-directory` to avoid touching unrelated
online data.

**Shortest red-baseline probe (before running the heavy-media cases):**

```bash
python3 -u ci/e2e/run.py --case-id 0092 \
  --scenario 0092:UP-0001,UP-0003 \
  --output-subdir issue3970-red-fast
```

These two older-local/newer-online untracked cases contrast ordinary upload
validation with `disable_upload_validation=true`. If either detects a local
mutation, retain its before/after JSON snapshots, differences and logs as the
red-baseline evidence. There is no need to spend five hours reproducing it.

**Recommended red-baseline run against unmodified `master`:**

```bash
python3 -u ci/e2e/run.py --case-id 0068,0070,0092 \
  --scenario 0092:UP-0001,UP-0003,UP-0005,UP-0007 \
  --output-subdir issue3970-red-baseline
```

**After fixing the client, targeted green-gate run:**

```bash
python3 -u ci/e2e/run.py --case-id 0008,0009,0023,0029,0068,0070,0092 \
  --output-subdir issue3970-targeted
```

The `--scenario` filter is applied to TC0092 only. TC0023 remains the normal
bidirectional `bypass_data_preservation=true` regression: it intentionally
allows the local canonical file to be replaced **without** safeBackup. TC0010
and TC0055 explicitly request source removal and therefore are not subject to
the ordinary upload-only immutability contract.

All TC0092 scenario outcomes are exported as `executed_scenario_ids` and
`failed_scenario_ids` so the existing targeted debug-rerun mechanism can narrow
retries to the failures. Be careful to distinguish **PASS** from **PASS WITH
RECOVERY** as with every other E2E gate.

## Issue #3990 — Shared Folder owner-path name-collision regression

`SFPTC0004` (Personal) and `BSFTC0008` (Business) exercise the actual
owner-side name collision reported in #3990. Business runs both the
SharePoint-backed (`SP-0000`–`SP-0010`) and user-owned (`UO-0000`–`UO-0010`)
backends; Personal runs `SL-0000`–`SL-0010`. The test discovers and validates
the **Graph owner root name and item ID**. The collision branches use the
*shortcut name searched by the historical bug*; deeper branches also use the
actual owner name. A SharePoint-backed shortcut may point to a drive root named
`root`, whereas a user-owned shortcut can have a different local display name.

Each backend creates a unique `ZZ_E2E_...` directory **only** beneath its
existing Shared Folder fixture parent. It uploads five test-owned files under
both exact-name and prefix-name collision branches (including nested repeats)
and a non-colliding control. A separate download-only client verifies the
initial remote upload; another client changes online eTags/content. The
already-synchronised client must reconcile those changes without moving a file
outside the shortcut. Only after download-only path checks pass is normal
bidirectional no-op reconciliation permitted. Fresh Graph downloads and item
IDs guard against deletion/recreation and remote reuploads.

The 11 permutations per backend cover no `sync_list`, whole-share inclusion,
deep subtree and exact-file inclusion, exclusion-first literal rules,
wildcard/globbing selection, wildcard exclusion, and multiple shortcuts.
**Each filtered client also receives an actual online change after its
initial resync**; merely passing an initial download is insufficient.

The immutable fixture is never renamed, overwritten, or deleted. Cleanup is
limited to the exact reserved testcase directory, and is attempted only after
all content, item-identity, and path-safety assertions succeed; an unsafe
failure deliberately leaves that owned subtree for manual inspection and
reports its path in the testcase metadata. Logs and manifests are written to
`ci/e2e/out` without writing refresh tokens there. Both tests must pass on
primary execution before #3991 is ready for reporter validation.

The new cases are registered in `run_personal_shared_folders.py` and
`run_business_shared_folders.py`. Targeted runs use the existing case filter:

```bash
python3 -u ci/e2e/run_personal_shared_folders.py --case-id sfptc0004
python3 -u ci/e2e/run_business_shared_folders.py --case-id bsftc0008
```

Use `E2E_SELECTED_SCENARIOS_JSON` for the existing scenario-filter mechanism,
e.g. `{"sfptc0004":["SL-0003","SL-0004"],"bsftc0008":["SP-0003","UO-0004"]}`.

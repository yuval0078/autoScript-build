# Complete Windows installation

The bootstrap package is intentionally incomplete: it contains the launcher and
Interface, while Analyzer, Runner and Builder require separate installation in
Updates. Updating Interface alone does not install those components. If the
signed catalog is expired or cannot be fetched, the Install buttons are disabled.

The complete setup fixes this distribution gap. Its `installation` directory
contains the current signed catalog, detached signature and all four unchanged
release ZIPs. On launch, `AutoScriptLauncher.exe` verifies installed files and installs or repairs components
through `ComponentUpdateManager`, then opens the managed Interface. Signature,
SHA-256, size, archive safety, version and atomic activation checks remain active.
The normal Updates dialog continues to work with the same per-user registry.

Installation requires no AutoScript account, Python, administrator access or
network while the included catalog is valid. Login is needed to use the cloud app.
Healthy component versions, research files, credentials and annotations are
preserved. Damaged or unverifiable components are restored from the current
signed catalog. Interrupted setup resumes with the remaining components. Healthy
installations do not reinstall components or require the original catalog to be valid.
For an expired or older catalog during installation, the launcher retrieves
current signed metadata and any newly required archives; it never disables expiry
or rollback protection. Extract the entire distribution before launching it.

## Build from verified release archives

1. Download the current signed catalog and its `.sig` into a payload directory.
2. Download the exact four component ZIPs referenced by that catalog into the
   same directory. Do not use a component filename or hash from another release.
3. Build `packaging/pyinstaller/Launcher.spec` from this checkout with PyInstaller.
   Each runtime remains isolated; existing released components can be reused.
4. Assemble the distribution (the output filename must not already exist):

```powershell
python scripts/create_complete_setup.py `
  --launcher-directory path/to/dist/AutoScriptLauncher `
  --payload-directory path/to/payload `
  --output path/to/AutoScript-complete-setup-windows-x86_64.zip
```

The assembler authenticates the catalog with the pinned trust key, verifies all
four archive sizes/hashes and archive safety, and emits a sibling SHA-256 file.

## Validate the packaged executable

Extract the resulting ZIP, then run the launcher without opening the cloud app:

```powershell
AutoScriptLauncher.exe --install-bundle path/to/installation `
  --root path/to/isolated-test-store --report path/to/install-report.json
```

This diagnostic mode uses only local signed payloads, never network fallback,
and reports success only after all missing components are activated. Inspect the
report and the four active pointers under the isolated store. Repeat the command
to check that setup is idempotent. Run normal installation as a Windows user by
double-clicking the launcher; it uses `%LOCALAPPDATA%/AutoScript`.

## Disk space, repair and failure recovery

Before installing any local payload, setup authenticates the catalog, verifies
all required archive hashes and calculates the peak additional space required
on the installation drive. It reserves at least 64 MiB (or 5% for larger plans)
for filesystem overhead and installation records. Each component checks space
again before copying and before extraction, because another process may consume
space after the initial check. Insufficient space reports the target path, required
space and available space. All sizes refer to the installation drive, which can
be different from the drive containing the downloaded ZIP.

After extraction, a file inventory records SHA-256 and size for every component
file. Subsequent launches check these records; missing EXEs, missing runtime DLLs,
same-size file corruption and damaged inventory records trigger repair. A valid
registry can also repair an unreadable active pointer. Invalid registry data is
never silently discarded. Legacy installations without file inventories require
a one-time verified reinstall of the affected components.

The active pointer and registry are committed with a recoverable transaction.
Both new documents and both original backups are written and flushed before any
live record changes. If saving fails, rollback renames the prewritten backups
instead of allocating more disk space. An interrupted journal is recovered under
the update lock at the next start. If recovery itself is blocked, its journal is
preserved and the error explains why recovery could not complete.

Every caught setup failure is translated to a reason and recovery action. The
message includes the failed component/stage where known. Normal Windows setup
uses a native error dialog that does not depend on a working Qt runtime. A text
log is attempted in the temporary directory; inability to write that log never
suppresses the error. Diagnostic mode writes a JSON error report and returns
exit code 2. If the report cannot be written, the native error message also
explains the report-writing failure.

To simulate low space in the packaged diagnostic installer without filling a real disk:

```powershell
AutoScriptLauncher.exe --install-bundle path/to/installation `
  --root path/to/isolated-test-store --report path/to/error-report.json `
  --space-limit-bytes 0
```

The diagnostic cap can only reduce actual available space; it cannot bypass
space checks. It is not used by normal installation. To test the delivered ZIP
including repair and failure reports:

```powershell
python scripts/verify_complete_setup.py --setup path/to/setup.zip `
  --workspace path/to/new-empty-test-directory --report path/to/validation.json
```

As with any Windows program, if Windows or security software prevents the EXE
from starting at all, the operating system must display that failure; installer
code cannot run its own dialog in that case.

## Rachel's installation report, 11 December 2026

The exact bootstrap from `components-r25` matches GitHub's published SHA-256
`e5bf23334acd1cdd7f988efc6541c8fbe42e3a19c7f3c2d4cedd390393d32ebc`.
Its only root executables are Interface and Launcher; Analyzer and Runner are
absent. Its trust key matches the current pinned release key.

The release catalog was renewed in `catalog-r32` on 30 November, preserving the
archives from `components-r31`. It expires on 30 December 2026 at 15:05:17 UTC and
references Interface 0.5, Builder 0.2, Runner 0.2 and Analyzer 0.8. The live updater
currently authenticates it successfully. Therefore expiry explains the initial
unavailable-catalog state, but the later 3 December symptom cannot be attributed
to expiry alone without Rachel's local error/log. The complete setup removes the
missing-dependency and initial online-fetch requirements together.

The preceding catalog, sequence 31, expired on 24 November at 08:32:34 UTC.
Loading those authenticated bytes with the time of Neta's initial 30 November
report reproduces `CatalogExpiredError: Update catalog has expired.`

Validation completed: 61 focused unit/regression tests passed. The delivered ZIP
was extracted and its packaged Launcher EXE installed all four components offline
into an isolated directory containing Hebrew characters. A second install left
all four active pointers unchanged. The installed Analyzer EXE created its real
`Stroke Analyzer - Pen Data Player` window successfully. No research data or
AutoScript login was needed. Reports and the dated 393,242,761-byte ZIP are under
`outputs/analyzer-install-fix-20261211/`. Package SHA-256:
`91c5aec5fecb2b7919ea1b8a9c83fe2ccc912e4149dd2687a9f5dd29e113c885`.

The corrected distribution is local; no existing GitHub release asset was
replaced, and Rachel's computer has not been accessed. No email or draft was
created or sent.

## Hardened build v3, 11 December 2026

The v3 installer supersedes the first local build above. All 75 focused tests
passed, including injected ENOSPC during copying, extraction and record commit;
failure to allocate rollback backups; interrupted and blocked recovery; damaged
EXEs, runtime DLLs, inventory records and active pointers; denied writes; and
failure to save the error report or access a writable temporary directory.

The delivered ZIP was separately exercised through its packaged Launcher EXE.
An intentional zero-space cap produced a reason with required/available space
before installing components. Offline installation and an unchanged repeat
installation passed in a Hebrew directory. Deleting Analyzer.exe and modifying
Qt5Core.dll both resulted in successful repair with research data preserved.
Missing payload and invalid signature produced explicit failure reports. The
normal GUI launch path displayed a native Windows dialog containing the failure
reason and recovery instruction. The repaired Analyzer created its actual main
window successfully. All four installer modules were compared against the
current source bytecode in the built executable before packaging.

Delivered artifact:
`outputs/analyzer-install-hardening-20261211/AutoScript-complete-setup-2026-12-11-v3-windows-x86_64.zip`
(393,255,609 bytes). SHA-256:
`6e2cb88a186ccf0e376f1eb74cc3e6eff470337f6207ffdbec5d81b17b552085`.
The machine-readable package validation is
`outputs/analyzer-install-hardening-20261211/validation-report.json`.
No email or draft was written or sent, and the package remains local.

## Detailed support reports and Copy details

The v4 launcher captures detailed reports for both known failures and unexpected
Python exceptions handled by the installer. Each report has a unique ID and UTC
timestamp, the failure phase, exception type and cause chain, errno/Windows error
codes when available, and stack frames with filenames, line numbers and function
names. System metadata includes Windows/Python versions, process architecture,
installer binary SHA-256, disk space, catalog sequence and installed component
versions. Collection failures are recorded as warnings while retaining the
original exception.

Reports do not collect frame locals, environment dumps, source-code lines,
command-line arguments or research-file contents. Common credential patterns
in exception messages are redacted, and standard user-profile path prefixes are
replaced with aliases. This filtering is not a guarantee about arbitrary text
originating from third-party exceptions; users choose whether to share a report.

On Windows the error window has a read-only scrolling report and **Copy details**
button. It uses native Windows controls and clipboard APIs, independently of Qt.
Copy details copies the complete in-memory report. If copying fails, the window
reports that failure instead of claiming success. Normal use never copies or
transmits anything automatically. If the custom window cannot be created, the
native fallback retains the full details and explains Windows' Ctrl+C support.

A separate text report is attempted for each report ID under the installation
store's `diagnostics` directory, with `%TEMP%/AutoScript` as fallback. Disk or
permission errors while saving do not remove the in-memory details. Diagnostic
JSON also includes the structured report and the same copyable text.

The explicit developer self-test raises an unexpected nested exception and can
exercise the real native Copy details command:

```powershell
AutoScriptLauncher.exe --diagnostic-self-test --root path/to/test-store `
  --report path/to/unexpected.json --copy-details-self-test
```

This flag is not used during normal installation. The validation harness compares
the real Windows clipboard contents with the full report and restores prior
clipboard formats afterwards. It also tests copying when the JSON report cannot
be saved. The harness uses Microsoft's
[OleDuplicateData](https://learn.microsoft.com/en-us/windows/win32/api/ole2/nf-ole2-oleduplicatedata)
to preserve clipboard data in memory; existing clipboard contents are never
printed, included in diagnostic reports, or transmitted.

```powershell
python scripts/verify_installer_diagnostics.py --launcher path/to/AutoScriptLauncher.exe `
  --store path/to/verified-test-store --workspace path/to/new-test-directory `
  --installation path/to/installation
```

The v4 build passed 86 focused unit/regression tests. All seven installer modules
in the packaged executable were compared with the tested source before assembly.
The full v4 ZIP was extracted and the actual EXE passed the native-window and
clipboard test: an unexpected nested exception produced structured JSON, a full
text report, and a native Copy details command whose real clipboard output exactly
matched that report. Copying also succeeded when the JSON report path could not
be written. The prior clipboard contents were restored after both tests. Known
low-space diagnostics and a repeat installation into the existing isolated
Hebrew-path component store also passed without changing its active components.

The v4 ZIP and source-validation record are in
`outputs/installer-diagnostics-20261211/`. The machine-readable integration result
is `outputs/installer-diagnostics-20261211/packaged-verification/validation-report.json`.
The package remains local. No email, draft or automatic transmission was created.

# Windows AirPrint Bridge

[![Website](https://img.shields.io/badge/Website-salmanasmat.com-2563eb?style=flat)](https://www.salmanasmat.com/projects/windows-airprint-bridge/)
[![Python 3.13–3.14](https://img.shields.io/badge/python-3.13--3.14-blue.svg)](https://www.python.org/downloads/)
[![Platform: Windows](https://img.shields.io/badge/platform-Windows-lightgray.svg)](https://www.microsoft.com/windows)
[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](https://www.gnu.org/licenses/gpl-3.0)
[![GitHub release](https://img.shields.io/github/v/release/martins-vds/Windows-AirPrint-Bridge?color=brightgreen)](https://github.com/martins-vds/Windows-AirPrint-Bridge/releases/latest)
[![GitHub All Releases](https://img.shields.io/github/downloads/martins-vds/Windows-AirPrint-Bridge/total)](https://github.com/martins-vds/Windows-AirPrint-Bridge/releases)

A Windows application that exposes an AirPrint-oriented discovery service and a subset of IPP (Internet Printing Protocol) operations. It lets compatible clients on the same local network submit documents to an installed Windows printer, including USB-connected printers without their own network interface. A working Windows printer driver is still required: on Windows ARM64, this bridge does not replace or emulate an unavailable ARM64 driver.

The [upstream Windows AirPrint Bridge website](https://www.salmanasmat.com/projects/windows-airprint-bridge/) provides additional guides. Use this repository's documentation and releases for the capabilities and configuration described here.

## Features

- **Driverless discovery:** Advertises IPv4/IPv6 IPP/IPPS, the Everywhere `_print` subtype, and Apple's `_universal` subtype on the selected interface.
- **Consistent printer identity:** Uses matching deterministic UUIDs and color-aware URF declarations in discovery and IPP responses. These declarations are not evidence of Apple certification or compatibility with every OS release.
- **HTTP/1.1 & Chunked Transfer Encoding:** A custom HTTP server that natively handles the `Expect: 100-continue` and chunked HTTP payloads sent by iOS for large print jobs.
- **Robust Headless PDF Rendering:** Avoids unreliable Windows shell commands (like `ShellExecute printto`) which break when Microsoft Edge is the default PDF viewer. Instead, it uses `PyMuPDF` to render documents natively.
- **Scale-to-Fit & DPI-Aware 1:1 Rendering:** Dynamically parses IPP `media` paper size attributes (A4, A5, A6, 4×6" labels, etc.) and configures Windows printer `DEVMODE` settings per print job. Renders at true physical 1:1 scale using the printer's native DPI with automatic safety clamping, fixing shrunken prints on thermal label printers (like Zebra ZD220D).

## Supported Devices

Client compatibility depends on the client implementation, Windows driver, printer, and network. Full Apple AirPrint, PWG IPP Everywhere, and Mopria conformance has **not** been established, and this project makes no certification claim. Implementing selected IPP operations and advertising a Bonjour service is not equivalent to passing their complete conformance suites.

- **iOS & iPadOS:** Intended for AirPrint clients. The upstream project reports successful iPhone printing; there is no verified, comprehensive OS/device compatibility matrix for this build.
- **macOS:** Intended for compatible Bonjour/IPP clients; interoperability must be checked with the actual client and printer.
- **Android:** Compatible IPP print services may work, but Android/Mopria interoperability is not verified for this build. See [Android configuration](#android-configuration-important).

### Implemented protocol scope

The endpoint accepts IPP 1.1 and 2.0 messages for `Print-Job`, `Validate-Job`,
`Create-Job`, `Send-Document`, `Close-Job`, `Cancel-My-Jobs`,
`Get-Printer-Attributes`, `Get-Job-Attributes`, `Get-Jobs`, and `Cancel-Job`.
Validation checks mandatory typed operation attributes, targets, formats,
compression, and supported job settings. With `ipp-attribute-fidelity=true`,
unsupported job settings are rejected; otherwise they are explicitly reported
as ignored/substituted rather than silently accepted. `Validate-Job` performs
the same settings validation without creating a job or submitting a document.

Supported input formats are PDF, JPEG, PNG, Apple URF, and PWG Raster;
`application/octet-stream` requests use content detection. Paper sizes and
color capabilities come from the Windows driver. IPP printing uses one-sided
output and supports collated software copies, orientation, page ranges, and
PDF page/document color overrides. Media collections include driver-backed
size, margins, source and type; only the declared choices are accepted.
Advertised resolutions are applied to the Windows DEVMODE; normal quality and
the default output bin are supported, not imaginary finishing hardware.
Driver defaults are not presented as sensed, loaded-paper readiness. Operators
can explicitly declare loaded stock with `printer_media_ready`; absent declarations
remain IPP `no-value`. Optional `Identify-Printer` requires an installed provider
that actually performs a declared printer-panel action, not a log-only substitute.
Backend query failures
produce errors, not invented idle/ready states.

Job IDs are allocated independently of request IDs and mapped to actual
Windows queue jobs. A bounded `jobs.sqlite3` file beside `config.json` preserves
identity and bounded metadata across restarts. Single-document multi-operation
jobs stage their input privately until Send-Document finalization or Close-Job.
Staging is reclaimed after completion, cancellation, timeout, shutdown, or
interrupted-process recovery. A live registry has exclusive ownership.
The Windows document title includes a unique bridge marker to avoid confusing
a reused Windows job ID with an unrelated job. Cancellation requests deletion
through the Windows spooler and checks for cancellation between rendering
bands; a native call already in progress may take time to return.

Job state reflects Windows queue observations, **not verified paper output**.
Windows `JOB_STATUS_COMPLETE` is reported with `queued-in-device`; if Windows
purges a job before its final state can be observed, its final disposition is
reported as IPP `unknown`, not assumed printed. Finished history expires after
the configured retention period and is pruned on access and startup. Active
jobs are never evicted to make room; a full metadata budget returns IPP
`server-error-busy`.

The shared listener supports direct TLS/IPPS and HTTP TLS Upgrade, with
TLS 1.2 minimum. A persistent self-signed identity is generated under
`airprint-tls` beside `config.json`, with SANs matching the DNS-SD target and
current interface. Clients must explicitly trust it or use an operator-provided
certificate; the bridge does not install trust roots. Certificate renewal
preserves the key. PEM overrides require both filenames and a restart.
Encrypted PDF passwords are accepted only with document data over TLS, are
never written to the registry, and remain memory-only while a document is staged.
PDF owner credentials and actual print permissions are checked before output.

Authentication is advertised as `none`: use only on a trusted network.
`requesting-user-name` and `requesting-user-uri` are client-supplied metadata,
not authenticated identities. URI metadata survives restarts; absent URIs are
reported as `unknown`. Name-based ownership checks are not access control
against an untrusted client that can supply another name.

The behavioral tests exercise real HTTP requests, independent IPP decoding,
real SQLite persistence, and stateful substitutes for documented Windows
interfaces. The source-pinned PWG protocol regression runs in CI and locally,
without modifying expectations or allowing known failures.
See the [conformance audit](docs/ipp-everywhere-self-certification-audit.md)
and [runner instructions](#external-pwg-protocol-regression).
These checks do not replace physical-device testing or the complete
[PWG IPP Everywhere self-certification tests](https://www.pwg.org/ipp/everywhere.html).

> [!TIP]
> **v1.5.0 Release Highlights:**
> - **Validated job lifecycle:** IPP 1.1/2.0 submission, staged single-document jobs, cancellation, persistent job identity/status, and bounded private document storage.
> - **Truthful capabilities:** Driver-backed media and settings, explicit operator-declared loaded stock, and optional Identify-Printer actions through a real configured notifier.
> - **IPv4/IPv6 IPP and IPPS:** Same-interface DNS-SD publication, shared listener limits, TLS Upgrade, and matching ASCII DNS-SD/URI/certificate identities for internationalized computer names.
> - **Reproducible conformance checks:** Unchanged posted tools report 38 protocol passes, 10 discovery passes, and 32 document passes, with profile/capability skips documented in the [audit](docs/ipp-everywhere-self-certification-audit.md). These are logical-profile integration results, not physical-output verification or certification.
> - **Native Windows distributions:** Separate ARM64 and AMD64 executables/installers with published checksums. A working driver for the host architecture remains required.

> [!NOTE]
> **Previous v1.4.3 Highlights:**
> - **Fixed Apple Raster (URF) Page Header Offsets (Issue #11):** Corrected `convert_urf_to_pdf()` to read `width`, `height`, and `dpi` at the spec-compliant CUPS/Apple URF offsets (`12`, `16`, `20`) instead of `16`, `20`, `8`, resolving `MemoryError` decoding failures on HarmonyOS 7 and other `image/urf` clients.
> - **Hardened URF Decoding:** Added support for URF `page_count`, DeviceGray (`cs=4`) and CMYK (`cs=6`) color spaces. The current build uses the configurable per-job decoded-pixel budget described below.

> [!NOTE]
> **Previous v1.4.2 Highlights:**
> - **Smart Default Printer Resolution (Issue #7):** Detects the logged-in user's default printer from `HKEY_USERS` even when running as the `SYSTEM` Windows Service, validates printers against `EnumPrinters` so deleted printers are never selected, automatically prefers physical printers over virtual printers (`Microsoft Print to PDF`), and adds an optional `"printer_name"` override in `config.json`.
> - **Automatic Windows Firewall Rules in Installer (Issue #8):** The setup wizard includes an option to configure inbound Windows Firewall rules for IPP (`TCP 631`) and mDNS (`UDP 5353`), restricted to the local subnet, and removes them on uninstallation.
> - **Banded GDI Rendering, 4-Pixel Stride Alignment & Raster Fixes (Issue #9):** Eliminates ~90 MB/page monolithic GDI `StretchDIBits` allocations by capping default rasterization at `300` DPI (`max_render_dpi` in `config.json`), aligning bitmap widths to 4-pixel boundaries to prevent 24-bit scanline shearing, drawing pages in 256-row horizontal bands, and fixing Apple URF / PWG Raster PackBits decoding.
> - **Media collections and landscape handling:** Exposes media-size collections and orientation settings for compatible clients. Current capability responses use driver-reported forms and do not claim sensed paper readiness or complete macOS/CUPS conformance.

## Configuration (Optional)

AirPrint Bridge automatically detects your network interface, default physical printer, and paper dimensions with zero configuration required. For advanced features, a `config.json` file is automatically created in the application directory on first launch:

```json
{
    "printer_name": "",
    "max_render_dpi": 300,
    "reverse_page_order": false,
    "auto_rotate_to_fit": false,
    "max_request_bytes": 67108864,
    "max_request_workers": 4,
    "max_raster_bytes": 134217728,
    "socket_timeout_seconds": 30,
    "log_max_bytes": 5242880,
    "log_backup_count": 3,
    "max_tracked_jobs": 1024,
    "max_job_metadata_bytes": 65536,
    "finished_retention_minutes": 10,
    "max_staged_bytes": 134217728,
    "multi_operation_timeout_seconds": 60,
    "tls_certificate_file": "",
    "tls_private_key_file": "",
    "printer_organization": "",
    "printer_organizational_unit": "",
    "printer_geo_location": "",
    "printer_media_ready": null,
    "printer_identification": null,
    "pages_per_minute": null,
    "pages_per_minute_color": null
}
```

| Setting | Default | Description |
|---|---|---|
| `printer_name` | `""` | Optional explicit Windows printer name to bridge. When empty (`""`), automatically selects the active user's default physical printer. |
| `max_render_dpi` | `300` | Maximum rasterization DPI (clamped `72..1200`). Keeps GDI spool memory compact (~20 MB vs ~90 MB per page on 600 DPI inkjets) while preserving 1:1 physical scaling. |
| `reverse_page_order` | `false` | When `true`, prints multi-page documents in reverse order (`N → 1`). Ideal for printers that output pages face-up so the resulting stack is ordered 1..N. |
| `auto_rotate_to_fit` | `false` | When `true`, automatically rotates landscape PDF pages 90° clockwise to fit portrait paper (and vice-versa). Eliminates manual rotation on iOS which lacks an orientation dialog. |
| `max_request_bytes` | `67108864` | Maximum HTTP upload or direct raster input size in bytes (64 MiB). |
| `max_request_workers` | `4` | Maximum simultaneous HTTP connections, including idle keep-alive connections and printing workers. |
| `max_raster_bytes` | `134217728` | Maximum aggregate decoded URF/PWG pixel bytes per job (128 MiB); also bounds decoded JPEG/PNG RGB pixels and each rendered PDF page, including RGB stride padding. PDF pages are released after drawing. |
| `socket_timeout_seconds` | `30` | Positive, finite socket inactivity timeout in seconds; not an overall job deadline. |
| `log_max_bytes` | `5242880` | Rotate the DEBUG log at approximately 5 MiB. A single record can exceed this size. |
| `log_backup_count` | `3` | Maximum rotated backups, in addition to the active log. |
| `max_tracked_jobs` | `1024` | Maximum retained bridge job records, including active and finished jobs. Reject new submissions explicitly when full. |
| `max_job_metadata_bytes` | `65536` | Maximum serialized print-settings snapshot per job, including accepted collections/ranges/overrides (64 KiB). |
| `finished_retention_minutes` | `10` | Finished metadata history lifetime in minutes, measured from the bridge's observation of the final or unavailable Windows state. |
| `max_staged_bytes` | `134217728` | Shared private document-staging capacity across all open jobs (128 MiB), separate from the per-request budget. |
| `multi_operation_timeout_seconds` | `60` | Inactivity lifetime in seconds (1 through 2147483647) for unclosed Create-Job submissions; expiration aborts the job and reclaims staging. |
| `tls_certificate_file` / `tls_private_key_file` | `""` / `""` | Optional PEM certificate chain and unencrypted private key. Set both or neither. Otherwise a private persistent self-signed identity is generated. |
| `printer_organization` / `printer_organizational_unit` | `""` | Optional truthful description text, at most 127 UTF-8 bytes each. |
| `printer_geo_location` | `""` | Optional `geo:latitude,longitude` URI; empty means unknown. |
| `printer_media_ready` | `null` | Optional operator declaration of loaded stock, using supported `media`, `media-source`, and `media-type` values. Not a paper sensor; unknown/empty remains `no-value`. |
| `printer_identification` | `null` | Optional protected executable command and supported printer-panel actions; see below. Disabled unless configured. Restart after changes. |
| `pages_per_minute` / `pages_per_minute_color` | `null` | Optional nonnegative nominal speeds. Otherwise use reported driver rates or IPP unknown, never fabricated performance. |

Resource byte counts and worker/backup counts must be positive integers. Invalid
resource policies fail startup explicitly. Uploads above their budget receive
HTTP 413; connections above worker capacity receive HTTP 503; print jobs above
their decoded-pixel budget receive IPP `client-error-request-entity-too-large`
(`0x0408`). These are resource budgets, not a process-wide RSS ceiling: codecs,
temporary copies, and native printer libraries also allocate memory.

For example, declare A4 stock only when that stock is actually loaded:

```json
{
    "printer_media_ready": [
        {"media": "iso_a4_210x297mm", "media-source": "auto", "media-type": "stationery"}
    ]
}
```

Each value must be supported by the selected Windows printer profile. The
declaration is read on capability queries and is not inferred from driver defaults.

An optional identification provider uses an existing absolute executable path:

```json
{
    "printer_identification": {
        "command": ["C:\\Program Files\\PrinterVendor\\panel-notifier.exe"],
        "actions": ["flash"]
    }
}
```

The bridge does not supply that vendor-specific panel controller. Configure only
actions it actually implements: `display`, `flash`, `sound`, or `speak`.
The fixed command runs without a shell. It receives `AIRPRINT_PRINTER`,
`AIRPRINT_IDENTIFY_ACTIONS` (comma-separated), and `AIRPRINT_IDENTIFY_MESSAGE`
as environment variables; messages are limited to 127 UTF-8 bytes.
Execution is limited to five seconds, one process at a time, and one admission
per five seconds. Failures are reported, not treated as identification.
Keep the provider executable and service configuration administrator-controlled.

IPv4 and IPv6 records come from the same selected adapter, including link-local
scope information. A dual-stack listener serves both families when supported;
otherwise separate listeners share one HTTP-worker budget. Both discovery
transports use the same HTTPS administration URL and DNS-SD hostname.
Internationalized computer names use an ASCII IDNA hostname consistently in
discovery, IPP URLs, and TLS certificates. If sanitization produces an oversized
IDNA label, the bridge logs and uses a stable ASCII alias.
Restart after changing the selected interface or its addresses so advertisements
and generated certificate names are refreshed.

Shutdown closes idle and uploading connections promptly and waits for printing
that has already started, including its response and temporary-file cleanup.
An active native print operation is not forcibly interrupted. Raster-to-PDF
conversion stages its output and replaces the destination only after success;
partial files and native image buffers are reclaimed on both success and failure.

> [!NOTE]
> Print-layout settings and the PDF-page raster budget are read on the next print
> job. Restart the service after changing HTTP, raster-input, job-history, or logging budgets.

> [!IMPORTANT]
> **Hardware Testing Disclaimer:** The features for **Reverse Page Order** (Issue #4) and **Auto-Rotate Landscape Pages** (Issue #5) were implemented in response to community requests. Because the maintainer does not possess every specific printer hardware setup (e.g., vintage face-up printers such as the Canon BJC-85), these options are provided as experimental features based on protocol and raster specifications. Community testing reports and feedback across different printer models are welcome!

## Android Configuration (Important)

> [!IMPORTANT]
> **Android Testing Disclaimer:** Android interoperability has not been verified for this build. The upstream project reports iPhone testing, not a complete Android/Mopria conformance run. Enabling a print service does not guarantee that its protocol requirements are satisfied.

Unlike iOS (where AirPrint is always enabled by default in the sharing sheet), **Android often has its built-in print service disabled by default** depending on the device manufacturer (e.g., Samsung, Xiaomi, OnePlus, Motorola).

To make your Windows printer discoverable on Android:

1. Open **Settings** on your Android device.
2. Navigate to **Connected devices → Connection preferences → Printing** *(or search for **"Printing"** in the Settings search bar)*.
3. Tap **Default Print Service** and toggle the switch to **ON**.
4. Open a photo, document, or webpage and select **Share → Print** (or menu **Print**). If the print service is compatible and discovery is reachable, the advertised Windows printer may appear.

> [!NOTE]
> - **Alternative Print Service:** If your device manufacturer removed the Default Print Service, install the official [Mopria Print Service](https://play.google.com/store/apps/details?id=org.mopria.clara) app from Google Play.
> - **Wi-Fi Network / AP Isolation:** Ensure your Android phone and Windows PC are connected to the same Wi-Fi network and subnet. Make sure **"AP Isolation" / "Client Isolation"** or **"Guest Network"** is disabled in your Wi-Fi router settings so mDNS (UDP 5353) multicast traffic can pass between devices.

## Installation (Recommended)

The easiest way to install and run AirPrint Bridge on Windows is using the pre-compiled installer. **No Python installation or dependencies are required.** Everything is bundled into a self-contained background Windows Service that automatically starts when your PC boots.

1. Download `AirPrintBridge_Setup_v<version>_arm64.exe` for Windows ARM64 or `AirPrintBridge_Setup_v<version>_amd64.exe` for Intel/AMD Windows from the [Releases page](https://github.com/martins-vds/Windows-AirPrint-Bridge/releases/latest).
2. Run the installer as Administrator and follow the setup wizard.
3. The AirPrint Bridge service will automatically start in the background.
4. On your iOS or Android device (connected to the same Wi-Fi network), open a document or photo, tap **Print**, and select your Windows printer.

## Development & Manual Setup (Developers)

If you prefer to run from source code or contribute to development:

### Prerequisites

- **Windows OS**
- **[uv 0.13.4](https://docs.astral.sh/uv/getting-started/installation/)** on `PATH`
- **Python 3.13** (default in `.python-version`; development also supports 3.14)

Install required dependencies:

```powershell
uv sync --locked --no-dev
```

### Running from Source

1. Set the printer you want to share as your **Default Printer** in Windows.
2. Run the bridge script:

```powershell
uv run --locked --no-dev python airprint_bridge.py
```

3. The server will detect your local IP address and default printer, bind to port `631` (the standard IPP port), and begin broadcasting on your local network.

### Python quality checks

Dependencies are declared in `pyproject.toml` and pinned, with hashes for all
supported platforms, in the committed `uv.lock`. The old root requirements
files and shared tooling requirements have been replaced by project dependencies
and `static`, `dev`, `concurrency`, and `build` dependency groups. `dev` is installed by default;
the Windows-only `pywin32` dependency is excluded on Linux.

Install the development environment without activating it:

```powershell
uv sync --locked
uv run --locked python -m pre_commit install --install-hooks
uv run --locked python -m scripts.run_quality_gates --tool crap
```

Install the official [CodeQL CLI bundle](https://docs.github.com/en/code-security/how-tos/find-and-fix-code-vulnerabilities/scan-from-the-command-line/set-up-codeql-cli)
(including its query packs) and add its `codeql` directory to `PATH`.
Alternatively, extract the Windows bundle under the ignored `.tools` directory
and select the executable explicitly:

```powershell
uv run --locked python scripts\run_static_analysis.py --codeql .\.tools\codeql\codeql.exe
```

With CodeQL on `PATH`, run `uv run --locked python scripts\run_static_analysis.py`.
`--codeql` or the `CODEQL` environment variable can select another installation.
`--tool codeql` runs only CodeQL. The default static suite always includes it;
a missing CLI, failed extraction/analysis, or invalid SARIF report fails the suite.
CodeQL creates a fresh Python database, analyzes it with the
**`security-and-quality` query suite**, and removes the database on success or
failure. SARIF findings and command logs remain in `.static-analysis`.
The shared configuration is `.github/codeql/codeql-config.yml`; it excludes
vendored skills, local tooling/environments, generated reports and mutant copies,
not application code or tests. Analysis uses at most two threads and a 2048 MB
CodeQL memory budget.

The CI static job installs CodeQL, runs this same runner/configuration, uploads
SARIF to GitHub code scanning, and preserves reports as artifacts. The former
standalone default-query CodeQL workflow is consolidated into this job, retaining
its weekly schedule as well as push/pull-request checks.

The static suite follows `cobra-nest`'s Python checks: Ruff lint and security
rules, Ruff formatting, mypy, and dependency auditing, plus CodeQL. Existing lint/type/security
findings are reported; syntax errors, missing tools, invalid reports, and stale
dependency snapshots fail the suite. Reports are saved under `.static-analysis`.
Type checking targets Windows, including when the suite runs in Linux CI.
The hash-pinned dependency snapshot covers the declared Windows ARM64/Python 3.13
runtime requirements, not whatever happens to be installed in the developer's
environment. It is generated from `uv.lock`, not resolved independently.
After changing dependencies, run `uv lock` and refresh this audit-only export
(the remaining `scripts/analysis-locks/windows/requirements.txt` is generated
input for pip-audit, not an installation manifest):

```powershell
uv run --locked python scripts\run_static_analysis.py --tool refresh-locks
```

The quality gates are **CRAP <= 5 for every production function** and
**mutation score >= 98%**. They cover the `airprint` package, application entry
point, and every diagnostic command in `tools`, including unexecuted functions,
methods, and nested functions.
Tests and quality-tooling scripts are not production scope. Adding production
files must remain in mutmut's expanded source inventory; the gate rejects a mismatch.
The CRAP gate uses the standard formula with coverage.py's executed and missing
executable statements within each function, including methods and nested
functions. Non-executable signature continuations, comments, and blank lines do
not lower coverage. This avoids Python-version-dependent physical-line counts
in the optional `pytest-crap` display. Scores remain unrounded for comparisons.

Mutation testing uses the reference branch's `mutmut` workflow and needs POSIX
fork support. Run it in WSL or Linux, in that environment's own virtualenv:

```bash
uv sync --locked
uv run --locked python -m scripts.run_quality_gates --tool mutation
```

Deterministic concurrency tests use [Frontrun](https://github.com/lucaswiman/frontrun)
and follow its [skill's exploration guidance](https://github.com/lucaswiman/frontrun/blob/main/SKILL.md).
The `concurrency` dependency group is included in `dev` on Linux only: Frontrun's
CLI and native I/O interception do not support Windows. Use Python 3.14 for this
suite: Frontrun 0.8.0's SQL instrumentation deadlocks on our lazy SQLite
parameters under Python 3.13. The runner rejects that configuration instead of
skipping tests or changing production code to accommodate the tracer.
Run in a separate Linux checkout in WSL or Linux:

```bash
uv sync --locked --python 3.14
uv run --locked --python 3.14 python -m scripts.run_quality_gates --tool concurrency
```

The runner invokes the required `frontrun` wrapper, rejects skipped tests, and
writes `.static-analysis/concurrency.xml`. These tests use real private staging
files and SQLite registries to check competing uploads, capacity reclamation,
job admission, cancellation, and shutdown. Each scenario creates fresh state per
execution and explores up to 64 schedules with at most two preemptions, five
seconds per execution, and 45 seconds per scenario. This is bounded regression
evidence, not a proof of all possible interleavings. `tests/concurrency.py` is
deliberately separate from plain pytest collection, which would otherwise skip
Frontrun exploration. CI requires the dedicated suite on Python 3.14; the regular
regression jobs continue to exercise Python 3.13.
Existing HTTP/native blocking-I/O tests remain in the regular test suite.
Use `--output-dir .static-analysis/windows` (or `linux`) when running quality
gates concurrently across platforms so coverage and reports remain independent.

### External PWG protocol regression

Use Linux/WSL and a separate Linux environment. The distro CUPS `ipptool` is
not sufficient: the pinned suite needs its matching `GENERATE-FILE` implementation.
For example, after installing the compiler, make, pkg-config, and GnuTLS development
and zlib development headers in the Linux build environment:

```bash
git clone https://github.com/istopwg/ippeveselfcert.git .tools/ippeveselfcert
git -C .tools/ippeveselfcert checkout --detach af2b5887854e86888b8bed25bf2c0dd3c5c25614
cd .tools/ippeveselfcert
./configure --with-tls=gnutls --with-dnssd=no
make -C cups -j2 libcups.a
make -C tools -j2 ipptool
cd ../..
uv run --locked python -m scripts.run_ipp_conformance --source .tools/ippeveselfcert
```

The runner verifies the unmodified checkout and exact test-file SHA-256 and
executes only the original suite over a real isolated IPPS connection.
Any original failure, missing case, altered source, unexpected skip, or
inconsistent summary fails the gate. `.static-analysis/ipp-everywhere*`
retains the original transcript, JUnit results, server log, and JSON evidence.
Use `--ipptool PATH --posted-archive ARCHIVE` to verify and run the unchanged
[posted Ubuntu v1.1 Update 4 client](https://ftp.pwg.org/pub/pwg/tools/sw-ippeveselfcert11-20220819-ubuntu.tar.gz).
An optional `--client-prefix` JSON array supplies emulator arguments on another
architecture; evidence hashes the actual posted executable, not a launcher.
The isolated client uses TLS 1.2, the required interoperability version: this
pinned CUPS client's GnuTLS path fails to retry a TLS 1.3 post-handshake
`GNUTLS_E_AGAIN`. The same failure reproduces with a standard Python TLS listener.
This client-only configuration does not restrict the bridge's TLS versions.
The unchanged posted client and original suite report **38 passes, zero failures,
and three logical-profile skips**. The fixture explicitly declares simulated
loaded A4 stock; it does not pretend the driver reports sensed paper.
A separate negative run with unknown stock confirms that an original failure
is rejected rather than waived.

The native queue substitute models actual queued/printing/completed transitions;
no physical sheets are produced. A separate native-network integration has
passed all ten original DNS-SD cases between isolated client/server namespaces,
including TLS Upgrade, IPPS resolution, and TXT/IPP consistency. The original
script's optional `plutil` tail command is unavailable there; its original
successful result plist is independently parsed and checked, with that exit
status retained rather than hidden.
The unchanged document suite also passed: **32 passes, zero failures, and 21
capability-dependent skips** across 53 cases, using an explicitly configured
simulated A4/Letter driver profile. Separate posted-client probes passed over
IPv4 and IPv6, including direct IPPS. These exercise real transport, conversion,
rendering, and simulated native job completion, not physical print quality.
Physical reference-sheet inspection, customer-driver/platform interoperability,
and PWG submission/approval remain separate certification steps. This build
does not claim complete Bonjour device conformance or certification.

### Whole-production mutation coverage

Use a Linux-filesystem checkout in WSL for performance. Do not reuse the native
Windows `.venv`. The mutation gate runs the full configured production scope
without mutant-name filters. It reports both killed / all mutants and the gated
score, killed / (all mutants - individually reviewed harmless survivors).
`mutation-reviews.json` records equivalent or presentation-only cases with a
reason and SHA-256 of each exact mutant diff, anchored to the complete production
source tree. A source change expires the manifest even when a mutant's immediate
diff is unchanged, so valid-domain rationales must be reviewed again.
Stale, changed, duplicate, or
unresolved reviews fail rather than silently excluding new code. Review a diff
with `mutmut show '<exact-mutant-name>'`, then record it with
`python -m scripts.mutation_reviews --category equivalent --reason '<rationale>' '<exact-mutant-name>'`
(use `presentation` only for incidental formatting that preserves diagnostic
meaning and context). Genuine behavior changes are fixed or tested, not reviewed
away. Untested,
skipped, timed-out, suspicious, crashed, and incomplete runs fail rather than
inflating the score. `python -m scripts.run_quality_gates` runs concurrency,
CRAP, and mutation gates in order on Linux. The **Python quality** workflow runs
tests/CRAP on Windows and Linux, static analysis, concurrency, and protocol
conformance on pushes and pull requests, without mutation testing.
The separate [Python mutation workflow](.github/workflows/python-mutation.yml)
runs the complete mutation gate nightly at **03:17 UTC** or manually through
**Actions > Python mutation > Run workflow**:

```bash
gh workflow run python-mutation.yml --ref main
```

Mutation runs have a 180-minute job budget, run independently of routine CI,
and are serialized per branch. The same 98% reviewed threshold, exact-diff
review validation, and baseline test run still apply.

Mutation subprocesses inherit an address-space ceiling of at most 1 GiB to
contain runaway image-allocation mutants; the parent process is unchanged.
Before and after each mutation run, including failed or interrupted runs, the
runner removes Python, pytest, mypy, and Ruff caches from the source/test inputs
and mutation working tree. Child processes disable bytecode generation.
Mutation source, result metadata, survivor diffs, and quality reports remain
available for diagnosis; they must not be copied into a new source checkout.
Mutmut's scaled timeout allowance includes a five-second base to accommodate
slower CI runners; any mutation that still times out fails the gate.

For the completed v1.5.0 inventory, **9,557 / 10,661 mutants were killed
(89.6445% raw)**. The 911 exact-diff reviews comprise 330 equivalent and 581
presentation-only survivors; 193 survivors remain unreviewed and count against
the gate. The reviewed score is **9,557 / 9,750 = 98.0205%**, with no unresolved
results. The threshold is unchanged. See the [versioned evidence](docs/ipp-everywhere-self-certification-audit.md#v150-engineering-verification).

Automated tests live in `tests`, including the full-size A4 and 600-DPI URF
regressions consolidated into `test_raster_behavior.py`. The
`tools.manual_print_pdf` command is an explicitly invoked hardware diagnostic,
not an automatically collected test. It reuses the production printing and
resource-management path instead of maintaining a second GDI implementation.
Offline tests use real
loopback HTTP and PDF/image rendering with stateful Windows and mDNS substitutes.
They block external network traffic and never create printer queues, advertise
on the LAN, or submit physical print jobs.

The repository-local `python-crap` and `python-mutmut` skills were imported
unchanged from `cobra-nest`'s `security/evaluation-remediation` branch; their
pinned source revision and hashes are in `.github/skills/SOURCES.json`.

### Building the Executable & Installer

Builds use the same lockfile, a separate `.venv-build-<architecture>` environment,
and the checked-in PyInstaller spec. Console mode is retained for Windows service
compatibility. Build with Python 3.13 matching the target architecture; PyInstaller
does not cross-compile. The script checks the interpreter and executable's PE
architecture and runs `--help` to verify bundled imports without installing or
starting the service.

```powershell
# Build the current machine's architecture
.\build.ps1

# Also compile the installer (Inno Setup 6.4+)
.\build.ps1 -Architecture arm64 -Installer
# On an AMD64 machine:
.\build.ps1 -Architecture amd64 -Installer

# Override interpreter/compiler locations if needed:
.\build.ps1 -Architecture arm64 -Python C:\Python313-arm64\python.exe -Installer -Iscc C:\Tools\InnoSetup\ISCC.exe
```

Outputs are `Release\AirPrintBridge_v<version>_<architecture>.exe` and
`Release\AirPrintBridge_Setup_v<version>_<architecture>.exe`. Each installer
accepts only its native OS architecture. Upgrades stop the existing service
gracefully (up to 60 seconds), update registration, and preserve `config.json`
and logs; uninstallation also preserves these user-created files, job history,
and the persistent TLS identity. Pending document contents are transient and
are reclaimed by normal service shutdown. An active
print operation is never force-killed. Registration/startup failures are reported.
The installed printer still needs a driver supported by the host Windows
architecture; bundling the bridge does not emulate printer drivers.

### Manual GitHub release

In **Actions → Windows release → Run workflow**, select the intended commit's
branch. Leave **Publish a GitHub release** enabled to publish; disable it for
build-only validation. The workflow builds on native `windows-11-arm` and
`windows-2025` runners, smoke-tests each executable, and compiles both installers
with checksum-verified Inno Setup 6.7.4. It publishes only after both builds
succeed, including real installation/upgrade/uninstallation checks on the
disposable runners. Those checks leave service startup and firewall tasks off,
so no printer, listener, or LAN advertisement is needed. The release attaches
the two standalone executables, two installers, and
`SHA256SUMS.txt`.

The tag is `v<project.version>` and points to the dispatched commit, not a moving
branch. Before a new release, set the same new numeric `X.Y.Z` version in
`pyproject.toml` and `airprint/settings.py`, update `uv.lock` and the audit export,
and commit those changes. Existing tags/releases are not overwritten. Executables
are unsigned; environments requiring trusted publisher signatures need a signed
distribution.

For v1.5.0, the implemented logical-printer scope is complete against the gaps
listed in the audit. Multiple-document jobs, duplex, compression beyond `none`,
non-default output bins, finishing hardware, `print-scaling`, and `number-up`
remain unsupported; they are not silently accepted as supported settings.
Physical output, customer driver interoperability, and native LAN behavior still
need verification on the intended installation. The development host blocked
local packaged execution under Application Control; [release run 50399723357](https://github.com/martins-vds/Windows-AirPrint-Bridge/actions/runs/50399723357)
passed executable smoke and installer installation/upgrade/uninstallation checks
on both native Windows architectures.
Neither publishing a release nor passing those checks grants PWG or Apple
certification.

## Diagnostics and Troubleshooting

If your device cannot find the printer, you can run the included diagnostic script:

```powershell
uv run --locked python -m tools.diagnose
```

Other commands, run from the repository directory:

```powershell
uv run --locked python -m tools.quick_check
uv run --locked python -m tools.decode_ipp
uv run --locked python -m tools.manual_print_pdf "C:\Documents\sample.pdf" "Canon"
```

The last command submits a real print job. Imports and `--help` do not print.
The old root-level diagnostic wrappers have been removed.

### Common Issues

- **Firewall Blocking:** Ensure that **TCP Port 631** (IPP) and **UDP Port 5353** (mDNS/Bonjour) are allowed through the Windows Defender Firewall for inbound connections.
- **Ghost Processes:** If the script crashes or is terminated forcefully, a zombie Python process might hold port `631` open, preventing the script from restarting. You can forcefully kill any process using the port with:
  ```powershell
  $pidToKill = (netstat -ano | Select-String ":631" | Select-String "LISTENING").Line.Split(' ', [System.StringSplitOptions]::RemoveEmptyEntries)[-1]; if ($pidToKill) { Stop-Process -Id $pidToKill -Force }
  ```
- **Different Subnets:** Your mobile device and Windows PC must be on the exact same local Wi-Fi subnet for mDNS multicast packets to reach the device.
- **Virtual Printers (e.g. RustDesk, PDF Printers):** If the service is running but printing does nothing (or you see a virtual printer name), a program likely changed your Windows Default Printer. To fix:
  1. Open the Windows Settings app.
  2. Go to **Bluetooth & devices > Printers & scanners**.
  3. Under "Printer preferences", make sure **"Let Windows manage my default printer"** is turned **OFF**.
  4. Click on your actual, physical printer in the list.
  5. Click the **"Set as default"** button at the top.

## How It Works (Technical Architecture)

1. **mDNS Registration:** Uses a dual-instance `zeroconf` approach to simultaneously register the primary IPP service and the Apple-specific `_universal` subtype pointing to the same instance name in the local domain.
2. **IPP Binary Protocol:** Validates IPP 1.1 / 2.0 requests and implements the six operations listed under [implemented protocol scope](#implemented-protocol-scope), with driver-derived capability responses and persistent, bounded job metadata.
3. **Print Spooling:** When a document is received, it is dumped to a temporary file. `win32ui` and `win32print` are used in combination with `pymupdf` to draw the document natively into the printer's device context, bypassing the problematic shell-based PDF printing methods.

`airprint_bridge.py` remains the compatibility and service entry point. The
`airprint` package separates protocol/job handling, raster/PDF rendering, and
Windows/discovery lifetimes so changes can be tested without physical hardware.
The three diagnostic scripts now run only when invoked, not when imported.

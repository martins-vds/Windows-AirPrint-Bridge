# IPP Everywhere implementation and conformance evidence

Target: **v1.5.0**, extending baseline commit
`f2bc1d272c5d36b0003cff79c68fc4de86c6b9f4`, as a **logical IPv4/IPv6 printer/server**.
This is not a physical marking engine or a certification declaration.

The baseline audit compared the May 2020 [self-certification manual][SC] and the
February 19, 2020 [Everywhere draft][EVE] it references. The implementation now
addresses the software gaps below. Certification still requires the separate
hardware, network, tool-distribution, and submission steps described later.

## Original gap disposition

| ID | Baseline gap | Current implementation and behavioral evidence |
|---|---|---|
| G1 | Missing Everywhere discovery subtype | `discovery.py` registers `_print._sub` alongside IPP/IPPS and Apple's `_universal` subtype. Tests exercise real ServiceInfo records, paired registration/cleanup, UUID/TXT consistency, bound ports, and certificate names matching sanitized DNS-SD targets. |
| G2 | Missing Create-Job, Send-Document, Close-Job and Cancel-My-Jobs | `operations.py`, `tracking.py`, and `pending.py` implement these operations, exclusive registry ownership, bounded private staging, finalization, selection prevalidation, timeout, cancellation, and recovery. Actual HTTP/SQLite/file tests and deterministic races exercise the lifecycle. Multiple-document jobs remain unsupported; staged single-document submission is supported. |
| G3 | Missing required capabilities | Driver-backed profiles now expose resolutions, normal quality, default output bin, media margins/source/type, profile/job policy, operation timeout, and applicable PDF capabilities. Unknown readiness remains `no-value`; no loaded stock is invented. |
| G4 | Missing required printer status/descriptions | `metadata.py` supplies observed change times, uptime, descriptions, icons, alerts, and reported/configured nominal rates. Unknown rates/location remain unknown. Failures are explicit instead of invented idle states. |
| G5 | Incomplete job descriptions and identity | Jobs expose persistent UUIDs, state messages, impression counts, relative/UTC event times, and printer uptime. Client URI identity is validated and persisted; missing `job-originating-user-uri` is `unknown`. A client URI is not authentication. |
| G6 | Missing required settings and advertised PDF behavior | Validation and the native DEVMODE/rendering path support declared media members, resolutions, normal quality, default output bin, page ranges, collated copies, and page/document color overrides. TLS-only PDF passwords honor actual owner/print permissions and stay out of SQLite. Unsupported values follow fidelity/unsupported-attribute semantics. |
| G7 | Incorrect attribute-group selection | Printer and job group keywords expand to their corresponding attributes and union with explicitly named attributes. Real client queries verify selection and omission behavior. |
| G8 | Incomplete HTTP behavior | HTTP/1.1 Host validation, IPP POST `no-cache`, conditional GET/304, Last-Modified, Expect, chunked framing, and TLS Upgrade/direct IPPS are exercised with real sockets. HTTP/1.0 requests without Host retain their permitted behavior. |
| G9 | Incomplete Raster negotiation/geometry | Advertised PWG resolutions match the driver. Raster conversion preserves independent horizontal/vertical resolution and per-page physical dimensions with bounded resource use. Incomplete pages, truncated headers, missing declared URF pages, and over-budget pages abort conversion instead of silently printing a valid prefix. Rendering and actual HTTP submission tests verify these outcomes. Full physical document inspection remains separate. |
| G10 | No reproducible external protocol regression | `scripts.run_ipp_conformance` and CI require the unchanged pinned protocol suite to pass over real IPPS. The runner also verifies the posted client against its pinned distribution and supports explicit emulator arguments. No accepted-failure waivers or patched expectations remain. |
| G11 | Implicit media-col-database disclosure | The database is omitted from default/all/printer-description responses unless explicitly named, as required by [JOBEXT] section 5.5.32. |
| G12 | Unsupported document-format ignored in printer queries | Get-Printer-Attributes validates supplied formats and returns `client-error-document-format-not-supported` for unsupported ones. |

Implementation modules are under [`airprint`](../airprint); the corresponding
behavior suites are under [`tests`](../tests), especially
`test_ipp_everywhere_settings.py`, `test_ipp_multi_operation_jobs.py`,
`test_ipp_user_identity.py`, `test_ipps_transport.py`, and
`test_ipp_printer_metadata.py`.

The native queue adapter follows the pinned [pywin32 312 implementation][PYWIN32]:
`DC_ENUMRESOLUTIONS` returns dictionaries containing `xdpi` and `ydpi`, and an
unsupported capability returning native `-1` raises a Windows API exception.
Resolution negotiation and real rendering tests use those dictionary results.
Unsupported nominal-rate queries retain the native error in a warning and permit
configured rates, rather than preventing capability discovery.

Persisting the uptime origin across a restart is permitted when previous uptime
and downtime are known ([RFC8011] section 5.4.29). Job printer uptime aliases the
current printer uptime; UTC event times and persistent IDs are retained.
The draft's `first-job-id` inventory entry does not establish a registered
operation attribute with defined semantics. The implemented Get-Jobs extensions
are the defined `first-index` and `job-ids`, not invented `first-job-id` behavior.

IPP attribute lengths use the signed-short encoding required by [RFC8010].
Negative lengths are rejected before spooling, rather than interpreted as large
positive values. Real HTTP regression tests cover both negative extremes and
the largest positive length; legacy document extraction also stops at a negative
length instead of exposing document bytes from a malformed request.

## External protocol evidence

Pinned upstream source:
`istopwg/ippeveselfcert@af2b5887854e86888b8bed25bf2c0dd3c5c25614`.

Original `tests/ipp-tests.test` SHA-256:
`919ea5a5ce3c89661696302a74e34df45852da9b3a0549c9a6d10926ca019610`.

| Execution | Passed | Failed | Profile skips |
|---|---:|---:|---:|
| Unmodified upstream protocol test, unchanged posted client | 38 | 0 | 3 |

The posted Ubuntu v1.1 Update 4 executable runs unchanged under task-local
x86-64 QEMU on the ARM64 Linux client. Archive SHA-256:
`f2ebb14170a0161eca4790f4459a662ba0b277cec78869296db73e619fc98043`.
The runner verifies the exact executable against that archive, source revision,
unmodified checkout, suite hash, complete case inventory, exit status, JUnit
outcome, and summary consistency. Every original failure and unexpected skip
fails. JSON evidence records the bridge source fingerprint and actual client
hash separately from its emulator invocation. CI can still build the matching
source client; a distro ipptool need not implement this suite's `GENERATE-FILE`.
The isolated client configuration pins TLS 1.2. The pinned legacy CUPS GnuTLS
transport fails to retry `GNUTLS_E_AGAIN` after a TLS 1.3 session ticket; the same
failure reproduced with a standard Python TLS listener, independently of the
bridge's dual-protocol listener. Selecting TLS 1.2 only in the client removed
this failure. The bridge's TLS configuration is unchanged; this protocol
integration is not evidence of TLS 1.3 interoperability with that legacy client.

### Resolution of the four original failures

1. **I-10 and unknown ready media.** The top-level expectation explicitly
   accepts a collection or `no-value`, but six nested-member checks still
   descend into the `no-value` parent. [RFC8011] sections 4.2.5.2 and 5.1.1
   permit `no-value` when the administrator has not configured the value.
   The integration now explicitly declares its simulated loaded A4 stock.
   Production exposes `printer_media_ready` for truthful operator declarations,
   validates supported values, and retains `no-value` when no stock is declared.
   A negative execution with unknown stock reproduces the original failure;
   the strict runner rejects it and leaves no successful JSON report.
2. **I-10.1, I-10.2, and I-10.5 and identification.** Three pairs of
   identification-attribute checks are unconditional despite the suite
   skipping Identify-Printer itself for this profile. [EVE] section 5.2,
   table 4 and its logical-printer qualification recommend identification
   rather than requiring a fake physical indicator. [JOBPRINTEREXT]
   sections 5.6.5-5.6.6 require those attributes when identification is
   implemented. The logical server reports these optional supported attributes
   as `no-value` while identification is disabled. Operators can enable a
   real panel-action provider; only then is Identify-Printer advertised and
   accepted. A subprocess notification, a log entry, or a passing simulation
   is not evidence that a physical printer identified itself.

The original expectations are no longer patched. No PWG exception has been
requested or assumed.

The three skips are I-9 (physical identification), I-20 and I-20.1
(physical media-needed behavior), as selected by the suite's logical-server
profile. They are reported explicitly, not counted as passes.

## Scope and remaining certification work

No known mandatory code gap remains from this audit for the declared logical
printer/server profile. Optional, unadvertised capabilities are not unfinished
mandatory implementation work: multiple-document jobs, duplex, compression
beyond `none`, non-default output bins, finishing hardware, `print-scaling`,
and `number-up` remain unsupported. Final engineering gates and release
publication are separate from physical/customer-driver verification and
third-party certification.

The automated integration runs real IPP/TLS and generated PWG Raster data
through production decoding/rendering, using a stateful native queue adapter
that completes jobs after EndDoc rather than inventing immediate completion.
It never changes host queues, services, firewall rules, LAN advertisements,
or trust stores, and produces no physical sheets.

Certification requires the default customer configuration and working native
Windows driver, the official posted test-tool distribution required by the
upstream BUILD instructions, physical DNS-SD/network and document checks,
visual inspection of reference sheets, and [SC] sections 7-8 submission and
approval. The source-built CI regression client is not a portal-valid substitute.
The Windows entry points include `dnssd-tests.bat`, `ipp-tests.bat`,
`document-tests.bat`, and `ippevesubmit.exe`.

IPv6 is implemented through native interface enumeration, scoped link-local
endpoints, A/AAAA publication, correctly bracketed URIs, dual-stack or separate
listeners with a shared worker budget, and generated certificates covering all
selected addresses. Both discovery transports and IPP use one canonical HTTPS
administration URL. Native socket tests verify printing/job polling over IPv6,
additional-address certificate verification, IPv6-only route selection, and
non-dual-stack listener fallback. Interface/address changes require a restart.
Internationalized computer names are converted to one ASCII IDNA identity for
DNS-SD, IPP URIs, and TLS. An oversized sanitized IDNA label receives a logged,
deterministic ASCII alias. Runtime tests cover both cases; the posted discovery
and document clients also passed with a Unicode computer name.

The unchanged posted clients and original DNS-SD script passed all ten cases
between private client/server network namespaces over a veth link. This covers
browsing, required TXT keys, IPP/IPPS resolution, TXT/IPP value agreement, and
HTTP TLS Upgrade. Private DBus/Avahi/NSS configuration never changes host
accounts, services, network interfaces, firewall, or trust stores.
The script's final optional `plutil` command is unavailable: the ten original
case verdicts and XML plist are checked independently, and its post-test exit
status is retained. This is not a missing-case waiver or a certification claim.
Apple [Bonjour] sections 4 and 7 have additional device requirements; native
IPv6 transport alone is not proof of complete Bonjour conformance.

The unchanged posted document suite completed **53 cases: 32 passed, zero
failed, and 21 capability-dependent skips**. Its simulated native driver
explicitly supports A4 and Letter; the original JPEG and PDF fidelity cases
request Letter unconditionally. An A4-only profile correctly rejects those
requests, so extending the fixture's native paper inventory is not a production
capability override or an official-test waiver. Loaded A4 remains an explicit
operator declaration. Independent posted-client probes also passed over IPv4
and IPv6, including direct IPPS. These runs exercise production transport,
decoding, rendering, and native queue transitions without physical sheets.

The bridge truthfully supports simplex only, `compression=none`, normal quality,
the default output bin, and no finishing hardware (`finishings=none`).
Conditional duplex, compression, sheet-back, and unadvertised Raster bit-depth
tests do not require fabricating those capabilities. `print-scaling` is
recommended in the referenced profile; `number-up` was not established as
mandatory. Neither is silently accepted with fidelity enabled.

CRAP, mutation, dependency auditing, CodeQL, and bounded concurrency exploration
are independent engineering gates, not substitutes for certification.
See the [README](../README.md#external-pwg-protocol-regression) for reproducible
commands and the [quality workflow](../.github/workflows/python-quality.yml)
for routine push/PR checks. The complete mutation gate runs out of band in the
[mutation workflow](../.github/workflows/python-mutation.yml), nightly at
03:17 UTC or by manual dispatch.

## v1.5.0 engineering verification

The verified production source fingerprint is
`09641f1d9a9006866f92f72363905f0e8807d9b4ee09969dae65eb4309060ce7`.
The complete native mutation inventory contains **10,661 mutants: 9,557 killed
and 1,104 survived**, with zero untested, skipped, suspicious, timed-out,
interrupted, or crashed outcomes. Native metadata and exported totals agree.

`mutation-reviews.json` contains **911 individually reviewed exact-diff
exceptions: 330 equivalent and 581 presentation-only**. The remaining 193
survivors are not exempted. The scores are **89.6445% raw** and **98.0205%
reviewed** (`9557 / (10661 - 911)`). The 330 equivalent cases alone limit the
theoretical raw score to 96.9046%, even if every other mutant is killed.
Exceptions retain their individual rationales and the complete source
fingerprint; they do not excuse missing behavior or diagnostic context.

Windows validation passed 1,180 tests with six platform skips; Linux passed
1,186 tests. Both per-function CRAP runs passed all 433 functions. Frontrun
passed five concurrency checks, CodeQL reported zero findings, and the locked
Windows runtime dependency audit reported zero findings. Ruff's separate
security heuristics retain 30 advisories; those are not reported as a clean
security scan.

[Release run 50399723357](https://github.com/martins-vds/Windows-AirPrint-Bridge/actions/runs/50399723357)
published v1.5.0 at `ad10dc07ec9137e5cda9c8b45b3cd47c65e6d402`.
ARM64 and AMD64 executable smoke tests and real installer
installation/upgrade/uninstallation checks passed. All four executable digests
match the published `SHA256SUMS.txt` and GitHub asset digests. These checks do
not verify physical printing or third-party certification.

The initial remote mutation job was cancelled at its 60-minute job budget
while still progressing at 7,325/10,661, without per-mutant timeouts or crashes.
The standalone manual/nightly workflow has a 180-minute budget; mutation is no
longer part of routine push/PR CI. Worker, memory, individual timeout,
review-validation, and score limits are unchanged.

## References

[SC]: https://ftp.pwg.org/pub/pwg/candidates/cs-ippeveselfcert11-20200515-5100.20.pdf
[EVE]: https://ftp.pwg.org/pub/pwg/ipp/wd/wd-ippeve11-20200219.pdf
[RFC8011]: https://www.rfc-editor.org/rfc/rfc8011.html
[RFC8010]: https://www.rfc-editor.org/rfc/rfc8010.html
[JOBEXT]: https://ftp.pwg.org/pub/pwg/candidates/cs-ippjobext20-20190816-5100.7.pdf
[JOBPRINTEREXT]: https://ftp.pwg.org/pub/pwg/candidates/cs-ippjobprinterext3v10-20120727-5100.13.pdf
[Bonjour]: https://developer.apple.com/bonjour/printing-specification/bonjourprinting-1.2.1.pdf
[PYWIN32]: https://github.com/mhammond/pywin32/blob/b312/win32/src/win32print/win32print.cpp

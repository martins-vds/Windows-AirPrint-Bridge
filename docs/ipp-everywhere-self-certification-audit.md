# IPP Everywhere implementation and conformance evidence

Target: the current working tree, extending baseline commit
`39ba9cd98264adb136da21873bea85784d768ba9`, as a **logical IPv4 printer/server**.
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
| G10 | No reproducible external protocol regression | `scripts.run_ipp_conformance` and CI run the pinned upstream protocol client/suite against a real isolated IPPS server. Original and corrected diagnostic results remain separate. This does not constitute the complete discovery/document/submission procedure. |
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
| Unmodified upstream protocol test | 34 | 4 | 3 |
| Diagnostic copy with the corrections below | 38 | 0 | 3 |

The integration uses the matching source-built client because distro ipptool
does not necessarily implement this suite's `GENERATE-FILE`. It verifies the
source revision, unmodified checkout, source hash, complete case inventory,
exit status, JUnit outcome, and summary consistency. Unknown failures and
unexpected skips fail. Both transcripts remain in `.static-analysis`, not just
the green result. JSON evidence also records the tested bridge source fingerprint.
The isolated client configuration pins TLS 1.2. The pinned legacy CUPS GnuTLS
transport fails to retry `GNUTLS_E_AGAIN` after a TLS 1.3 session ticket; the same
failure reproduced with a standard Python TLS listener, independently of the
bridge's dual-protocol listener. Selecting TLS 1.2 only in the client removed
this failure. The bridge's TLS configuration is unchanged; this protocol
integration is not evidence of TLS 1.3 interoperability with that legacy client.

### Narrow diagnostic corrections, not certification waivers

1. **I-10 and unknown ready media.** The top-level expectation explicitly
   accepts a collection or `no-value`, but six nested-member checks still
   descend into the `no-value` parent. [RFC8011] sections 4.2.5.2 and 5.1.1
   permit `no-value` when the administrator has not configured the value.
   The diagnostic copy retains the mandatory parent check and conditions nested
   checks on an actual collection. Source/type conditions remain respected.
2. **I-10.1, I-10.2, and I-10.5 and identification.** Three pairs of
   identification-attribute checks are unconditional despite the suite
   skipping Identify-Printer itself for this profile. [EVE] section 5.2,
   table 4 and its logical-printer qualification recommend identification
   rather than requiring a fake physical indicator. [JOBPRINTEREXT]
   sections 5.6.5-5.6.6 require those attributes when identification is
   implemented. The diagnostic copy conditions only these six expectations
   on the existing `HAVE_IDENTIFY_PRINTER` variable.

The source hash and exact correction-anchor counts are checked before applying
the corrections to a temporary copy. These are diagnostic results, **not an
unmodified official pass or an accepted PWG exception**. [SC] section 8.1
provides an exception-request process for members; the project has not completed it.

The three skips are I-9 (physical identification), I-20 and I-20.1
(physical media-needed behavior), as selected by the suite's logical-server
profile. They are reported explicitly, not counted as passes.

## Scope and remaining certification work

The automated integration runs real IPP/TLS and generated PWG Raster data
through production decoding/rendering, using a stateful native queue adapter
that completes jobs after EndDoc rather than inventing immediate completion.
It never changes host queues, services, firewall rules, LAN advertisements,
or trust stores, and produces no physical sheets.

Certification requires the default customer configuration and working native
Windows driver, the official posted test-tool distribution required by the
upstream BUILD instructions, actual DNS-SD/network and document suites,
visual inspection of reference sheets, and [SC] sections 7-8 submission and
approval. The source-built regression client is not a portal-valid substitute.
The Windows entry points include `dnssd-tests.bat`, `ipp-tests.bat`,
`document-tests.bat`, and `ippevesubmit.exe`.

IPv6 is not implemented. Apple [Bonjour] sections 4 and 7 require it for a
Bonjour-compatible-device claim. The referenced draft's logical-printer
DNS-SD SHOULD versus its section 9.2 MUST summary, and its informative Bonjour
reference, do not establish an unambiguous unconditional logical-server IPv6
requirement. This project does not claim complete Bonjour device conformance;
that profile interpretation requires PWG clarification.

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
for required CI jobs.

## References

[SC]: https://ftp.pwg.org/pub/pwg/candidates/cs-ippeveselfcert11-20200515-5100.20.pdf
[EVE]: https://ftp.pwg.org/pub/pwg/ipp/wd/wd-ippeve11-20200219.pdf
[RFC8011]: https://www.rfc-editor.org/rfc/rfc8011.html
[RFC8010]: https://www.rfc-editor.org/rfc/rfc8010.html
[JOBEXT]: https://ftp.pwg.org/pub/pwg/candidates/cs-ippjobext20-20190816-5100.7.pdf
[JOBPRINTEREXT]: https://ftp.pwg.org/pub/pwg/candidates/cs-ippjobprinterext3v10-20120727-5100.13.pdf
[Bonjour]: https://developer.apple.com/bonjour/printing-specification/bonjourprinting-1.2.1.pdf
[PYWIN32]: https://github.com/mhammond/pywin32/blob/b312/win32/src/win32print/win32print.cpp

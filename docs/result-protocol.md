# Result protocol

A collected Result is distinct from its [producer input](adapters.md#producer-data-contract).
The provenance type determines the artifact schema:

- [GitHub v0](https://github.com/alchemmist/quality-graph/blob/main/schemas/result-v0.schema.json): repository, revision, run and attempt, with PR context where applicable.
- [GitLab v1](https://github.com/alchemmist/quality-graph/blob/main/schemas/result-v1.schema.json): server, project, revision, pipeline and exact job, with [MR evidence checks](gitlab-evidence.md).

Required result data includes:

- `schemaVersion`, `nodeId`, `title`, `status`, and optional `failureKind`;
- producer-owned Markdown `summary` body and ordered string metrics;
- stable findings and safe repository-relative source annotations;
- structured diagnostics, semantic approval controls, and notes;
- provider-specific provenance including the graph digest.

`failureKind` distinguishes quality, command, adapter, protocol, cancellation, and
infrastructure failures. Of the failure kinds, only quality is approvable. Whole-node approval can also mark passing work skipped. Adapter and command
failures cannot be hidden through any approval.

Finding IDs must represent semantic identity rather than line position. SARIF uses partial
fingerprints when available; JUnit uses suite, class, test, failure type, and message. Moving
an unchanged finding within a file therefore does not automatically invalidate approval.

Any language can produce conforming JSON. Validate it without importing Python:

```bash
qg result validate result.json
```

Emit a minimal result through the CLI with `qg result emit`; workflow provenance arguments
are mandatory. Serialization is UTF-8, sorted, indented JSON with one final newline.

The protocol rejects unknown fields, duplicate finding IDs, absolute or traversal paths,
invalid line ranges, oversized collections, and inconsistent status/failure combinations.

`summary` is custom body content, not a complete GitHub Job Summary. Producers may use it for
explanatory Markdown, custom tables, metrics context, and domain-specific notes. The GitHub
provider owns the result anchor, status and title, standard metrics, findings with stable IDs and
source locations, diagnostics, notes, size bounds, and administrator controls.

Controls in collected artifacts are framework-owned derived state. GitHub PR collection replaces
any controls supplied by a native report with finding-, file-, and node-level controls allowed by
the compiled graph policy. Their checkbox markers and canonical apply and reverse `/qg` commands
are rendered centrally; producer Markdown is never an authorization source.

Producer report v0 is a separate data-only collection input described in [Result adapters](adapters.md#producer-data-contract). It omits framework identity and controls; it does not change the provider-specific Result artifact or its provenance validation.

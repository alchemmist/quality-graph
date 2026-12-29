# GitLab evidence admission

The GitLab publisher admits exactly one machine-readable result per check job. Results
are separated from the human-facing report files that share the same job artifact, and
every transfer and expansion is bounded before any content is trusted.

## What admission reads

Each execution job uploads one ZIP artifact containing the declared result at
`.qg/results/<flow>/<node>.json` plus any report files the check produced, for example a
Playwright HTML report with hundreds of entry files. The publisher downloads the complete
artifact bundle of the current resolved job, never the latest artifact by reference.
Admission then:

- checks names while iterating entries, reading matching results in the same pass;
- rejects absolute paths, `..` traversal, backslash names and symlink entries;
- reads only the declared result entries, never report content; identical duplicate results are accepted, conflicting bytes are rejected.

The admitted result must match the current job exactly: server URL, execution project,
target project and merge request, head SHA, pipeline, exact job ID, graph digest, flow and
operation. Native job state and admitted evidence must agree; a passing result cannot
override a failed job.

## Limits

| Resource | Bound | Behavior when exceeded |
| --- | --- | --- |
| Any single HTTP response | 50 MiB | ResponseTooLargeError; the transport stops reading the body and the node fails closed |
| Archive entry count | 10,000 entries | Node fails closed |
| Declared result entries | 50 MiB expanded | Node fails closed |

Report entries are never expanded and never count against the result size bound; only
their names and count are examined. A small result bundled with a large report is admitted
as long as the complete archive stays within the response bound and the entry count. The
entry bound accommodates report bundles with hundreds of files, such as Playwright
reports with more than one hundred entries.

## Oversized bundles fail closed

When the complete artifact bundle exceeds the 50 MiB response bound, admission stops
reading the response and the node fails closed. Admission never retries the declared
result through the single artifact file endpoint. A single-file response cannot prove
that the job's complete archive held exactly one unambiguous declared result: it
bypasses the entry scan that rejects unsafe entry names, bounds the entry count and
detects conflicting duplicate result paths. Evidence is admitted only from the complete
validated bundle, so a check that bundles large human-facing reports must keep its
complete artifact archive within the response bound.

## Failure behavior

Evidence failures fail closed. Missing or oversized artifacts cannot authorize success.
A managed summary can still report pending or failed admission, including a node with
no result. Check the aggregate state, not just the presence of the summary.

## Local validation

The bounds and the fail-closed oversize behavior are covered by
`tests/test_gitlab_admission.py` and `tests/test_gitlab_transport.py`, and end to end
against a local GitLab laboratory in `tests/integration/test_gitlab_publication_http.py`.
See [Local GitLab laboratory](gitlab-testing.md).

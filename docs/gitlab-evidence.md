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

- scans every entry name in the archive central directory before reading any content;
- rejects absolute paths, `..` traversal, backslash names and symlink entries;
- reads only the declared result entries, never report content.

The admitted result must match the current job exactly: server URL, execution project,
target project and merge request, head SHA, pipeline, exact job ID, graph digest, flow and
operation. Native job state and admitted evidence must agree; a passing result cannot
override a failed job.

## Limits

| Resource | Bound | Behavior when exceeded |
| --- | --- | --- |
| Any single HTTP response | 50 MiB | ResponseTooLargeError; the transport stops reading the body |
| Archive entry count | 10,000 entries | Node fails closed |
| Declared result entries | 50 MiB expanded | Node fails closed |
| Single result file | 50 MiB response bound | Node fails closed |

Report entries are never expanded and never count against the result size bound; only
their names and count are examined. A small result bundled with a large report is admitted
as long as the complete archive stays within the response bound and the entry count. The
entry bound accommodates report bundles with hundreds of files, such as Playwright
reports with more than one hundred entries.

## Large reports

When the complete artifact bundle exceeds the 50 MiB response bound, admission requests
the declared result file alone through the single artifact file endpoint by exact
project, job and path. That request follows redirects without forwarding GitLab
credentials or cookies, and the returned file is still parsed and validated as a
complete result with full provenance.

The fallback is deliberately narrow. A single file response alone cannot prove that the
archive contained one unambiguous result entry, so it is used only after the complete
bundle proved too large to read. Any bundle that does arrive within the bounds is fully
validated first, and none of the following failures ever trigger the single-file request:

- an archive that does not contain the declared result fails closed;
- duplicate result entries must be byte-identical, and conflicting duplicates fail closed;
- unsafe entry names, unreadable entries, too many entries or corrupt archives fail closed.

## Failure behavior

Evidence failures fail closed. A node whose evidence cannot be admitted reports the
failure state in the managed summary, never a skip: a missing artifact, a missing single
file after the fallback, or any transport or protocol failure is a failure. The
publisher's own admission job must succeed before any summary is published.

## Local validation

The bounds and the fallback are covered by `tests/test_gitlab_admission.py` and
`tests/test_gitlab_transport.py`, and end to end against a local GitLab laboratory in
`tests/integration/test_gitlab_publication_http.py`. See
[Local GitLab laboratory](gitlab-testing.md).

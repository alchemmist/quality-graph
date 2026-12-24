# Local pilot results for #136

Actual GitLab CE 16.11.10 (`47403677d65`, amd64 via Rosetta), Runner 16.11.4,
Docker executor on arm64, local QG development wheels (metadata 0.2.12, **not**
the published release). IDs below identify disposable records on this instance,
not GitLab.com. This run used dedicated project runners and a local wheelhouse,
not the new automated harness. No production credentials were used.

## Consumer results

- Private project 2 MR !1: server-side CI Lint accepted the root and local include.
  Pipeline 3 exposed a missing Python 3.12 dependency on the Python 3.15 build host
  (job 4); after adding `typing_extensions` the retry (8) and coverage (5) passed.
  Their downloaded QG results matched the MR, job, SHA, pipeline and declaration.
  The browser job (6) could not start without the example execution image.
- After building the image locally, MR pipeline 27 passed: build 56, unit 57,
  coverage 58, browser 59 and lint 60. The browser test used real Chromium and
  an nginx container started by Compose over DinD TLS. The downloaded ZIP contained
  the QG result, HTML page, browser JSON and a 34,479-byte screenshot. The job log
  confirmed Compose network removal. This is a custom Playwright smoke report,
  not a stress test of multi-gigabyte trace archives.
- Rebuilt QG wheels and deliberately broke the browser assertion. Pipeline 30
  failed only at job 68. Both JSON results reported failure, the HTML and screenshot
  survived upload and the Compose network was removed. The test did not simulate
  runner loss, cancellation or a hard timeout.
- Public project 10, generated MR jobs: pipeline 23 failed on required job 45,
  dependent 47 skipped, advisory 46 failed with `allow_failure`. Retry 48 still
  failed. Fixing the input yielded successful pipeline 24: jobs 49 and 51 passed
  while advisory job 50 still failed. No privileged service was used there.
- Project 11 routing (pipeline creation only): push to main produced pipeline 25;
  MR to main produced 28. No pipeline for feature push, MR to a nondefault target
  or tag under the tested explicit flows. Project 9 demonstrated that GitLab can
  silently replace a generated job with a root job of the same name (pipeline 20).
- In project 4 with successful pipelines required, missing, empty and skipped
  pipelines blocked merge. Use `detailed_merge_status`, not `merge_status` alone;
  draft status may mask the CI reason. No merge was performed.

## Publication boundary

The job-token probes ran inside real MR jobs against their own projects:

| Visibility | MR detail | MR notes |
| --- | --- | --- |
| Private (project 3) | 404 | 401 |
| Public (project 10, job 30) | 200 | 401 |

Anonymous public reads returned the same 200/401. The required note read fails
in both cases. `qg doctor` blocked 16.11.10. Keep `presentation: none`; no write
token belongs in consumer jobs. A separate preview in project 7 used admitted
results, the Markdown API and an ordinary note updated in place. It confirmed
Mermaid markup and table output, not browser rendering or trusted publication.

## Recovery and validation

Restoring the browser assertion produced green MR pipeline 32 (jobs 72–76).
Job 75 returned both successful JSON results, a 34,479-byte screenshot and a
confirmed network teardown. On fresh copies of project 9's tracked files,
`qg validate` now rejects both the root collision and the missing static stage.
The clean include passed after regeneration.

## CE 19.3.1 publisher retake

The publication tests were rerun against a live GitLab CE 19.3.1 lab
(`/tmp/qg136lab/modern`, mapped to `127.0.0.1:8930`), using local pre-release
QG wheels installed from the lab wheelhouse — **not** the PyPI release — and
no network egress. Read-only GET polling of the live instance produced the
capacity and backlog assessment below; settings and jobs were not modified
during the poll.

### Publisher execution on the lab instance

- The publisher job executed for real on CE 19.3.1: actual pipeline 9, job 9,
  retried as job 31, driven by MR !1.
- Five publication tests passed before the first failure.

### Command-approval defect (LAB-09)

- MR !5, pipeline 150: the Verification node's native execution failed
  (`ci_must_pass`), yet the published summary reported the pipeline as
  **success** with the check shown as `failed → skipped`. The test
  `test_command_failures_cannot_be_approved` caught this: the MR head never
  converged to failed because a whole-node approval had flipped the failed
  execution to skipped, masking a genuine command failure. Result: 5 passed,
  1 failed.
- After the core fix in commit `0f6f79c` ("Stop node approvals from overriding
  command failures", LAB-09), the retest ran against MR !6, pipeline 181:
  the pipeline failed as expected, confirming command failures now survive
  whole-node approval. MR !7 successfully switched its summary to pipeline 243 on a new head.
- The fork test passed (MR !10, parent pipeline 326). Cancellation initially
  timed out before execution: two push pipelines occupied the single runner
  with the same 120-second delay. With the delay restricted to MR jobs, the
  test waited for a running verify job and canceled pipeline 369 in MR !12.
  Both GitLab and the bot reported `canceled`. All nine scenarios passed
  across the initial and targeted reruns, not in one uninterrupted run.

### HTTPS GET proxy doctor

- `qg doctor` was exercised over an HTTPS GET proxy against the rehearsal
  consumer project 3 (`qg-lab/team/doctor-rehearsal`) and service project 2
  (`qg-lab/team/publisher`) on CE 19.3.1 (`https://127.0.0.1:8943`, API
  `https://127.0.0.1:8944/api/v4`). Publication-gating checks
  `api-origin`, `server-version`, `operator`, `projects-distinct`,
  `consumer-project`, `service-project`, `publisher-user`, `bot-access-*`,
  `consumer-merge-checks`, branch protections, `service-variables-override`,
  `service-shared-runners`, deployed declaration/CI/manifest/publisher parity
  and `publisher-content` all returned PASS: **0 blocked, 2 unknown**.
- The two unknowns are operator attestations not yet provided
  (`publisher-runner-isolation`, `publisher-secret-controls`); their
  remediations are confirm-and-rerun items, not observed failures.
- The execution-only diagnostic `consumer-runners` is UNKNOWN (no runner
  enabled for the consumer project in the rehearsal); it does not gate
  publication.

### Capacity and webhook amplification (GET-only poll)

- Server: modern CE 19.3.1 omnibus, puma worker_processes=0, sidekiq
  concurrency=5, one registered runner per project.
- Consumer project 1 (11 jobs in 8 pipelines) carries one webhook pointed at
  the publisher trigger endpoint (token redacted) subscribed to `job_events`
  and `note_events` only. Each consumer job state change fires one trigger,
  giving roughly an order-of-magnitude amplification per consumer pipeline.
- Publisher project 2 showed 40 trigger pipelines for 40 `publish` jobs:
  25 canceled, 6 success, 6 waiting_for_resource, 1 failed (pip retried
  5x then gave up, `script_failure`), 1 running, 1 pending, 1 created. All
  40 had `source=trigger`, `ref=main` — none from user pushes.
- Resource group `quality-graph-publication` with `process_mode: unordered`
  serializes publications to one at a time. Observed arrival rate ~0.7
  pipelines/s during bursts versus a service rate of ~0.125 publishes/s
  (≈4.5–5.0 s run plus ~3 s queue wait per publish) — utilization ~5.6 ≫ 1,
  a 5–6x capacity deficit. Cancellation was the only thing that kept the
  queue finite (standing backlog ≈ 9–10 jobs).
- Production-hardening directions identified (retry/acknowledgement
  semantics untouched): idempotency gating at the trigger source, avoiding
  token-bearing GETtable webhook URLs, bounded publisher concurrency or a
  bounded buffer instead of strict serialization, fail-fast pip wheelhouse
  settings, per-SHA event coalescing, and `waiting_for_resource`-depth SLOs.
  These are recommendations from this poll, not changes already applied.
- Instance settings observed unchanged during the poll:
  `allow_local_requests_from_web_hooks_and_services: false`, whitelist
  `['gitlab:8929']`, `push_event_hooks_limit: 3`, `git_push_pipeline_limit: 4`.

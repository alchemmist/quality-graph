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

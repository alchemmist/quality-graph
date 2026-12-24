# GitLab production pilot: research for [#136](https://github.com/alchemmist/quality-graph/issues/136)

## Decision for the operator

Keep explicit MR flows on `presentation: none` on CE 16.11. Do not configure a
publisher webhook or put any bot credential in consumer CI. This preserves native
blocking failures but does not publish or apply approvals. It is not a fallback to
select automatically when trusted publication fails. The pilot has linted a merged
configuration and exercised local commands, not a real runner or publisher.

For full operation plan a GitLab upgrade. **18.4.0 is the first upstream minor
identified with both job-token reads required by the current protocol**, not a
certified production minimum. Target a currently maintained, fully patched release
with a compatible Runner, not an old .0 release. Use the [upgrade path tool](https://gitlab-com.gitlab.io/support/toolbox/upgrade-path/)
for the exact patch, edition and instance size; rehearse restore, required stops and
background migrations on staging. [Security backports](https://docs.gitlab.com/policy/maintenance/)
normally cover the current and two preceding minors. A compatibility test on 16.11
would not make it safe to run untrusted privileged workloads on an obsolete server.

## Evidence and limits

Baseline: QG `v0.2.12`, checkout `f2e1dca` (no diff in `packages/gitlab`),
upstream GitLab tagged sources including `v16.11.10-ee` (shared API code, not a
CE binary test). The operator's precise CE patch and Runner version are unknown.
`uv run --offline pytest -q tests/test_gitlab*.py tests/integration/test_gitlab*.py`
passed 247 tests locally. These exercise compiler, runtime, CLI, transport, admission
and simulated HTTP, not GitLab permissions, Runner or browser rendering.
[Existing lab](../gitlab-testing.md) pins CE 19.3.1 / Runner 19.3.0 only. No live
instance was changed or tested. All interfaces below are proposals unless identified
as existing. Do not publish a supported-version claim from this report alone.

| Capability | Evidence | Consequence |
| --- | --- | --- |
| Standalone checks | [16.11 YAML reference](https://gitlab.com/gitlab-org/gitlab/-/blob/v16.11.10-ee/doc/ci/yaml/index.md) marks `workflow:auto_cancel:on_new_commit` GA in 16.10 | 16.10 is a syntax baseline, not a tested minimum. Qualify 16.11 for execution separately. Jobs-only mode need not emit this keyword. |
| Pipeline variable restriction | [17.1 model](https://gitlab.com/gitlab-org/gitlab/-/blob/v17.1.0-ee/app/models/project_ci_cd_setting.rb) explicitly allows overrides when the legacy switch is off. [Projects API](https://docs.gitlab.com/api/projects/) documents both settings for 17.1–17.7. [17.7 change](https://docs.gitlab.com/ci/variables/#restrict-pipeline-variables) concerns defaults on GitLab.com. | 16.11's Maintainer restriction is not a ban. Neither 17.1 nor 17.7 alone makes QG compatible. |
| Status identity | [16.11 routes](https://gitlab.com/gitlab-org/gitlab/-/blob/v16.11.10-ee/lib/api/commit_statuses.rb) accept POST `pipeline_id`; [entity](https://gitlab.com/gitlab-org/gitlab/-/blob/v16.11.10-ee/lib/api/entities/commit_status.rb) returns it. GET filter [added in 17.9](https://docs.gitlab.com/api/commits/#list-commit-statuses). | Do not confuse POST with GET. Local identity filtering helps but cannot recover omitted rows. Test simultaneous push and MR pipelines on one SHA. |
| Job-token acknowledgement | Compare [18.3 MR](https://gitlab.com/gitlab-org/gitlab/-/blob/v18.3.0-ee/lib/api/merge_requests.rb) and [18.3 notes](https://gitlab.com/gitlab-org/gitlab/-/blob/v18.3.0-ee/lib/api/notes.rb) with [18.4 MR](https://gitlab.com/gitlab-org/gitlab/-/blob/v18.4.0-ee/lib/api/merge_requests.rb), [18.4 notes](https://gitlab.com/gitlab-org/gitlab/-/blob/v18.4.0-ee/lib/api/notes.rb) and [18.4 job-token table](https://gitlab.com/gitlab-org/gitlab/-/blob/v18.4.0-ee/doc/ci/jobs/ci_job_token.md). Neither read is documented in [16.11](https://gitlab.com/gitlab-org/gitlab/-/blob/v16.11.10-ee/doc/ci/jobs/ci_job_token.md). | The 18.4 routes explicitly allow job tokens. Verify actual private-project responses, including `head_pipeline` and bot notes, under the triggering user's permissions. Public anonymous access is not proof. |

## P0 — publisher trust and onboarding

[`runtime._acknowledged`](../../packages/gitlab/src/qg_gitlab/runtime.py) polls MR
and paginated notes with `CI_JOB_TOKEN` every 3 s for up to 240 s. Both the gate
and **each retry** need markers from the configured bot. The [publisher](../../packages/gitlab/src/qg_gitlab/publication.py)
reads policy at protected target SHA, validates evidence, sets the pipeline-specific
status, rechecks currency, then upserts the note. Removing the wait allows an old
success to survive into a new attempt. A separate polling service instead of a
trigger would address variable injection only, not these reads. No equivalent
16.11 configuration established. Supporting it would require a separately reviewed
acknowledgement protocol, not a token substitution.

Propose an out-of-band, read-only preflight **before** creating any trigger. A
check inside `publish` is too late: the service job already installed Python code.
Use trusted local configuration, verified HTTPS and a short-lived operator identity;
never fetch raw variable contents, dump webhook URLs or persist secrets in reports.

1. Report server version, effective API origin/prefix, numeric consumer/service IDs,
   actor and per-capability PASS/BLOCKED/UNKNOWN with remediation. Reject identical
   projects, untrusted origins, unqualified versions, missing fields, denied reads
   and ambiguous responses for publication. Separate execution-only diagnostics.
2. Read service project settings and require `ci_pipeline_variables_minimum_override_role=no_one_allowed`.
   Verify protected default branch and who may push/merge, reviewed CI file/path,
   protected dedicated runner scoped to service, no competing shared runners,
   no consumer checkout/cache, pinned image and trusted package source. Verify
   masked/protected token and protected project allowlist via operator controls
   where API inspection would expose values. Tags alone are routing, not isolation.
3. Check bot `/user` against `publisher-user-id`, project access, consumer target
   protection and `only_allow_merge_if_pipeline_succeeds=true`,
   `allow_merge_on_skipped_pipeline=false`. Verify target `qg.yaml` and deployed
   publisher match. Review inherited group variables, schedules, runner trust,
   token expiry and rotation separately. Never silently pass unverifiable controls.
4. In staging use a private detached MR and real job token to read the MR and a
   known bot note. Manually run trusted reconciliation before enabling webhook.
   Independently verify override denial with a harmless sentinel in a disposable
   secret-free service clone. Test actual job/MR/comment triggers without variables,
   then schedule recovery. Never register hooks on failed preflight. Existing
   manually created hooks cannot be prevented by a local CLI; monitor drift and
   revoke trigger immediately on regression. See [trigger semantics](https://docs.gitlab.com/ci/triggers/).
5. Test missing gate, modified consumer CI, omitted QG jobs, skipped pipeline,
   competing push, forged note, stale SHA and bot mismatch. **Verify mergeability
   in GitLab**, not just the note. A protected policy file does not itself enforce
   execution of MR-controlled scripts. If a changed MR can omit checks and merge,
   block rollout pending independently enforced CI/review controls on CE.

Capacity: the service serializes publication, scans all open MRs in allowed
projects and downloads evidence again. Waiting checks occupy runner slots. Measure
queue + scan + API delay against 240 s and gate job timeout 5 min; reserve publisher
capacity separately. Exercise delayed/duplicate events, 429/5xx, expired artifacts,
concurrent retries, missed webhook and schedule recovery. A schedule slower than
the wait cannot guarantee rescue. Alert on queue age, failed reconciliation and
unacknowledged jobs; require explicit retry after timeout. On incident freeze merges,
disable hooks/schedules, revoke affected credentials and restore known-good CI;
never convert an outstanding trusted failure to `none` automatically.

## P1 — existing pipeline and DinD

[`compiler.py`](../../packages/gitlab/src/qg_gitlab/compiler.py) treats `ci-path`
as a destination only. It still emits `workflow`, `stages: [quality]` and `default`.
[Includes](https://docs.gitlab.com/ci/yaml/includes/) merge maps but replace arrays:
a root stage list can remove `quality`, and a root `before_script` can remove the
runtime install. Conversely unrelated jobs may inherit installation. A successful
lint does not prove equivalent jobs or deploy ordering.

- Add an explicit jobs-only mode; preserve standalone defaults. Emit only uniquely
  named jobs, including admission, with explicit image, tags, install, rules,
  timeout, stage and `inherit: {default: false}`. Make global YAML variable
  inheritance explicit; this does not remove project/group secrets. Use an existing
  configurable stage such as `test`. Reject collisions in **merged** configuration.
  Preserve `allow_failure:exit_codes` only for published blocking quality results.
- Root must authorize [MR pipelines](https://docs.gitlab.com/ci/pipelines/merge_request_pipelines/)
  directly. Include rules alone are insufficient. Compare baseline and merged jobs
  for MR, push with/without MR, tag, schedule, web and protected deploy. `needs: []`
  starts immediately; specify whether checks must wait for an earlier build.
  A deploy with explicit `needs` may bypass checks: never promise a deploy gate
  without an explicit consumer dependency. Test `check → [coverage, e2e]` and
  whether downstream jobs actually require upstream artifacts before disabling
  automatic transfer. Compare [CI Lint](https://docs.gitlab.com/api/lint/) merged
  YAML and job lists, then run real MRs; a branch simulation is not an MR.
- Map existing profile service keys to validated image, DNS alias and command
  argv only. Reject unknown keys, duplicate aliases and arbitrary YAML. No service
  on gate or publisher. Prefer typed services over `extends`: templates can replace
  scripts, rules, evidence and failure policy. Validate schema, digest, projections,
  CLI diagnostics and unchanged GitHub behavior together.
- Use a pinned execution image with Python ≥3.12, pip, Docker CLI/Compose, browser
  dependencies and project tools. Pair a compatible pinned DinD service with TLS,
  alias `docker`, port 2376 and isolated per-job client certificates. Test readiness
  with bounded `docker info`, parallel jobs and retries. No host socket, shared
  daemon or persistent cross-job certs. Prefer [restricted rootless services](https://docs.gitlab.com/runner/executors/docker/#use-rootless-docker-in-docker-with-restricted-privileged-mode)
  where supported; otherwise require disposable dedicated VM isolation and review
  privilege risk. [DinD](https://docs.gitlab.com/ci/docker/using_docker_build/) is
  not a security boundary. Do not run uncontrolled forks on privileged runners.

## P1 — cleanup and evidence must be designed together

[Runner semantics](https://docs.gitlab.com/ci/yaml/#after_script): separate shell,
before artifact upload, failure generally does not change successful job status.
Use deterministic Compose project names based on job ID, idempotent cleanup and
reserved timeout. Do not rely on exports from `script`, cleanup after timeout or
cancellation on 16.11. Use disposable infrastructure for guaranteed teardown.
Keep mandatory verification inside the main command.

Add node-level cleanup and additional relative artifact paths with deterministic
union, reserved `.qg` result path, `when: always` and bounded retention. Reject
absolute/traversal paths and prevent cleanup from being treated as trusted proof.
Test JSON and Playwright report on pass, test failure and retry; absent JSON on
bootstrap failure must not be interpreted as a skip. Restrict trace retention and
access because reports may contain credentials or personal data.

**Hidden blocker:** [transport](../../packages/gitlab/src/qg_gitlab/api.py) caps
responses at 50 MiB; [admission](../../packages/gitlab/src/qg_gitlab/admission.py)
validates the entire ZIP, max 100 entries and 50 MiB expanded. Even a small HTML
report with 101 entries can invalidate a good result. `when: always` cannot fix
this. Compare two options before committing the public schema:

1. Keep current validation and bound the combined archive; demonstrate with actual
   pilot traces. A nested report archive reduces entry count, not transport size.
2. Evaluate [single-file by exact job ID](https://docs.gitlab.com/api/job_artifacts/#download-a-single-artifact-file-by-job-id),
   never latest-by-ref. Preserve provenance, redirect credential isolation, size
   limits and rejection of conflicting duplicate result paths. A single-file GET
   alone cannot prove uniqueness. If equivalent validation is unavailable, separate
   evidence from large reports or retain strict limits; do not silently weaken checks.

## P2 — dependency view in the existing MR note

Use `expected.graph.nodes` and `node.needs` from the projected trusted graph, not
MR-supplied diagram text. Keep the existing table, add dependencies and direct
validated job links there; add an optional [Mermaid](https://docs.gitlab.com/user/markdown/#mermaid)
flowchart with generated IDs and controlled status labels. Do not rely on diagram
click handlers or browser feature detection. Always show the table. Preserve
native vs effective status after approvals, skipped/canceled/missing distinctions,
bot ownership, hidden markers and `_upsert` idempotency. Budget complete blocks
before the current 900,000-character slice; drop diagram/details before markers.
Test special characters, large DAG, mobile layout, disabled rendering and retry:
same note ID, new job link/status, no stale acknowledgement or webhook loop.

## Release gates and pilot inputs

1. Parameterize the isolated lab by pinned CE/Runner pair. 16.11 exact pilot patch:
   real execution-only success/failure/retry, publisher preflight blocked. 18.3/18.4:
   negative/positive private job-token probes. Maintained target and current lab:
   full end-to-end including actual merge blocking and recovery. No production secrets.
2. Commit a reproducible fixture with root CI, ordinary tests, inert deploy and
   generated include. Run `qg generate`, `qg validate`, clean regeneration, CI Lint,
   real DinD, Playwright and browser note assertions without editing generated files.
3. Request sanitized root CI and manual overrides, exact versions/executor, stage
   ordering, runner isolation capabilities, report file count/bytes, expected MR
   concurrency, private CA/proxy and upgrade window. No credentials or raw traces.
4. Split delivery into preflight/version qualification, jobs-only integration,
   typed DinD, cleanup/evidence, MR graph, and final staging qualification. Publish
   a support matrix and rollback runbook only after recorded real-instance results.

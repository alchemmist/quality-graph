# GitLab publisher doctor

`qg doctor --provider gitlab` is a read-only, fail-closed preflight for the trusted
GitLab publisher deployment described in [GitLab](gitlab.md). Run it from a trusted
operator machine **before** creating a pipeline trigger, webhook or schedule: a check
inside the publish job is too late, because the service job has already installed and
run Python code by then. The doctor is deliberately out of band — it verifies the
deployment from outside the CI it must judge.

## Trust model

The doctor never mutates GitLab. It issues authenticated `GET` requests only, never
reads CI variable values, webhook URLs or trigger tokens, never prints the operator
token, and writes no files. Failure details are bounded and response bodies are never
echoed, so the report is safe to store in a ticket.

It trusts exactly three explicit inputs, and nothing else:

1. **The local declaration.** The command must run from a trusted checkout of the
   consumer repository whose reviewed `qg.yaml` compiles with the installed provider
   version. Every deployed file is compared against the compiler output for that
   revision.
1. **The operator token.** A short-lived personal access token with `api` scope for a
   trusted operator account, read from the environment. Never `CI_JOB_TOKEN`, never the
   long-lived publisher token.
1. **The project numbers.** `--consumer-project` and `--service-project` are given
   explicitly. Repository names resolve to numbers, and numbers are what the publisher
   authorizes, so the doctor verifies numbers directly.

Any capability the API cannot confirm is reported as `BLOCKED` or `UNKNOWN` — never as
a pass. Publication checks gate the exit code; execution-only diagnostics are reported
separately and never do.

## Running the doctor

```sh
uv tool install quality-graph-cli==X.Y.Z --with quality-graph-gitlab==X.Y.Z
cd /path/to/consumer-checkout
export QG_GITLAB_DOCTOR_TOKEN=<short-lived operator token>
qg doctor --provider gitlab \
  --consumer-project 123 \
  --service-project 456 \
  --attest-runner-isolation \
  --attest-secret-controls
```

| Flag | Meaning |
| --- | --- |
| `--root` | Trusted consumer checkout root (default: current directory) |
| `--consumer-project` | Numeric ID of the consumer project (required) |
| `--service-project` | Numeric ID of the publisher service project (required) |
| `--token-env` | Environment variable holding the operator token (default `QG_GITLAB_DOCTOR_TOKEN`) |
| `--api-url` | API origin override, otherwise the declared `api-url` |
| `--attest-runner-isolation` | Attest the dedicated protected publisher runner |
| `--attest-secret-controls` | Attest masked, protected and rotating publisher secrets |

Exit codes:

- `0` — every publication capability passed, including both attestations.
- `1` — at least one publication capability is `BLOCKED`. Fix the reported remediation
  and rerun. **Never register hooks, triggers or schedules while any check is blocked.**
- `2` — no capability is blocked, but at least one is `UNKNOWN`, typically an
  unattested operator control. Rerun with the attestation flag once the control is
  actually confirmed.

Each report line names one capability, its state and, when it fails, a concrete
remediation. The header records the server URL, effective API URL, server version,
project identities, publisher bot identity, operator identity and the declaration the
run verified against.

## What the CLI verifies

| Capability | Requirement |
| --- | --- |
| `api-origin` | Every request goes to one trusted HTTPS origin (loopback allowed for the local laboratory); the doctor ignores `QG_GITLAB_INSECURE_HTTP_HOST` |
| `server-version` | A currently maintained, fully patched release at or above 18.4, where the job-token reads the publisher acknowledgement protocol needs first exist; initial `.0` releases are rejected as not fully patched |
| `operator` | The operator token is a valid identity |
| `projects-distinct` | The service project is not the consumer itself |
| `consumer-project` / `service-project` | Both projects are readable and answer with the requested numeric ID |
| `publisher-user` | The declared `publisher-user-id` exists and is active |
| `bot-access-consumer` / `bot-access-service` | The publisher account has effective Maintainer access to both projects |
| `consumer-merge-checks` | Merging requires a successful pipeline and skipped pipelines do not count |
| `consumer-default-branch` | The project default branch is the declared `default-branch` |
| `consumer-branch-protection` | The target branch is protected; push and merge are restricted to Maintainers or above, with no direct developer access |
| `consumer-declaration-deployed` | The `qg.yaml` on the protected branch matches the trusted local declaration digest |
| `consumer-ci-deployed` | The generated CI file at `ci-path` matches the compiler output |
| `consumer-manifest-deployed` | The `.qg/gitlab.json` manifest matches the compiler output |
| `service-variables-override` | The service project's minimum pipeline variable override role is *No one allowed* |
| `service-shared-runners` | Shared runners are disabled for the service project |
| `service-branch-protection` | The publisher default branch is protected |
| `service-publisher-deployed` | The service project's `.gitlab-ci.yml` matches the generated publisher file |
| `publisher-content` | The deployed publisher disables repository checkout, uses no cache, runs only `qg-gitlab publish`, uses a pinned image, pins the exact runtime version and is serialized by `resource_group` |
| `publisher-runner-isolation` | Operator attestation of the dedicated runner (see below) |
| `publisher-secret-controls` | Operator attestation of variable masking and protection (see below) |
| `consumer-runners` | Execution-only diagnostic: at least one runner is enabled for the consumer project |

## Operator attestations

Two controls cannot be verified through the API without exposing the very secrets
they protect. The doctor therefore reports them as `UNKNOWN` until a trusted operator
attests them with an explicit flag. **Never pass the flags to make the exit code
green** — pass them only after confirming each item.

`--attest-runner-isolation` — confirm in the runner settings:

1. The publisher runner is enabled only for the service project and is locked to it.
1. It runs only on protected refs.
1. It is tagged exactly with the declared `publisher-tags`, and those tags select no
   execution or shared runner.
1. It shares no host credentials, container socket or cache with consumer runners.

Tags alone are routing, not isolation. If any item cannot be confirmed, the runner is
not isolated and publication must not be enabled.

`--attest-secret-controls` — confirm in the service project settings:

1. `QG_GITLAB_TOKEN` is masked and protected, short-lived, and has a rotation plan.
1. `QG_GITLAB_PROJECTS` is protected and lists exactly the intended consumer project
   IDs.
1. Any `QG_GITLAB_SERVER_URL` / `QG_GITLAB_API_URL` override is protected.
1. Inherited group variables, schedules and other credentials in the inheritance chain
   have been reviewed and contain no write credentials for the consumer.

## What the doctor deliberately does not do

- It never reads CI variable values, webhook URLs or trigger tokens; those checks would
  expose secrets to the operator log. They are covered by the attestations above and by
  the staging rehearsal below.
- It does not exercise the runner or the acknowledgement protocol end to end. A passing
  preflight proves configuration, not behavior; rehearse on staging before production.
- It does not enforce mergeability. Branch protection settings are read, but GitLab's
  mergeability is ultimately enforced by GitLab — verify it during the drills.
- It cannot prevent anyone from manually creating webhooks later. Monitor for drift and
  revoke the trigger token immediately on regression.
- It does not cover consumer-side execution correctness (runner support, image
  availability). `consumer-runners` is reported as an execution-only diagnostic and
  never gates publication.

## Staging rehearsal before enabling the webhook

Perform this on a private staging project with the same server version and settings.
Never register hooks on a failed preflight.

1. Run the doctor to a fully passing report (`exit 0`) on staging.
1. Open a private detached merge request. Confirm a real execution job's
   `CI_JOB_TOKEN` can read that MR, and that the configured bot's note is readable.
1. Manually run trusted reconciliation once (the publisher's manual web pipeline on the
   protected branch) and inspect the resulting status and summary note.
1. In a disposable, secret-free clone of the service project, try to pass a pipeline
   variable that would alter the publisher environment (for example a package index or
   Python path override). The trigger must fail because the minimum override role is
   *No one allowed*. Destroy the clone afterwards.
1. Fire real job, merge-request and comment events through the webhook and confirm
   each produces exactly the expected publication behavior, without variables.
1. Delete or miss events deliberately, then let the scheduled recovery pipeline
   reconcile, and confirm no double publication.
1. Only then repeat the doctor against production, and register the production webhook
   and schedule.

## Failure-mode drills

Before enabling merge enforcement, exercise each failure and confirm the outcome —
especially that mergeability in GitLab itself, not just the note, reflects the failure:

| Drill | Expected outcome |
| --- | --- |
| Remove the acknowledgement gate | MR remains unmergeable; no trusted status |
| Modify consumer CI on the target branch | Doctor blocks `consumer-ci-deployed`; publisher ignores the modified CI |
| Omit all Quality Graph jobs from an MR | MR cannot satisfy the merge check |
| Skip a pipeline | Merge stays blocked; skipped pipelines do not count as success |
| Push a competing commit while a check waits | Old results are not applied to the new SHA |
| Forge or replay a publisher note | Status is not installed; evidence mismatch is reported |
| Present stale-SHA evidence | Publisher rejects stale evidence |
| Mismatch the bot identity | Publisher refuses to act; `/user` mismatch is reported |
| Consumer MR without checks merges anyway | **Block the rollout** pending independently enforced CI or review controls — a protected policy file alone does not force MR-controlled scripts to run |

The last row is the reason to verify mergeability in GitLab, not merely in the report.

## Capacity and monitoring

The service serializes publication, scans every open MR in the allowed projects and
downloads evidence again. Waiting check jobs occupy runner slots while they poll for up
to 240 seconds, and the gate job timeout is 5 minutes.

- Measure queue wait plus scan plus API delay on a realistically loaded instance
  against the 240-second acknowledgement window, and reserve publisher runner capacity
  separately from execution capacity.
- Exercise delayed and duplicate events, 429 and 5xx responses, expired artifacts,
  concurrent retries, a missed webhook and schedule recovery.
- A schedule slower than the acknowledgement wait cannot guarantee rescue; alert on
  queue age, failed reconciliations and unacknowledged jobs, and require an explicit
  retry after a timeout rather than automatic retry storms.

## Incident response

1. Freeze merges on the affected consumer projects.
1. Disable the webhook and the scheduled publisher pipeline in the service project.
1. Revoke the affected credentials: trigger token, publisher token, operator token.
1. Restore the known-good service CI from the protected branch (it is the generated
   publisher file, so a re-run of `qg generate` plus commit also reproduces it).
1. Never convert an outstanding trusted failure to `presentation: none` or otherwise
   bypass it automatically. Diagnose, fix, rerun the doctor to a passing report, then
   re-enable.

While the deployment exists, monitor for manually created hooks (the doctor cannot
prevent them) and for drift between the protected branch and the generated files; rerun
the doctor on any report of drift and after every GitLab upgrade.

## Version qualification

The publisher acknowledgement protocol reads MR state and paginated notes with
`CI_JOB_TOKEN`; both reads first exist together in GitLab 18.4. The doctor rejects older
releases, and rejects initial `.0` releases because they are not fully patched. When
planning an instance upgrade, rehearse the upgrade, required stops and restore on
staging first, and rerun the doctor against the upgraded instance before the next
publication cycle.

## Existing consumer pipelines

Run the doctor only from a reviewed, trusted checkout. Verify the declared
`server-url` and `api-url` before supplying credentials. An explicit `--api-url`
override must use the instance hostname. In jobs-only mode the doctor verifies
one unconditional `include: [{local: .qg/gitlab-ci.yml}]` and no root `qg:` job
redefinitions at the protected revision. More complex include chains are blocked,
not resolved. This check does not replace GitLab CI Lint or a staging MR.

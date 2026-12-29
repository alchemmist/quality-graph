# GitLab

The GitLab provider is a separate Python distribution, `quality-graph-gitlab`.
Install it alongside the CLI at the same exact release version. The GitLab runtime
does not depend on the GitHub provider, GitHub Actions or GitHub credentials.

## Choose a deployment mode

- **Native execution:** GitLab CE 16.11.10 with Runner 16.11.4 is the oldest
  combination tested for this pilot. Use `presentation: none` and the
  [execution-only starter](#execution-only-starter). This is compatibility
  evidence, not a recommendation to stay on an unsupported security release.
- **Trusted MR publication:** use a maintained, fully patched GitLab release.
  The job-token protocol requires at least 18.4; this is a prerequisite, not
  certification of every release since 18.4. We exercised publication on CE
  19.3.1 with Runner 19.3.0. Run the [publisher preflight](gitlab-doctor.md)
  before enabling any trigger. On CE 16.11.10, even public projects denied
  the MR notes read, and the publisher could not enforce `no_one_allowed`.
  Upgrade rather than exposing a write token to consumer jobs.

See the [local GitLab results](https://github.com/alchemmist/quality-graph/blob/main/docs/plans/136-live-results.md) for tested scenarios
and limitations.

## Install and initialize

```sh
uv tool install quality-graph-cli==X.Y.Z --with quality-graph-gitlab==X.Y.Z
qg init --provider gitlab
```

Initialization writes a starter declaration. Before generation, set the instance URL and
the publisher account's numeric user ID in `qg.yaml`; MR publication cannot be generated
without that identity:

```yaml
version: 0
provider:
  name: gitlab
  configuration:
    default-branch: main
    server-url: https://gitlab.example.com
    runtime-version: X.Y.Z
    publisher-user-id: 42
    runner-tags: [qg-execution]
    publisher-tags: [qg-publisher]
profiles:
  default:
    container: python:3.12-slim
administration:
  roles: [maintain, admin]
nodes:
  test:
    title: Tests
    run: python -m unittest discover -s tests -v
```

Then run:

```sh
qg generate
qg generated-files
qg validate
```

### Execution-only starter

The default starter targets an instance with publisher support. On an older pin such
as GitLab CE 16.11, where the required job-token reads are unavailable,
first-run generation would otherwise block on the missing publisher identity. The
explicit opt-in avoids that dead end without changing default behavior:

```sh
qg init --provider gitlab --execution-only
```

The execution-only starter declares one merge-request flow and one push flow over a
shared operation, both with `presentation: none`, and omits `publisher-user-id`
entirely, so `qg generate` and `qg validate` succeed immediately and native pipeline
failures stay blocking. Nothing is published and no bot credential is configured; add
`publisher-user-id` and switch the flow presentation to `gitlab-mr` later to enable MR
publication. `--execution-only` is rejected for the GitHub starter.

Commit the declaration and generated files. The provider generates `.gitlab-ci.yml`,
`.qg/gitlab.json` and `.qg/gitlab-publisher.yml`. Existing commands remain in the
declaration; the generated jobs invoke the installed runtime once per check.

The image must provide Python 3.12 or later and pip. Choose an image containing
your check tools, or install them through profile setup commands. The default slim
Python image does not include every language toolchain or `make`.

For an existing hand-maintained `.gitlab-ci.yml`, configure
`ci-mode: include` under `provider.configuration`. This emits only jobs in
`.qg/gitlab-ci.yml`. Set `stage: test` (the default) or another existing stage.
The root file must itself allow MR pipelines. Preserve existing push and deploy
rules and add the following include there:

```yaml
include:
  - local: .qg/gitlab-ci.yml
```

Jobs opt out of inherited YAML defaults and global YAML variables. Configure
required environment values on the profile. Check the merged CI configuration
for name collisions and explicit deployment `needs` that bypass your checks.
`ci-path` alone only changes the destination of a standalone configuration.

### Production pilot fixture

`examples/gitlab-pilot` is a runnable consumer fixture for the GitLab
production pilot plan in `docs/plans/136-gitlab-research.md`. Its root `.gitlab-ci.yml` stays
hand-maintained, keeps its own `workflow`, stage list and global variables, and
includes the generated `.qg/gitlab-ci.yml`. The declaration uses
`ci-mode: include`, an explicit `presentation: none` on both flows, a coverage
report, a Playwright browser check on a pinned DinD service with TLS, and an inert
deploy that names every generated job in `needs`.

```sh
uv run --locked --all-packages qg generate --root examples/gitlab-pilot
uv run --locked --all-packages qg validate --root examples/gitlab-pilot
```

`make examples-check` validates it alongside the other examples.
`tests/test_gitlab_pilot.py` recomputes the merged configuration from the root
file and the include, which is what CI Lint would report for it, and asserts job
name uniqueness, stage membership, non-inheritance, the deploy ordering, the
Docker TLS variables, cleanup placement and the recorded artifact paths. It
performs no network, container, runner or browser execution.

For DinD, use a dedicated isolated runner with per-job shared client certificates
at `/certs/client`, no host Docker socket, and an execution image containing
Python, pip and Docker CLI/Compose. Profile `services` maps names to `image`,
optional DNS `alias` and optional `command` argument list. For example:

```yaml
profiles:
  integration:
    container: registry.example.com/ci/python-docker:1.0
    services:
      daemon:
        image: docker:27.5.1-dind
        alias: docker
```

The `docker` alias adds TLS client defaults on port 2376. Verify readiness inside
the main command before running Compose, and reserve the Compose teardown for
`after-script` with a project name derived from `CI_JOB_ID`; cleanup runs in a
separate shell, before artifact upload, and its exit status is never evidence.
Use disposable isolated runners for privileged services; do not run unreviewed
fork code on privileged infrastructure.

The execution image a browser profile runs in must exist in a registry the
runner can reach. `examples/gitlab-pilot` ships the recorded recipe as
`examples/gitlab-pilot/Dockerfile`: pinned `python:3.12-slim`, a Docker CLI in
the same `27.5.1` series as the daemon plus the Compose plugin, and pinned
Playwright with Chromium and its system dependencies installed at build time,
so the job command performs no runtime download. Build, tag and push it once:

```sh
docker build -t registry.example.com/ci/python-docker:1.0 examples/gitlab-pilot
docker push  registry.example.com/ci/python-docker:1.0
```

A missing or drifting image is a build artifact defect, never something the job
repairs with a runtime `pip` or browser download. To serve the image from another
registry, retag the build and change `profiles.browser.container` in qg.yaml to
the new reference; the declared daemon service and TLS contract stay untouched.

Generation refuses to overwrite unmanaged CI files. A standalone generated CI has
this shape; the complete generated file also includes publication admission jobs:

```yaml
default:
  image: python:3.12-slim
  tags: [qg-execution]
  before_script:
    - python -m pip install quality-graph-gitlab==X.Y.Z
qg:mr:test:
  rules:
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'
  script:
    - qg-gitlab execute --flow mr --node test
  artifacts:
    when: always
    paths: [.qg/results/mr/test.json]
```

## Configure trusted publication

Use a separate service project on the same GitLab instance. Its protected default
branch contains the generated `.qg/gitlab-publisher.yml` as `.gitlab-ci.yml`.
The publisher installs the pinned runtime with `GIT_STRATEGY: none`; it never runs
consumer checkout, setup commands, caches or repository scripts.

Run the [publisher doctor](gitlab-doctor.md) preflight before creating the trigger,
webhook and schedule in the steps below, and again after any GitLab upgrade or
configuration change. It performs read-only checks and fails closed so that no
trigger is ever registered on an unverified deployment.

1. Protect the consumer target branch and publisher default branch. Configure the
   consumer's merge checks to require successful pipelines and disallow success
   from skipped pipelines.
1. Create a dedicated publisher account and an `api` access token. The supported
   setup grants this account Maintainer access to the consumer and publisher
   projects. Store the token only in the service project's masked, protected
   `QG_GITLAB_TOKEN` variable.
1. Set the service project's protected `QG_GITLAB_PROJECTS` variable to a JSON array
   of allowed consumer project IDs, for example `[123]`. The runtime does not trust
   webhook payloads to expand this list.
   Disable pipeline-variable overrides in the service project by setting the
   minimum override role to **No one allowed**. This prevents a trigger-token holder
   from changing package indexes, Python paths, tokens or the allowed-project list.
   Keep configuration in protected project variables, not trigger/schedule variables.
1. Register a consumer execution runner with `qg-execution` and a separate protected
   publisher runner with `qg-publisher`. Keep execution caches and credentials
   separate. Do not expose a host container socket to check jobs.
1. Create a pipeline trigger token for the service project. In the consumer project,
   configure a webhook with job, merge-request and comment events, using
   `https://gitlab.example.com/api/v4/projects/PUBLISHER_ID/ref/main/trigger/pipeline?token=TRIGGER_TOKEN`.
   Keep the trigger token in webhook settings, not in consumer job variables.
1. Add a scheduled publisher pipeline on its protected branch for missed-event
   recovery. A manual web pipeline on the same branch also reconciles current state.

Pipeline events are intentionally not used to trigger publisher pipelines: GitLab
documents a loop-prevention restriction for that path. Jobs and notes can generate
several events, so publisher writes are serialized and unchanged state produces no
new summary or status. [GitLab trigger documentation](https://docs.gitlab.com/ci/triggers/).

Publisher processing does not re-execute the checks. Each new check job, including
a retry, first waits for its own publisher acknowledgement. The acknowledgement is
written only after the trusted external status is installed. This prevents an old
successful status from authorizing a newly retried job before its results are read.

GitLab's built-in `CI_JOB_TOKEN` remains available to execution jobs with GitLab's
normal restrictions. The Quality Graph write token is never available there. Do
not store other unprotected write credentials in the consumer project.

## Results, retries and commands

Native GitLab job state and admitted result evidence are both required. A result
binds server, execution project, target project/MR, SHA, pipeline, exact job ID,
graph digest, flow and operation. GitHub run attempts are not used.

Missing, malformed, mismatched or conflicting evidence cannot establish success.
A current job cannot reuse an older retried job's artifact. Findings are approvable
only after admission; approvals do not suppress command failures. No approval, including
explicit whole-node ignore, can skip a command, protocol or infrastructure failure. Native cancellation is published as `canceled`.
Bounded evidence handling for large report artifacts is described in
[GitLab evidence admission](gitlab-evidence.md).

Use new MR comments for commands:

```text
/qg status
/qg help
/qg ignore <finding-or-node>[,<target>...]
/qg remove-ignore <finding-or-node>[,<target>...]
/qg ignore-file <path>[,<path>...]
/qg remove-ignore-file <path>[,<path>...]
```

`maintain`, `admin` and `write` map to GitLab Maintainer, Owner and Developer access,
respectively. The starter allows Maintainer/Owner. Commands are authorized using
current target-project membership and the protected target declaration. Bot-owned
immutable records retain accepted decisions; repeated delivery is idempotent.
Editing a checkbox, hidden marker or another user's comment is not authorization.

The managed summary shows execution and effective results separately. Unrelated
notes and labels are preserved. Labels are managed only when explicitly declared
by the trusted graph.

## Cleanup and report artifacts

A node can declare cleanup commands and additional report artifact paths:

```yaml
nodes:
  test:
    run: make test
    after-script:
      - docker compose -p qg-$CI_JOB_ID down
    artifacts:
      paths:
        - playwright-report
        - reports/junit.xml
```

Cleanup maps to GitLab `after_script` and runs in a separate shell after the command,
before artifact upload. A failing cleanup command does not change the job result, so
keep mandatory verification in the command itself. Keep cleanup idempotent and derive
disposable resources from `$CI_JOB_ID` so parallel jobs cannot release each other's
resources. Reserve time for cleanup and upload with `RUNNER_SCRIPT_TIMEOUT` and
`RUNNER_AFTER_SCRIPT_TIMEOUT` below the overall job timeout. Do not rely on cleanup
for canceled, timed-out or unstarted jobs. Use disposable runners.

`artifacts.paths` entries are literal repository-relative paths appended after the
reserved result JSON, so reviewers can open report evidence directly from the managed
pipeline. The job keeps `artifacts.when: always` with a 7-day retention so failed
checks still upload their reports. Paths must be unique, relative and glob-free;
absolute, traversal and `.qg` paths are rejected. Both declarations are part of the
graph digest. Drain active pipelines before upgrading both publisher and execution
runtimes; regenerate the manifest and rerun old pipelines on digest mismatches.
The digest does not authenticate report contents. Remove secrets and personal data
from traces and restrict artifact access in GitLab.

## Pipelines and supported differences

- MR checks target the configured protected default branch. Ordinary push checks
  run on branches, including branches with open MRs. MR and push projections are
  independent: declaring both runs both, so push-only checks cannot disappear. Explicit push flows
  can restrict their branch membership.
- Explicit MR flows use `presentation: gitlab-mr`; `none` opts out of publication.
- A legitimate explicit result skip remains a skip. Missing evidence is not a skip,
  and a skipped blocking job without a result cannot silently turn the graph green.
- Approvals update the effective status without re-running all checks.
- The MR note includes a status table, a size-limited Mermaid dependency diagram,
  a text dependency listing, findings and job links. Use new `/qg` comments for approvals.
- GitHub `uses`, GitHub runner labels, deployment permission escape hatches,
  custom flow concurrency lanes, merged-results pipelines and merge trains are not
  translated implicitly. Unsupported settings fail validation or execution.
- The execution image must support the Python runtime. Arbitrary GitLab YAML
  fragments and service escape hatches are not part of this first interface.

For fork contributions, a Maintainer starts the MR pipeline in the **target project**
after reviewing the fork's CI changes. That pipeline executes fork code without the
publisher token and is evaluated against target-project governance. A fork-only
pipeline cannot assume the publisher has write access to the fork. Do not grant a
target-project write token to fork jobs to work around this restriction.

## Self-managed GitLab

Configure `server-url` with the canonical instance URL. `api-url` can override the
API endpoint, including a relative installation prefix or a separate API hostname.
The publisher also accepts protected `QG_GITLAB_SERVER_URL` and
`QG_GITLAB_API_URL` overrides; otherwise it uses its GitLab CI environment.

Project IDs are used for authority checks. HTTP helpers also support URL-encoded
paths such as `group/team/project`. HTTPS is required for API endpoints outside loopback. An isolated private HTTP laboratory
can explicitly set `QG_GITLAB_INSECURE_HTTP_HOST` to its exact API hostname in both
execution and protected publisher environments. This exception sends credentials without
TLS and must not be used for public instances. TLS verification remains enabled. Use the
standard CA configuration for private certificate authorities.

Artifact redirects are followed without forwarding GitLab credentials or cookies.
HTTP redirects from an HTTPS API, unsafe archive entries and oversized responses
are rejected. Configure self-managed webhook networking according to the instance's
policy; the local lab explicitly permits callbacks inside its private network.

The real laboratory pins GitLab CE 19.3.1 and Runner 19.3.0. The implementation uses
Free-tier APIs; cloud execution is not part of the local validation evidence.

## Migrate from GitHub

Keep repository commands, graph dependencies and report adapters. Install the
GitLab provider alongside the CLI, change the provider declaration, replace GitHub
setup actions with shell commands, select the execution image and runner tags, and
use `gitlab-mr` presentation for explicit MR flows.

Configure and validate the publisher before enabling merge enforcement. Generate
and commit the GitLab outputs, verify a real MR, then retire the old GitHub workflows
as an explicit repository migration. The GitLab provider does not delete unrelated
GitHub CI automatically. Existing GitHub Result v0 remains supported; GitLab emits
Result v1 and accepts native results with matching GitLab provenance.

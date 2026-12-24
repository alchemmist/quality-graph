# GitLab test laboratory

There are two independent integration layers.

`make t-medium` runs stateful fake GitHub and GitLab HTTP scenarios first in process
and then through container endpoints. The same state and route implementations back
both adapters. Set `QG_FAKE_GITLAB_PORT` to override the GitLab fake's default port
18081\. Tests interact through the production transport, `reset()` and `snapshot()`.

The real laboratory executes actual GitLab jobs, webhooks and package installations:

```sh
make gitlab-up
make gitlab-seed
make t-gitlab-e2e
make gitlab-status
make gitlab-logs
make gitlab-down
```

The laboratory is parameterized by release pair. `pin` renders one pair into the
ignored state directory, so qualified versions can be probed one after another without
rewriting the checked-in definition:

```sh
uv run --locked --all-packages python scripts/gitlab_lab.py matrix
uv run --locked --all-packages python scripts/gitlab_lab.py pin --version 18.4
uv run --locked --all-packages python scripts/gitlab_lab.py pin
make gitlab-up
make gitlab-seed
uv run --locked --all-packages python scripts/gitlab_lab.py probe
make t-gitlab-e2e
make gitlab-status
make gitlab-logs
make gitlab-down
```

`pin` records which pair is active, and `seed`, `probe`, `status` and `down` address that
same rendered definition, so state from one minor can never be mistaken for another. The
pair that the checked-in template carries keeps the documented port; any other pair gets a
port derived from its minor series, so a second laboratory version cannot silently collide
with a running one. Pass `--port` to choose one explicitly.

The slow suite is explicitly selected from `e2e/gitlab_scenarios.py`; ordinary
unit/HTTP tests do not silently depend on a running GitLab server. A missing or
broken lab fails the explicit slow suite rather than skipping it.

## Container engine

The macOS development setup uses an isolated Colima Docker profile:

```sh
colima start qg-gitlab --cpu 6 --memory 12 --disk 60 \
  --runtime docker --vm-type vz --activate=false --ssh-config=false \
  --mount "$(pwd):w"
```

The profile does not replace the existing Podman machine or default Docker context.
Set `QG_GITLAB_DOCKER_CONTEXT` to use another Docker context. The lab requires the
`docker-compose` executable. For HTTP fake tests on this profile, use:

```sh
make t-medium COMPOSE='docker-compose --context colima-qg-gitlab'
```

The Compose definition pins official multi-architecture GitLab CE 19.3.1 and Runner
19.3.0 image digests. HTTP and SSH ports are bound to host loopback. The host API is
available at `http://127.0.0.1:8929`; containers use `http://gitlab:8929` through the
private lab network. Its jobs explicitly set `QG_GITLAB_INSECURE_HTTP_HOST=gitlab`;
other non-loopback HTTP API hosts remain rejected.

## Version matrix and image digests

`scripts/gitlab_versions.py` records the release pairs the publisher is qualified
against, the profiles that consume each pair, and the private-project `CI_JOB_TOKEN`
reads each pair documents:

| CE | Runner | Job-token reads | Qualification |
| --- | --- | --- | --- |
| 16.11.10 | 16.11.4 | none documented | execution, probe-negative |
| 18.3.0 | 18.3.0 | none documented | execution, probe-negative |
| 18.4.0 | 18.4.0 | merge request, notes | execution, probe-positive |
| 19.3.1 | 19.3.0 | merge request, notes | execution, probe-positive |
| 19.4.0 | 19.4.0 | merge request, notes | execution, probe-positive, end-to-end |

Only the pair already carried by the checked-in definition has recorded digests. Every
other pair needs a digest from the operator, because pinning to a tag inherited from
another release, or to a value nobody observed, would reproduce nothing:

```sh
uv run --locked --all-packages python scripts/gitlab_lab.py pin --version 18.4 \
  --digest gitlab/gitlab-ce=<sha256:observed> \
  --digest gitlab/gitlab-runner=<sha256:observed>
```

An unrecorded pair fails closed and names the repository it still needs. Rendering also
rejects a definition that carries a mutable tag or a build, so a rendered definition
cannot quietly become unreproducible.

## Pilot runner setup

`scripts/gitlab_pilot_runner.py` prepares the isolated real Docker runner for the pilot
pair, CE 16.11.10 with Runner 16.11.4, on the same dedicated Colima context
`colima-qg-gitlab`. The pilot instance answers as `http://gitlab:8929` inside the
private lab network, and its host loopback port is derived from the series, so a pilot
laboratory cannot collide with a running qualified laboratory. The pilot pair records
no image digest, so pinning it fails closed until the operator resolves both digests:

```sh
uv run --locked --all-packages python scripts/gitlab_pilot_runner.py pin \
  --digest gitlab/gitlab-ce=<sha256:observed> \
  --digest gitlab/gitlab-runner=<sha256:observed>
make gitlab-pilot-up
```

Two isolation rules distinguish the pilot from the qualified laboratory:

- **No Docker socket in jobs.** The pilot template removes the
  `/var/run/docker.sock` mount the qualified laboratory carries. Job containers are
  created through one TLS-only Docker-in-Docker service that lives on the private lab
  network, publishes no host port and requires client-certificate authentication.
  Because a 16.11 Runner is out of security support, no job can reach the Colima host
  daemon through it.
- **DinD TLS for the private trusted fixture only.** The service daemon exists for the
  browser check of the private trusted fixture (`examples/gitlab-pilot`); the runner that
  uses it is registered for the pilot project alone, and its generated client
  certificates are shared read-only with the runner services.

The rendered runner configuration (make `gitlab-pilot-config`, with the registration
token captured into pilot state) reaches only
`tcp://pilot-dind:2376` with TLS and never a socket. `gitlab-pilot-verify` re-checks a
rendered definition offline: no host socket reference, a privileged TLS-only DinD
service, no published daemon port and immutable laboratory image digests.

`gitlab-pilot-wheels` builds a wheelhouse from the current working tree, not from a
published release, so pilot evidence describes the code under review. Each package
wheel resolves to exactly one build, Linux dependency wheels are downloaded for the lab
architecture, and jobs install offline from the wheelhouse with `PIP_NO_INDEX=true`.

All pilot state (rendered definition, pin, wheelhouse, runner configuration and token)
lives under the ignored `tests/gitlab/.state/pilot/` directory with private permissions.

## Private-project job-token probe

The acknowledgement gate reads the merge request that must carry the current
`head_pipeline`, and the notes that must carry the publisher markers. On a private
project both are performed with `CI_JOB_TOKEN`, so both are probed against a private
project: anonymous reads of a public project prove nothing about the permissions of a
private one.

`seed` creates two private probe namespaces, one for a release that documents a denial
and one for a release that documents an allowance, and `probe` addresses whichever
matches the pinned release unless `--target` says otherwise. Each probe classifies to:

- `PASS` — the read behaved as that release documents.
- `BLOCKED` — a read the publisher depends on was refused, so publication stays off.
- `UNKNOWN` — the read could not be observed, or behaved contrary to the documentation.

A private read that succeeds on a release documented as denying it is `UNKNOWN`, not
`PASS`: an undocumented allowance is a finding to investigate, not a qualification. A
separate sentinel probe requires that a pipeline variable the publisher depends on stays
unreadable, and the recorded publisher identity must match the configured publisher user
before publication is reported as allowed.

A job token only exists inside a running pipeline, and the marker bodies a probe expects
are only written by a real publisher run. Nothing in this repository yet captures a job
token into `tests/gitlab/.state/probe-token`, or records the pipeline, job and declaration
digest a publisher run used into `projects.json`. Record them from an observed publisher
run, with private permissions, before expecting a positive verdict: until then a read that
succeeds classifies `UNKNOWN` rather than `PASS`, while an explicit denial still classifies
against the release documentation, so the negative control and the fail-closed default
both stay usable.

Probes use a dedicated client that sends `CI_JOB_TOKEN` and nothing else, so the
administrator bootstrap token cannot quietly grant a permission the job token lacks, and
a pass reflects the credential production jobs actually hold. Reports are written per
version as `tests/gitlab/.state/probe-<version>.json` and record status codes and payload
presence only, never a token or a response body.

## Bootstrap and package installation

`gitlab-seed` creates nested consumer/publisher projects, a publisher account, a
Reporter account, separate execution/protected runners, protected publication
variables and job/MR/comment webhooks. Only bootstrap uses the administrator token.
Publisher jobs use the dedicated scoped account.

The 16.11 execution-only pilot is seeded without any of that publication scaffolding:
no publisher account or token, no protected runner, no publication variable, no webhook
and no instance-wide webhook setting. Its runner registers through the legacy
registration-token endpoint because that CE predates the current runner-creation API,
so the publisher preflight is expected to report BLOCKED on that pin.

`gitlab-wheels` builds and checks distributions, prepares Linux dependency wheels
and serves the candidate wheelhouse inside the private network. Real jobs use
`PIP_NO_INDEX=true`; they cannot accidentally load an older same-version core from
PyPI or import source files from the development checkout.

Credentials and mutable state are stored under the ignored `tests/gitlab/.state/`
directory with private permissions. They are excluded from Docker build contexts.
The ordinary `down` target preserves persistent GitLab data for debugging.

The laboratory contains disposable data only. Tests update their own consumer
declaration and close previous lab MRs before starting a new scenario. They do not
run against an external GitLab account or production project.

After a package release, repeat the consumer scenario using the exact PyPI versions
instead of the candidate wheelhouse. A successful candidate test does not claim
that the distribution has already been published.

# GitHub release trains

Use a release train (v0.2.24+) when verification and deployment take longer than the interval
between merges. Keep selective PR checks immediate. Instead of starting production checks on
each push, verify one snapshot of the protected default branch at a time.

Suppose production is at **P**. A tick admits **P → A**. While A is being checked, B and C
merge. A later tick sees a busy lane, even if verification has finished and the publisher is
still deploying A. Once production confirms A and D and E have merged, the next candidate is
**A → E**. A tick after E is deployed does no project setup if the branch has not changed.

This is not a debounce or a deployment service. QG generates the workflows and checks evidence.
You provide an authenticated state resolver, persistent lock, deployment service and recovery
process. If you only need a status for each push, use [push visibility](flows.md#push-visibility-on-github).
A [scheduled PR publisher](configuration.md#choosing-a-github-pr-publisher) does not start verification.

## Configure the flow

Replace `acme/demo` with the canonical repository. The following complete declaration checks
Git history and packages a source archive. Replace those operations with your own checks and
immutable bundle. Use a release pin supporting trains.

```yaml
version: 0
provider:
  name: github
  configuration:
    runtime:
      action: alchemmist/quality-graph@QG_RELEASE_SHA
    release-train:
      repository: acme/demo
      schedule: '7,22,37,52 * * * *'
      workflow-dispatch: true
      artifact: source
profiles:
  default:
    runner: ubuntu-latest
    setup:
      - uses: actions/checkout@v7
        with: {persist-credentials: 'false'}
operations:
  verify:
    run: git fsck --no-dangling
  accept:
    run: git diff --check "$QG_BASE_SHA" "$QG_HEAD_SHA"
  package:
    steps:
      - run: git archive -o source.tar "$QG_HEAD_SHA"
      - uses: actions/upload-artifact@v7
        with:
          name: ${{ env.QG_ARTIFACT }}
          path: source.tar
          if-no-files-found: error
dags:
  quality:
    verify: {}
flows:
  review:
    trigger: pull-request
    presentation: github-pr
    dag: quality
  release:
    trigger: release-train
    dag: quality
    selection: full
    nodes:
      accept: {after-required: true}
      package: {needs: [accept]}
```

- Pair `trigger: release-train` with `provider.configuration.release-train`. Supply `repository`,
  `artifact` (a name prefix), and at least one of `schedule` or `workflow-dispatch: true`.
  The schedule accepts one UTC minute list repeated hourly, at least five minutes apart including
  across the hour. GitHub may delay or drop ticks. An obsolete event fails preflight rather than
  checking out a different tip. There is no replay of missed ticks.
- Omit the old push flow if the train replaces it. Use graph dependencies, no `concurrency` lane,
  no PR presentation and no remaining decisions. Reserve `qg-admit` and `qg-verified` as job IDs.
  [Full selection](configuration.md#flow-selection) removes change routing, not differential analysis.
- Run `qg generate` and `qg validate`. Commit the generated `quality-graph-train.yml` workflow,
  manifest and other generated changes alongside the declaration. Protect these files with review.

## Protect admission

Restrict the `qg-admission` GitHub environment to the protected default branch, excluding tags.
Set its `QG_RESOLVER` variable to an HTTPS endpoint and `QG_LEASE_TOKEN` secret to an
admission-only bearer token. Do not expose it to project jobs. Restrict self-hosted runner groups
to the trusted workflow and ref. For a profile shared with PRs, replace push-only routing with
an explicit hosted fallback, for example:

```yaml
runner: ${{ (github.event_name == 'schedule' || github.event_name == 'workflow_dispatch') && vars.TRAIN_RUNNERS == 'enabled' && 'trusted-build' || 'ubuntu-latest' }}
```

The hosted preflight checks repository, fork status, protected default ref, trigger, attempt and
workflow SHA. It verifies the current branch tip before requesting admission. There is no caller
supplied SHA. Disable the workflow to pause admissions; disable the runner variable to fall back
to hosted jobs. Neither replaces the lock.

## Implement the resolver

Seed one persistent lane per repository and production target with an independently confirmed
deployed SHA. Bootstrap the first deployment separately. Never infer deployment from a tag,
a successful build or the latest push. See the [SQLite transaction and state machine](https://github.com/alchemmist/quality-graph/blob/main/examples/train/lease.py)
and [handler responsibilities](https://github.com/alchemmist/quality-graph/tree/main/examples/train).

1. Authenticate the POST and verify the live run, actor, protected branch and deployment state.
   The request contains string fields `repository`, `flow`, `trigger`, `base_ref`, `head_sha`,
   `graph_digest`, `run_id` and `attempt`. Reject replay or contradictory evidence.
1. Read and update the lease **in one transaction** across ticks and dispatches. Commit before
   returning HTTP 200 with `request` (the exact echoed object), `base_sha` (40 lowercase hex
   characters) and `reason`. Missing or unavailable state must be an error, not `unchanged`.
1. Return `admitted` only after reserving the lane for that run. `busy`, `unchanged`,
   `quality-failed` and `retry-exhausted` skip project jobs. Inspect the summary and
   `qg-admission-1` artifact. A green no-op must never authorize publication.

QG verifies that the admitted head is ahead of the deployed base. Investigate unknown history,
rollback or force-push rather than resetting the baseline. Direct `actions/checkout` steps get
full history and the event SHA; omit `ref` and `repository` overrides. Replace `github.event.before`
with `QG_BASE_SHA`. Use `QG_HEAD_SHA` for the other end of coverage, mutation and performance
comparisons. Include both SHAs in range-sensitive cache keys and reports.

## Publish and recover

Upload the bundle as `QG_ARTIFACT` (`<prefix>-<run_id>-<attempt>`). Only after admitted jobs,
acceptance and packaging succeed does `qg-verified` look up the exact unexpired artifact and
emit `qg-candidate-1`. The receipt binds the request and base SHA to the artifact name, ID and
digest. It is not proof of deployment.

Use the separate [workflow_run publisher example](https://github.com/alchemmist/quality-graph/blob/main/examples/train/publisher.yml).
Adapt its repository, flow, prefix and protected `production` environment. Validate the source
workflow, event, successful attempt, candidate manifest, receipt and downloaded archive digest.
Compare the receipt against the **current lease and deployment**, not today's branch tip.
Claim the exact bundle before side effects. Keep production credentials outside verification.

- **Quality failure or unknown cause:** block automatic retries of that head. Use a fresh,
  authorized dispatch to recheck, not **Re-run jobs**. Only attempt 1 is eligible.
- **Infrastructure failure:** the example coordinator permits two automatic retries. Reconcile
  terminal failures and cancellations independently. After six hours the example allows recovery
  only with confirmation that verification ended without a candidate. Time alone never unlocks it.
- **Deployment interrupted:** retain the lease and retry the same verified bytes idempotently.
  If artifacts expire, recover a digest-matching copy or fence the old publisher and reconcile
  production before authorizing a rebuild. Advance the baseline only on independent confirmation.
  A release notes failure after confirmation does not undo deployment.

## Waive an in-progress test (opt-in)

Available since **v0.2.28**. For an existing train, follow the
[upgrade checklist](migration.md#upgrade-a-github-release-train-to-v0228) first.

By default there is no comment listener or cancellation watchdog. To enable them, configure a
real issue in the same repository and list individual **test** nodes under
`provider.configuration.release-train`:

```yaml
waivers:
  issue: 42
  tests: [flaky-tests]
```

Only root operations also used for PR verification are eligible. Use the same ID for node and
operation, a lowercase `test` or `tests` suffix separated by `-` or `_`, one Bash `run`,
`exit-code`, read-only permissions and `ubuntu-latest` without a container. Do not mix tests
with deployment safety, artifact integrity or packaging in one script. The compiler rejects
release-only operations, dependent gates, reserved safety names and multi-step jobs; it cannot
infer the purpose of arbitrary shell code. Keep the protected configuration under review.

While **Run waivable test** is running, a current repository admin can post one new, unedited
comment on issue #42 (substitute the actual run ID):

```text
/release skip flaky-tests --run 52831682983 --attempt 1 --reason "Investigating excessive repetition time"
```

Use a nonblank reason of at most 300 characters without double quotes or line breaks. Commands
predating the running step, reruns and duplicate authorizations do not count. The first valid
command for that node wins. No comment text is evaluated as shell or workflow code.

- `qg-watchdog` runs separately without checkout. Failed or unexpectedly skipped project jobs
  trigger cancellation. It needs Actions
  write to cancel on failure and Issues write to post an authorization digest. Budget one
  additional hosted runner while the train runs. The test job reads the signal and checks the
  original command and permission again before terminating the Bash process group (TERM, then
  KILL). Do not daemonize tests or detach them into separate sessions.
- For one active train, polling targets 600 REST requests per repository per hour: 300 for
  the watchdog and 300 shared equally among allowlisted tests. Each request (including extra
  pages and retries) adds 12 seconds to the next watchdog delay or 12 seconds times the
  allowlist size to the next supervisor delay. Allow headroom for bursts, verification and
  other workflows; this is not a global rate limiter. Reads retry twice after 30 and 60 seconds.
  If reads keep failing, the supervisor stops accepting waivers and waits for the real test
  result. Controller or verification failures still block release. The supervisor uses its own
  credential for API calls; the test keeps its original `GH_TOKEN`, if any.
- A test that has already exited keeps its outcome. An acknowledged interruption skips the
  ordinary pass/fail collector and lets dependent jobs continue in the **same run**. Another
  job's failure still blocks the release.
- `qg-verified` checks the controller output, acknowledgement, original issue comment and
  current admin rights before uploading. Deleted or changed evidence, permission loss and API
  errors block publication. **Waived by admin** appears in the verification summary and in
  `candidate.json` under `waivers` with actor, reason, timestamp, permalink and run identity.
  Preserve that evidence through publication and deployment retries; it is not a test pass.

### Check the outcome

A bot reply means the watchdog authorized a request. It does **not** prove that the test
stopped or that the release was verified. Check the `qg-verified` summary. To inspect the
receipt from a successful run, use a fresh directory and substitute your run ID:

```bash
gh run download 52831682983 --name qg-candidate-1 --dir receipt
jq '{run_id, head_sha, waivers: (.waivers // [])}' receipt/candidate.json
```

- **No reply:** check the configured issue, exact node ID, run ID and current admin access.
  Allow time for polling. If you posted before the test started, post a new command while
  the test is running instead of editing the old one.
- **No waiver in a verified receipt:** the test may have finished before it could be stopped.
  Inspect its ordinary result. Do not treat an issue comment as release evidence.
- **Verification failed:** keep publication blocked. Inspect the watchdog and verification
  logs, reconcile the lease and use a fresh authorized dispatch if needed. Re-running jobs
  does not carry an authorization into a second attempt.

## Reuse a passing check

**Unreleased, GitHub only.** By default every admitted train executes every check.
To opt in, add a `reuse` mapping to the release flow, keyed by node ID:

```yaml
reuse:
  syntax:
    inputs: [smoke.sh]
    environment: hosted-bash-v1
    max-age: 7d
```

In the [example](https://github.com/alchemmist/quality-graph/blob/main/examples/train/reuse.yaml), `syntax` runs `bash -n smoke.sh`.
If that command passes on A but packaging fails, B may reuse the pass even if
other files changed. A second check can independently reuse a pass from another
failed train. Reverting a file restores its earlier snapshot; intervening commits
do not matter. This does **not** make either check optional. Prerequisites still
have to succeed, and acceptance and packaging still run against the current head.

### Decide whether a check is safe

Declare **everything the command reads**, including scripts, shared config and
lockfiles. Use repository-relative tracked file names or `directory/**` for a
subtree. Treat this as a reviewed assertion, not dependency discovery. QG cannot
prove what shell code reads or whether it has side effects. Never opt in checks
that need history, base/head identity, time, network state, secrets, outputs from
other jobs or mutable tools. Do not reuse artifact producers, deployment, live
smoke tests or acceptance. A hit restores no files or reports.

Use a blocking single command on `ubuntu-latest` with only SHA-pinned checkout
and credentials persistence disabled. The environment label is your version of
the execution assumptions, not proof of an immutable runner. QG also compares
hosted image version, OS and architecture. If identical image metadata cannot
establish equivalence for your tools, leave reuse off. Bump `environment` when
assumptions change. Graph changes can invalidate even unrelated checks.

### Verify a retry

After admission a separate read-only job inspects Actions history and Git trees.
It does not use resolver credentials or run project code. Protect the default
branch and generated workflow, review changes to the declaration and pins, and
trust GitHub's run, job and runner metadata. Do not rely on an artifact name,
cache entry or green workflow. A completed check can survive later cancellation
of its workflow; a cancelled check or failed post step cannot supply a pass.
A reused job is not another execution and cannot extend the original expiry.

Inspect the job summary for the original run, job, head and age. To investigate
an unexpected hit, dispatch with `force-fresh` enabled. This bypasses lookup,
not admission, the lane lock or retry limits. Remove `reuse` and regenerate to
disable the optimization. A miss runs the command normally; a hard planner job
failure blocks the train rather than bypassing a dependency. The publisher must
still validate the new candidate and its current-run bundle.

### Limits and cost

Use at most 16 checks, 24 input patterns per check and `max-age` from `1d` to
`30d`. Enable `workflow-dispatch` for manual recovery. Do not combine waiver
supervision and reuse in one train. Empty matches, symlinks, submodules, LFS
pointers and checkout transformations are not reusable. The snapshot includes
raw tracked paths, modes, object types and IDs, not the whole commit ID.

The planner reads up to 31 workflow runs including the current run, newest first.
It stops before fetching a twelfth distinct revision (including the current one)
or after inspecting 20 matching attempts (up to 100 jobs each, 4 MiB per response).
Non-admitted ticks also consume this budget. `max-age` limits evidence age;
it does not guarantee that the search reaches that far back.
It fetches each distinct revision once into a temporary bare repository and
requires identical workflow content. Large repositories (over 100,000 tree
entries), missing history, metadata gaps and API errors can force execution.
The newest matching original execution wins; a later failure or overlapping
results block an older pass. Trust protected branch governance throughout the
lookback period and keep Actions history intact. No uploaded manifest is trusted.

In the two-failed-train A/B/C test, the mock Actions service received three
requests (one run list and two job lists). The compiled retry adds one planner
job, retains both check allocations and skips both checkout/command pairs on
hits. For scale, five local trials cloning this repository from disk at depth
one and running the example syntax check took a median 225 ms including temp
directory creation and cleanup; the command with that harness alone took 19 ms.
These are local proxies, not hosted savings. The tiny example is for teaching:
runner startup, Git fetches and history lookup can easily cost more. Compare
hosted step timings against a forced retry before enabling this for a real check.

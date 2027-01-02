# Configuration reference

The human-edited source of truth is `qg.yaml`. The provisional machine-readable
schema is [`schemas/graph-v0.schema.json`](https://github.com/alchemmist/quality-graph/blob/main/schemas/graph-v0.schema.json).

## Top-level fields

- `version`: currently `0`.
- `provider.name`: installed provider name; legacy declarations default to `github`.
- `provider.configuration`: opaque provider-owned configuration. The GitHub provider supports an
  explicit `default-branch` contract, an optional `merge.required` synchronization contract, and
  requires `runtime.action` as
  `owner/repository@<40-character-commit>` inside this object. An optional
  `runtime.publisher-action` independently rolls the trusted publisher forward. Set the optional
  `runtime.upload-artifact-action` to an immutable `owner/repository@<40-character-commit>` ref when
  repository policy prohibits mutable action tags.
- `execution`: optional dependency policies keyed by provider-recognized execution event.
- `profiles`: reusable execution environments; `default` is required.
- `nodes`: ordered graph operations keyed by stable node ID.
- `operations`: reusable commands or actions for explicit flows.
- `dags`: named sets of placements and dependencies shared across flows.
- `flows`: event-specific plans. Use `operations` and `flows` instead of top-level
  `nodes` and `execution` when sharing a DAG.
- `labels`: optional aggregate label management.
- `administration.roles`: `admin`, `maintain`, or `write`; default is `admin`.

Unknown fields fail closed.

## Native GitHub checks

**Unreleased.** A blocking, single-command check without a report path and with
standard error severity runs directly in Actions. The command keeps its original
stdout, stderr and exit status. There is no QG collector, result upload, enforcement
step or generated Job Summary for that command. Click its name in the
[dashboard](flows.md#reading-the-pr-dashboard) to open the job. The publisher
reads job metadata, not logs. GitHub's masking and log retention still apply.

Node approval adds the pre-command gate, not a result upload. Multi-step checks,
advisory checks, custom severity policies, explicit report files and waiver-enabled
trains retain collection. User-defined uploads are unchanged. This execution mode
is unrelated to the [native JSON adapter](adapters.md#native-json).

Set `provider.configuration.runtime.native-checks: false` to retain portable results
for ordinary checks when another tool consumes `quality-result-*` artifacts.
Explicit release [reuse](release-trains.md#reuse-a-passing-check) requires direct
execution and takes precedence for those nodes. Before upgrading an existing
publisher, follow the [migration steps](migration.md#native-github-checks).

## GitHub runtime pins

`runtime.action` runs collection and approval gates inside pull-request jobs and remains part of graph provenance.
`runtime.publisher-action` executes only in the trusted default-branch publisher without checking
out pull-request code. It does not change execution provenance, which permits a reviewed publisher
upgrade to land without invalidating artifacts produced by the existing execution runtime. Both
actions must use the same `owner/repository`; only their immutable commit pins may differ.

The compiler uses `actions/upload-artifact@v7` by default for compatibility. Repositories that
require every action to be immutable can pin the compiler-owned upload step explicitly:

```yaml
provider:
  name: github
  configuration:
    runtime:
      action: alchemmist/quality-graph@0123456789abcdef0123456789abcdef01234567
      upload-artifact-action: actions/upload-artifact@043fb46d1a93c77aae656e7c1c64a875d1fc6a0a
```

Changing `runtime.upload-artifact-action` changes the graph digest and regenerates both execution
workflows. The publisher workflow does not execute the upload action.

## Flow selection

`flows.<id>.selection` controls routing, not what a command measures. Omitting it keeps
existing behavior. Explicit `selection` requires v0.2.21 or later.

- `selective` (default): evaluate decisions and follow their selected ports at runtime.
- `full`: require `dag` and graph dependencies. Compile out `changed` decisions and
  require all selected producers at joins. This applies to shared and flow-local nodes.
  A `branch` or `event` decision is an error, not an unconditional pass.

Use `overrides` to map a shared check ID to a different operation. Use `nodes` for
flow-local additions such as an `after-required` gate. Neither changes the shared DAG.
See the [complete two-flow example](flows.md#one-dag-for-selective-review-and-full-verification)
and [migration checklist](migration.md#replace-duplicate-pr-and-main-dags).

## Choosing a GitHub PR publisher

`provider.configuration.runtime.publication` controls **when the PR dashboard is refreshed**.
It does not run checks, change push verification or admit a release candidate. Choose one mode:

- `workflow-run` (default): watch individual PR runs. Choose this for frequent progress updates.
- `scheduled`: reconcile open PRs every five minutes or on manual dispatch. Choose this to
  limit scan frequency if waiting for the next tick is acceptable.
- `hybrid` (v0.2.24+): also reconcile on PR workflow completion. Choose this for prompt final
  results with a periodic fallback, without a dedicated watcher for every running PR.

For example, add `publication: hybrid` beside `action` in the existing runtime mapping:

```yaml
provider:
  name: github
  configuration:
    runtime:
      action: alchemmist/quality-graph@QG_RELEASE_SHA
      publication: hybrid
```

If `publisher-action` is set separately, update that pin too. Changing the Action alone cannot
add triggers to a committed workflow. See [hybrid reconciliation](#hybrid-github-publication-opt-in)
for queue behavior and [scheduled reconciliation](#scheduled-github-publication-opt-in) for
manual recovery. For periodic **execution** instead, see [release trains](release-trains.md).

## GitHub command queue

All publication modes serialize commands per pull request. GitHub Actions `queue: max` allows up to
100 waiting jobs instead of replacing the previous pending command. Comments without `/qg` skip
this job. The publisher still parses the complete comment and checks permissions. Regenerate
and merge the publisher into the default branch to enable the queue. Updating only the action
revision does not change concurrency.

## GitHub reruns

GitHub emits `workflow_run.requested` only for the first attempt. The default publisher watches
`in_progress` instead on full and failed-job reruns. It waits for the workflow to complete before
publishing final results because GitHub can list completed jobs from earlier attempts while new
jobs are still starting. Upgrade the CLI and GitHub provider to a revision with rerun support
before regenerating: the installed provider supplies the workflow template. Pin
`runtime.publisher-action` to that revision and keep `runtime.action` unchanged. Run `qg generate`
and `qg validate`, then merge the declaration and publisher workflow into the default branch.

## GitHub dashboard link

The publisher adds a `Quality Graph` link to the dashboard comment
at the start of the PR description, or immediately under PR-Agent's `### **User description**`
heading when present. It uses the PR's own web URL, including on GitHub Enterprise.
The hidden `<!-- quality-graph:dashboard-link -->` marker lets the publisher refresh a
recreated comment's link in place without moving neighboring links such as PR-Beta.

The publisher rechecks the description before editing and skips conflicting edits. GitHub
cannot make this read and write atomic. A later publication can restore a removed link.
An edit failure does not invalidate the dashboard or its check.

## Hybrid GitHub publication (opt-in)

Set `provider.configuration.runtime.publication: hybrid` and pin `runtime.publisher-action`
to a revision supporting hybrid reconciliation. Run `qg generate` and `qg validate` with
that revision and merge the declaration and generated publisher into the default branch.

Each completed `Quality Graph` pull request workflow wakes the same reconciler as the
five-minute schedule and manual dispatch below. The publish job shares one repository-wide
concurrency group: one running job and at most one pending job, replaced by newer arrivals.
This bounds pending jobs, not the number of workflow runs GitHub creates.

A completion is only a wake-up signal. Even a stale event can start a scan: the job checks
**all** open PRs targeting the default branch, not the triggering SHA. This lets one scan
cover several completions without losing another PR's update. Only verified current attempts
are eligible for publication. For repositories with many open PRs, monitor API usage or use
`scheduled` to limit scan frequency.

## Scheduled GitHub publication (opt-in)

To replace `workflow_run`, set `provider.configuration.runtime.publication: scheduled`, and
pin `runtime.publisher-action` to a revision that implements `reconcile`. Use the compiler
from that revision to run `qg generate` and `qg validate`. Leave `runtime.action` and the
required `Quality Graph` check in place. Review and merge the declaration and generated
publisher together: the schedule is **not active until it is on the default branch**.
The setting changes only the publisher, not read-only execution workflows or artifact digests.
Omitting it (or selecting `workflow-run`) retains the existing publisher.

GitHub schedules a tick every five minutes; ticks can be delayed, dropped or disabled by
GitHub. There is no immediate workflow event notification in this mode. A tick samples
open PRs targeting the repository default branch, posts progress for active executions, and
publishes completed results using the same artifact admission and base governance as the event
publisher. It neither dispatches work from the PR nor accepts caller-supplied run IDs.

If a scheduled tick is delayed, an operator with Actions access can select **Run workflow**
for **Quality Graph Publisher** on the default branch:

```sh
gh workflow run quality-graph-publish.yml --ref main
```

There are no PR, run, ref override, or artifact inputs. The job and runtime reject other branch refs and use the same reconciliation
and concurrency group as a tick. Dispatch requires the updated workflow and runtime on the
default branch (replace `main` with its name). It is an operator recovery path, not evidence
the schedule itself ran. Do not dispatch a workflow revision from a feature branch.

A PR-specific API or validation error leaves the tick failed but does not prevent later PRs
from being sampled. A recognized rate limit stops the sweep rather than issuing more requests.
An unclassified 403 is not proof of a missing grant: check the failing target and the job's
effective token permissions; do not paste response bodies, authorization headers, or artifact URLs.

The reconciler requires the latest run of `quality-graph.yml` for the exact PR head to have
one unambiguous GitHub PR association, including matching head and base revisions. Later pushes to the
base are allowed for fork runs if branch activity proves the original base revision.
An unverifiable association
(including some fork runs), a different PR sharing that head, or an incomplete run listing
will not produce a new aggregate. GitHub limits a filtered workflow-run search to 1,000 results;
if more runs share the exact head SHA, the reconciler cannot prove the listing is complete.
Use a fresh PR head rather than bypassing the check. Repeated ticks skip
already completed attempts; rerunning creates a new attempt to verify. For protection against
merging a **previously** checked head after the base moves, require branches to be up to date:
GitHub checks attach to a head SHA, not a head/base pair.

## Default branch

`provider.configuration.default-branch` selects the `pull_request` base and the legacy `push`
branch. Explicit push flows use their own `branches` list instead. Values follow Git branch-name constraints and may contain path segments,
for example `main`, `trunk`, or `release/stable`.

`qg init --default-branch <name>` writes the value explicitly without querying GitHub. Existing
declarations that omit it retain the graph-v0 `main` behavior; add the field and regenerate to make
the contract visible and to support a non-`main` repository. Omitted legacy values also preserve
their existing manifest and graph digest, so migration does not invalidate in-flight artifacts.

## Merge requirements

Set `provider.configuration.merge.required` to `true` to make the stable synthetic
`Quality Graph` check a merge requirement. Set it to `false`, or remove the `merge` object, to
remove only that Quality Graph-owned requirement during the next manual synchronization. Node
`policy.blocking` continues to determine which nodes contribute to the aggregate check.

Configuration alone does not mutate GitHub. Run `qg github required-checks sync` explicitly after
changing it. See [required-check synchronization](required-checks.md) for API behavior and token
permissions.

## Profiles

A profile supports one parent through `extends`. Parent setup runs before child setup;
environment, permissions, and services merge with child values taking precedence.

Supported fields are `runner`, `setup`, `env`, read-only `permissions`,
`timeout-minutes`, `container`, and `services`. Setup steps use exactly one of `run` or
`uses`, plus optional `name`, `with`, `env`, `working-directory`, and `shell`.

Execution permissions accept only `none` and `read`. Pull-request jobs cannot request
write access through the declaration.

## Nodes

Node keys are stable IDs matching `[a-z][a-z0-9-]{0,62}`. A node supports:

- `title`, `profile`, ordered `needs` dependencies, and optional `events` selection;
- exactly one `run` command or pinned `uses` action;
- node-level `env` and `timeout-minutes`;
- one result adapter in `results`;
- `policy` for blocking severities and approval scopes;
- optional failure `label` object, string, or `false`;
- optional `after-script` cleanup commands and additional `artifacts.paths` report
  paths, currently translated by the GitLab provider (see
  [GitLab cleanup and report artifacts](gitlab.md#cleanup-and-report-artifacts)).

Validation rejects cycles, self-dependencies, unknown references, duplicate YAML keys,
unsafe paths, mutable runtime refs, and conflicting adapters.

## Event projections

For legacy `nodes` and `execution`, GitHub recognizes `pull-request` and `push`.
The [release-train trigger](release-trains.md) requires explicit flows. A node with no `events` field belongs to
both event projections. Set `events: [pull-request]` for checks that inspect only changed code and
must not run after merge.

`execution.<event>.dependencies` controls scheduling independently from event selection. `graph`
preserves declared `needs`; `none` removes scheduling dependencies so the selected nodes start in
parallel:

```yaml
execution:
  pull-request:
    dependencies: graph
  push:
    dependencies: none
```

Omitting `execution` preserves the declared graph for both events. A `graph` projection must be
closed over dependencies: every dependency of a selected node must also select that event. Each
GitHub event projection must contain at least one node.

Quality Graph generates separate pull-request and push workflows. Trusted dashboard publication
continues to observe only the pull-request workflow.

## Policies and labels

`policy.blocking` controls aggregate failure. `blocking-severities` defaults to `error`.
Finding approvals default on; file and node approvals are explicit opt-ins.

Global label management is off by default. Enabling it requires an aggregate `failing`
label. Label objects support `name`, six-digit `color`, `description`, and `create`.
`enabled: false` performs no label API reads or writes.

For release flows only, see [snapshot check reuse](release-trains.md#reuse-a-passing-check) (unreleased).

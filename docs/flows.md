# Operations and explicit flows

The explicit operations and flows contract requires v0.2.0 or later.

An operation owns an executable contract: command or action, execution profile, environment
variables, timeout, result adapter and local blocking/approval policy. A flow owns when that
contract runs, its node membership, dependencies and presentation. An unused operation is valid.

<!-- docs-smoke: declaration -->

```yaml
version: 0
provider:
  name: github
  configuration:
    default-branch: main
    runtime:
      action: alchemmist/quality-graph@QG_RELEASE_SHA
profiles:
  default:
    setup:
      - uses: actions/checkout@v7
        with:
          persist-credentials: "false"
operations:
  format:
    run: make fmt-check
    diff-only: true
  lint:
    run: make lint
  test:
    run: make test
flows:
  review:
    trigger: pull-request
    presentation: github-pr
    nodes:
      format: {}
      lint:
        needs: [format]
      test:
        needs: [lint]
  main:
    trigger:
      push:
        branches: [main]
    nodes:
      lint: {}
      test: {}
```

Use the matching [released toolchain](installation.md) with the runtime pinned above.

## Validation and scheduling

Identifiers use lowercase letters, digits and hyphens, start with a letter, and have at most 63
characters. Operations and flows have independent namespaces. Each placement has a flow-local
node ID and references an operation through `operation`, defaulting to its node ID. An ordinary placement
accepts `operation`, `needs`, `join` and, for local extensions, `after-required`. It cannot override a
command or execution profile. Aliases use the operation title followed by their local ID in
parentheses so repeated operations remain distinguishable in the PR dashboard.

Every flow validates its complete declared DAG, including when `dependencies: none` removes
scheduling edges. Unknown operations, missing dependencies, self-dependencies, duplicate
dependencies, duplicate IDs and cycles are errors. Dependencies cannot refer to another flow.
Operations cannot declare `needs` or `events`. A `diff-only: true` operation may only appear in a
pull-request flow; membership never silently filters out a misplaced check.

Without a shared DAG, `dependencies` defaults to `graph` for PR flows and `none` for push flows. The main
flow runs exactly its explicitly selected checks, concurrently by default. Authors should include
every applicable post-merge check and leave diff-only checks in the PR flow. `dependencies: graph`
can opt a push flow into a DAG. Parallel execution still respects the provider's capacity limits.

GitHub supports at most one flow per trigger: `pull-request`, `push` and
[release-train](release-trains.md). Flow IDs are arbitrary. Omit a trigger to disable it;
a train does not implicitly create a push workflow. Push branches
are explicit literal branch names, not wildcard patterns. The PR trigger targets the configured
default branch. Explicit PR workflows do not include the legacy manual-dispatch trigger.

An operation may define `steps` instead of a single `run` or `uses`; mixing the forms is rejected.
Every step has the same command/action fields as a profile setup step. An operation's optional
`permissions` replace its profile permissions. GitHub only allows `read` and `none`.

An optional literal `concurrency` lane serializes executions without cancelling an in-progress
run. Without it, PR/main retain the per-workflow/per-ref cancellation policy. Provider concurrency
does not promise FIFO delivery or retain every queued execution.

## Conditional branches on GitHub Actions

Available since **v0.2.20**. Upgrade the CLI, GitHub provider and pinned runtime together.

A decision is a flow-local node, not an operation. It evaluates one condition and selects
one named output. Both paths exist in the generated workflow, but GitHub skips jobs on
the other path. Use `dependencies: graph` (explicitly required for push flows). GitLab
does not support conditional flows.

For example, replace the `review` flow above with this one to run tests after linting
when source files change, and after formatting otherwise:

```yaml
review:
  trigger: pull-request
  dependencies: graph
  presentation: github-pr
  nodes:
    source-changed:
      type: decision
      condition:
        changed: ["src/**"]
    lint:
      needs: [source-changed.true]
    format:
      needs: [source-changed.false]
    test:
      needs: [lint, format]
      join: active
```

Use `condition: {branch: main}` to test a branch name (the source branch on a pull
request), or `condition: {event: pull_request}` to test the GitHub event. A decision can
itself have `needs`, including a port of another decision, for nested branches.

By default all incoming dependencies must be active. A skipped path therefore stays
inactive through subsequent jobs. Use `join: active` at the point where mutually
exclusive paths converge: at least one incoming path must be active. A join does not
ignore failures. A failed decision is an error, **not** a `false` result. In particular,
do not use a contributor-controlled branch name to authorize privileged work.

### Nested decisions and the Quality Gate

For a second decision inside the source branch, replace `review` under `flows` with
this example. It reuses the operations declared at the top of this page.

<!-- docs-smoke: nested -->

```yaml
review:
  trigger: pull-request
  dependencies: graph
  presentation: github-pr
  nodes:
    source:
      type: decision
      condition: {changed: ["src/**", "lib/**"]}
    tests:
      type: decision
      needs: [source.true]
      condition: {changed: ["tests/**"]}
    lint:
      needs: [tests.false]
    format:
      needs: [source.false]
    test:
      needs: [tests.true, lint, format]
      join: active
```

- **Only docs or tests changed:** `source.false` selects `format`, then `test` runs.
  The nested decision is inactive, so neither of its ports is selected.
- **Source changed without tests:** `tests.false` selects `lint`, then `test` runs.
- **Source and tests changed:** `tests.true` leads directly to `test`.

`changed` matches any listed repository-relative Git glob. Pull requests compare the
merge base with the PR head. Pushes compare the previous and new commits; a new
branch compares against an empty tree. Deletions count as changes. Renames match both
old and new paths.

For two or more `changed` decisions, the PR workflow uses one read-only planner job.
It fetches the revisions and computes the merge base once, without checking out PR code.
Each predicate uses a local Git diff with `:(top,glob)` pathspecs. The planner can match
paths for an inactive decision: that does **not** select either port. Checks still wait
for their original prerequisites. The manifest retains the logical DAG.
For example, the shared DAG below has seven PR checks and four path decisions: the
workflow declares eight jobs instead of eleven. Full push selection needs no planner.

Run `qg generate` and `qg validate`, then commit the declaration and generated
workflows together. The same PR comment shows only selected checks, including pending
ones. While decisions are unresolved, it shows “Determining checks…” and omits
uncertain branches. The publisher reads decision steps from each run, not the last
commit diff. Workflow-run mode refreshes on the next poll; scheduled mode takes one
snapshot per tick and can miss the live phase of short runs. A changed base needs a
matching workflow run. See the aggregate check summary for routing diagnostics.
An inactive check needs no result artifact. An unexpected skip on the selected path
is not a pass. If `lint` fails, `test` is blocked and the gate stays failed; the
inactive `format` path cannot rescue it.

## Reading the PR dashboard

In the unreleased GitHub provider, the check name links directly to the job for
that execution. If its URL is not available, the link opens the workflow run.
There is no separate Summary or Logs column. For a failed
[native check](configuration.md#native-github-checks), open the failed command
itself to see its output, not a later enforcement step.

As of v0.2.24 the rows and approval controls follow the current run's selected path. For example,
if a web-only change selects `web-test` but not `api-test`, the dashboard shows `web-test`
even while it waits for a runner. It does not show `api-test` as passed or skipped. The native
Actions view still shows the generated jobs, including the planner and inactive branches.

- **Determining checks…**: routing is incomplete. Already selected checks can appear while
  the publisher waits for another decision. Do not infer the final scope from this snapshot.
- **No checks selected.**: routing resolved without selecting a check. This differs from a
  missing result for a job that should have run.
- **Blocked by upstream failure**: inspect the failed prerequisite before rerunning a dependent.
- **Could not determine all checks. See the workflow run.**: inspect the completed planner or
  decision steps and the aggregate summary. Do not approve a missing check as a workaround.

The publisher uses the run's revision and attempt, not a new diff against a moving branch.
After a base change, obtain a matching run; refreshing publication does not re-execute the DAG.
[Publication mode](configuration.md#choosing-a-github-pr-publisher) affects how quickly the
comment catches up, not which checks are required.

## Presentation and result identity

`presentation` is an adapter selector: `none` (default), or `github-pr`. These are scalar
selectors in this first interface, not independently configurable feature flags. `github-pr` is
valid only for a PR trigger and enables the existing dashboard, check summary, annotations,
labels and reversible approval controls.

PR publication is gated both when generating workflows and when the runtime reads the trusted
base-branch declaration. Main jobs have no PR publisher invocation or approval controls.
Main jobs retain raw result artifacts, job summaries, command output and GitHub job conclusions.
They do not emit the PR adapter's annotations. `merge.required: true` requires PR presentation.

Explicit results add paired `provenance.flowId` and `provenance.operationId`; top-level `nodeId`
identifies the placement. The publisher checks all three against trusted flow membership, in
addition to repository, PR, head SHA, run, attempt and declaration digest. An explicit flow cannot
accept an artifact with missing or foreign flow/operation identity. Producer-supplied controls
remain untrusted; the runtime derives controls from policy and strips them for non-PR adapters.

Generated jobs expose `QG_FLOW_ID`, `QG_OPERATION_ID`, `QG_NODE_ID`, `QG_NODE_TITLE` and
`QG_GRAPH_DIGEST` for native producers. Pass the identities to `qg result emit --flow-id ... --operation-id ...`, alongside the existing workflow provenance arguments. Native adapters require
an exact identity/provenance match. Structured adapters use trusted collection context.

## Migrating graph-v0

Legacy `nodes`, node `events` and `execution.<event>.dependencies` remain supported. Their
generated workflow bytes, paths and digest calculation are unchanged by this refactor. Legacy
results can omit flow/operation provenance. There is no removal date in this change.

To migrate:

1. Keep `version: 0`, provider settings and profiles.
1. Move executable node definitions into `operations`, removing their `needs` and `events`.
1. Declare explicit PR/main memberships under `flows`. Copy the PR dependencies into its
   placements; main defaults to parallel. Mark diff-only contracts and keep them PR-only.
1. Set `presentation: github-pr` on the PR flow to retain the interactive product behavior.
1. Update native producers and pin a compatible Action runtime, then run `qg generate` and
   `qg validate`. Commit the declaration, generated files and `.prettierignore` together.

Mixing explicit `operations`/`flows` with legacy `nodes`/`execution` is rejected. Empty operation
catalogues or flow maps are rejected. Explicit declarations use manifest version 1 with separate
`operations` and `flows`, and a new digest. Legacy declarations retain manifest version 0.

For compatibility with pinned publishers, the GitHub version 1 manifest keeps empty `inputs`
and per-node `checkpoint` objects, and records `execution: github-actions`. These are output
fields, not declaration options. The manifest is not a replacement for `qg.yaml`.

PR/main workflow paths remain `quality-graph.yml` and `quality-graph-push.yml`. When a flow or PR
presentation is removed, generation removes its retired compiler-marked workflow; validation
reports a retired file until generation runs. Unmanaged retired files are preserved and cause an
error, requiring the author to resolve the conflict. Generated files should be committed before
migration so removed workflows remain recoverable from version control.

At the Python interface, `Graph.operations` and `Graph.flows` retain the declaration, while
`Graph.for_flow(id)` resolves operation references to nodes for policy evaluation. Compile the
original declaration; compiling a resolved flow is rejected to preserve trigger identity.

## Push visibility on GitHub

For push flows, `qg generate` also writes `quality-graph-push-check.yml`. Commit this workflow
on the default branch. Its short-lived publisher reads the push run through the Actions API and
writes `Quality Graph (push)` on the pushed SHA, linking to the run. It does not check out code,
wait for production capacity or replace native job checks. Use the original push workflow for
release handoff, not the publisher.

Publication is asynchronous: the check appears after GitHub delivers `workflow_run` and starts
the publisher. Reruns normally become visible at `in_progress` because GitHub does not send
`requested` again. An hourly repair job revisits pushes updated within four hours (among runs
created in the last 31 days, subject to GitHub's search limits) to recover missed completions.

The publisher runs on a hosted runner with `actions: read` and `checks: write`. It rereads
GitHub's run metadata, verifies the workflow path, push event and source repository, then
maps waiting states to `queued`. The check progresses to `in_progress` and finally reports the
run conclusion. A newer attempt can update the same check; late events cannot move the same
attempt backwards. Repair updates existing checks but does not backfill missing completed checks.

If the check is absent, confirm that both `quality-graph-push.yml` and
`quality-graph-push-check.yml` were committed, then inspect **Quality Graph Push Publisher**
for permission errors. This check is not the [required PR aggregate](required-checks.md).
For deployment from a pinned, periodically admitted snapshot, use [release trains](release-trains.md).

## Updating a repository's own declaration

The trusted publisher normally validates artifacts against the base-branch declaration. When
only the declaration digest changes, a publisher containing this migration support can also read
the immutable PR-head declaration and compare its effective PR contract with the base. Acceptance
preserves existing nodes in relative order, including their commands, adapters, dependencies, effective profiles, labels,
administrator roles, provider settings outside `runtime`, runtime repository and artifact-upload repository. Pin revisions and unrelated flows
may change. Results must then match the actual head declaration digest and flow/operation IDs;
the publisher never rewrites results to claim the base digest.

New checks and certain additive changed-path selectors are allowed; see
[graph evolution](security.md#graph-evolution) for the limits. Other changes to existing
checks or governance fail closed. Activate the updated
publisher on the default branch before migrating a repository that runs an older publisher.
Updating only `publisher-action` and its generated workflow is compatible with existing result
digests, so this activation can be reviewed and merged before the configuration migration.

<a id="fixed-shards-unreleased"></a>

## Fixed shards

Declare a literal `items` list on an operation to share its contract. Choose placements
explicitly so each flow can select and depend on individual shards:

```yaml
operations:
  chart:
    items: [api, web, worker, cron]
    run: ./ci/check-chart "charts/$QG_ITEM" "reports/$QG_ITEM.xml"
    results: {junit: "reports/{item}.xml"}
flows:
  review:
    trigger: pull-request
    presentation: github-pr
    nodes: {chart-api: {}, chart-web: {}, chart-worker: {}, chart-cron: {}}
```

Each of the 1–64 items must be a distinct literal identifier. Expansion follows list order;
`chart` itself is not an operation. The combined IDs must also be valid and unique. The
compiler sets `QG_ITEM` as operation environment data; neither the family nor its execution
steps may override it. Command text is never rewritten. An explicit family title gains an
item suffix, for example `Check chart (api)`.
Only report paths substitute `{item}`, which is required when specifying a report file.
`qg generate` emits the same manifest and jobs as the equivalent explicit operations;
review and commit those files as usual. No runtime matrix or discovery step is involved.

## Reuse PR checks before a main release (v0.2.19+)

Define placements once in `dags`. Each event runs fresh jobs against its own checkout. Replace
`QG_RELEASE_SHA` with the full commit SHA of the installed release.

```yaml
version: 0
provider:
  name: github
  configuration:
    runtime:
      action: alchemmist/quality-graph@QG_RELEASE_SHA
profiles:
  default:
    setup:
      - uses: actions/checkout@v7
        with:
          fetch-depth: "0"
          persist-credentials: "false"
operations:
  lint: {run: make lint}
  test: {run: make test}
  audit: {run: make audit, policy: {blocking: false}}
  coverage-diff:
    diff-only: true
    env: {BASE_SHA: "${{ github.event.pull_request.base.sha }}"}
    run: make coverage-diff
  coverage-full:
    env: {BASE_SHA: "${{ github.event.before }}"}
    run: make coverage-full
  accept: {run: make release-acceptance}
  image: {run: make image}
  publish: {run: make publish}
  promote: {run: make promote}
dags:
  quality:
    lint: {}
    test: {needs: [lint]}
    coverage: {operation: coverage-diff, needs: [test]}
    audit: {}
flows:
  review:
    trigger: pull-request
    presentation: github-pr
    dag: quality
  main:
    trigger: {push: {branches: [main]}}
    dag: quality
    overrides: {coverage: coverage-full}
    nodes:
      accept: {after-required: true}
      image: {needs: [accept]}
      publish: {needs: [image]}
      promote: {needs: [publish]}
```

`overrides` maps shared node IDs to replacement operations without changing edges. A shared DAG
always uses `dependencies: graph`. Local `nodes` extend it and must use distinct IDs.
`after-required: true` adds every shared placement whose effective operation has
`policy.blocking: true` (the default) to the local job's `needs`, alongside any explicit needs.
At least one blocking check is required. Here `accept` needs `lint`, `test` and `coverage`.
Adding an independent blocking check adds it to the gate automatically.

GitHub's default job success condition prevents release if any required job fails, is cancelled
or is skipped. `audit` runs but does not gate release. An optional job explicitly listed as a
prerequisite still gates its dependents. The push workflow runs each placement once, without
reading PR artifacts. Each job has a fresh workspace: arrange storage and credentials for the
image in your release commands.

## One DAG for selective review and full verification

Available since **v0.2.21**. Move the review placements,
including decisions, into `dags.quality`. Point both flows at it. Move main-only jobs into
`main.nodes` and implementation differences into `main.overrides`. Compare the generated
manifest with the old main plan before deleting the duplicate DAG.

This smoke example uses shell commands so it needs no project-specific test runner. Save it
as `qg.yaml` and run `qg generate` with the matching CLI and GitHub provider.

<!-- docs-smoke: full-selection -->

```yaml
version: 0
runtime: {action: 'alchemmist/quality-graph@QG_RELEASE_SHA'}
profiles: {default: {}}
operations:
  suite: {run: echo validate}
  browser: {run: echo browser}
  build: {run: echo build}
  unit: {run: echo unit}
  integration: {run: echo integration}
  diff: {run: echo diff, diff-only: true}
  baseline: {run: echo baseline, env: {BASE: '${{ github.event.before }}'}}
  audit: {run: echo audit, policy: {blocking: false}}
  accept: {run: echo accepted}
  image: {run: echo image}
dags:
  quality:
    suite: {}
    ui: {type: decision, condition: {changed: ['web/**']}, needs: [suite]}
    browser: {needs: [ui.true]}
    bundle:
      type: decision
      condition: {changed: ['web/**', 'build/**']}
      needs: [browser, ui.false]
      join: active
    build: {needs: [bundle.true]}
    backend: {type: decision, condition: {changed: ['server/**']}, needs: [suite]}
    tests: {type: decision, condition: {changed: ['server/src/**']}, needs: [backend.true]}
    unit: {needs: [tests.true]}
    integration: {needs: [tests.true]}
    coverage: {operation: diff, needs: [unit, integration]}
    audit: {}
flows:
  review: {trigger: pull-request, presentation: github-pr, dag: quality, selection: selective}
  main:
    trigger: {push: {branches: [main]}}
    dag: quality
    selection: full
    overrides: {coverage: baseline}
    nodes:
      accept: {after-required: true}
      image: {needs: [accept]}
```

- `selective` (also the default) keeps the declared routes. A build-only change reaches
  `bundle` through `ui.false`. A failed browser job cannot take that bypass.
- `full` requires a shared DAG and applies to the whole flow, including local extensions.
  Every `changed` selector takes its true route. Follow each incoming edge backwards through
  selectors until you hit checks: those are the job's prerequisites. Keep each once, in
  `needs` order. A selector with no prerequisites contributes none. Active joins now require
  **all** selected producers. No change detection jobs run on main.
- A `.false` edge is a bypass only at `join: active` with another path from that selector's
  true port. Here `build` needs `browser`, not just `suite`. Separate artifact producers
  on opposite ports are rejected: use one logical node and an operation override instead.
  `branch` and `event` decisions are rejected, not treated as authorization.
- `after-required` includes the shared blocking checks after overrides, not `audit` or
  decisions. Explicit local prerequisites still apply. Use the gate on the full flow:
  a selective job skipped by routing is not a successful GitHub prerequisite.

Inspect the concrete plans with
`jq '.flows | map_values([.nodes[] | {id, operation, needs}])' .quality-graph/manifest.json`
(or select `.flows.main.nodes` directly). For generated execution workflows run
`actionlint -shellcheck= .github/workflows/quality-graph{,-push}.yml`. Older actionlint
versions may not understand the separate publisher's `queue` key; see `make lint`.

**Full selection does not mean full analysis.** Commands and `BASE` are not rewritten.
For example, have `unit` and `integration` upload separate coverage files with pinned
artifact actions in their `steps`. Both coverage implementations download those two
artifacts from the current run, combine once, then either compare against the PR base
(`diff`) or upload the combined file as the main baseline (`baseline`). Do not rerun tests
or import PR results on push. A `diff-only` operation still requires a replacement on push.
Keep privileged publishing in a separate trusted workflow, bound to the successful main
run and exact SHA. Selection does not confer trust or change concurrency.

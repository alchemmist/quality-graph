# Migrating an existing repository

## Native GitHub checks

**Unreleased.** Upgrade the trusted publisher before removing result uploads.
An older publisher expects an artifact from every executed check.

1. With the existing CLI and provider, update only `runtime.publisher-action`
   to the compatible immutable release commit. Regenerate and merge that change first.
1. Upgrade the CLI and provider together. Update `runtime.action` and regenerate
   with `qg generate`. Review the generated diff, run `qg validate` and commit it.
   Regenerate open PRs too: the new publisher verifies the exact generated workflow
   and will reject stale execution files. Do not retry an old SHA to migrate it.
1. On a test PR, confirm an ordinary failure links to its command log. Check that
   explicit report consumers still receive their artifacts. To preserve automatic
   uploads for ordinary checks, [disable native checks](configuration.md#native-github-checks)
   and regenerate using the new compiler.

## Upgrade a GitHub release train to v0.2.28

Existing trains keep their current behavior. If you do not need admin waivers, leave
`waivers` out of the configuration. There is no new permission or runner requirement for
those trains.

To enable [in-progress test waivers](release-trains.md#waive-an-in-progress-test-opt-in):

1. [Upgrade the CLI and GitHub provider together](installation.md#repository-pinned-installation)
   and update your existing `runtime.action` pin to `alchemmist/quality-graph@QG_RELEASE_SHA`.
1. Check that the publisher accepts and preserves the optional `waivers` array in
   `candidate.json`. Never convert a waived result into a passing test in reports.
1. Configure one eligible test and an issue in the same repository. Run `qg generate` and
   `qg validate`. Review the generated permissions and the new `qg-watchdog` job before merging.
1. Try a fresh dispatch in a non-production lane. Check that the candidate SHA and run ID
   stay the same after a waiver and that the receipt links to the original command.

To disable future waivers, remove the `waivers` block, regenerate and commit. Changing the
configuration does not modify a workflow run already in progress.

## Upgrade GitHub workflows from v0.2.23

1. Upgrade `quality-graph-cli` and `quality-graph-github` together. Pin `runtime.action` and
   any separate `runtime.publisher-action` to the release commit, not a moving tag.
1. Keep the existing PR trigger. The [selected-check dashboard](flows.md#reading-the-pr-dashboard)
   needs no new operation. Optionally select [hybrid publication](configuration.md#choosing-a-github-pr-publisher).
1. Choose whether to keep checking each push or [move production verification to a train](release-trains.md).
   Keeping push adds a [trusted status publisher](flows.md#push-visibility-on-github). Do not point
   release automation at this status workflow. A train requires external state before enabling it.
1. Run `qg generate` and `qg validate`. Review and commit `qg.yaml`, the generated workflows,
   manifest, managed `.prettierignore` changes and any retired workflow deletions together.
   Check the default branch after merge: publisher triggers do not activate from a PR branch.

## Rename the source specification

Quality Graph accepts `qg.yaml` as its only source specification filename. Repositories using
the former filename must migrate explicitly:

```console
git mv quality-graph.yml qg.yaml
qg generate
qg validate
```

Commands reject the former filename instead of treating it as a fallback. If both files exist,
remove `quality-graph.yml` before running Quality Graph again.

For version-specific upgrade instructions and breaking changes, see the
[GitHub release notes](https://github.com/alchemmist/quality-graph/releases). Keep package
versions, immutable Action pins, and generated workflows on a compatible release set.

Migrate orchestration before deleting working checks. Existing commands remain the behavioral
baseline; Quality Graph initially calls the same Make targets and report producers.

## 1. Inventory the current pipeline

For every existing job, record:

- its command and setup requirements;
- dependencies on other jobs;
- required runner, container, services, and environment variables;
- report files such as SARIF or JUnit XML;
- permissions, secrets, artifacts, labels, and required-check status.

Separate portable quality checks from repository-specific deployment or credential-bearing jobs.
Quality Graph pull-request execution is secretless by default; do not move privileged deployment
steps into the graph.

## 2. Install without changing required checks

```bash
uv add --dev \
  quality-graph-cli==QG_RELEASE_VERSION \
  quality-graph-github==QG_RELEASE_VERSION
```

Add `quality-graph-python==QG_RELEASE_VERSION` when reusing its optional Python gates. Keep the old workflows
enabled during migration.

## 3. Map jobs to graph nodes

Use one node per independently useful GitHub job. Preserve parallel branches and encode only real
dependencies in `needs`.

Use `events: [pull-request]` for diff-only checks. To reuse the remaining checks on the default
branch without their pull-request scheduling chain, configure `execution.push.dependencies: none`.

```yaml
nodes:
  lint:
    run: make lint
    results:
      sarif: reports/lint.sarif

  unit:
    needs: [lint]
    run: make t-fast
    results:
      junit: reports/unit.xml

  integration:
    needs: [lint]
    run: make t-medium
    results:
      junit: reports/integration.xml
```

Do not copy arbitrary workflow YAML into the declaration. Put repeated runner/setup behavior in a
profile and leave deployment, release, and credential-bearing workflows outside the graph.

## 4. Bootstrap generated files

```bash
uv run qg init \
  --default-branch trunk \
  --runtime-action alchemmist/quality-graph@QG_RELEASE_SHA
uv run qg generate
uv run qg validate
```

If a declaration was prepared manually, skip `init` and run `generate` directly.
Replace `trunk` with the repository's actual default branch. Quality Graph does not query GitHub
for this value.

Generation also adds a compiler-owned block to `.prettierignore`. Commit that change, then run the
repository formatter from its root. Existing ignore rules remain untouched. Repositories that
maintain other formatter exclusions can obtain the exact current paths with:

```bash
uv run qg generated-files
```

The bootstrap pull request may show an incomplete or failing aggregate dashboard because the
trusted publisher evaluates topology from the base branch. Review the generated workflows and
individual execution jobs, merge the bootstrap, then open a probe pull request from the updated
default branch.

## 5. Compare old and new results

Keep both systems active for at least one representative pull request. Compare:

- commands and exit codes;
- job dependencies and parallelism;
- findings, annotations, summaries, and report counts;
- fork behavior and permissions;
- required checks and branch protection.

Investigate differences before changing required-check policy. A green replacement is not proof
of parity if a command, report adapter, or changed-file base was silently omitted.

## 6. Switch governance

After the probe is green:

1. make the aggregate `Quality Graph` check required;
1. remove superseded old required checks;
1. delete only workflows and scripts whose behavior is now represented elsewhere;
1. retain repository-specific commands called by graph nodes;
1. run `uv run qg validate` after the cleanup.

Generated workflows are outputs, not customization points. Change `qg.yaml`, regenerate,
and commit source and outputs together.

## Monori-shaped repositories

A repository with a mature internal graph should migrate node-by-node rather than importing its
orchestrator implementation. Reuse proven Make targets, report producers, quality policies, and
Python gates. Replace internal dashboard, artifact, authorization, and workflow mechanics with the
public provider instead of running two lifecycle implementations permanently.

## Moving releases out of Quality Graph in 0.2.18

This update is incompatible with release declarations. Before upgrading, convert any generated
`.github/workflows/release.yml` into a native workflow. Keep its publishing jobs, dependencies,
permissions, environments and trigger. Remove the generated header, QG collection, result upload
and enforcement steps, and QG metadata. Ensure failed build commands still fail their jobs.
If you no longer publish, delete the workflow yourself: QG no longer manages or retires it.

Remove tag, manual and branch release flows, publishing operations and privileged profiles from
`qg.yaml`. Keep PR and branch checks. Upgrade the packages and runtime together, then run
`qg generate` and `qg validate`. Review the workflow diff before pushing any tags.

## Replace duplicate PR and main DAGs

If `review` and `main` already run the same checks, keep the review topology, including
its decisions. First upgrade the compiler, provider and runtime to a compatible release
with `selection` support. The v0.2.20 toolchain does not support this migration.

1. Save the previous manifest for comparison. Move `flows.review.nodes` to `dags.quality`
   without renaming checks. Keep deployment and publication outside the verification DAG.
1. Reference `dag: quality` from both flows. Keep `review` selective. Set `selection: full`
   on `main` and remove any `dependencies: none` setting.
1. Compare implementations by logical ID. For example, set `overrides: {coverage: baseline}`
   on main rather than declaring a second coverage node. Keep the two test producers in
   the shared DAG. Move main-only jobs such as `accept` and `image` into `flows.main.nodes`.
1. Set `after-required: true` on `accept` and `needs: [accept]` on `image`. Keep explicit
   dependencies for any extra local prerequisites. Remove the now-unused main DAG.
1. Generate and inspect both plans before merging:

```bash
qg generate
qg validate
jq '.flows | map_values([.nodes[] | {id, operation, needs}])' .quality-graph/manifest.json
```

For the [complete example](flows.md#one-dag-for-selective-review-and-full-verification),
expect the following checks on review, excluding decision jobs:

| Changed files | Review checks |
| --- | --- |
| `docs/intro.md` | `suite`, `audit` |
| `build/config` | `suite`, `audit`, `build` |
| `web/app.js` | `suite`, `audit`, `browser`, `build` |
| `server/src/api.py` | `suite`, `audit`, `unit`, `integration`, `coverage` |
| Both web and server source | All seven checks |

Main always runs all seven checks, then `accept` and `image` if the required checks pass.
`audit` is optional, so `accept` does not wait for it. Verify that `build` needs `browser`,
`coverage` needs both test jobs, and `accept` lists the six blocking checks. No change
selector should appear in the main workflow. If a route cannot be projected safely, see
[full selection errors](troubleshooting.md#full-selection-rejects-a-route).

# Troubleshooting

## Provider is not installed

Provider-backed commands require the CLI and provider in the same environment:

```bash
uv add --dev quality-graph-cli==QG_RELEASE_VERSION quality-graph-github==QG_RELEASE_VERSION
uv run qg validate
```

With a user-level tool, install both distributions into that tool environment:

```bash
uv tool install quality-graph-cli==QG_RELEASE_VERSION --with quality-graph-github==QG_RELEASE_VERSION
```

Do not install mismatched versions.

## Full selection rejects a route

- **Unknown field `selection`:** v0.2.20 and earlier cannot parse it. Check the compiler
  used by CI as well as your local installation. Removing the field restores selective
  routing, not full verification.
- **`.false` is not a bypass:** find the consumer named in the error. A bypass must join
  the same selector's true path with `join: active`. If the two ports produce different
  versions of an artifact, use one logical check and choose its operation with `overrides`.
- **Cannot remove non-change decision:** keep event or branch restrictions intact. Move
  the restricted work to a separate flow with an appropriate trigger rather than deleting
  the guard to make compilation succeed.
- **Diff-only operation must remain PR-only:** override the shared placement ID with a
  push-compatible operation. Selecting every check does not change its inputs.

Compare the [browser bypass example](flows.md#one-dag-for-selective-review-and-full-verification)
with the `needs` entries in `.quality-graph/manifest.json`.

## Generated file is missing or stale

`qg validate` never writes files. Regenerate, review, and commit the result:

```bash
uv run qg generate
uv run qg validate
git diff -- qg.yaml .github/workflows .quality-graph
```

Do not edit generated workflows or `.quality-graph/manifest.json` by hand.

To distinguish declaration drift from a formatter rewrite, first list the owned paths and inspect
only their diff:

```bash
uv run qg generated-files
uv run qg generate
git diff -- .github/workflows .quality-graph/manifest.json .prettierignore
```

If regeneration removes the diff, the committed artifact was stale or rewritten. Run Prettier
from the repository root so it reads the managed `.prettierignore`; invoking it from another
working directory can bypass repository ignore discovery. Quality Graph supports Prettier 3.6.2
with its default configuration. The managed block may be moved among user rules, but its marker
lines and contents must not be edited.

## Runtime Action ref is rejected

`provider.configuration.runtime.action` requires an exact 40-character commit SHA. For release
`vQG_RELEASE_VERSION`, use:

```yaml
action: alchemmist/quality-graph@QG_RELEASE_SHA
```

Update the CLI, provider, and runtime SHA as one reviewed change.

## Diff gate cannot find `origin/main`

Diff-based Python gates default to `origin/main`. Fetch history in CI:

```yaml
- uses: actions/checkout@v7
  with:
    persist-credentials: "false"
    fetch-depth: "0"
```

Or pass the intended base explicitly:

```bash
uv run qg-python-suppressions --base origin/trunk
```

## First graph-changing pull request has an incomplete dashboard

The trusted publisher currently reads topology from the base branch. New or renamed nodes in the
pull-request head cannot become trusted dashboard topology in the same pull request. Merge the
reviewed bootstrap and open a probe pull request from the updated base.
[Issue #23](https://github.com/alchemmist/quality-graph/issues/23) tracks secure single-PR graph
evolution.

## Structured report is missing or malformed

The command and adapter are separate failure sources. Confirm that the node command writes the
declared file below the repository workspace and that it is smaller than 10 MiB. Use no `results`
field when only process exit status should determine the node result.

## `qg init` refuses to replace a declaration

Initialization preserves an existing `qg.yaml`. Edit it directly, or use `--force` only
when replacement is intentional and the current file is safely committed.

### Fork run has an empty `pull_requests` list

Both publishers can recover the association when GitHub reports exactly one PR
(open or closed) for the fork's source branch and that PR is open on the default
branch. They check repository IDs, head SHA, latest run attempt, base branch
activity and PR target history, then repeat the checks before writing. A PR
artifact, branch name or matching commit alone cannot authorize publication.

Later pushes and PR merges do not invalidate a fork run when the latest 100 branch
activity entries prove an unbroken chain back to the PR base SHA at run creation.
The publisher still reads policy at that original SHA. If the history is incomplete,
rewritten or ambiguous, the completion handler cancels a matching pending check
rather than publishing success. Synchronize the PR and trigger
**a new run**, not another attempt of the old run. If the branch was reused for
multiple PRs or the PR was retargeted, use a fresh branch and PR. Missing or
inconclusive GitHub metadata does not grant permission to publish.

## Dashboard says Waiting for GitHub Actions

If the PR head changes before a replacement run appears, the active watcher stops publishing
old results, cancels its pending aggregate and marks its own dashboard as waiting. This is not a
passing check. Compare the displayed SHA with the PR head and check for merge conflicts or
queued workflows. A new run for the current head replaces the waiting message. Rerunning the
previous commit does not validate the current head.

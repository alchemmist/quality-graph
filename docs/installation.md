# Installation and generation

Install the CLI and GitHub provider from the same exact release. Pin the generated runtime
Action to the commit attached to that release, never to a mutable branch or major-version tag.

## Repository-pinned installation

Use repository dev dependencies when every contributor and CI job should receive the same
Quality Graph version through the existing lockfile:

```bash
uv add --dev quality-graph-cli==QG_RELEASE_VERSION quality-graph-github==QG_RELEASE_VERSION
uv run qg init \
  --default-branch main \
  --runtime-action alchemmist/quality-graph@QG_RELEASE_SHA
```

Add `quality-graph-python==QG_RELEASE_VERSION` to the same command only when the repository uses the optional
Python gates.

## User-level tool installation

Use an isolated uv tool when operating on several repositories without adding the CLI itself to
their dependencies:

```bash
uv tool install quality-graph-cli==QG_RELEASE_VERSION --with quality-graph-github==QG_RELEASE_VERSION
qg --version
```

The repository-pinned form is preferable for CI and shared development. The user-level form is
convenient for evaluation and administration. Do not mix CLI and provider versions.

## Initialize and generate

`qg init` creates `qg.yaml`. `--default-branch` records the repository branch that
receives pull requests and trusted pushes; it defaults to `main` and never queries GitHub. Use
`--preset internal` only to select a self-hosted starter runner; it does not grant credentials or
write permissions. Existing declarations are preserved unless `--force` is explicit.

Generate and commit observable GitHub files:

```bash
uv run qg generate
uv run qg validate
git add qg.yaml .github/workflows .quality-graph/manifest.json .prettierignore
```

`qg validate` recomputes output in memory and fails for an invalid declaration, a missing
generated file, or stale generated content. It never changes the repository.

Generation checks the ownership markers of existing GitHub workflows and the manifest before
writing any files. If a path contains handwritten content or the marker is missing, move the
file aside, regenerate, and compare the two versions before discarding anything. Validation
also checks existing managed blocks in `.prettierignore` without requiring that file.

The generated files are:

- `.github/workflows/quality-graph.yml`: untrusted native graph execution;
- `.github/workflows/quality-graph-publish.yml`: trusted publication and commands;
- `.quality-graph/manifest.json`: expanded semantic graph and digest.

List the provider-owned paths without duplicating them in repository tooling:

```bash
uv run qg generated-files
```

`qg generate` maintains a marked block for these paths in `.prettierignore`. It preserves all
unrelated rules and replaces only its own block, so repeated generation is idempotent. Generated
workflows use standard yamllint sequence indentation. The supported formatter contract is
Prettier 3.6.2 with its default configuration and yamllint 1.37 or newer with line-length policy
chosen by the adopting repository.

Review and update both the installed CLI commit and
`provider.configuration.runtime.action` together.

The workspace builds four distributions independently. Installing `quality-graph-cli` without a
provider is supported, but provider-backed project commands fail with an actionable installation
message.
`quality-graph-python` is optional and can be installed separately for reusable Python quality
gates.

Continue with the [quickstart](quickstart.md), or follow the staged
[migration guide](migration.md) for an existing CI repository.

For version-specific upgrade instructions and breaking changes, see the
[GitHub release notes](https://github.com/alchemmist/quality-graph/releases).

## Renovate updates

To group the Quality Graph Python packages in one pull request, add this preset to
`extends` in your repository's `renovate.json`:

```json
{
  "extends": ["github>alchemmist/quality-graph:renovate-quality-graph"]
}
```

The preset adds project and release links to the PR. It only covers PyPI packages.
Before merging, update the runtime and publisher pins in `qg.yaml` to the matching
release commit and run `uv run qg generate`. Commit the regenerated workflows with
the updated lockfile rather than editing the generated `uses` entries directly.

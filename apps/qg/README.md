# qg

Provider-driven command-line application for Quality Graph projects.

The CLI discovers providers through the `qg.providers` entry-point group. Providers can
additionally expose a read-only deployment preflight through the `qg.doctors` group.
Install it together
with the GitHub provider using
`uv tool install quality-graph-cli==0.1.8 --with quality-graph-github==0.1.8`.

Initialize a repository with its default branch, generate the provider-owned files, list
those paths for repository tooling, and preflight a provider deployment read-only:

```bash
qg init \
  --default-branch main \
  --runtime-action alchemmist/quality-graph@<release-commit-sha>
qg generate
qg generated-files
qg validate
qg doctor --provider gitlab --consumer-project 123 --service-project 456
```

The graph declaration can select the generated workflow projections per node:

```yaml
nodes:
  lint:
    events: [pull-request, push]
    run: make lint
  diff-check:
    events: [pull-request]
    run: make diff-check
```

Nodes without `events` run for both supported events. See the
[configuration reference](../../docs/configuration.md) for dependency projection rules.

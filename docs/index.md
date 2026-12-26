Quality Graph turns repository-owned checks into a native GitHub Actions pipeline.
You describe commands, environments, and dependencies in `qg.yaml`; Quality Graph
generates the workflows and connects their results to pull-request reporting and governance.

```yaml
version: 0
provider:
  name: github
  configuration:
    default-branch: main
    runtime:
      action: alchemmist/quality-graph@<exact-commit-sha>

profiles:
  default:
    runner: ubuntu-latest
    setup:
      - uses: actions/checkout@v7

nodes:
  lint:
    run: make lint

  test:
    needs: [lint]
    run: make test
    results:
      junit: reports/tests.xml
```

Each node remains an ordinary command or reusable action. `needs` defines execution order, and
`results` lets Quality Graph render structured output such as test failures.

Generate the GitHub workflows from the declaration:

```bash
qg generate
```

Generated workflows keep native jobs, logs, statuses, and retries. The declaration remains the
source of truth.

On GitHub Actions, [conditional branches](flows.md#conditional-branches-on-github-actions)
let you select checks by changed files, branch or event and join the selected paths.

[Use one DAG for PRs and main](flows.md#one-dag-for-selective-review-and-full-verification):
run only affected checks on pull requests, then run every check on main. For example,
keep both test jobs as prerequisites for coverage, but replace diff coverage with a full
baseline on main. Available since v0.2.21.

On GitHub, [choose how PR results are published](configuration.md#choosing-a-github-pr-publisher),
[track queued pushes](flows.md#push-visibility-on-github), or [verify a release train](release-trains.md)
without rebuilding every intermediate commit.

[Get started →](quickstart.md)

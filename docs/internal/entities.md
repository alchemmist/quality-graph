# Entity and source index

For the vocabulary of execution events and dependency policy see [CONTEXT](../../CONTEXT.md). For messages use [symptoms](symptoms.md).

| Entity or alias | Start here | Source |
| --- | --- | --- |
| `qg`, `quality-graph-cli`, `init`, `generate`, `validate`, `schema`, `result`, `doctor` | [Installation](../installation.md) | [dispatch](../../apps/qg/src/qg_cli/cli.py) |
| `Project`, `qg.yaml`, former `quality-graph.yml`, manifest, `.prettierignore` | [File ownership](architecture.md#file-ownership) | [project](../../apps/qg/src/qg_cli/project.py) |
| `Provider`, `GeneratedProject`, `ProviderCapabilities`, `qg.providers`, `qg.doctors` | [Provider authoring](../provider-authoring.md) | [protocols](../../packages/core/src/quality_graph_core/provider.py), [lookup](../../apps/qg/src/qg_cli/providers.py) |
| `quality_graph_core`, `Graph`, `Profile`, `Operation`, `FlowNode`, `Node`, `items`, `QG_ITEM` | [Generation](architecture.md#generation) | [graph](../../packages/core/src/quality_graph_core/graph.py) |
| `project_event`, `DependencyPolicy`, selection, ports, join | [Flows](../flows.md) | [projection](../../packages/core/src/quality_graph_core/projection.py), [decisions](../../packages/github/src/qg_github/decisions.py) |
| `AdapterContext`, `reportVersion`, SARIF, JUnit, native, Lua | [Adapters](../adapters.md) | [collection](../../packages/core/src/quality_graph_core/collection.py), [worker](../../packages/core/src/quality_graph_core/lua_worker.py) |
| `Result`, `Finding`, `FailureKind`, `GitLabProvenance`, `graphDigest` | [Evidence](architecture.md#evidence) | [result](../../packages/core/src/quality_graph_core/result.py) |
| `ApprovalTarget`, `EffectiveGraph`, `Control`, severity | [Policies](../configuration.md#policies-and-labels) | [policy](../../packages/core/src/quality_graph_core/policy.py) |
| `qg_github`, `QG_OPERATION`, `QG_GRAPH_DIGEST`, `QG_NODE_ID`, `QG_FLOW_ID` | [GitHub](providers.md#github) | [Action](../../action.yml), [compiler](../../packages/github/src/qg_github/compiler.py) |
| `native-checks`, GitHub command logs | [Native checks](../configuration.md#native-github-checks) | [compiler](../../packages/github/src/qg_github/compiler.py), [job verification](../../packages/github/src/qg_github/declarations.py) |
| `qg_paths`, `PathPlan`, physical job, copied attempt | [GitHub](providers.md#github) | [decisions](../../packages/github/src/qg_github/decisions.py), [execution history](../../packages/github/src/qg_github/declarations.py) |
| `merge.required`, `required-checks sync`, `RequiredChecksPlan` | [Branch settings](providers.md#presentation-and-branch-settings) | [sync](../../packages/github/src/qg_github/required_checks.py) |
| `workflow_run`, watcher, `Quality Graph` aggregate, dashboard | [Publisher selection](../configuration.md#choosing-a-github-pr-publisher) | [publication](../../packages/github/src/qg_github/publication.py), [transport](../../packages/github/src/qg_github/github.py) |
| `/qg`, ignore, ledger, reruns | [Commands](../commands.md) | [controls](../../packages/github/src/qg_github/controls.py), [authorization](../../packages/github/src/qg_github/commands.py) |
| `pr_contract`, route expansion, trusted base | [Graph evolution](../security.md#graph-evolution) | [admission](../../packages/github/src/qg_github/admission.py) |
| Train, resolver, candidate, receipt | [Trains](../release-trains.md) | [train](../../packages/github/src/qg_github/train.py) |
| `qg_gitlab`, MR, `QG_GITLAB_PROJECTS`, `QG_GITLAB_SERVER_URL`, `QG_GITLAB_API_URL`, `QG_GITLAB_TOKEN` | [GitLab](providers.md#gitlab) | [publisher](../../packages/gitlab/src/qg_gitlab/publication.py), [doctor](../../packages/gitlab/src/qg_gitlab/doctor.py) |
| `gate_marker`, `execution_marker`, `CI_JOB_TOKEN`, `publisher-user-id` | [Gate acknowledgements](providers.md#gate-acknowledgements) | [runtime](../../packages/gitlab/src/qg_gitlab/runtime.py) |
| GitLab pilot, lab, Runner | [Testing](../gitlab-testing.md) | [lab](../../scripts/gitlab_lab.py), [pilot](../../scripts/gitlab_pilot_runner.py) |
| `quality-graph-python`, `qg-python-*`, `BASE`, flaky | [Python gates](development.md#python-gates) | [entry points](../../packages/python/pyproject.toml) |
| MkDocs, `QG_RELEASE_SHA`, `QG_RELEASE_VERSION`, adopters | [Site](development.md#documentation-site) | [hooks](../../scripts/mkdocs_hooks.py), [catalog](../adopters.json) |

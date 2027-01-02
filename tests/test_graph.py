from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from quality_graph_core.graph import (
    AdapterKind,
    DependencyPolicy,
    Graph,
    LabelPolicy,
    LabelSpec,
    Node,
    NodePolicy,
    Profile,
    ProviderConfiguration,
    ResultAdapter,
    Severity,
    Step,
)

RUNTIME = "alchemmist/quality-graph@" + "a" * 40
GRAPH = f"""version: 0
provider:
  name: github
  configuration:
    default-branch: main
    runtime:
      action: {RUNTIME}
      native-checks: false
profiles:
  default:
    runner: ubuntu-latest
    setup:
      - uses: actions/checkout@v7
        with:
          persist-credentials: "false"
  python:
    extends: default
    setup:
      - uses: astral-sh/setup-uv@v7
    env:
      UV_NO_SYNC: "1"
nodes:
  format:
    title: Formatting
    profile: python
    run: make fmt-check
  lint:
    title: Lint
    profile: python
    needs: [format]
    run: make lint
    results:
      sarif: reports/lint.sarif
    policy:
      blocking-severities: [error, warning]
      approvals:
        files: true
    label:
      name: quality:lint
      color: ff0000
      create: true
labels:
  enabled: true
  failing: quality:failed
administration:
  roles: [admin, maintain]
"""

NONE_PROJECTION_GRAPH = (
    GRAPH.replace(
        "profiles:\n",
        "execution:\n  pull-request:\n    dependencies: none\nprofiles:\n",
    )
    .replace("title: Formatting\n", "title: Formatting\n    events: [push]\n")
    .replace("title: Lint\n", "title: Lint\n    events: [pull-request]\n")
)

MAXIMAL_GRAPH = (
    GRAPH.replace(
        "runner: ubuntu-latest",
        "runner: ubuntu-latest\n    timeout-minutes: 45\n    container: python:3.12\n"
        "    services:\n      redis:\n        image: redis:7",
    )
    .replace("- uses: actions/checkout@v7", "- name: Checkout\n        uses: actions/checkout@v7")
    .replace(
        'persist-credentials: "false"',
        'persist-credentials: "false"\n        env:\n          CHECKOUT_MODE: safe',
    )
    .replace('UV_NO_SYNC: "1"', 'UV_NO_SYNC: "1"\n    permissions:\n      actions: none')
    .replace(
        "run: make fmt-check",
        "run: make fmt-check\n    env:\n      FORMAT_MODE: check\n    timeout-minutes: 10",
    )
    .replace("run: make lint", "run: make lint\n    working-directory: tools\n    shell: bash")
    .replace(
        "blocking-severities: [error, warning]",
        "blocking: false\n      blocking-severities: [error, warning]",
    )
    .replace("files: true", "findings: false\n        files: true\n        node: true")
    .replace("color: ff0000", "color: ff0000\n      description: Lint failed")
    .replace(
        "failing: quality:failed",
        "failing:\n    name: quality:failed\n    color: aa0000\n"
        "    description: Quality checks failed\n    create: true",
    )
)


def test_graph_loads_profiles_nodes_policies_and_labels() -> None:
    graph = Graph.from_yaml(GRAPH)

    assert graph.version == 0
    assert graph.provider.name == "github"
    assert graph.provider.values["default-branch"] == "main"
    assert graph.provider.values["runtime"] == {"action": RUNTIME, "native-checks": False}
    assert graph.node_order() == ("format", "lint")
    assert graph.nodes[1].result.kind is AdapterKind.SARIF
    assert graph.nodes[1].result.path == "reports/lint.sarif"
    assert graph.nodes[1].policy.blocking_severities == (Severity.ERROR, Severity.WARNING)
    assert graph.nodes[1].policy.approvals.files is True
    assert graph.nodes[1].failing_label == LabelSpec("quality:lint", "ff0000", create=True)
    assert graph.labels.failing == LabelSpec("quality:failed")
    assert graph.administrator_roles == ("admin", "maintain")


def test_graph_defaults_to_github_provider_for_legacy_declarations() -> None:
    provider = (
        f"provider:\n  name: github\n  configuration:\n    default-branch: main\n"
        f"    runtime:\n      action: {RUNTIME}\n      native-checks: false\n"
    )
    legacy = GRAPH.replace(provider, f"runtime:\n  action: {RUNTIME}\n")
    graph = Graph.from_yaml(legacy)

    assert graph.provider == ProviderConfiguration("github", {"runtime": {"action": RUNTIME}})


def test_graph_loads_event_selections_and_dependency_policies() -> None:
    source = GRAPH.replace(
        "profiles:\n",
        "execution:\n  pull-request:\n    dependencies: graph\n"
        "  push:\n    dependencies: none\nprofiles:\n",
    ).replace("title: Lint\n", "title: Lint\n    events: [pull-request]\n")

    graph = Graph.from_yaml(source)

    assert graph.execution == {
        "pull-request": DependencyPolicy.GRAPH,
        "push": DependencyPolicy.NONE,
    }
    assert graph.nodes[0].events == ()
    assert graph.nodes[1].events == ("pull-request",)


def test_provider_configuration_rejects_legacy_runtime_and_unknown_fields() -> None:
    with pytest.raises(ValueError, match="cannot be combined"):
        Graph.from_yaml(GRAPH.replace("profiles:\n", f"runtime:\n  action: {RUNTIME}\nprofiles:\n"))
    with pytest.raises(ValueError, match="unknown fields"):
        Graph.from_yaml(GRAPH.replace("  name: github", "  name: github\n  unknown: true"))


def test_complete_graph_model_matches_contract_snapshot() -> None:
    snapshot = Path(__file__).parent / "snapshots" / "graph.txt"

    assert repr(Graph.from_yaml(MAXIMAL_GRAPH)) + "\n" == snapshot.read_text()


def test_profile_inheritance_appends_setup_and_merges_mappings() -> None:
    graph = Graph.from_yaml(GRAPH)

    python = graph.expanded_profiles()["python"]

    assert [step.uses for step in python.setup] == [
        "actions/checkout@v7",
        "astral-sh/setup-uv@v7",
    ]
    assert python.environment == {"UV_NO_SYNC": "1"}
    assert python.permissions == {}
    assert python.runner == "ubuntu-latest"
    assert python.extends is None


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("", "must not be empty"),
        (GRAPH.replace("version: 0", "version: 1"), "unsupported graph version"),
        (GRAPH.replace("  lint:\n", "  lint:\n  lint:\n"), "duplicate YAML key"),
        (GRAPH.replace("needs: [format]", "needs: [missing]"), "unknown dependencies"),
        (GRAPH.replace("profile: python", "profile: missing", 1), "unknown profile"),
        (GRAPH.replace("extends: default", "extends: missing"), "unknown parent profile"),
        (GRAPH.replace("needs: [format]", "needs: [lint]"), "exclude itself"),
        (GRAPH.replace("needs: [format]", "needs: [format, format]"), "must be unique"),
        (GRAPH.replace("title: Lint", "title: Lint\n    events: []"), "must not be empty"),
        (
            GRAPH.replace("title: Lint", "title: Lint\n    events: [push, push]"),
            "events must be unique",
        ),
        (
            GRAPH.replace(
                "profiles:\n",
                "execution:\n  push:\n    dependencies: invalid\nprofiles:\n",
            ),
            "unsupported dependency policy",
        ),
        (GRAPH.replace("sarif: reports/lint.sarif", "sarif: ../lint.sarif"), "repository-relative"),
    ],
)
def test_graph_rejects_invalid_declarations(source: str, message: str) -> None:
    with pytest.raises((TypeError, ValueError), match=message):
        Graph.from_yaml(source)


def test_graph_rejects_dependency_and_profile_cycles() -> None:
    dependency_cycle = GRAPH.replace(
        "run: make fmt-check",
        "needs: [lint]\n    run: make fmt-check",
    )
    profile_cycle = GRAPH.replace("runner: ubuntu-latest", "extends: python")

    with pytest.raises(ValueError, match="graph contains a cycle"):
        Graph.from_yaml(dependency_cycle)
    with pytest.raises(ValueError, match="profile inheritance contains a cycle"):
        Graph.from_yaml(profile_cycle)


@pytest.mark.parametrize(
    "replacement",
    [
        "uses: actions/checkout@v7\n    run: make lint",
        "run: ''",
    ],
)
def test_node_steps_require_one_valid_execution_form(replacement: str) -> None:
    source = GRAPH.replace("run: make lint", replacement)
    with pytest.raises(ValueError, match=r"step|action"):
        Graph.from_yaml(source)


def test_node_label_can_explicitly_disable_inherited_management() -> None:
    configured = "label:\n      name: quality:lint\n      color: ff0000\n      create: true"
    graph = Graph.from_yaml(GRAPH.replace(configured, "label: false"))

    assert graph.nodes[1].failing_label is False


def test_graph_loads_node_cleanup_and_artifact_paths() -> None:
    source = GRAPH.replace(
        "run: make fmt-check",
        "run: make fmt-check\n"
        "    after-script:\n"
        "      - docker compose -p qg-${CI_JOB_ID} down\n"
        "      - make clean\n"
        "    artifacts:\n"
        "      paths:\n"
        "        - playwright-report\n"
        "        - reports/junit.xml",
    )

    graph = Graph.from_yaml(source)

    node = graph.nodes[0]
    assert node.after_script == ("docker compose -p qg-${CI_JOB_ID} down", "make clean")
    assert node.artifact_paths == ("playwright-report", "reports/junit.xml")
    assert graph.nodes[1].after_script == ()
    assert graph.nodes[1].artifact_paths == ()


@pytest.mark.parametrize(
    ("declaration", "message"),
    [
        ("after-script: []", "must not be empty"),
        ('after-script: [""]', "commands must not be empty"),
        ('after-script: ["   "]', "commands must not be empty"),
        ("after-script: docker compose down", "must be an array"),
        ("after-script: [42]", "must be a string"),
        ("artifacts: {}", "require a paths list"),
        ("artifacts: {paths: []}", "must not be empty"),
        ("artifacts: {retention: 7}", "unknown fields"),
        ("artifacts: {paths: [reports, reports]}", "must be unique"),
        ("artifacts: {paths: [/reports]}", "relative POSIX path"),
        ("artifacts: {paths: [../reports]}", "relative POSIX path"),
        ("artifacts: {paths: [./reports]}", "relative POSIX path"),
        ("artifacts: {paths: [reports/]}", "relative POSIX path"),
        ("artifacts: {paths: [reports//x]}", "relative POSIX path"),
        ('artifacts: {paths: ["reports\\\\x"]}', "relative POSIX path"),
        ('artifacts: {paths: [""]}', "relative POSIX path"),
        ('artifacts: {paths: ["reports/*.json"]}', "glob wildcards"),
        ('artifacts: {paths: ["report?"]}', "glob wildcards"),
        ("artifacts: {paths: [.qg]}", "reserved .qg"),
        ("artifacts: {paths: [.qg/results/mr/format.json]}", "reserved .qg"),
    ],
)
def test_graph_rejects_invalid_cleanup_and_artifact_declarations(
    declaration: str, message: str
) -> None:
    source = GRAPH.replace("run: make fmt-check", f"run: make fmt-check\n    {declaration}")

    with pytest.raises((TypeError, ValueError), match=message):
        Graph.from_yaml(source)


def test_graph_bounds_cleanup_and_artifact_declaration_size() -> None:
    paths = ", ".join(f'"report-{index}"' for index in range(101))
    commands = ", ".join(f'"echo {index}"' for index in range(101))

    with pytest.raises(ValueError, match="at most 100 entries"):
        Graph.from_yaml(
            GRAPH.replace(
                "run: make fmt-check", f"run: make fmt-check\n    artifacts: {{paths: [{paths}]}}"
            )
        )
    with pytest.raises(ValueError, match="at most 100 commands"):
        Graph.from_yaml(
            GRAPH.replace(
                "run: make fmt-check", f"run: make fmt-check\n    after-script: [{commands}]"
            )
        )


def test_node_model_validates_cleanup_and_artifact_paths() -> None:
    node = Node("test", "Tests", Step(run="make test"))

    assert node.after_script == ()
    assert node.artifact_paths == ()
    assert Node(
        "test", "Tests", Step(run="make test"), after_script=("true",), artifact_paths=("r",)
    )
    with pytest.raises(ValueError, match="commands must not be empty"):
        Node("test", "Tests", Step(run="make test"), after_script=("",))
    with pytest.raises(ValueError, match="relative POSIX path"):
        Node("test", "Tests", Step(run="make test"), artifact_paths=("../reports",))
    with pytest.raises(ValueError, match="glob wildcards"):
        Node("test", "Tests", Step(run="make test"), artifact_paths=("reports/*",))
    with pytest.raises(ValueError, match=r"reserved \.qg"):
        Node("test", "Tests", Step(run="make test"), artifact_paths=(".qg/results/x.json",))
    with pytest.raises(ValueError, match="must be unique"):
        Node("test", "Tests", Step(run="make test"), artifact_paths=("reports", "reports"))


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (GRAPH.replace("runner: ubuntu-latest", "runner: ''"), "runner must not be empty"),
        (
            GRAPH.replace("runner: ubuntu-latest", "timeout-minutes: 361"),
            "profile timeout",
        ),
        (
            GRAPH.replace("blocking-severities: [error, warning]", "blocking-severities: []"),
            "must not be empty",
        ),
        (
            GRAPH.replace(
                "blocking-severities: [error, warning]",
                "blocking-severities: [error, error]",
            ),
            "must not contain duplicates",
        ),
        (GRAPH.replace("color: ff0000", "color: invalid"), "label color"),
        (
            GRAPH.replace("failing: quality:failed", "failing: ''"),
            "label name length",
        ),
        (
            GRAPH.replace("title: Formatting", "title: ''"),
            "node title",
        ),
        (
            GRAPH.replace("title: Formatting", "title: Formatting\n    timeout-minutes: 361"),
            "node timeout",
        ),
        (
            GRAPH.replace("roles: [admin, maintain]", "roles: [read]"),
            "administrator roles",
        ),
        (
            GRAPH.replace("roles: [admin, maintain]", "roles: [admin, admin]"),
            "must not contain duplicates",
        ),
        (
            GRAPH.replace(
                "sarif: reports/lint.sarif",
                "sarif: reports/lint.sarif\n      junit: reports/lint.xml",
            ),
            "exactly one adapter",
        ),
        (
            GRAPH.replace("enabled: true\n  failing: quality:failed", "enabled: true"),
            "configured together",
        ),
    ],
)
def test_graph_rejects_invalid_policy_and_execution_bounds(source: str, message: str) -> None:
    with pytest.raises((TypeError, ValueError), match=message):
        Graph.from_yaml(source)


def test_core_step_accepts_provider_owned_action_fields() -> None:
    step = Step(uses="local-action", working_directory="src")

    assert step.uses == "local-action"


def test_result_adapter_requires_structured_reports_and_accepts_exit_output() -> None:
    with pytest.raises(ValueError, match="inconsistent"):
        ResultAdapter(AdapterKind.SARIF)
    adapter = ResultAdapter(AdapterKind.EXIT_CODE, "command.log")
    graph = Graph.from_yaml(
        GRAPH.replace("sarif: reports/lint.sarif", "exit-code: reports/command.log")
    )

    assert adapter.path == "command.log"
    assert graph.nodes[1].result == ResultAdapter(AdapterKind.EXIT_CODE, "reports/command.log")


def test_graph_constructor_rejects_duplicate_and_missing_declarations() -> None:
    provider = ProviderConfiguration("github", {"runtime": {"action": RUNTIME}})
    profile = Profile("default")
    node = Node("test", "Tests", Step(run="make test"))

    with pytest.raises(ValueError, match="profile identifiers"):
        Graph(provider, (profile, profile), (node,))
    with pytest.raises(ValueError, match="default profile"):
        Graph(provider, (Profile("python"),), (node,))
    with pytest.raises(ValueError, match="node identifiers"):
        Graph(provider, (profile,), (node, node))


def test_direct_model_validation_covers_label_and_policy_bounds() -> None:
    with pytest.raises(ValueError, match="description"):
        LabelSpec("failure", description="x" * 101)
    with pytest.raises(ValueError, match="configured together"):
        LabelPolicy(enabled=False, failing=LabelSpec("failure"))
    with pytest.raises(ValueError, match="node timeout"):
        Node("test", "Tests", Step(run="test"), timeout_minutes=0)
    with pytest.raises(ValueError, match="blocking-severities"):
        NodePolicy(blocking_severities=())


@pytest.mark.parametrize(
    "source",
    [
        "? [one, two]\n: value",
        "1: value",
        "version: 2026-08-23",
        (f"version: 0\nruntime:\n  action: {RUNTIME}\nprofiles:\n  default: {{}}\nnodes: []\n"),
        GRAPH.replace("needs: [format]", "needs: format"),
        GRAPH.replace("title: Formatting", "title: 1"),
        GRAPH.replace("version: 0", "version: false"),
        GRAPH.replace("files: true", "files: 1"),
        GRAPH.replace("  python:\n", "  Invalid:\n", 1),
        GRAPH.replace("sarif: reports/lint.sarif", "sarif: ''"),
    ],
)
def test_graph_narrows_untrusted_yaml_types(source: str) -> None:
    with pytest.raises((TypeError, ValueError, yaml.YAMLError)):
        Graph.from_yaml(source)


def test_root_profile_leaves_execution_defaults_to_the_provider() -> None:
    profile = Profile("default")
    assert profile.runner is None
    assert profile.permissions is None


DECISION_FLOW = (
    "version: 0\nprofiles: {default: {}}\n"
    "flows:\n  review:\n    trigger: pull-request\n    nodes:\n"
    "      gate: {type: decision, condition: {branch: release/main}}\n"
)


@pytest.mark.parametrize("operations", ["", "operations: {}\n"])
def test_decision_only_flow_needs_no_operation(operations: str) -> None:
    graph = Graph.from_yaml(DECISION_FLOW + operations)
    assert not graph.operations
    (gate,) = graph.for_flow("review").nodes
    assert gate.condition == {"branch": "release/main"}
    assert gate.step == Step(run=":")
    assert gate.profile == "default"
    assert gate.operation_id == "gate"


def test_shared_decision_is_not_an_operation_or_an_override_target() -> None:
    source = (
        "version: 0\nprofiles: {default: {}}\n"
        "operations: {gate: {run: unrelated}, lint: {run: lint}, finish: {run: finish}}\n"
        "dags:\n  checks:\n"
        "    gate: {type: decision, condition: {event: push}}\n"
        "    lint: {needs: [gate.true]}\n"
        "flows:\n  main:\n    trigger: {push: {branches: [main]}}\n    dag: checks\n"
        "    nodes: {finish: {after-required: true, join: active}}\n"
    )
    gate, lint, finish = Graph.from_yaml(source).for_flow("main").nodes
    assert gate.condition == {"event": "push"}
    assert gate.step.run != "unrelated"
    assert lint.ports == {"gate": True}
    assert finish.needs == ("lint",)
    with pytest.raises(ValueError, match="override target"):
        Graph.from_yaml(source + "    overrides: {gate: lint}\n")


@pytest.mark.parametrize(
    "condition",
    [
        "{}",
        "{branch: main, event: push}",
        "{script: arbitrary}",
        "{event: unknown}",
        "{branch: ''}",
        "{branch: 'main || true'}",
        "{branch: '${{ github.ref }}'}",
        "{branch: 'release/*'}",
        "{changed: src}",
        "{changed: []}",
        "{changed: [a, a]}",
        "{changed: [42]}",
        "{changed: ['/src/**']}",
        "{changed: ['src//*.py']}",
        "{changed: ['../src/**']}",
        "{changed: ['src/../file.txt']}",
        "{changed: ['src/./file.txt']}",
        "{changed: ['src\\*.py']}",
        "{changed: ['$(echo hi)']}",
        "{changed: ['${{ secrets.TOKEN }}']}",
    ],
)
def test_decisions_reject_unsafe_or_ambiguous_conditions(condition: str) -> None:
    with pytest.raises((TypeError, ValueError), match="decision"):
        Graph.from_yaml(DECISION_FLOW.replace("{branch: release/main}", condition))


@pytest.mark.parametrize(
    ("replacement", "error"),
    [
        ("type: decision", "condition"),
        ("type: arbitrary", "type must be decision"),
        ("condition: {event: push}", "unknown fields"),
        ("type: decision, condition: {event: push}, operation: lint", "unknown fields"),
        ("type: decision, condition: {event: push}, run: echo", "unknown fields"),
        ("type: decision, condition: {event: push}, needs: [gate.false]", "exclude itself"),
        ("type: decision, condition: {event: push}, needs: [lint]", "cycle"),
    ],
)
def test_decisions_reject_invalid_contracts_and_cycles(replacement: str, error: str) -> None:
    source = DECISION_FLOW.replace("type: decision, condition: {branch: release/main}", replacement)
    with pytest.raises((TypeError, ValueError), match=error):
        Graph.from_yaml(
            source + "      lint: {needs: [gate.true]}\noperations: {lint: {run: lint}}"
        )


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ("needs: [gate]", "requires a .true or .false"),
        ("needs: [gate.other]", "invalid decision port"),
        ("needs: [gate.true.false]", "invalid decision port"),
        ("needs: [gate.true, gate.false]", "unique"),
        ("needs: [gate.true, gate.true]", "unique"),
        ("needs: [missing.false]", "unknown dependencies"),
        ("needs: [lint.true]", "only decision dependencies"),
        ("needs: [gate.true], join: all", "join must be active"),
        ("join: active", "requires dependencies"),
    ],
)
def test_flow_rejects_invalid_ports_and_joins(fields: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        Graph.from_yaml(
            DECISION_FLOW
            + "      lint: {}\n"
            + f"      check: {{{fields}}}\n"
            + "operations: {lint: {run: lint}, check: {run: check}}\n"
        )


def test_programmatic_decision_cannot_replace_operation_or_use_unknown_ports() -> None:
    graph = Graph.from_yaml(DECISION_FLOW)
    (flow,) = graph.flows
    (gate,) = flow.nodes
    with pytest.raises(ValueError, match="cannot reference an operation"):
        replace(graph, flows=(replace(flow, nodes=(replace(gate, operation="lint"),)),))
    with pytest.raises(ValueError, match="ports must map dependencies"):
        replace(graph, flows=(replace(flow, nodes=(replace(gate, ports={"other": True}),)),))


@pytest.mark.parametrize(
    "settings",
    [
        "trigger: pull-request\n    dependencies: none",
        "trigger: {push: {branches: [main]}}",
    ],
)
def test_decisions_require_graph_dependencies(settings: str) -> None:
    with pytest.raises(ValueError, match="require graph dependencies"):
        Graph.from_yaml(DECISION_FLOW.replace("trigger: pull-request", settings))


def test_deep_reverse_dependencies_and_profiles_are_iterative() -> None:
    profiles = "".join(f"  p{i}: {{extends: p{i - 1}}}\n" for i in range(1100, 0, -1))
    nodes = "".join(f"  n{i}: {{run: echo, needs: [n{i - 1}]}}\n" for i in range(1100, 0, -1))
    graph = Graph.from_yaml(
        f"version: 0\nprofiles:\n  default: {{}}\n{profiles}  p0: {{runner: linux}}\n"
        f"nodes:\n{nodes}  n0: {{run: echo}}\n"
    )
    assert graph.expanded_profiles()["p1100"].runner == "linux"
    assert graph.node_order()[-1] == "n1100"

"""Load and validate the declarative Quality Graph interface."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from enum import StrEnum
from graphlib import CycleError, TopologicalSorter
from typing import TYPE_CHECKING, cast

import yaml

from quality_graph_core.json_values import JSON
from quality_graph_core.provider import ProfileDefaults
from quality_graph_core.result import JsonValue, Severity

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

NODE_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
ADMIN_ROLES = {"admin", "maintain", "write"}
MAX_TIMEOUT_MINUTES = 360
MAX_LABEL_NAME_LENGTH = 50
MAX_LABEL_DESCRIPTION_LENGTH = 100
MAX_NODE_TITLE_LENGTH = 255
MAX_LUA_SOURCE_BYTES = 65_536
MAX_OPERATION_ITEMS = 64
MAX_AFTER_SCRIPT_COMMANDS = 100
MAX_ARTIFACT_PATHS = 100
MAX_CHANGED_GLOBS = 100
MAX_CONDITION_LENGTH = 255
MAX_REUSE_NODES = 16
MAX_REUSE_INPUTS = 24
MAX_REUSE_PATH_LENGTH = 255
_SECONDS_PER_DAY = 86_400
_MAX_REUSE_AGE = 30 * _SECONDS_PER_DAY
_REUSE_SEGMENT = r"(?!(?:\.{1,2}|\.git)(?:/|$))[a-zA-Z0-9._+@-]+"
REUSE_INPUT_PATTERN = rf"^{_REUSE_SEGMENT}(?:/{_REUSE_SEGMENT})*(?:/\*\*)?$"
REUSE_ENVIRONMENT_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9._+@:-]{0,127}$"
REUSE_AGE_PATTERN = r"^(?:[1-9]|[12][0-9]|30)d$"
DECISION_EVENTS = ("pull_request", "push")
_BRANCH_SEGMENT = r"[a-zA-Z0-9_+@-][a-zA-Z0-9._+@-]*"
BRANCH_PATTERN = rf"^(?!.*\.\.)(?!-){_BRANCH_SEGMENT}(?:/{_BRANCH_SEGMENT})*$"
_GLOB_SEGMENT = r"(?!\.{1,2}(?:/|$))[a-zA-Z0-9._+@*?-]+"
CHANGED_GLOB_PATTERN = rf"^{_GLOB_SEGMENT}(?:/{_GLOB_SEGMENT})*$"


class AdapterKind(StrEnum):
    """Represent the report adapter selected for one node."""

    EXIT_CODE = "exit-code"
    NATIVE = "native"
    SARIF = "sarif"
    LUA = "lua"
    JUNIT = "junit"


class DependencyPolicy(StrEnum):
    """Select how an execution event projects declared node dependencies."""

    GRAPH = "graph"
    NONE = "none"

    def validate(self, nodes: Iterable[Node | FlowNode]) -> None:
        """Never erase routing when projecting independent operations."""
        if self is DependencyPolicy.NONE and any(
            node.condition is not None or node.ports or node.join_active for node in nodes
        ):
            message = "decisions, conditional edges and active joins require graph dependencies"
            raise ValueError(message)


@dataclass(frozen=True)
class Step:
    """Describe one setup or node execution step."""

    name: str | None = None
    run: str | None = None
    uses: str | None = None
    arguments: Mapping[str, str] = field(default_factory=dict)
    environment: Mapping[str, str] = field(default_factory=dict)
    working_directory: str | None = None
    shell: str | None = None

    def __post_init__(self) -> None:
        """Validate the constrained GitHub step escape hatch."""
        if (self.run is None) == (self.uses is None):
            message = "a step must define exactly one of run or uses"
            raise ValueError(message)
        if self.run is not None and not self.run.strip():
            message = "a run step must not be empty"
            raise ValueError(message)


@dataclass(frozen=True)
class Profile:
    """Describe a reusable execution environment."""

    id: str
    extends: str | None = None
    runner: str | None = None
    setup: tuple[Step, ...] = ()
    environment: Mapping[str, str] = field(default_factory=dict)
    permissions: Mapping[str, str] | None = None
    timeout_minutes: int | None = None
    container: str | None = None
    services: Mapping[str, JsonValue] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Validate profile identity and least-privilege execution policy."""
        _identifier(self.id, "profile")
        if self.runner == "":
            message = "profile runner must not be empty"
            raise ValueError(message)
        if self.timeout_minutes is not None and not (
            1 <= self.timeout_minutes <= MAX_TIMEOUT_MINUTES
        ):
            message = "profile timeout must be between 1 and 360 minutes"
            raise ValueError(message)


@dataclass(frozen=True)
class ResultAdapter:
    """Describe how one node command produces its result."""

    kind: AdapterKind = AdapterKind.EXIT_CODE
    path: str | None = None

    def __post_init__(self) -> None:
        """Require reports for structured adapters and validate optional command output."""
        if self.kind is not AdapterKind.EXIT_CODE and self.path is None:
            message = f"{self.kind.value} adapter report path is inconsistent"
            raise ValueError(message)
        if self.path is not None:
            _relative_path(self.path, "result report")


@dataclass(frozen=True)
class LuaAdapter(ResultAdapter):
    """Bind the declared conversion to the exact source in this revision."""

    code: str = ""
    file: str | None = None

    def bind(self, read_source: Callable[[str], str] | None) -> LuaAdapter:
        """Read source as data only, including on trusted publication paths."""
        if self.file is None:
            return self
        if read_source is None:
            message = "Lua file declaration requires a repository source reader"
            raise ValueError(message)
        return replace(self, code=_lua_source(read_source(self.file)))


def _lua_source(code: str) -> str:
    if not code.strip() or len(code.encode()) > MAX_LUA_SOURCE_BYTES:
        message = "Lua source must be nonempty and at most 65536 bytes"
        raise ValueError(message)
    return code


@dataclass(frozen=True)
class ApprovalPolicy:
    """Declare which reversible approval scopes a node permits."""

    findings: bool = True
    files: bool = False
    node: bool = False


@dataclass(frozen=True)
class NodePolicy:
    """Declare effective graph blocking and approval behavior."""

    blocking: bool = True
    blocking_severities: tuple[Severity, ...] = (Severity.ERROR,)
    approvals: ApprovalPolicy = ApprovalPolicy()

    def __post_init__(self) -> None:
        """Reject empty or duplicate blocking severity declarations."""
        if not self.blocking_severities:
            message = "blocking-severities must not be empty"
            raise ValueError(message)
        if len(set(self.blocking_severities)) != len(self.blocking_severities):
            message = "blocking-severities must not contain duplicates"
            raise ValueError(message)


@dataclass(frozen=True)
class LabelSpec:
    """Describe one Quality Graph-owned pull-request label."""

    name: str
    color: str = "b60205"
    description: str = "Quality Graph failure"
    create: bool = False

    def __post_init__(self) -> None:
        """Validate GitHub label bounds and color syntax."""
        if not 1 <= len(self.name) <= MAX_LABEL_NAME_LENGTH:
            message = "label name length must be between 1 and 50"
            raise ValueError(message)
        if re.fullmatch(r"[0-9a-fA-F]{6}", self.color) is None:
            message = "label color must contain six hexadecimal characters"
            raise ValueError(message)
        if len(self.description) > MAX_LABEL_DESCRIPTION_LENGTH:
            message = "label description must contain at most 100 characters"
            raise ValueError(message)


@dataclass(frozen=True)
class LabelPolicy:
    """Declare optional aggregate label management."""

    enabled: bool = False
    failing: LabelSpec | None = None

    def __post_init__(self) -> None:
        """Require an aggregate label when management is enabled."""
        if self.enabled != (self.failing is not None):
            message = "labels.enabled and labels.failing must be configured together"
            raise ValueError(message)


@dataclass(frozen=True)
class Node:
    """Describe one independently executed graph operation."""

    id: str
    title: str
    step: Step
    profile: str = "default"
    needs: tuple[str, ...] = ()
    result: ResultAdapter = ResultAdapter()
    policy: NodePolicy = NodePolicy()
    failing_label: LabelSpec | None | bool = None
    environment: Mapping[str, str] = field(default_factory=dict)
    timeout_minutes: int | None = None
    events: tuple[str, ...] = ()
    operation_id: str | None = None
    steps: tuple[Step, ...] = ()
    permissions: Mapping[str, str] | None = None
    after_script: tuple[str, ...] = ()
    artifact_paths: tuple[str, ...] = ()
    condition: Mapping[str, JsonValue] | None = None
    ports: Mapping[str, bool] = field(default_factory=dict)
    join_active: bool = False

    def __post_init__(self) -> None:
        """Validate node identity and local execution overrides."""
        _identifier(self.id, "node")
        _validate_routing(self)
        if self.steps and self.step != self.steps[0]:
            message = "the primary step must match the first execution step"
            raise ValueError(message)
        if not self.title:
            message = "node title must not be empty"
            raise ValueError(message)
        if len(set(self.needs)) != len(self.needs) or self.id in self.needs:
            message = f"node dependencies must be unique and exclude itself: {self.id}"
            raise ValueError(message)
        if len(set(self.events)) != len(self.events):
            message = f"node events must be unique: {self.id}"
            raise ValueError(message)
        for event in self.events:
            _identifier(event, f"node {self.id} event")
        if self.timeout_minutes is not None and not (
            1 <= self.timeout_minutes <= MAX_TIMEOUT_MINUTES
        ):
            message = "node timeout must be between 1 and 360 minutes"
            raise ValueError(message)
        _validate_after_script(self.after_script, f"node {self.id}")
        _validate_artifact_paths(self.artifact_paths, f"node {self.id}")


@dataclass(frozen=True)
class Operation:
    """Own an executable contract independently of placement and scheduling."""

    id: str
    title: str
    step: Step
    profile: str = "default"
    result: ResultAdapter = ResultAdapter()
    policy: NodePolicy = NodePolicy()
    failing_label: LabelSpec | None | bool = None
    environment: Mapping[str, str] = field(default_factory=dict)
    timeout_minutes: int | None = None
    diff_only: bool = False
    steps: tuple[Step, ...] = ()
    permissions: Mapping[str, str] | None = None
    after_script: tuple[str, ...] = ()
    artifact_paths: tuple[str, ...] = ()

    def place(self, placement: FlowNode, dependencies: DependencyPolicy) -> Node:
        """Resolve this contract at a flow-local identity."""
        title = self.title if placement.id == self.id else f"{self.title} ({placement.id})"
        if len(title) > MAX_NODE_TITLE_LENGTH:
            message = f"flow placement title exceeds the result protocol limit: {placement.id}"
            raise ValueError(message)
        return Node(
            id=placement.id,
            title=title,
            step=self.step,
            profile=self.profile,
            needs=placement.needs if dependencies is DependencyPolicy.GRAPH else (),
            result=self.result,
            policy=self.policy,
            failing_label=self.failing_label,
            environment=self.environment,
            timeout_minutes=self.timeout_minutes,
            operation_id=self.id,
            steps=self.steps,
            permissions=self.permissions,
            after_script=self.after_script,
            artifact_paths=self.artifact_paths,
            condition=placement.condition,
            ports=placement.ports,
            join_active=placement.join_active,
        )


@dataclass(frozen=True)
class FlowNode:
    """Place an operation and its dependencies in exactly one flow."""

    id: str
    operation: str
    needs: tuple[str, ...] = ()
    condition: Mapping[str, JsonValue] | None = None
    ports: Mapping[str, bool] = field(default_factory=dict)
    join_active: bool = False


@dataclass(frozen=True)
class ReusePolicy:
    """Attest a check's complete snapshot inputs and bound evidence age in seconds."""

    inputs: tuple[str, ...]
    environment: str
    max_age: int

    def __post_init__(self) -> None:
        """Keep the snapshot declaration bounded, literal and unambiguous."""
        count = len(self.inputs)
        if not 1 <= count <= MAX_REUSE_INPUTS or len(set(self.inputs)) != count:
            message = f"reuse inputs must contain 1 to {MAX_REUSE_INPUTS} unique paths"
            raise ValueError(message)
        for path in self.inputs:
            if len(path) > MAX_REUSE_PATH_LENGTH or not re.fullmatch(REUSE_INPUT_PATTERN, path):
                message = "reuse inputs require safe repository-relative files or directory/**"
                raise ValueError(message)
        if not re.fullmatch(REUSE_ENVIRONMENT_PATTERN, self.environment):
            message = "reuse environment must be a literal identifier of at most 128 characters"
            raise ValueError(message)
        if self.max_age % _SECONDS_PER_DAY or not 0 < self.max_age <= _MAX_REUSE_AGE:
            message = "reuse max-age must be 1d to 30d"
            raise ValueError(message)


@dataclass(frozen=True)
class Flow:
    """Own membership, trigger, scheduling and presentation for an execution."""

    id: str
    trigger: str
    nodes: tuple[FlowNode, ...]
    dependencies: DependencyPolicy = DependencyPolicy.GRAPH
    presentation: str = "none"
    branches: tuple[str, ...] = ()
    concurrency: str | None = None
    reuse: Mapping[str, ReusePolicy] = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderConfiguration:
    """Carry one provider name and its opaque validated-by-provider configuration."""

    name: str
    values: Mapping[str, JsonValue] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Validate only the platform-independent provider identity."""
        _identifier(self.name, "provider")


@dataclass(frozen=True)
class Graph:
    """Represent a validated provisional Quality Graph declaration."""

    provider: ProviderConfiguration
    profiles: tuple[Profile, ...]
    nodes: tuple[Node, ...] = ()
    labels: LabelPolicy = LabelPolicy()
    administrator_roles: tuple[str, ...] = ("admin",)
    version: int = 0
    execution: Mapping[str, DependencyPolicy] = field(default_factory=dict)
    operations: tuple[Operation, ...] = ()
    flows: tuple[Flow, ...] = ()
    flow_id: str | None = None

    def __post_init__(self) -> None:
        """Validate cross-reference, graph, and governance invariants."""
        if self.version != 0:
            message = f"unsupported graph version: {self.version}"
            raise ValueError(message)
        profiles = _unique_profiles(self.profiles)
        nodes = _unique_nodes(self.nodes)
        _validate_profile_references(self.profiles, profiles)
        _validate_node_references(self.nodes, profiles, nodes)
        for event in self.execution:
            _identifier(event, "execution event")
        _validate_administrator_roles(self.administrator_roles)
        if self.operations or self.flows:
            _validate_flows(self)

    def for_flow(self, flow_id: str) -> Graph:
        """Resolve a flow's placements without changing the reusable operations."""
        flow = next((item for item in self.flows if item.id == flow_id), None)
        if flow is None:
            message = f"unknown flow: {flow_id}"
            raise ValueError(message)
        operations = {operation.id: operation for operation in self.operations}
        nodes = _resolve_flow_nodes(flow, operations, flow.dependencies)
        return replace(self, nodes=nodes, operations=(), flows=(), flow_id=flow.id)

    def expanded_profiles(self, defaults: ProfileDefaults | None = None) -> dict[str, Profile]:
        """Return profiles with inheritance resolved in declaration order."""
        defaults = defaults or ProfileDefaults()
        source = {
            profile.id: replace(
                profile,
                runner=(
                    profile.runner
                    if profile.extends or profile.runner is not None
                    else defaults.runner
                ),
                permissions=(
                    defaults.permissions
                    if not profile.extends and profile.permissions is None
                    else profile.permissions
                ),
            )
            for profile in self.profiles
        }
        expanded: dict[str, Profile] = {}

        parents = {key: (value.extends,) if value.extends else () for key, value in source.items()}
        for key in TopologicalSorter(parents).static_order():
            profile = source[key]
            if profile.extends is None:
                result = profile
            else:
                parent = expanded[profile.extends]
                result = replace(
                    profile,
                    setup=(*parent.setup, *profile.setup),
                    environment={**parent.environment, **profile.environment},
                    permissions={**(parent.permissions or {}), **(profile.permissions or {})},
                    runner=profile.runner or parent.runner,
                    timeout_minutes=profile.timeout_minutes or parent.timeout_minutes,
                    container=profile.container or parent.container,
                    services={**parent.services, **profile.services},
                    extends=None,
                )
            expanded[profile.id] = result
        return {key: expanded[key] for key in source}

    def node_order(self) -> tuple[str, ...]:
        """Return deterministic topological order with declaration-order ties."""
        pending = {node.id: set(node.needs) for node in self.nodes}
        order: list[str] = []
        while pending:
            ready = [node.id for node in self.nodes if node.id in pending and not pending[node.id]]
            for node_id in ready:
                order.append(node_id)
                pending.pop(node_id)
                for dependencies in pending.values():
                    dependencies.discard(node_id)
        return tuple(order)

    @classmethod
    def from_yaml(cls, source: str, read_source: Callable[[str], str] | None = None) -> Graph:
        """Load and validate a graph declaration from YAML."""
        node = yaml.compose(source, Loader=yaml.SafeLoader)
        if node is None:
            message = "qg.yaml must not be empty"
            raise ValueError(message)
        _reject_duplicate_yaml_keys(node)
        value = _narrow_yaml(cast("object", yaml.safe_load(source)), "qg.yaml")
        graph = _parse_graph(JSON.object(value, "qg.yaml"))

        def bind[T: (Node, Operation)](node: T) -> T:
            if isinstance(node.result, LuaAdapter):
                return replace(node, result=node.result.bind(read_source))
            return node

        return replace(
            graph,
            nodes=tuple(map(bind, graph.nodes)),
            operations=tuple(map(bind, graph.operations)),
        )


# pragma: no mutate start
def _parse_graph(data: dict[str, JsonValue]) -> Graph:
    _reject_unknown(
        data,
        {
            "version",
            "provider",
            "runtime",
            "execution",
            "profiles",
            "nodes",
            "labels",
            "administration",
            "operations",
            "flows",
            "dags",
        },
        "graph",
    )
    profiles = _mapping(data.get("profiles"), "profiles")
    explicit = "dags" in data or "operations" in data or "flows" in data
    if explicit and ("nodes" in data or "execution" in data):
        message = "operations/flows cannot be combined with legacy nodes/execution"
        raise ValueError(message)
    if explicit and not data.get("flows"):
        message = "explicit declarations require nonempty operations and flows"
        raise ValueError(message)
    nodes = _mapping(data.get("nodes", {}) if explicit else data.get("nodes"), "nodes")
    profiles_parsed = tuple(
        _parse_profile(name, JSON.object(value, f"profile {name}"))
        for name, value in profiles.items()
    )
    operations = tuple(
        operation
        for name, value in _mapping(data.get("operations", {}), "operations").items()
        for operation in _expand_operation(name, JSON.object(value, f"operation {name}"))
    )
    contracts = {operation.id: operation for operation in operations}
    dags = {}
    for name, value in _mapping(data.get("dags", {}), "dags").items():
        placements = _placements(JSON.object(value, f"dag {name}"), ())
        _validate_flow(Flow(name, "pull-request", placements), contracts, profiles_parsed)
        dags[name] = placements
    return Graph(
        _parse_provider(data.get("provider", "github"), data.get("runtime")),
        profiles_parsed,
        tuple(
            _parse_node(name, JSON.object(value, f"node {name}")) for name, value in nodes.items()
        ),
        _parse_labels(JSON.object(data.get("labels", {}), "labels")),
        _parse_administration(JSON.object(data.get("administration", {}), "administration")),
        JSON.integer(data.get("version"), "graph version"),
        _parse_execution(_mapping(data.get("execution", {}), "execution")),
        operations,
        tuple(
            _parse_flow(name, JSON.object(value, f"flow {name}"), dags, contracts, profiles_parsed)
            for name, value in _mapping(data.get("flows", {}), "flows").items()
        ),
    )


def _parse_provider(value: JsonValue, legacy_runtime: JsonValue) -> ProviderConfiguration:
    if isinstance(value, str):
        configuration = {} if legacy_runtime is None else {"runtime": legacy_runtime}
        return ProviderConfiguration(JSON.string(value, "provider"), configuration)
    data = JSON.object(value, "provider")
    _reject_unknown(data, {"name", "configuration"}, "provider")
    if legacy_runtime is not None:
        message = "provider configuration cannot be combined with legacy runtime"
        raise ValueError(message)
    return ProviderConfiguration(
        JSON.string(data.get("name"), "provider name"),
        _mapping(data.get("configuration", {}), "provider configuration"),
    )


def _expand_operation(name: str, data: dict[str, JsonValue]) -> tuple[Operation, ...]:
    if "items" not in data:
        return (_parse_operation(name, data),)
    _identifier(name, "operation family")
    contract = dict(data)
    items = JSON.array(contract.pop("items"), f"operation {name} items")
    if not 1 <= len(items) <= MAX_OPERATION_ITEMS:
        message = f"operation {name} requires 1 to {MAX_OPERATION_ITEMS} items"
        raise ValueError(message)
    env = _mapping(contract.get("env", {}), "operation env")
    if "QG_ITEM" in env:
        message = f"operation {name} cannot override QG_ITEM"
        raise ValueError(message)
    expanded = []
    for literal in items:
        item = JSON.string(literal, "operation item")
        _identifier(item, "operation item")
        operation = _parse_operation(
            f"{name}-{item}", {**contract, "env": {**env, "QG_ITEM": item}}
        )
        if any("QG_ITEM" in step.environment for step in operation.steps):
            message = f"operation {name} steps cannot override QG_ITEM"
            raise ValueError(message)
        if "title" in contract:
            operation = replace(operation, title=f"{operation.title} ({item})")
        path = operation.result.path
        if path is not None:
            if "{item}" not in path:
                message = f"operation {name} report path must contain {{item}}"
                raise ValueError(message)
            operation = replace(
                operation, result=replace(operation.result, path=path.replace("{item}", item))
            )
        expanded.append(operation)
    return tuple(expanded)


def _parse_operation(name: str, data: dict[str, JsonValue]) -> Operation:
    if "needs" in data or "events" in data:
        message = f"operation {name} cannot own needs or events; declare flow placements"
        raise ValueError(message)
    contract = dict(data)
    diff_only = JSON.boolean(contract.pop("diff-only", False), f"operation {name} diff-only")
    node = _parse_node(name, contract)
    return Operation(
        node.id,
        node.title,
        node.step,
        node.profile,
        node.result,
        node.policy,
        node.failing_label,
        node.environment,
        node.timeout_minutes,
        diff_only,
        node.steps,
        node.permissions,
        node.after_script,
        node.artifact_paths,
    )


def _parse_dependencies(value: JsonValue) -> tuple[tuple[str, ...], dict[str, bool]]:
    needs: list[str] = []
    ports: dict[str, bool] = {}
    for item in JSON.array(value, "needs"):
        name, separator, port = JSON.string(item, "dependency").partition(".")
        _identifier(name, "dependency")
        if separator:
            if port not in {"true", "false"}:
                message = f"invalid decision port on {name}: expected .true or .false"
                raise ValueError(message)
            ports[name] = port == "true"
        needs.append(name)
    return tuple(needs), ports


def _placement_condition(placement: dict[str, JsonValue]) -> Mapping[str, JsonValue] | None:
    if "type" not in placement:
        _reject_unknown(placement, {"operation", "needs", "join", "after-required"}, "flow node")
        return None
    if placement["type"] != "decision":
        message = "flow node type must be decision"
        raise ValueError(message)
    _reject_unknown(placement, {"type", "condition", "needs", "join"}, "decision node")
    return JSON.object(placement.get("condition"), "decision condition")


def _placements(data: dict[str, JsonValue], required: tuple[str, ...]) -> tuple[FlowNode, ...]:
    nodes: list[FlowNode] = []
    for node_id, value in data.items():
        placement = JSON.object(value, f"node {node_id}")
        condition = _placement_condition(placement)
        needs, ports = _parse_dependencies(placement.get("needs", []))
        if "join" in placement and placement["join"] != "active":
            message = "flow node join must be active"
            raise ValueError(message)
        if JSON.boolean(placement.get("after-required", False), "after-required"):
            if not required:
                message = "after-required needs a DAG with blocking checks"
                raise ValueError(message)
            needs += tuple(item for item in required if item not in needs)
        nodes.append(
            FlowNode(
                node_id,
                JSON.string(placement.get("operation", node_id), "operation reference"),
                needs,
                condition=condition,
                ports=ports,
                join_active="join" in placement,
            )
        )
    return tuple(nodes)


def _shared_nodes(
    data: dict[str, JsonValue], dags: Mapping[str, tuple[FlowNode, ...]]
) -> tuple[FlowNode, ...]:
    if "dag" not in data and "overrides" not in data:
        return ()
    name = JSON.string(data.get("dag"), "dag reference")
    if name not in dags:
        message = f"unknown DAG: {name}"
        raise ValueError(message)
    if data.get("dependencies", "graph") != "graph":
        message = "shared DAG requires graph dependencies"
        raise ValueError(message)
    overrides = _string_mapping(data.get("overrides", {}), "overrides")
    nodes = dags[name]
    if set(overrides) - {node.id for node in nodes if node.condition is None}:
        message = f"unknown override target in DAG {name}"
        raise ValueError(message)
    return tuple(replace(node, operation=overrides.get(node.id, node.operation)) for node in nodes)


def _parse_reuse(value: JsonValue) -> dict[str, ReusePolicy]:
    policies = JSON.object(value, "flow reuse")
    if not policies:
        message = "flow reuse must not be empty"
        raise ValueError(message)
    result = {}
    for key, raw in policies.items():
        _identifier(key, "reuse node")
        policy = JSON.object(raw, f"reuse {key}")
        _reject_unknown(policy, {"inputs", "environment", "max-age"}, f"reuse {key}")
        age = JSON.string(policy.get("max-age"), "reuse max-age")
        if not re.fullmatch(REUSE_AGE_PATTERN, age):
            message = "reuse max-age must be 1d to 30d"
            raise ValueError(message)
        inputs = JSON.array(policy.get("inputs"), "reuse inputs")
        result[key] = ReusePolicy(
            tuple(JSON.string(item, "reuse input") for item in inputs),
            JSON.string(policy.get("environment"), "reuse environment"),
            int(age[:-1]) * _SECONDS_PER_DAY,
        )
    return result


def _parse_flow(
    name: str,
    data: dict[str, JsonValue],
    dags: Mapping[str, tuple[FlowNode, ...]],
    contracts: Mapping[str, Operation],
    profiles: tuple[Profile, ...],
) -> Flow:
    _reject_unknown(
        data,
        {
            "trigger",
            "nodes",
            "dependencies",
            "presentation",
            "concurrency",
            "dag",
            "overrides",
            "selection",
            "reuse",
        },
        f"flow {name}",
    )
    trigger, branches = _parse_trigger(data.get("trigger"))
    shared = _shared_nodes(data, dags)
    required = tuple(
        node.id
        for node in shared
        if node.condition is None
        and node.operation in contracts
        and contracts[node.operation].policy.blocking
    )
    nodes = shared + _placements(_mapping(data.get("nodes", {}), f"flow {name} nodes"), required)
    flow = Flow(
        name,
        trigger,
        tuple(nodes),
        DependencyPolicy(
            JSON.string(
                data.get(
                    "dependencies",
                    "none" if trigger == "push" and not shared else "graph",
                ),
                "dependencies",
            )
        ),
        JSON.string(data.get("presentation", "none"), "presentation"),
        branches,
        JSON.optional_string(data.get("concurrency"), "flow concurrency"),
        _parse_reuse(data["reuse"]) if "reuse" in data else {},
    )
    selection = data.get("selection", "selective")
    if selection == "selective":
        return flow
    if selection != "full" or not shared:
        message = f"flow {name}: selection must be selective or full (full requires a shared DAG)"
        raise ValueError(message)
    _validate_flow(flow, contracts, profiles)
    return replace(flow, nodes=_full_selection(flow))


def _full_selection(flow: Flow) -> tuple[FlowNode, ...]:
    """
    Contract change selectors to their nearest real prerequisites, in needs order.

    The frontier stops at each real job. Route ancestry instead crosses jobs, so a
    false edge can only bypass a path downstream of the same selector's true port.
    Validate the original flow before contracting it; Graph validates the result.
    """
    nodes = {node.id: node for node in flow.nodes}
    frontier: dict[str, tuple[str, ...]] = {}
    routes: dict[str, set[str]] = {}
    projected: dict[str, FlowNode] = {}
    for key in TopologicalSorter({node.id: node.needs for node in flow.nodes}).static_order():
        node = nodes[key]
        active = [parent for parent in node.needs if node.ports.get(parent, True)]
        routes[key] = {selector for parent in active for selector in routes[parent]}
        for selector, port in node.ports.items():
            if not port and not (node.join_active and selector in routes[key]):
                message = (
                    f"flow {flow.id}: {selector}.false at {key} is not a bypass; "
                    "full selection requires an active join with the true route"
                )
                raise ValueError(message)
        needs = tuple(dict.fromkeys(check for parent in active for check in frontier[parent]))
        if node.condition is None:
            projected[key] = replace(node, needs=needs, ports={}, join_active=False)
            frontier[key] = (key,)
        else:
            if "changed" not in node.condition:
                message = f"flow {flow.id}: full selection cannot remove non-change decision {key}"
                raise ValueError(message)
            routes[key].add(key)
            frontier[key] = needs
    return tuple(projected[key] for key in nodes if key in projected)


def _parse_trigger(
    value: JsonValue,
) -> tuple[str, tuple[str, ...]]:
    if isinstance(value, str):
        _identifier(value, "flow trigger")
        if value == "push":
            message = "trigger must be pull-request or a push branch mapping"
            raise ValueError(message)
        return value, ()
    data = JSON.object(value, "flow trigger")
    if set(data) != {"push"}:
        message = "flow trigger must select exactly one supported event"
        raise ValueError(message)
    trigger, raw = next(iter(data.items()))
    configuration = JSON.object(raw, "trigger configuration")
    _reject_unknown(configuration, {"branches"}, "push trigger")
    branches = tuple(
        JSON.string(item, "push branch")
        for item in JSON.array(configuration.get("branches", []), "push branches")
    )
    if not branches or len(set(branches)) != len(branches) or any(not item for item in branches):
        message = "push branches must be nonempty and unique"
        raise ValueError(message)
    return trigger, branches


def _validate_flows(graph: Graph) -> None:
    missing_operations = not graph.operations and any(
        node.condition is None for flow in graph.flows for node in flow.nodes
    )
    if graph.nodes or graph.execution or missing_operations or not graph.flows:
        message = "explicit declarations require operations and flows, without nodes/execution"
        raise ValueError(message)
    operations = {operation.id: operation for operation in graph.operations}
    if len(operations) != len(graph.operations) or len({flow.id for flow in graph.flows}) != len(
        graph.flows
    ):
        message = "operation and flow identifiers must be unique"
        raise ValueError(message)
    for operation in graph.operations:
        _identifier(operation.id, "operation")
        operation.place(FlowNode(operation.id, operation.id), DependencyPolicy.GRAPH)
        if operation.profile not in {profile.id for profile in graph.profiles}:
            message = f"unknown profile for operation {operation.id}: {operation.profile}"
            raise ValueError(message)
    for flow in graph.flows:
        _validate_flow(flow, operations, graph.profiles)


def _validate_flow_settings(flow: Flow) -> None:
    _identifier(flow.id, "flow")
    _identifier(flow.trigger, "flow trigger")
    _identifier(flow.presentation, "presentation adapter")
    if not flow.nodes:
        message = f"flow {flow.id} must contain at least one node"
        raise ValueError(message)
    if flow.concurrency is not None:
        _identifier(flow.concurrency, "flow concurrency lane")


def _validate_flow(
    flow: Flow, operations: Mapping[str, Operation], profiles: tuple[Profile, ...]
) -> None:
    _validate_flow_settings(flow)
    flow.dependencies.validate(flow.nodes)
    nodes = _resolve_flow_nodes(flow, operations, DependencyPolicy.GRAPH)
    by_id = _unique_nodes(nodes)
    _validate_node_references(nodes, {profile.id: profile for profile in profiles}, by_id)
    if flow.reuse:
        _validate_reuse(flow, by_id)


def _validate_reuse(flow: Flow, nodes: Mapping[str, Node]) -> None:
    if flow.trigger != "release-train" or flow.dependencies is not DependencyPolicy.GRAPH:
        message = "reuse requires a release-train flow with graph dependencies"
        raise ValueError(message)
    if len(flow.reuse) > MAX_REUSE_NODES:
        message = f"reuse supports at most {MAX_REUSE_NODES} checks per flow"
        raise ValueError(message)
    for key in flow.reuse:
        node = nodes.get(key)
        if node is None or node.condition is not None:
            message = f"flow {flow.id}: reuse requires an executable placement: {key}"
            raise ValueError(message)
        if (
            not node.policy.blocking
            or node.policy.blocking_severities != (Severity.ERROR,)
            or node.result != ResultAdapter()
            or node.artifact_paths
            or node.after_script
        ):
            message = f"reuse {key} requires a blocking exit-code check without reports or cleanup"
            raise ValueError(message)
        _validate_snapshot_command(node)


def _validate_snapshot_command(node: Node) -> None:
    """Reject visible dynamic inputs; authors still attest purity of the program itself."""
    command = (node.step.run or "").strip()
    executable = re.match(r"(?:[a-zA-Z0-9._+@/-]*/)?([a-zA-Z0-9._+@-]+)(?:\s|$)", command)
    if (
        executable is None
        or executable.group(1) in {"git", "date", "curl", "wget"}
        or node.steps
        or node.step.arguments
        or node.step.shell not in (None, "sh", "bash")
        or re.search(r"[\r\n$`;&|<>]", command)
    ):
        message = f"reuse {node.id} requires a single deterministic run command"
        raise ValueError(message)


def _resolve_flow_nodes(
    flow: Flow, operations: Mapping[str, Operation], dependencies: DependencyPolicy
) -> tuple[Node, ...]:
    resolved: list[Node] = []
    for node in flow.nodes:
        if node.condition is not None:
            if node.operation != node.id:
                message = f"decision {node.id} cannot reference an operation"
                raise ValueError(message)
            operation = Operation(node.id, node.id.replace("-", " ").title(), Step(run=":"))
        elif node.operation in operations:
            operation = operations[node.operation]
        else:
            message = f"unknown operation in flow {flow.id}: {node.operation}"
            raise ValueError(message)
        if operation.diff_only and flow.trigger != "pull-request":
            message = f"diff-only operation must remain PR-only: {operation.id}"
            raise ValueError(message)
        resolved.append(operation.place(node, dependencies))
    return tuple(resolved)


def _parse_profile(name: str, data: dict[str, JsonValue]) -> Profile:
    known = {
        "extends",
        "runner",
        "setup",
        "env",
        "permissions",
        "timeout-minutes",
        "container",
        "services",
    }
    _reject_unknown(data, known, f"profile {name}")
    return Profile(
        name,
        JSON.optional_string(data.get("extends"), f"profile {name} parent"),
        JSON.optional_string(data.get("runner"), f"profile {name} runner"),
        tuple(
            _parse_step(JSON.object(value, f"profile {name} setup step"))
            for value in JSON.array(data.get("setup", []), f"profile {name} setup")
        ),
        _string_mapping(data.get("env", {}), f"profile {name} env"),
        _string_mapping(data["permissions"], f"profile {name} permissions")
        if "permissions" in data
        else None,
        JSON.optional_integer(data.get("timeout-minutes"), f"profile {name} timeout"),
        JSON.optional_string(data.get("container"), f"profile {name} container"),
        _mapping(data.get("services", {}), f"profile {name} services"),
    )


def _parse_node(name: str, data: dict[str, JsonValue]) -> Node:
    known = {
        "title",
        "profile",
        "needs",
        "events",
        "run",
        "uses",
        "with",
        "env",
        "working-directory",
        "shell",
        "results",
        "policy",
        "label",
        "timeout-minutes",
        "steps",
        "permissions",
        "after-script",
        "artifacts",
    }
    _reject_unknown(data, known, f"node {name}")
    steps = _parse_execution_steps(data)
    return Node(
        name,
        JSON.string(data.get("title", name.replace("-", " ").title()), f"node {name} title"),
        steps[0] if steps else _parse_step(data),
        JSON.string(data.get("profile", "default"), f"node {name} profile"),
        tuple(
            JSON.string(value, f"node {name} dependency")
            for value in JSON.array(data.get("needs", []), f"node {name} needs")
        ),
        _parse_results(JSON.object(data.get("results", {}), f"node {name} results")),
        _parse_policy(JSON.object(data.get("policy", {}), f"node {name} policy")),
        _parse_node_label(data.get("label"), f"node {name} label"),
        _string_mapping(data.get("env", {}), f"node {name} env"),
        JSON.optional_integer(data.get("timeout-minutes"), f"node {name} timeout"),
        _parse_node_events(name, data),
        steps=steps,
        permissions=_string_mapping(data["permissions"], "operation permissions")
        if "permissions" in data
        else None,
        after_script=_parse_after_script(name, data),
        artifact_paths=_parse_artifact_paths(name, data),
    )


def _parse_after_script(name: str, data: dict[str, JsonValue]) -> tuple[str, ...]:
    if "after-script" not in data:
        return ()
    commands = tuple(
        JSON.string(value, f"node {name} after-script command")
        for value in JSON.array(data["after-script"], f"node {name} after-script")
    )
    if not commands:
        message = f"node {name} after-script must not be empty"
        raise ValueError(message)
    return commands


def _parse_artifact_paths(name: str, data: dict[str, JsonValue]) -> tuple[str, ...]:
    if "artifacts" not in data:
        return ()
    artifacts = JSON.object(data["artifacts"], f"node {name} artifacts")
    _reject_unknown(artifacts, {"paths"}, f"node {name} artifacts")
    if "paths" not in artifacts:
        message = f"node {name} artifacts require a paths list"
        raise ValueError(message)
    paths = tuple(
        JSON.string(value, f"node {name} artifact path")
        for value in JSON.array(artifacts["paths"], f"node {name} artifact paths")
    )
    if not paths:
        message = f"node {name} artifact paths must not be empty"
        raise ValueError(message)
    return paths


def _parse_execution_steps(data: dict[str, JsonValue]) -> tuple[Step, ...]:
    if "steps" not in data:
        return ()
    if data.keys() & {"run", "uses", "with", "working-directory", "shell"}:
        message = "steps cannot be combined with a single run/uses contract"
        raise ValueError(message)
    steps: list[Step] = []
    for value in JSON.array(data["steps"], "execution steps"):
        step = JSON.object(value, "execution step")
        _reject_unknown(
            step,
            {"name", "run", "uses", "with", "env", "working-directory", "shell"},
            "execution step",
        )
        steps.append(_parse_step(step))
    if not steps:
        message = "execution steps must not be empty"
        raise ValueError(message)
    return tuple(steps)


def _parse_node_events(name: str, data: dict[str, JsonValue]) -> tuple[str, ...]:
    if "events" not in data:
        return ()
    values = JSON.array(data["events"], f"node {name} events")
    if not values:
        message = f"node {name} events must not be empty"
        raise ValueError(message)
    return tuple(JSON.string(value, f"node {name} event") for value in values)


def _parse_execution(data: Mapping[str, JsonValue]) -> dict[str, DependencyPolicy]:
    result: dict[str, DependencyPolicy] = {}
    for event, value in data.items():
        configuration = JSON.object(value, f"execution event {event}")
        _reject_unknown(configuration, {"dependencies"}, f"execution event {event}")
        dependency = JSON.string(
            configuration.get("dependencies", DependencyPolicy.GRAPH.value),
            f"execution event {event} dependencies",
        )
        try:
            result[event] = DependencyPolicy(dependency)
        except ValueError as error:
            message = f"unsupported dependency policy for execution event {event}: {dependency}"
            raise ValueError(message) from error
    return result


def _parse_step(data: dict[str, JsonValue]) -> Step:
    return Step(
        JSON.optional_string(data.get("name"), "step name"),
        JSON.optional_string(data.get("run"), "step run"),
        JSON.optional_string(data.get("uses"), "step action"),
        _string_mapping(data.get("with", {}), "step arguments"),
        _string_mapping(data.get("env", {}), "step env"),
        JSON.optional_string(data.get("working-directory"), "step working directory"),
        JSON.optional_string(data.get("shell"), "step shell"),
    )


def _parse_results(data: dict[str, JsonValue]) -> ResultAdapter:
    _reject_unknown(data, {kind.value for kind in AdapterKind}, "results")
    if not data:
        return ResultAdapter()
    if len(data) != 1:
        message = "results must configure exactly one adapter"
        raise ValueError(message)
    name, value = next(iter(data.items()))
    kind = AdapterKind(name)
    if kind is AdapterKind.LUA:
        config = JSON.object(value, "lua adapter")
        _reject_unknown(config, {"input", "code", "file"}, "lua adapter")
        if ("code" in config) == ("file" in config):
            message = "Lua adapter requires exactly one of code or file"
            raise ValueError(message)
        path = JSON.string(config.get("input"), "Lua input")
        if "file" in config:
            file = JSON.string(config["file"], "Lua file")
            _relative_path(file, "Lua file")
            if not file.endswith(".lua"):
                message = "Lua file must have .lua extension"
                raise ValueError(message)
            return LuaAdapter(kind, path, file=file)
        return LuaAdapter(kind, path, code=_lua_source(JSON.string(config["code"], "Lua code")))
    report_path = None if value is None else JSON.string(value, f"{name} report path")
    return ResultAdapter(kind, report_path)


def _parse_policy(data: dict[str, JsonValue]) -> NodePolicy:
    _reject_unknown(data, {"blocking", "blocking-severities", "approvals"}, "node policy")
    approvals = JSON.object(data.get("approvals", {}), "approval policy")
    _reject_unknown(approvals, {"findings", "files", "node"}, "approval policy")
    severities = tuple(
        Severity(JSON.string(value, "blocking severity"))
        for value in JSON.array(data.get("blocking-severities", ["error"]), "blocking severities")
    )
    return NodePolicy(
        JSON.boolean(data.get("blocking", True), "node blocking"),
        severities,
        ApprovalPolicy(
            JSON.boolean(approvals.get("findings", True), "finding approvals"),
            JSON.boolean(approvals.get("files", False), "file approvals"),
            JSON.boolean(approvals.get("node", False), "node approvals"),
        ),
    )


def _parse_labels(data: dict[str, JsonValue]) -> LabelPolicy:
    _reject_unknown(data, {"enabled", "failing"}, "labels")
    enabled = JSON.boolean(data.get("enabled", False), "labels enabled")
    failing = data.get("failing")
    label = _parse_label(failing, "aggregate label") if failing is not None else None
    return LabelPolicy(enabled, label)


def _parse_node_label(value: JsonValue, context: str) -> LabelSpec | None | bool:
    if value is None or isinstance(value, bool):
        return value
    return _parse_label(value, context)


def _parse_label(value: JsonValue, context: str) -> LabelSpec:
    if isinstance(value, str):
        return LabelSpec(value)
    data = JSON.object(value, context)
    _reject_unknown(data, {"name", "color", "description", "create"}, context)
    return LabelSpec(
        JSON.string(data.get("name"), f"{context} name"),
        JSON.string(data.get("color", "b60205"), f"{context} color"),
        JSON.string(data.get("description", "Quality Graph failure"), f"{context} description"),
        JSON.boolean(data.get("create", False), f"{context} create"),
    )


def _parse_administration(data: dict[str, JsonValue]) -> tuple[str, ...]:
    _reject_unknown(data, {"roles"}, "administration")
    return tuple(
        JSON.string(value, "administrator role")
        for value in JSON.array(data.get("roles", ["admin"]), "administrator roles")
    )


# pragma: no mutate end
def _visit_profiles(profiles: Mapping[str, Profile]) -> None:
    _check_cycles(
        {key: (profile.extends,) if profile.extends else () for key, profile in profiles.items()},
        "profile inheritance",
    )


def _check_cycles(edges: dict[str, tuple[str, ...]], name: str) -> None:
    try:
        TopologicalSorter(edges).prepare()
    except CycleError as error:
        message = f"{name} contains a cycle at {error.args[1][0]}"
        raise ValueError(message) from error


def _unique_profiles(profiles: tuple[Profile, ...]) -> dict[str, Profile]:
    result = {profile.id: profile for profile in profiles}
    if len(result) != len(profiles):
        message = "profile identifiers must be unique"
        raise ValueError(message)
    if "default" not in result:
        message = "a default profile is required"
        raise ValueError(message)
    return result


def _unique_nodes(nodes: tuple[Node, ...]) -> dict[str, Node]:
    result = {node.id: node for node in nodes}
    if len(result) != len(nodes):
        message = "node identifiers must be unique"
        raise ValueError(message)
    return result


def _validate_profile_references(
    declared: tuple[Profile, ...], profiles: Mapping[str, Profile]
) -> None:
    for profile in declared:
        if profile.extends is not None and profile.extends not in profiles:
            message = f"unknown parent profile: {profile.extends}"
            raise ValueError(message)
    _visit_profiles(profiles)


class InvalidSelectorError(ValueError):
    """An invalid path selector, without reflecting untrusted input into diagnostics."""


def _validate_condition(node_id: str, condition: Mapping[str, JsonValue]) -> None:
    if len(condition) != 1 or not condition.keys() <= {"branch", "event", "changed"}:
        message = "decision condition must select exactly one of branch, event or changed"
        raise ValueError(message)
    if "event" in condition:
        if condition["event"] not in DECISION_EVENTS:
            message = "decision event must be pull_request or push"
            raise ValueError(message)
    elif "branch" in condition:
        branch = JSON.string(condition["branch"], "decision branch")
        if len(branch) > MAX_CONDITION_LENGTH or not re.fullmatch(BRANCH_PATTERN, branch):
            message = "decision branch must be a safe literal branch name"
            raise ValueError(message)
    else:
        patterns = JSON.array(condition["changed"], "decision changed")
        if not 1 <= len(patterns) <= MAX_CHANGED_GLOBS:
            message = f"decision changed requires 1 to {MAX_CHANGED_GLOBS} globs"
            raise ValueError(message)
        seen: set[str] = set()
        for item in patterns:
            pattern = JSON.string(item, "decision changed glob")
            if (
                len(pattern) > MAX_CONDITION_LENGTH
                or not re.fullmatch(CHANGED_GLOB_PATTERN, pattern)
                or pattern in seen
            ):
                message = (
                    f"decision {node_id} condition.changed selector {len(seen) + 1}: "
                    "decision changed requires unique, safe repository-relative globs; "
                    "exclusions are not supported"
                )
                raise InvalidSelectorError(message)
            seen.add(pattern)


def _validate_routing(node: Node) -> None:
    if node.condition is not None:
        _validate_condition(node.id, node.condition)
    if node.ports.keys() - set(node.needs) or not all(
        isinstance(value, bool) for value in node.ports.values()
    ):
        message = f"node {node.id} ports must map dependencies to true or false"
        raise ValueError(message)
    if node.join_active and not node.needs:
        message = f"active join requires dependencies: {node.id}"
        raise ValueError(message)


def _validate_node_references(
    declared: tuple[Node, ...],
    profiles: Mapping[str, Profile],
    nodes: Mapping[str, Node],
) -> None:
    for node in declared:
        if node.profile not in profiles:
            message = f"unknown profile for node {node.id}: {node.profile}"
            raise ValueError(message)
        unknown = set(node.needs) - nodes.keys()
        if unknown:
            message = f"unknown dependencies for node {node.id}: {', '.join(sorted(unknown))}"
            raise ValueError(message)
        for dependency in node.needs:
            if nodes[dependency].condition is not None and dependency not in node.ports:
                message = f"decision dependency {dependency} requires a .true or .false port"
                raise ValueError(message)
            if nodes[dependency].condition is None and dependency in node.ports:
                message = f"only decision dependencies have ports: {dependency}"
                raise ValueError(message)
    _visit_nodes(nodes)


def _validate_administrator_roles(roles: tuple[str, ...]) -> None:
    if not roles or set(roles) - ADMIN_ROLES:
        message = "administrator roles must use admin, maintain, or write"
        raise ValueError(message)
    if len(set(roles)) != len(roles):
        message = "administrator roles must not contain duplicates"
        raise ValueError(message)


def _visit_nodes(nodes: Mapping[str, Node]) -> None:
    _check_cycles({key: node.needs for key, node in nodes.items()}, "graph")


def _reject_duplicate_yaml_keys(node: yaml.Node) -> None:
    if isinstance(node, yaml.MappingNode):
        observed: set[str] = set()
        for key, value in node.value:
            if not isinstance(key, yaml.ScalarNode):
                message = "YAML mapping keys must be strings"
                raise TypeError(message)
            if key.value in observed:
                message = f"duplicate YAML key: {key.value}"
                raise ValueError(message)
            observed.add(key.value)
            _reject_duplicate_yaml_keys(value)
    elif isinstance(node, yaml.SequenceNode):
        for value in node.value:
            _reject_duplicate_yaml_keys(value)


def _narrow_yaml(value: object, context: str) -> JsonValue:
    if value is None or isinstance(value, bool | float | int | str):
        return value
    if isinstance(value, list):
        return [_narrow_yaml(item, context) for item in value]
    if isinstance(value, dict):
        result: dict[str, JsonValue] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                message = f"{context} mapping keys must be strings"
                raise TypeError(message)
            result[key] = _narrow_yaml(item, context)
        return result
    message = f"{context} contains unsupported YAML value: {type(value).__name__}"
    raise TypeError(message)


def _mapping(value: JsonValue, context: str) -> dict[str, JsonValue]:
    return JSON.object(value, context)


def _string_mapping(value: JsonValue, context: str) -> dict[str, str]:
    return {
        key: JSON.string(item, f"{context}.{key}") for key, item in _mapping(value, context).items()
    }


def _reject_unknown(data: Mapping[str, JsonValue], known: Iterable[str], context: str) -> None:
    unknown = sorted(data.keys() - set(known))
    if unknown:
        message = f"{context} contains unknown fields: {', '.join(unknown)}"
        raise ValueError(message)


def _identifier(value: str, context: str) -> None:
    if NODE_ID_RE.fullmatch(value) is None:
        message = f"invalid {context} identifier: {value}"
        raise ValueError(message)


def _relative_path(value: str, context: str) -> None:
    if not value or value.startswith(("/", "\\")) or ".." in value.replace("\\", "/").split("/"):
        message = f"{context} path must be repository-relative"
        raise ValueError(message)


def _validate_after_script(commands: tuple[str, ...], context: str) -> None:
    """Keep declared cleanup bounded and nonempty while ignoring cleanup proof."""
    if len(commands) > MAX_AFTER_SCRIPT_COMMANDS:
        message = (
            f"{context} after-script must contain at most {MAX_AFTER_SCRIPT_COMMANDS} commands"
        )
        raise ValueError(message)
    if any(not command.strip() for command in commands):
        message = f"{context} after-script commands must not be empty"
        raise ValueError(message)


def _validate_artifact_paths(paths: tuple[str, ...], context: str) -> None:
    """Declare a bounded, unique, literal list of additional report paths."""
    if len(paths) > MAX_ARTIFACT_PATHS:
        message = f"{context} artifact paths must contain at most {MAX_ARTIFACT_PATHS} entries"
        raise ValueError(message)
    if len(set(paths)) != len(paths):
        message = f"{context} artifact paths must be unique"
        raise ValueError(message)
    for path in paths:
        _artifact_path(path, f"{context} artifact path")


def _artifact_path(value: str, context: str) -> None:
    segments = value.split("/")
    if (
        not value
        or value.startswith("/")
        or "\\" in value
        or any(not segment or segment in {".", ".."} for segment in segments)
    ):
        message = f"{context} must be a relative POSIX path without traversal"
        raise ValueError(message)
    if any(character in value for character in "*?[]"):
        message = f"{context} must not contain glob wildcards"
        raise ValueError(message)
    if value == ".qg" or value.startswith(".qg/"):
        message = f"{context} cannot use the reserved .qg result namespace"
        raise ValueError(message)

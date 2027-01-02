"""Generate published JSON Schemas from protocol invariants."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, cast

from quality_graph_core.graph import (
    BRANCH_PATTERN,
    CHANGED_GLOB_PATTERN,
    DECISION_EVENTS,
    MAX_CHANGED_GLOBS,
    MAX_CONDITION_LENGTH,
    MAX_REUSE_INPUTS,
    MAX_REUSE_NODES,
    MAX_REUSE_PATH_LENGTH,
    REUSE_AGE_PATTERN,
    REUSE_ENVIRONMENT_PATTERN,
    REUSE_INPUT_PATTERN,
)
from quality_graph_core.result import MAX_CONTROLS, MAX_FINDINGS

if TYPE_CHECKING:
    from quality_graph_core.result import JsonValue

_ARTIFACT_PATH_SEGMENT = r"(?!\.{1,2}(?:/|$))[^/*?\[\]\\]+"
_ARTIFACT_PATH_PATTERN = rf"^(?!\.qg(?:/|$)){_ARTIFACT_PATH_SEGMENT}(?:/{_ARTIFACT_PATH_SEGMENT})*$"


def _object_schema(
    properties: dict[str, JsonValue],
    required: tuple[str, ...],
) -> dict[str, JsonValue]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


def _string_schema(
    *,
    minimum: int = 0,
    maximum: int | None = None,
    pattern: str | None = None,
    enum: tuple[str, ...] = (),
) -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {"type": "string", "minLength": minimum}
    if maximum is not None:
        result["maxLength"] = maximum
    if pattern is not None:
        result["pattern"] = pattern
    if enum:
        result["enum"] = list(enum)
    return result


def _array_schema(item: JsonValue, maximum: int) -> dict[str, JsonValue]:
    return {"type": "array", "items": item, "maxItems": maximum}


def result_schema_value() -> dict[str, JsonValue]:
    """Return the provisional result protocol JSON Schema."""
    source_location = _object_schema(
        {
            "path": _string_schema(
                minimum=1,
                maximum=4_096,
                pattern=r"^(?!/)(?!.*(?:^|/)\.\.(?:/|$))[^\\]+$",
            ),
            "startLine": {"type": "integer", "minimum": 1},
            "endLine": {"type": "integer", "minimum": 1},
            "startColumn": {"type": "integer", "minimum": 1},
            "endColumn": {"type": "integer", "minimum": 1},
        },
        ("path", "startLine", "endLine"),
    )
    metric = _object_schema(
        {
            "label": _string_schema(minimum=1, maximum=100),
            "value": _string_schema(maximum=500),
        },
        ("label", "value"),
    )
    finding = _object_schema(
        {
            "id": _string_schema(
                minimum=1,
                maximum=255,
                pattern=r"^[a-z0-9][a-z0-9._:-]{0,254}$",
            ),
            "severity": _string_schema(enum=("notice", "warning", "error")),
            "message": _string_schema(minimum=1, maximum=1_000),
            "ruleId": _string_schema(maximum=255),
            "documentationUrl": {"type": "string", "format": "uri"},
            "fingerprint": _string_schema(maximum=512),
            "location": {"$ref": "#/$defs/sourceLocation"},
            "group": _string_schema(maximum=255),
        },
        ("id", "severity", "message"),
    )
    annotation = _object_schema(
        {
            "level": _string_schema(enum=("notice", "warning", "error")),
            "message": _string_schema(minimum=1, maximum=1_000),
            "location": {"$ref": "#/$defs/sourceLocation"},
            "title": _string_schema(maximum=255),
        },
        ("level", "message", "location"),
    )
    diagnostic = _object_schema(
        {
            "kind": _string_schema(enum=("command", "adapter", "protocol", "infrastructure")),
            "message": _string_schema(minimum=1, maximum=1_000),
            "detail": _string_schema(maximum=20_000),
        },
        ("kind", "message", "detail"),
    )
    control = _object_schema(
        {
            "kind": _string_schema(enum=("finding", "file", "node")),
            "target": _string_schema(minimum=1, maximum=4_096),
            "checked": {"type": "boolean"},
        },
        ("kind", "target", "checked"),
    )
    provenance = _object_schema(
        {
            "repository": _string_schema(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"),
            "pullRequest": {"type": "integer", "minimum": 1},
            "headSha": _string_schema(pattern=r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$"),
            "workflowRunId": {"type": "integer", "minimum": 0},
            "runAttempt": {"type": "integer", "minimum": 1},
            "graphDigest": _string_schema(pattern=r"^[0-9a-f]{64}$"),
            "flowId": _string_schema(pattern=r"^[a-z][a-z0-9-]{0,62}$"),
            "operationId": _string_schema(pattern=r"^[a-z][a-z0-9-]{0,62}$"),
        },
        ("repository", "headSha", "workflowRunId", "runAttempt", "graphDigest"),
    )
    provenance["dependentRequired"] = {"flowId": ["operationId"], "operationId": ["flowId"]}
    properties: dict[str, JsonValue] = {
        "schemaVersion": {"const": 0},
        "nodeId": _string_schema(pattern=r"^[a-z][a-z0-9-]{0,62}$"),
        "title": _string_schema(minimum=1, maximum=255),
        "status": _string_schema(
            enum=("waiting", "in_progress", "passed", "failed", "skipped", "cancelled")
        ),
        "failureKind": _string_schema(
            enum=("quality", "command", "adapter", "protocol", "cancellation", "infrastructure")
        ),
        "summary": _string_schema(maximum=200_000),
        "metrics": _array_schema({"$ref": "#/$defs/metric"}, 100),
        "findings": _array_schema({"$ref": "#/$defs/finding"}, MAX_FINDINGS),
        "annotations": _array_schema({"$ref": "#/$defs/annotation"}, 10_000),
        "diagnostics": _array_schema({"$ref": "#/$defs/diagnostic"}, 100),
        "controls": _array_schema({"$ref": "#/$defs/control"}, MAX_CONTROLS),
        "omittedFindings": {"type": "integer", "minimum": 0},
        "notes": _array_schema(_string_schema(minimum=1, maximum=1_000), 100),
        "provenance": {"$ref": "#/$defs/provenance"},
    }
    schema = _object_schema(
        properties,
        (
            "schemaVersion",
            "nodeId",
            "title",
            "status",
            "summary",
            "metrics",
            "findings",
            "annotations",
            "diagnostics",
            "controls",
            "notes",
            "provenance",
        ),
    )
    schema.update(
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": "https://github.com/alchemmist/quality-graph/blob/main/schemas/result-v0.schema.json",
            "title": "Quality Graph Result v0",
            "$defs": {
                "sourceLocation": source_location,
                "metric": metric,
                "finding": finding,
                "annotation": annotation,
                "diagnostic": diagnostic,
                "control": control,
                "provenance": provenance,
            },
            "allOf": [
                {
                    "if": {
                        "properties": {
                            "status": {"enum": ["failed", "cancelled"]},
                        },
                        "required": ["status"],
                    },
                    "then": {"required": ["failureKind"]},
                    "else": {"not": {"required": ["failureKind"]}},
                }
            ],
        }
    )
    return schema


def gitlab_result_schema_value() -> dict[str, JsonValue]:
    """Describe GitLab results with native project, pipeline and job identity."""
    schema = result_schema_value()
    schema["$id"] = (
        "https://github.com/alchemmist/quality-graph/blob/main/schemas/result-v1.schema.json"
    )
    schema["title"] = "Quality Graph Result v1"
    properties = cast("dict[str, JsonValue]", schema["properties"])
    properties["schemaVersion"] = {"const": 1}
    definitions = cast("dict[str, JsonValue]", schema["$defs"])
    provenance = _object_schema(
        {
            "provider": {"const": "gitlab"},
            "serverUrl": {"type": "string", "format": "uri"},
            "projectId": {"type": "integer", "minimum": 1},
            "targetProjectId": {"type": "integer", "minimum": 1},
            "mergeRequest": {"type": "integer", "minimum": 1},
            "pipelineId": {"type": "integer", "minimum": 1},
            "jobId": {"type": "integer", "minimum": 1},
            "headSha": _string_schema(pattern=r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$"),
            "graphDigest": _string_schema(pattern=r"^[0-9a-f]{64}$"),
            "flowId": _string_schema(pattern=r"^[a-z][a-z0-9-]{0,62}$"),
            "operationId": _string_schema(pattern=r"^[a-z][a-z0-9-]{0,62}$"),
        },
        ("provider", "serverUrl", "projectId", "pipelineId", "jobId", "headSha", "graphDigest"),
    )
    provenance["dependentRequired"] = {
        "flowId": ["operationId"],
        "operationId": ["flowId"],
        "targetProjectId": ["mergeRequest"],
        "mergeRequest": ["targetProjectId"],
    }
    definitions["provenance"] = provenance
    return schema


def result_schema_json(version: int = 0) -> str:
    """Serialize the result JSON Schema deterministically."""
    if version not in {0, 1}:
        message = f"unsupported result schema version: {version}"
        raise ValueError(message)
    schema = result_schema_value() if version == 0 else gitlab_result_schema_value()
    return json.dumps(schema, indent=2, sort_keys=True) + "\n"


def graph_schema_value() -> dict[str, JsonValue]:
    """Return the provisional graph declaration JSON Schema."""
    identifier = _string_schema(pattern=r"^[a-z][a-z0-9-]{0,62}$")
    event_selection = _array_schema(identifier, 100)
    event_selection.update({"minItems": 1, "uniqueItems": True})
    execution_event = _object_schema(
        {
            "dependencies": _string_schema(enum=("graph", "none")),
        },
        (),
    )
    provider_configuration: dict[str, JsonValue] = {
        "type": "object",
        "properties": {
            "default-branch": _string_schema(minimum=1, maximum=255),
            "merge": _object_schema({"required": {"type": "boolean"}}, ()),
        },
        "additionalProperties": True,
    }
    string_mapping: dict[str, JsonValue] = {
        "type": "object",
        "additionalProperties": {"type": "string"},
    }
    step = _object_schema(
        {
            "name": _string_schema(minimum=1),
            "run": _string_schema(minimum=1),
            "uses": _string_schema(minimum=1),
            "with": string_mapping,
            "env": string_mapping,
            "working-directory": _string_schema(minimum=1),
            "shell": _string_schema(minimum=1),
        },
        (),
    )
    step["oneOf"] = [
        {"required": ["run"], "not": {"required": ["uses"]}},
        {"required": ["uses"], "not": {"required": ["run"]}},
    ]
    profile = _object_schema(
        {
            "extends": identifier,
            "runner": _string_schema(minimum=1),
            "setup": _array_schema({"$ref": "#/$defs/step"}, 100),
            "env": string_mapping,
            "permissions": {
                "type": "object",
                "additionalProperties": {"type": "string"},
            },
            "timeout-minutes": {"type": "integer", "minimum": 1, "maximum": 360},
            "container": _string_schema(minimum=1),
            "services": {"type": "object"},
        },
        (),
    )
    result_adapters: dict[str, JsonValue] = {
        "type": "object",
        "properties": {
            "exit-code": {
                "oneOf": [{"type": "null"}, _string_schema(minimum=1)],
            },
            "native": _string_schema(minimum=1),
            "sarif": _string_schema(minimum=1),
            "lua": {
                "oneOf": [
                    _object_schema(
                        {"input": _string_schema(minimum=1), key: _string_schema(minimum=1)},
                        ("input", key),
                    )
                    for key in ("code", "file")
                ]
            },
            "junit": _string_schema(minimum=1),
        },
        "additionalProperties": False,
        "minProperties": 1,
        "maxProperties": 1,
    }
    artifact_path = _string_schema(
        minimum=1,
        maximum=4_096,
        pattern=_ARTIFACT_PATH_PATTERN,
    )
    approvals = _object_schema(
        {
            "findings": {"type": "boolean"},
            "files": {"type": "boolean"},
            "node": {"type": "boolean"},
        },
        (),
    )
    policy = _object_schema(
        {
            "blocking": {"type": "boolean"},
            "blocking-severities": _array_schema(
                {"enum": ["notice", "warning", "error"]},
                3,
            ),
            "approvals": approvals,
        },
        (),
    )
    label = _object_schema(
        {
            "name": _string_schema(minimum=1, maximum=50),
            "color": _string_schema(pattern=r"^[0-9a-fA-F]{6}$"),
            "description": _string_schema(maximum=100),
            "create": {"type": "boolean"},
        },
        ("name",),
    )
    node_properties = dict(cast("dict[str, JsonValue]", step["properties"]))
    node_properties.update(
        {
            "title": _string_schema(minimum=1, maximum=255),
            "profile": identifier,
            "needs": _array_schema(identifier, 1_000),
            "events": event_selection,
            "results": result_adapters,
            "policy": policy,
            "label": {
                "oneOf": [
                    {"type": "boolean"},
                    {"type": "string", "minLength": 1, "maxLength": 50},
                    {"$ref": "#/$defs/label"},
                ]
            },
            "timeout-minutes": {"type": "integer", "minimum": 1, "maximum": 360},
            "steps": {"type": "array", "minItems": 1, "items": {"$ref": "#/$defs/step"}},
            "permissions": string_mapping,
            "after-script": {
                **_array_schema(_string_schema(minimum=1), 100),
                "minItems": 1,
            },
            "artifacts": _object_schema(
                {
                    "paths": {
                        **_array_schema(artifact_path, 100),
                        "minItems": 1,
                        "uniqueItems": True,
                    }
                },
                ("paths",),
            ),
        }
    )
    node = _object_schema(node_properties, ())
    node["oneOf"] = [
        {"required": ["run"], "not": {"anyOf": [{"required": ["uses"]}, {"required": ["steps"]}]}},
        {"required": ["uses"], "not": {"anyOf": [{"required": ["run"]}, {"required": ["steps"]}]}},
        {
            "required": ["steps"],
            "not": {
                "anyOf": [
                    {"required": [key]}
                    for key in ("run", "uses", "with", "shell", "working-directory")
                ]
            },
        },
    ]
    labels = _object_schema(
        {
            "enabled": {"type": "boolean"},
            "failing": {
                "oneOf": [
                    {"type": "string", "minLength": 1, "maxLength": 50},
                    {"$ref": "#/$defs/label"},
                ]
            },
        },
        (),
    )
    labels["if"] = {"properties": {"enabled": {"const": True}}}
    labels["then"] = {"required": ["failing"]}
    schema = _object_schema(
        {
            "version": {"const": 0},
            "provider": {
                "oneOf": [
                    identifier,
                    _object_schema(
                        {
                            "name": identifier,
                            "configuration": provider_configuration,
                        },
                        ("name",),
                    ),
                ]
            },
            "runtime": {"type": "object"},
            "execution": {
                "type": "object",
                "propertyNames": identifier,
                "additionalProperties": execution_event,
                "maxProperties": 100,
            },
            "profiles": {
                "type": "object",
                "propertyNames": identifier,
                "additionalProperties": {"$ref": "#/$defs/profile"},
                "required": ["default"],
            },
            "nodes": {
                "type": "object",
                "propertyNames": identifier,
                "additionalProperties": {"$ref": "#/$defs/node"},
                "minProperties": 1,
            },
            "labels": labels,
            "administration": _object_schema(
                {
                    "roles": _array_schema(
                        {"enum": ["admin", "maintain", "write"]},
                        3,
                    )
                },
                (),
            ),
        },
        ("version", "profiles"),
    )
    schema.update(
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": "https://github.com/alchemmist/quality-graph/blob/main/schemas/graph-v0.schema.json",
            "title": "Quality Graph Declaration v0",
            "$defs": {"step": step, "profile": profile, "label": label, "node": node},
        }
    )
    operation_properties = dict(node_properties)
    operation_properties.pop("needs")
    operation_properties.pop("events")
    operation_properties["diff-only"] = {"type": "boolean"}
    operation_properties["items"] = {
        **_array_schema(identifier, 64),
        "minItems": 1,
        "uniqueItems": True,
    }
    operation = _object_schema(operation_properties, ())
    operation["oneOf"] = node["oneOf"]
    properties = cast("dict[str, JsonValue]", schema["properties"])
    properties["operations"] = {
        "type": "object",
        "propertyNames": identifier,
        "additionalProperties": {"$ref": "#/$defs/operation"},
    }
    properties["dags"] = {
        "type": "object",
        "propertyNames": identifier,
        "additionalProperties": _placements_schema(identifier, gate=False),
    }
    properties["flows"] = {
        "type": "object",
        "minProperties": 1,
        "propertyNames": identifier,
        "additionalProperties": {"$ref": "#/$defs/flow"},
    }
    decisions_only: dict[str, JsonValue] = {"additionalProperties": {"$ref": "#/$defs/decision"}}
    schema["oneOf"] = [
        {
            "required": ["nodes"],
            "not": {
                "anyOf": [
                    {"required": ["operations"]},
                    {"required": ["flows"]},
                    {"required": ["dags"]},
                ]
            },
        },
        {
            "required": ["flows"],
            "not": {"anyOf": [{"required": ["nodes"]}, {"required": ["execution"]}]},
            "if": {"properties": {"operations": {"maxProperties": 0}}},
            "then": {
                "properties": {
                    "dags": {"additionalProperties": decisions_only},
                    "flows": {
                        "additionalProperties": {"properties": {"nodes": decisions_only}},
                    },
                }
            },
        },
    ]
    definitions = cast("dict[str, JsonValue]", schema["$defs"])
    definitions.update(
        {
            "operation": operation,
            "flow": _flow_schema(identifier),
            "decision": _decision_schema(),
            "dependency": _string_schema(pattern=r"^[a-z][a-z0-9-]{0,62}(?:\.(?:true|false))?$"),
        }
    )
    return schema


def _reuse_schema(identifier: dict[str, JsonValue]) -> dict[str, JsonValue]:
    inputs = _array_schema(
        _string_schema(maximum=MAX_REUSE_PATH_LENGTH, pattern=REUSE_INPUT_PATTERN),
        MAX_REUSE_INPUTS,
    )
    inputs.update({"minItems": 1, "uniqueItems": True})
    return {
        "type": "object",
        "minProperties": 1,
        "maxProperties": MAX_REUSE_NODES,
        "propertyNames": identifier,
        "additionalProperties": _object_schema(
            {
                "inputs": inputs,
                "environment": _string_schema(pattern=REUSE_ENVIRONMENT_PATTERN),
                "max-age": _string_schema(pattern=REUSE_AGE_PATTERN),
            },
            ("inputs", "environment", "max-age"),
        ),
    }


def _flow_schema(identifier: dict[str, JsonValue]) -> dict[str, JsonValue]:
    branches = _array_schema(_string_schema(minimum=1, maximum=255), 100)
    branches.update({"minItems": 1, "uniqueItems": True})
    trigger: dict[str, JsonValue] = {
        "oneOf": [
            _string_schema(pattern=r"^(?!push$)[a-z][a-z0-9-]{0,62}$"),
            _object_schema(
                {"push": _object_schema({"branches": branches}, ("branches",))}, ("push",)
            ),
        ]
    }
    flow = _object_schema(
        {
            "trigger": trigger,
            "dependencies": _string_schema(enum=("graph", "none")),
            "presentation": identifier,
            "concurrency": identifier,
            "dag": identifier,
            "selection": _string_schema(enum=("selective", "full")),
            "overrides": {
                "type": "object",
                "propertyNames": identifier,
                "additionalProperties": identifier,
            },
            "nodes": _placements_schema(identifier, gate=True),
            "reuse": _reuse_schema(identifier),
        },
        ("trigger",),
    )
    flow["anyOf"] = [{"required": ["nodes"]}, {"required": ["dag"]}]
    flow["if"] = {"required": ["selection"], "properties": {"selection": {"const": "full"}}}
    flow["then"] = {"required": ["dag"]}
    flow["dependentSchemas"] = {
        "reuse": {
            "properties": {
                "trigger": {"const": "release-train"},
                "dependencies": {"const": "graph"},
            }
        }
    }
    return flow


def _routing_fields() -> dict[str, JsonValue]:
    return {
        "needs": {"type": "array", "items": {"$ref": "#/$defs/dependency"}, "uniqueItems": True},
        "join": {"const": "active"},
    }


def _decision_schema() -> dict[str, JsonValue]:
    changed = _array_schema(
        _string_schema(maximum=MAX_CONDITION_LENGTH, pattern=CHANGED_GLOB_PATTERN),
        MAX_CHANGED_GLOBS,
    )
    changed.update({"minItems": 1, "uniqueItems": True})
    condition = _object_schema(
        {
            "branch": _string_schema(maximum=MAX_CONDITION_LENGTH, pattern=BRANCH_PATTERN),
            "event": _string_schema(enum=DECISION_EVENTS),
            "changed": changed,
        },
        (),
    )
    condition.update({"minProperties": 1, "maxProperties": 1})
    return _object_schema(
        {**_routing_fields(), "type": {"const": "decision"}, "condition": condition},
        ("type", "condition"),
    )


def _placements_schema(identifier: dict[str, JsonValue], *, gate: bool) -> dict[str, JsonValue]:
    fields: dict[str, JsonValue] = {**_routing_fields(), "operation": identifier}
    if gate:
        fields["after-required"] = {"type": "boolean"}
    return {
        "type": "object",
        "minProperties": 1,
        "propertyNames": identifier,
        "additionalProperties": {
            "oneOf": [_object_schema(fields, ()), {"$ref": "#/$defs/decision"}]
        },
    }


def graph_schema_json() -> str:
    """Serialize the graph declaration JSON Schema deterministically."""
    return json.dumps(graph_schema_value(), indent=2, sort_keys=True) + "\n"


def producer_schema_json() -> str:
    """Render the data-only native producer input schema."""
    schema = result_schema_value()
    properties = cast("dict[str, JsonValue]", schema["properties"])
    for name in ("nodeId", "title", "provenance", "controls", "schemaVersion"):
        properties.pop(name)
    properties["reportVersion"] = {"const": 0}
    properties["status"] = _string_schema(enum=("passed", "failed", "skipped", "cancelled"))
    schema["required"] = ["reportVersion", "status"]
    schema["$id"] = "https://quality-graph.xyz/schemas/producer-v0.schema.json"
    schema["title"] = "Quality Graph producer report v0"
    return json.dumps(schema, indent=2, sort_keys=True) + "\n"

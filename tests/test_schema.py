import json
import re

from quality_graph_core.schema import (
    graph_schema_json,
    graph_schema_value,
    result_schema_json,
    result_schema_value,
)


def test_result_schema_is_deterministic_and_describes_protocol_contract() -> None:
    serialized = result_schema_json()
    schema = json.loads(serialized)

    assert serialized == result_schema_json()
    assert schema == result_schema_value()
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["properties"]["schemaVersion"] == {"const": 0}
    assert schema["additionalProperties"] is False
    assert "failureKind" not in schema["required"]
    assert schema["allOf"][0]["then"] == {"required": ["failureKind"]}


def test_graph_schema_is_deterministic_and_describes_declaration_contract() -> None:
    serialized = graph_schema_json()
    schema = json.loads(serialized)

    assert serialized == graph_schema_json()
    assert schema == graph_schema_value()
    assert schema["properties"]["version"] == {"const": 0}
    assert schema["properties"]["profiles"]["required"] == ["default"]
    assert [item["required"] for item in schema["$defs"]["node"]["oneOf"]] == [
        ["run"],
        ["uses"],
        ["steps"],
    ]
    provider = schema["properties"]["provider"]["oneOf"][1]
    configuration = provider["properties"]["configuration"]
    assert configuration["properties"]["default-branch"]["minLength"] == 1
    assert configuration["properties"]["merge"]["properties"]["required"] == {"type": "boolean"}
    assert configuration["additionalProperties"] is True
    assert schema["$defs"]["flow"]["properties"]["concurrency"] == {
        "type": "string",
        "minLength": 0,
        "pattern": "^[a-z][a-z0-9-]{0,62}$",
    }


def test_graph_schema_describes_node_cleanup_and_artifact_paths() -> None:
    schema = graph_schema_value()

    node = schema["$defs"]["node"]["properties"]
    after_script = node["after-script"]
    assert after_script == {
        "type": "array",
        "minItems": 1,
        "maxItems": 100,
        "items": {"type": "string", "minLength": 1},
    }
    artifacts = node["artifacts"]
    assert artifacts["required"] == ["paths"]
    assert artifacts["additionalProperties"] is False
    paths = artifacts["properties"]["paths"]
    assert paths["type"] == "array"
    assert paths["minItems"] == 1
    assert paths["maxItems"] == 100
    assert paths["uniqueItems"] is True
    assert paths["items"]["minLength"] == 1
    assert paths["items"]["maxLength"] == 4096
    pattern = paths["items"]["pattern"]
    for valid in ("playwright-report", "reports/junit.xml", "report.html"):
        assert re.fullmatch(pattern, valid)
    for invalid in (
        "",
        "/abs",
        "../up",
        "./here",
        "a/",
        "a//b",
        "a\\b",
        "a*b",
        "a?b",
        ".qg",
        ".qg/results/mr/test.json",
    ):
        assert re.fullmatch(pattern, invalid) is None
    operation = schema["$defs"]["operation"]["properties"]
    assert operation["after-script"] == after_script
    assert operation["artifacts"] == artifacts


def test_graph_schema_describes_decisions_ports_and_joins_for_flows_and_dags() -> None:
    schema = graph_schema_value()
    definitions = schema["$defs"]
    decision = definitions["decision"]
    assert decision["required"] == ["type", "condition"]
    fields = decision["properties"]
    assert fields["type"] == {"const": "decision"}
    assert "operation" not in fields
    assert fields["join"] == {"const": "active"}
    condition = fields["condition"]
    assert condition["minProperties"] == condition["maxProperties"] == 1
    assert condition["additionalProperties"] is False
    assert condition["properties"]["event"]["enum"] == ["pull_request", "push"]
    pattern = condition["properties"]["changed"]["items"]["pattern"]
    assert re.fullmatch(pattern, "src/**")
    assert not re.fullmatch(pattern, "src/../file")
    dependency = definitions["dependency"]["pattern"]
    for value in ("gate", "gate.true", "gate.false"):
        assert re.fullmatch(dependency, value)
    assert not re.fullmatch(dependency, "gate.invalid")
    for placements in (
        definitions["flow"]["properties"]["nodes"],
        schema["properties"]["dags"]["additionalProperties"],
    ):
        operation, synthetic = placements["additionalProperties"]["oneOf"]
        assert synthetic == {"$ref": "#/$defs/decision"}
        assert operation["properties"]["needs"] == fields["needs"]
        assert operation["properties"]["join"] == fields["join"]

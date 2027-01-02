from __future__ import annotations

import json
import runpy
import signal
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

import pytest
import yaml
from examples.train.lease import Lane, Receipt

from qg_github.compiler import compile_graph
from quality_graph_core.graph import Graph

if TYPE_CHECKING:
    from quality_graph_core.result import JsonValue

SOURCE = Path("examples/train/qg.yaml").read_text().replace("verify", "flaky-tests")
POLICY = "waivers: {issue: 42, tests: [flaky-tests]}"
NODE = "flaky-tests"
COMMAND = '/release skip flaky-tests --run 91 --attempt 1 --reason "slow $(touch injected)"'
SHA = "a" * 40


class Step(TypedDict):
    env: dict[str, str]
    run: str


class Job(TypedDict):
    permissions: dict[str, str]
    needs: list[str]
    steps: list[Step]


def workflow(policy: str = POLICY, source: str = SOURCE) -> dict[str, Job]:
    source = source.replace("artifact: source", f"artifact: source\n      {policy}")
    project = compile_graph(Graph.from_yaml(source))
    train = next(f for f in project.files if f.path.name == "quality-graph-train.yml")
    jobs: dict[str, Job] = yaml.safe_load(train.content)["jobs"]
    return jobs


@pytest.mark.parametrize(
    "node", ["package", "accept", "qg-verified", "missing", "flaky-tests, flaky-tests"]
)
def test_waiver_policy(node: str) -> None:
    with pytest.raises(ValueError, match="root test"):
        workflow(POLICY.replace(NODE, node))


def test_reject_self_hosted_waiver() -> None:
    with pytest.raises(ValueError, match="hosted read-only"):
        workflow(source=SOURCE.replace("ubuntu-latest", "self-hosted"))


def test_opt_in_and_isolation() -> None:
    assert "qg-watchdog" not in workflow("")
    jobs = workflow()
    assert jobs["accept"]["needs"] == [NODE, "qg-admit"]
    assert "qg-watchdog" in jobs["qg-verified"]["needs"]
    assert set(jobs[NODE]["permissions"].values()) == {"read"}
    assert "LEASE_TOKEN" not in str(jobs[NODE])
    assert "checkout" not in str(jobs["qg-watchdog"])
    assert "checkout" not in str(jobs["qg-verified"])


class GitHub:
    def __init__(self) -> None:
        """Simulate a single release attempt."""
        self.permission = "admin"
        self.cancelled = False
        self.failure = ""
        self.outages = 0
        self.calls = 0
        self.signals: list[dict[str, JsonValue]] = []
        self.comment: dict[str, JsonValue] = {
            "body": COMMAND,
            "id": 87,
            "created_at": "03",
            "updated_at": "03",
            "user": {"login": "alice", "id": 5, "type": "User"},
            "issue_url": "https://api.github.com/repos/acme/demo/issues/42",
            "html_url": "https://github.com/acme/demo/issues/42#issuecomment-87",
        }

    def jobs(self) -> list[JsonValue]:
        self.calls += 1
        done = self.calls > 1
        return [
            {
                "name": f"QG release / {node}",
                "started_at": "02",
                "status": "completed" if done else "in_progress",
                "conclusion": self.failure
                if self.failure and node == "accept"
                else ("success" if done else None),
                "steps": [
                    {"name": "Run waivable test", "started_at": "02", "status": "in_progress"},
                    {
                        "name": "Collect waiver acknowledgement",
                        "conclusion": "success" if self.signals else "skipped",
                    },
                ],
            }
            for node in (NODE, "accept", "package")
        ]

    def api(self, args: list[str], *, timeout: int, env: dict[str, str]) -> bytes:
        assert env["GH_TOKEN"] == env["QG_WAIVER_AUTH"]
        assert timeout
        assert args[:2] == ["gh", "api"]
        path = args[2].removeprefix("repos/acme/demo/")
        result: JsonValue
        if path == "actions/runs/91/attempts/1/jobs?per_page=100":
            result = [{"jobs": self.jobs()}]
        elif path == "issues/42/comments?since=01&per_page=100":
            if self.outages:
                self.outages -= 1
                raise subprocess.CalledProcessError(1, args, stderr=b"API rate limit exceeded")
            result = [[self.comment, self.comment, *self.signals]]
        elif path == "issues/42/comments":
            self.signals.append(
                {"body": args[-1].removeprefix("body="), "user": {"login": "github-actions[bot]"}}
            )
            result = {}
        elif path == "actions/runs/91/cancel":
            self.cancelled = True
            result = {}
        else:
            if path == "collaborators/alice/permission" and self.permission == "missing":
                raise subprocess.CalledProcessError(1, args, output=b'{"status":"404"}')
            responses: dict[str, JsonValue] = {
                "actions/runs/91": {"head_sha": SHA, "run_attempt": 1, "run_started_at": "01"},
                "issues/42": {},
                "issues/comments/87": self.comment,
                "collaborators/alice/permission": {
                    "permission": self.permission,
                    "user": {"id": 5},
                },
            }
            result = responses[path]
        return json.dumps(result).encode()


Execute = Callable[[str], str]


@pytest.fixture
def github() -> GitHub:
    return GitHub()


@pytest.fixture
def execute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, github: GitHub) -> Execute:
    jobs = workflow()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GH_TOKEN", "read-only")
    monkeypatch.setenv("QG_WAIVER_AUTH", "supervisor")
    monkeypatch.setattr(subprocess, "check_output", github.api)
    for key, value in {
        "GITHUB_REPOSITORY": "acme/demo",
        "GITHUB_RUN_ID": "91",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_SHA": SHA,
        "GITHUB_OUTPUT": "output",
        "GITHUB_STEP_SUMMARY": "summary",
        "QG_NODE_ID": NODE,
        "QG_SCRIPT": 'test "$GH_TOKEN" = read-only && test -z "$QG_WAIVER_AUTH" || exit 1; '
        "sleep 60 & wait",
    }.items():
        monkeypatch.setenv(key, value)

    def run(job: str) -> str:
        monkeypatch.delenv("QG_POLL_WEIGHT", raising=False)
        step = jobs[job]["steps"][0 if job == "qg-watchdog" else 1]
        for key, value in step["env"].items():
            if key != "QG_SCRIPT" and not value.startswith("${{"):
                monkeypatch.setenv(key, value)
        Path("output").write_text("")
        code = (
            step["run"]
            .replace("time.sleep(poll_delay())", "pass")
            .replace("timeout=poll_delay()", "timeout=0.1")
            .replace("time.sleep(30 * 2**attempt)", "pass")
        )
        Path("step.py").write_text(code)
        previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
        try:
            runpy.run_path("step.py")
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        return Path("output").read_text().strip().partition("=")[2]

    return run


def test_same_candidate(execute: Execute, github: GitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    approved = execute("qg-watchdog")
    assert len(github.signals) == 1
    with pytest.raises(SystemExit) as stopped:
        execute(NODE)
    assert stopped.value.code == 0
    decision = Path("output").read_text().strip().partition("=")[2]
    assert decision == json.loads(approved)[NODE][1]
    monkeypatch.setenv("APPROVED", approved)
    monkeypatch.setenv("RESULTS", json.dumps({NODE: {"outputs": {"decision": decision}}}))
    candidate = {"run_id": "91", "head_sha": SHA, "artifact": {"id": 17}}
    Path("candidate.json").write_text(json.dumps(candidate))
    execute("qg-verified")
    receipt = json.loads(Path("candidate.json").read_text())
    (record,) = receipt.pop("waivers")
    assert receipt == candidate
    assert record["actor"] == "alice"
    assert record["timestamp"] == "03"
    assert record["url"] == github.comment["html_url"]
    assert "Waived by admin" in Path("summary").read_text()
    assert not Path("injected").exists()
    github.permission = "write"
    with pytest.raises(SystemExit, match="Unverified"):
        execute("qg-verified")
    monkeypatch.setenv("APPROVED", "{}")
    with pytest.raises(KeyError):
        execute("qg-verified")


@pytest.mark.parametrize(
    ("permission", "body"),
    [
        ("write", COMMAND),
        ("missing", COMMAND),
        ("admin", COMMAND + "\n"),
        ("admin", COMMAND.replace("91", "92")),
        ("admin", COMMAND.replace("attempt 1", "attempt 2")),
    ],
)
def test_rejected(execute: Execute, github: GitHub, permission: str, body: str) -> None:
    github.permission = permission
    github.comment["body"] = body
    assert execute("qg-watchdog") == "{}"
    assert not github.signals


def test_failure_wins(execute: Execute, github: GitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    github.failure = "failure"
    with pytest.raises(SystemExit, match="failed"):
        execute("qg-watchdog")
    assert github.cancelled
    assert not github.signals
    monkeypatch.setenv("QG_SCRIPT", "exit 9")
    with pytest.raises(SystemExit) as failed:
        execute(NODE)
    assert failed.value.code == 9
    assert not Path("output").read_text()
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    with pytest.raises(SystemExit, match="rerun"):
        execute("qg-watchdog")


def test_waiver_retained_on_publisher_retry() -> None:
    lane = Lane("P")
    owner = {"head_sha": SHA, "trigger": "schedule"}
    lane.admit(owner, 0)
    receipt: Receipt = {
        **owner,
        "base_sha": "P",
        "artifact": {"id": 17},
        "waivers": [{"node": NODE}],
    }
    lane.claim(receipt)
    with pytest.raises(ValueError, match="waiver evidence changed"):
        lane.claim({**owner, "base_sha": "P", "artifact": {"id": 17}})
    lane.confirmed(receipt)
    assert lane.deployed == SHA


def test_stale_and_edited_requests(execute: Execute, github: GitHub) -> None:
    github.comment.update(created_at="01", updated_at="01")
    assert execute("qg-watchdog") == "{}"
    github.calls = 0
    github.comment.update(created_at="03", updated_at="04")
    assert execute("qg-watchdog") == "{}"


def test_ordinary_completion(execute: Execute, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QG_SCRIPT", "exit 0")
    with pytest.raises(SystemExit) as result:
        execute(NODE)
    assert result.value.code == 0
    assert Path("output").read_text().strip() == "decision=passed"


def test_skipped_job_cancels_release(execute: Execute, github: GitHub) -> None:
    github.failure = "skipped"
    with pytest.raises(SystemExit, match="failed"):
        execute("qg-watchdog")
    assert github.cancelled
    assert github.calls == 1


def test_transient_api_error(execute: Execute, github: GitHub) -> None:
    github.outages = 1
    assert NODE in json.loads(execute("qg-watchdog"))


def test_rate_limit_keeps_test_running(
    execute: Execute, github: GitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    github.outages = 4
    monkeypatch.setenv(
        "QG_SCRIPT",
        'test "$GH_TOKEN" = read-only && test -z "$QG_WAIVER_AUTH" || exit 1; sleep 0.5',
    )
    with pytest.raises(SystemExit) as result:
        execute(NODE)
    assert result.value.code == 0
    assert github.outages == 1
    assert Path("output").read_text().strip() == "decision=passed"


def test_shared_polling_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = SOURCE.replace(
        "  accept:\n    run:", "  unit-tests:\n    run: true-command\n  accept:\n    run:"
    ).replace("    flaky-tests: {}", "    flaky-tests: {}\n    unit-tests: {}")
    jobs = workflow(POLICY.replace(NODE, f"{NODE}, unit-tests"), source)
    step = jobs[NODE]["steps"][1]
    assert step["env"]["QG_POLL_WEIGHT"] == "2"
    assert "GH_TOKEN" not in step["env"]
    for key, value in step["env"].items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/demo")
    monkeypatch.setenv("GITHUB_RUN_ID", "91")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_SHA", SHA)
    script = tmp_path / "budget.py"
    script.write_text(
        step["run"].partition("def authorize(")[0]
        + "\nrequests = 3\ndelays = poll_delay(), poll_delay()\n"
    )
    assert runpy.run_path(str(script))["delays"] == (72, 24)


@pytest.mark.parametrize("exit_code", [0, 9, 143])
def test_cooperative_stop(
    execute: Execute, monkeypatch: pytest.MonkeyPatch, exit_code: int
) -> None:
    approved = json.loads(execute("qg-watchdog"))
    monkeypatch.setenv("QG_SCRIPT", f"trap 'exit {exit_code}' TERM; sleep 60 & wait")
    with pytest.raises(SystemExit) as result:
        execute(NODE)
    decision = Path("output").read_text().strip()
    if exit_code == 9:
        assert result.value.code != 0
        assert not decision
    else:
        assert result.value.code == 0
        assert decision == "decision=" + approved[NODE][1]


@pytest.mark.parametrize("name", ["Run waivable test", "Collect waiver acknowledgement"])
def test_reserved_waiver_steps(name: str) -> None:
    source = SOURCE.replace(
        "- uses: actions/checkout", f"- name: {name}\n        uses: actions/checkout"
    )
    with pytest.raises(ValueError, match="reserved"):
        workflow(source=source)


def test_implicit_bash_pipeline(execute: Execute, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QG_SCRIPT", "false | true")
    with pytest.raises(SystemExit) as result:
        execute(NODE)
    assert result.value.code == 0


def test_reuse_cannot_promote_a_waived_check() -> None:
    source = (
        Path("examples/train/reuse.yaml")
        .read_text()
        .replace(
            "artifact: source", "artifact: source\n      waivers: {issue: 42, tests: [syntax]}"
        )
    )
    with pytest.raises(ValueError, match="reuse"):
        compile_graph(Graph.from_yaml(source))

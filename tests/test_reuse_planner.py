from __future__ import annotations

import json
import os
import runpy
import shlex
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from scripts.format_staged import GIT, git_output

if TYPE_CHECKING:
    from collections.abc import Callable

PLANNER = Path("packages/github/src/qg_github/reuse_planner.py.in")
WORKFLOW = ".github/workflows/quality-graph-train.yml"
IMAGE = "ubuntu24:20260405.1:Linux:X64"
Policy = dict[str, str | int | list[str]]
Snapshot = tuple[str, dict[str, str]]


def policy(*paths: str) -> Policy:
    return {"inputs": list(paths), "environment": "v1", "max_age": 3600, "contract": "a" * 64}


class Repository:
    def __init__(self, path: Path) -> None:
        """Use a bare index so unusual paths need not be representable on the host filesystem."""
        path.mkdir(parents=True)
        self.path = path
        self.git("init", "--bare")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "commit.gpgsign", "false")
        self.workflow = self.add(WORKFLOW.encode(), b"name: trusted")
        self.add(b"shared.lock", b"pinned")
        self.add(b"src/check", b"v1")
        self.add(b"web/check", b"v1")
        self.first = self.commit()

    def git(self, *args: str, data: bytes | None = None) -> str:
        return git_output(*args, cwd=self.path, data=data).decode().strip()

    def add(self, path: bytes, content: bytes, mode: str = "100644") -> str:
        oid = self.git("hash-object", "-w", "--stdin", data=content)
        self.git(
            "update-index", "-z", "--index-info", data=f"{mode} {oid}\t".encode() + path + b"\0"
        )
        return oid

    def commit(self) -> str:
        head = self.git("commit-tree", self.git("write-tree"), "-m", "snapshot")
        self.git("update-ref", f"refs/heads/{head[:12]}", head)
        return head


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repository:
    server = tmp_path / "server"
    repository = Repository(server / "acme/demo.git")
    wrapper = tmp_path / "git"
    wrapper.write_text(
        "#!/bin/sh\n"
        'test -z "$GH_TOKEN" || exit 1\n'
        'case "$*" in *fetch*) test -n "$AUTH" || exit 1; '
        'echo fetch >> "$(dirname "$0")/log";; esac\n'
        f"exec {shlex.quote(str(GIT))} -c protocol.allow=never -c protocol.file.allow=always "
        f'-c url.{server.as_uri()}/.insteadOf=https://github.com/ "$@"\n'
    )
    wrapper.chmod(0o755)
    for key, value in {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITHUB_WORKFLOW_REF": f"acme/demo/{WORKFLOW}@refs/heads/main",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REPOSITORY": "acme/demo",
        "GITHUB_REPOSITORY_ID": "42",
        "GITHUB_OUTPUT": str(tmp_path / "outputs"),
        "GH_TOKEN": "read-only",
        "QG_FORCE": "false",
        "ImageOS": "ubuntu24",
        "ImageVersion": "20260405.1",
        "RUNNER_OS": "Linux",
        "RUNNER_ARCH": "X64",
    }.items():
        monkeypatch.setenv(key, value)
    return repository


def run(
    policies: dict[str, Policy], *heads: str
) -> tuple[list[Snapshot], str, dict[str, dict[str, str]]]:
    results: list[Snapshot] = []

    def history(
        settings: dict[str, Policy], snapshot: Callable[[str], Snapshot], image: str
    ) -> dict[str, dict[str, str]]:
        assert settings == policies
        assert image
        results.extend(snapshot(head) for head in heads)
        return {node: {"reason": "no-match"} for node in settings}

    output = Path(os.environ["GITHUB_OUTPUT"])
    output.write_text("")
    with pytest.MonkeyPatch.context() as env:
        env.setenv("QG_POLICIES", json.dumps(policies))
        runpy.run_path(str(PLANNER), init_globals={"history": history})
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    return results, values["image"], json.loads(values["decisions"])


def test_exact_snapshots_support_independent_reverts(repo: Repository, tmp_path: Path) -> None:
    policies = {"backend": policy("src/**", "shared.lock"), "web": policy("web/**", "shared.lock")}
    repo.add(b"src/check", b"v2")
    repo.add(b"web/check", b"v2")
    second = repo.commit()
    repo.add(b"src/check", b"v1")
    repo.add(b"src-other/check", b"outside")
    current = repo.commit()
    repo.add(b"shared.lock", b"upgrade")
    changed = repo.commit()
    samples, image, decisions = run(policies, current, repo.first, second, current, changed)
    assert image == IMAGE
    assert decisions == {node: {"reason": "no-match"} for node in policies}
    assert {workflow for workflow, _ in samples} == {repo.workflow}
    c, a, b, repeated, updated = (keys for _, keys in samples)
    assert c == repeated == {"backend": a["backend"], "web": b["web"]}
    assert c["backend"] != b["backend"]
    assert c["web"] != a["web"]
    assert all(c[node] != updated[node] for node in policies)
    assert (tmp_path / "log").read_text().splitlines() == ["fetch"] * 4


def test_paths_are_raw_bytes_and_include_moves_deletions_and_modes(repo: Repository) -> None:
    path = b"src/\xff\t\nname"
    repo.add(path, b"v1")
    extra = repo.commit()
    repo.add(path, b"v1", "100755")
    executable = repo.commit()
    repo.add(path, b"", "0")
    repo.add(b"outside", b"v1", "100755")
    moved = repo.commit()
    repo.add(b"src/\xfe\t\nname", b"v1")
    renamed = repo.commit()
    repo.add(b"src/check", b"", "0")
    deleted = repo.commit()
    samples, _, _ = run(
        {"n": policy("src/**")}, repo.first, extra, executable, moved, renamed, deleted
    )
    keys = [keys["n"] for _, keys in samples]
    assert keys[0] == keys[3]
    assert len(set(keys)) == 5


def test_unsupported_inputs_do_not_hide_independent_checks(repo: Repository) -> None:
    repo.add(b"src/link", b"../web/check", "120000")
    repo.git("update-index", "--add", "--cacheinfo", "160000", repo.first, "module")
    repo.add(b"large", b"version https://git-lfs.github.com/spec/v1\noid sha256:abc\nsize 100\n")
    repo.add(b"asset", b"unresolved")
    repo.add(b".gitattributes", b"asset filter=external\n")
    policies = {
        "symlink": policy("src/**"),
        "gitlink": policy("module"),
        "lfs": policy("large"),
        "filter": policy("asset"),
        "missing": policy("src/check", "missing"),
        "empty": policy("absent/**"),
        "directory": policy("web"),
        "supported": policy("web/**"),
    }
    samples, _, _ = run(policies, repo.commit())
    assert set(samples[0][1]) == {"supported"}


def test_key_contract_and_workflow_provenance(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = policy("src/**")

    def key(name: str = "node", settings: Policy = original) -> str:
        samples, _, _ = run({name: settings}, repo.first)
        return samples[0][1][name]

    baseline = key()
    assert len(baseline) == 64
    assert key("other") != baseline
    assert key(settings=policy("src/check")) != baseline
    assert key(settings={**original, "environment": "v2"}) != baseline
    assert key(settings={**original, "contract": "b" * 64}) != baseline
    assert key(settings={**original, "max_age": 86400}) != baseline
    monkeypatch.setenv("GITHUB_REPOSITORY_ID", "99")
    assert key() != baseline
    monkeypatch.setenv("GITHUB_REPOSITORY_ID", "42")
    monkeypatch.setenv("ImageVersion", "20260406.1")
    assert key() != baseline
    workflow = repo.add(WORKFLOW.encode(), b"different")
    samples, _, _ = run({"node": original}, repo.commit())
    assert samples[0][0] == workflow != repo.workflow


@pytest.mark.parametrize("head", ["--upload-pack=bad", "a" * 40])
def test_invalid_or_unavailable_revision_discards_all_results(repo: Repository, head: str) -> None:
    _, image, decisions = run({"n": policy("src/**")}, repo.first, head)
    assert image == IMAGE
    assert decisions == {"n": {"reason": "lookup-error"}}


@pytest.mark.parametrize(
    ("variable", "value"),
    [("GITHUB_SERVER_URL", "https://unrelated.invalid"), ("GITHUB_REF", "refs/heads/other")],
)
def test_only_fetches_from_trusted_context(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, variable: str, value: str
) -> None:
    monkeypatch.setenv(variable, value)
    _, _, decisions = run({"n": policy("src/**")}, repo.first)
    assert decisions == {"n": {"reason": "lookup-error"}}
    assert not (tmp_path / "log").exists()


def test_force_and_unresolved_image_skip_history(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    policies = {"n": policy("src/**")}
    monkeypatch.setenv("QG_FORCE", "true")
    assert run(policies, repo.first) == ([], IMAGE, {"n": {"reason": "force-fresh"}})
    monkeypatch.setenv("QG_FORCE", "false")
    monkeypatch.setenv("ImageOS", "invalid\ndecisions=forged")
    assert run(policies, repo.first) == ([], "", {"n": {"reason": "unknown-image"}})
    assert not (tmp_path / "log").exists()

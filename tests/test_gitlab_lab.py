"""
Offline orchestration of the private-project job-token probe.

Every test drives the real probe code against a loopback HTTP stand-in, so credential
isolation and the versioned verdict are observed rather than asserted against a hand-built
double. No container is started, no registry is contacted and no digest is invented.
"""

import contextlib
import io
import json
import os
import re
import secrets
import sys
import threading
from collections.abc import Iterator, Sequence
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import ClassVar

import pytest
import scripts.gitlab_lab as lab
from scripts.gitlab_capability import BLOCKED, PASS, UNKNOWN_VERDICT
from scripts.gitlab_markers import probe_bodies, seeded_marker
from scripts.gitlab_versions import profiles, release, releases

from quality_graph_core.result import JsonValue


def _credential(prefix: str) -> str:
    """Generate one stand-in credential so no secret value ships in source."""
    return f"{prefix}{secrets.token_urlsafe(24)}"


JOB_TOKEN = _credential("gljt-")
ADMIN_TOKEN = _credential("glpat-bootstrap-")
RECORDS = {
    "consumer": 7,
    "publisher": 8,
    "probe_project": 9,
    "probe_positive": 10,
    "publisher_user": 3,
    "probe_pipeline": 11,
    "probe_job": 12,
    "probe_digest": "abc123",
}
Laboratory = tuple[Path, HTTPServer]
BODIES = probe_bodies(consumer=7, pipeline=11, job=12, digest="abc123", flow="quality")


class Handler(BaseHTTPRequestHandler):
    """Answer the reads a probe performs and record the headers each one carried."""

    protocol_version = "HTTP/1.1"
    behaviour: ClassVar[str] = "allows"
    requests: ClassVar[list[dict[str, str]]] = []

    def log_message(self, *args: int | str) -> None:
        """Keep the test output clean."""

    def do_GET(self) -> None:
        headers = {key.lower(): str(value) for key, value in self.headers.items()}
        type(self).requests.append({"path": self.path, **headers})
        if "variables" in self.path:
            self._send(403, {"message": "403 Forbidden"})
            return
        if type(self).behaviour == "denies":
            self._send(403, {"message": "403 Forbidden"})
            return
        if type(self).behaviour == "errors":
            self._send(500, {"message": "boom"})
            return
        self._send(200, self._payload())

    def _payload(self) -> JsonValue:
        path = self.path
        if "merge_requests?" in path or "issues?" in path:
            return [{"id": 42}]
        if "issues/42/notes" in path:
            return [{"body": seeded_marker("42")}]
        if "notes" in path:
            return [{"body": BODIES["notes"]}]
        return {"id": 42, "head_pipeline": {"sha": "deadbeef"}, "probe": BODIES["merge_request"]}

    def _send(self, status: int, body: JsonValue) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture
def laboratory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Laboratory]:
    """Serve one laboratory API on a loopback port over a private state directory."""
    Handler.behaviour = "allows"
    Handler.requests = []
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(lab, "STATE", tmp_path)
    monkeypatch.setattr(lab, "active_port", lambda: server.server_address[1])
    yield tmp_path, server
    server.shutdown()


def seeded(tmp_path: Path, series: str) -> None:
    """Write the pin and seed records a probe reads, including the admin bootstrap token."""
    lab.write_state(
        tmp_path / "pin.json",
        {"series": series, "ce_version": series + ".0", "runner_version": series + ".0"},
    )
    lab.write_state(tmp_path / "projects.json", RECORDS)
    (tmp_path / "admin-token").write_text(ADMIN_TOKEN)
    (tmp_path / "probe-token").write_text(JOB_TOKEN)


def read_paths(project: int) -> list[str]:
    """Return the probe requests that targeted one private project's acknowledgement reads."""
    return [
        entry["path"]
        for entry in Handler.requests
        if f"/projects/{project}/" in entry["path"] and "variables" not in entry["path"]
    ]


def notes_path(path: str) -> bool:
    """Report whether one request walked a paginated note read."""
    return "/notes" in path


def query_value(path: str, key: str) -> str:
    """Read one query parameter without tripping over the similarly named ``per_page``."""
    for pair in path.split("?", 1)[1].split("&"):
        name, _, value = pair.partition("=")
        if name == key:
            return value
    message = f"{path} carries no {key!r} query parameter"
    raise AssertionError(message)


def verdicts(result: dict[str, JsonValue]) -> dict[str, str]:
    capabilities = result["capabilities"]
    assert isinstance(capabilities, list)
    return {str(item["name"]): str(item["verdict"]) for item in capabilities}


def test_a_documented_allowance_observed_on_a_private_project_passes(
    laboratory: Laboratory,
) -> None:
    tmp_path, _ = laboratory
    seeded(tmp_path, "19.4")

    result = lab.probe()

    assert verdicts(result)["merge_request_read"] == PASS
    assert verdicts(result)["notes_read"] == PASS
    assert result["verdict"] == PASS


def test_a_documented_allowance_that_was_refused_blocks_publication(laboratory: Laboratory) -> None:
    tmp_path, _ = laboratory
    Handler.behaviour = "denies"
    seeded(tmp_path, "19.4")

    result = lab.probe()

    assert verdicts(result)["merge_request_read"] == BLOCKED
    assert verdicts(result)["notes_read"] == BLOCKED
    assert result["verdict"] == BLOCKED


def test_a_refusal_matching_the_documented_denial_is_the_expected_negative_result(
    laboratory: Laboratory,
) -> None:
    tmp_path, _ = laboratory
    Handler.behaviour = "denies"
    seeded(tmp_path, "18.3")

    result = lab.probe()

    assert result["release"] == "18.3.0+runner-18.3.0"
    assert result["verdict"] == PASS


def test_a_private_read_succeeding_against_an_undocumented_release_is_not_a_pass(
    laboratory: Laboratory,
) -> None:
    tmp_path, _ = laboratory
    seeded(tmp_path, "18.3")

    result = lab.probe()

    assert verdicts(result)["merge_request_read"] == UNKNOWN_VERDICT
    assert result["verdict"] == UNKNOWN_VERDICT


def test_an_unreachable_read_reports_unknown_rather_than_a_denial(laboratory: Laboratory) -> None:
    tmp_path, _ = laboratory
    Handler.behaviour = "errors"
    seeded(tmp_path, "19.4")

    result = lab.probe()

    assert verdicts(result)["merge_request_read"] == UNKNOWN_VERDICT
    assert result["verdict"] == UNKNOWN_VERDICT


def test_no_probe_ever_carried_the_administrator_bootstrap_credential(
    laboratory: Laboratory,
) -> None:
    tmp_path, _ = laboratory
    seeded(tmp_path, "19.4")

    lab.probe()

    assert Handler.requests
    assert not any(ADMIN_TOKEN in json.dumps(entry) for entry in Handler.requests)


def test_every_probe_carried_the_job_token_and_no_substitute_authorization(
    laboratory: Laboratory,
) -> None:
    tmp_path, _ = laboratory
    seeded(tmp_path, "19.4")

    lab.probe()

    assert all(entry.get("job-token") == JOB_TOKEN for entry in Handler.requests)
    assert not any("authorization" in entry for entry in Handler.requests)
    assert not any("private-token" in entry for entry in Handler.requests)


def test_the_negative_target_serves_a_release_that_denies_the_reads(laboratory: Laboratory) -> None:
    tmp_path, _ = laboratory
    Handler.behaviour = "denies"
    seeded(tmp_path, "18.3")

    lab.probe()

    assert read_paths(9)
    assert not read_paths(10)


def test_the_positive_target_serves_a_release_that_allows_the_reads(laboratory: Laboratory) -> None:
    tmp_path, _ = laboratory
    seeded(tmp_path, "19.4")

    lab.probe()

    assert read_paths(10)
    assert not read_paths(9)


def test_an_explicit_target_overrides_the_release_expectation(laboratory: Laboratory) -> None:
    tmp_path, _ = laboratory
    seeded(tmp_path, "19.4")

    lab.probe(project="negative")

    assert read_paths(9)
    assert not read_paths(10)


def test_every_notes_page_is_probed_because_the_gate_walks_them_all(laboratory: Laboratory) -> None:
    tmp_path, _ = laboratory
    seeded(tmp_path, "19.4")

    lab.probe()

    pages = {query_value(path, "page") for path in read_paths(10) if notes_path(path)}

    assert {"1", "2", "3"} <= pages


def test_the_sentinel_probe_requires_a_refusal_before_variables_count_as_protected(
    laboratory: Laboratory,
) -> None:
    tmp_path, _ = laboratory
    seeded(tmp_path, "19.4")

    result = lab.probe()

    assert verdicts(result)["sentinel_denied"] == PASS
    assert any("ci/variables/QG_LAB_SENTINEL" in entry["path"] for entry in Handler.requests)


def test_a_recorded_publisher_identity_is_required_before_publication_passes(
    laboratory: Laboratory,
) -> None:
    tmp_path, _ = laboratory
    seeded(tmp_path, "19.4")
    lab.write_state(tmp_path / "projects.json", {**RECORDS, "publisher_user": None})

    result = lab.probe()

    assert verdicts(result)["publisher_identity"] == UNKNOWN_VERDICT
    assert result["verdict"] == UNKNOWN_VERDICT


def test_a_report_is_persisted_per_pinned_version_and_carries_no_credential(
    laboratory: Laboratory,
) -> None:
    tmp_path, _ = laboratory
    seeded(tmp_path, "19.4")

    lab.probe()

    text = (tmp_path / "probe-19.4.0.json").read_text()
    assert JOB_TOKEN not in text
    assert ADMIN_TOKEN not in text
    assert "deadbeef" not in text


def test_a_probe_without_a_job_token_reports_every_read_as_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lab, "STATE", tmp_path)
    lab.write_state(tmp_path / "pin.json", {"series": "19.4", "ce_version": "19.4.0"})
    lab.write_state(tmp_path / "projects.json", RECORDS)
    (tmp_path / "admin-token").write_text(ADMIN_TOKEN)

    result = lab.probe()

    assert verdicts(result)["merge_request_read"] == UNKNOWN_VERDICT
    assert result["verdict"] == UNKNOWN_VERDICT


def seeded_without_publisher_markers(tmp_path: Path, series: str) -> None:
    """Write exactly the records ``seed`` produces, before any publisher run recorded markers."""
    marker_keys = ("probe_pipeline", "probe_job", "probe_digest", "probe_flow")
    lab.write_state(
        tmp_path / "pin.json",
        {"series": series, "ce_version": series + ".0", "runner_version": series + ".0"},
    )
    lab.write_state(
        tmp_path / "projects.json",
        {key: value for key, value in RECORDS.items() if key not in marker_keys},
    )
    (tmp_path / "admin-token").write_text(ADMIN_TOKEN)
    (tmp_path / "probe-token").write_text(JOB_TOKEN)


def test_a_probe_after_seeding_without_publisher_markers_stays_conservative(
    laboratory: Laboratory,
) -> None:
    tmp_path, _ = laboratory
    seeded_without_publisher_markers(tmp_path, "19.4")

    result = lab.probe()

    # Seeding alone cannot know a publisher pipeline's marker seeds, so the merge-request
    # read stays unconfirmed instead of crashing or passing from a payload nobody wrote.
    assert verdicts(result)["merge_request_read"] == UNKNOWN_VERDICT
    assert verdicts(result)["notes_read"] == PASS
    assert result["verdict"] == UNKNOWN_VERDICT


def test_a_documented_denial_passes_without_publisher_marker_state(
    laboratory: Laboratory,
) -> None:
    tmp_path, _ = laboratory
    Handler.behaviour = "denies"
    seeded_without_publisher_markers(tmp_path, "18.3")

    result = lab.probe()

    assert result["release"] == "18.3.0+runner-18.3.0"
    assert result["verdict"] == PASS


def test_a_probe_refuses_to_address_an_unseeded_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lab, "STATE", tmp_path)
    lab.write_state(tmp_path / "pin.json", {"series": "19.4", "ce_version": "19.4.0"})
    lab.write_state(tmp_path / "projects.json", {**RECORDS, "probe_positive": None})
    (tmp_path / "probe-token").write_text(JOB_TOKEN)

    with pytest.raises(ValueError, match="seed the laboratory before probing"):
        lab.probe()


def test_a_probe_rejects_a_target_that_is_not_a_probe_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lab, "STATE", tmp_path)
    lab.write_state(tmp_path / "pin.json", {"series": "19.4", "ce_version": "19.4.0"})
    lab.write_state(tmp_path / "projects.json", RECORDS)
    (tmp_path / "probe-token").write_text(JOB_TOKEN)

    with pytest.raises(ValueError, match="must be 'negative' or 'positive'"):
        lab.probe(project="consumer")


def test_the_laboratory_runs_as_a_script_because_the_makefile_invokes_it_that_way() -> None:
    """The Makefile calls ``python scripts/gitlab_lab.py`` without setting PYTHONPATH."""
    script = Path(lab.__file__)
    read_end, write_end = os.pipe()
    try:
        process = os.posix_spawn(
            sys.executable,
            [sys.executable, str(script), "matrix"],
            {**os.environ, "PYTHONPATH": ""},
            file_actions=[(os.POSIX_SPAWN_DUP2, write_end, 1)],
        )
    finally:
        os.close(write_end)
    captured = bytearray()
    while chunk := os.read(read_end, 4096):
        captured += chunk
    os.close(read_end)
    _, status = os.waitpid(process, 0)

    assert os.waitstatus_to_exitcode(status) == 0
    stdout = captured.decode()
    assert "token-probes" in stdout
    assert "nothing here invents one" in stdout


def test_matrix_names_every_profile_and_says_when_an_operator_digest_is_needed() -> None:
    """No release is presented as reproducible before a real digest was recorded."""
    names = {selected.name for selected in profiles()}

    captured = io.StringIO()
    with contextlib.redirect_stdout(captured):
        lab.matrix()
    printed = captured.getvalue()

    assert all(name in printed for name in names)
    unrecorded = [
        pinned for pinned in releases() if not (pinned.lab_ce_digest and pinned.lab_runner_digest)
    ]
    assert printed.count("operator digest required") == len(unrecorded)
    assert "digests recorded" in printed


def test_up_renders_a_first_pin_on_the_port_the_operator_requested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``up --port`` pins the first render, so it must not silently drop the operator's port."""
    monkeypatch.setattr(lab, "STATE", tmp_path)
    monkeypatch.setattr(lab, "prepare", lambda: None)
    started: list[tuple[str, ...]] = []
    monkeypatch.setattr(lab, "compose", lambda *arguments: started.append(arguments) or b"")

    assert lab.main(["up", "--port", "8969"]) == 0

    recorded = json.loads((tmp_path / "pin.json").read_text())
    assert recorded["port"] == 8969
    assert started[0][-1] == "gitlab"


def test_every_recorded_pair_derives_its_own_loopback_port() -> None:
    """Derived ports must differ between series, or two labs could collide silently."""
    ports = [lab.resolve_port(pinned, None) for pinned in releases()]

    assert len(set(ports)) == len(ports)
    assert lab.resolve_port(release("19.3"), None) == lab.DEFAULT_PORT


REGISTRATION_TOKEN = _credential("glrt-")


class SeedHandler(BaseHTTPRequestHandler):
    """Answer the reads and writes a seed performs and record every request it carried."""

    protocol_version = "HTTP/1.1"
    requests: ClassVar[list[dict[str, JsonValue]]] = []
    identities: ClassVar[Iterator[int]]
    settings: ClassVar[dict[str, JsonValue]] = {"outbound_local_requests_whitelist": []}
    readback_drops_allowlist: ClassVar[bool] = False
    settings_updates: ClassVar[int] = 0

    def log_message(self, *args: int | str) -> None:
        """Keep the test output clean."""

    def do_GET(self) -> None:
        """Serve one seeding read."""
        self._handle("GET")

    def do_POST(self) -> None:
        """Serve one seeding write."""
        self._handle("POST")

    def do_PUT(self) -> None:
        """Serve one seeding update."""
        self._handle("PUT")

    @classmethod
    def next_identity(cls) -> int:
        """Issue one resource identity, so later seeds can address what earlier ones created."""
        return next(cls.identities)

    @staticmethod
    def _settings_body() -> JsonValue:
        """Serve the instance settings a seed reads, with the allowlist readback."""
        if SeedHandler.readback_drops_allowlist and SeedHandler.settings_updates:
            return {}
        return dict(SeedHandler.settings)

    def _handle(self, method: str) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body: JsonValue = json.loads(self.rfile.read(length)) if length else None
        path = self.path.split("?", 1)[0].removeprefix("/api/v4")
        type(self).requests.append({"method": method, "path": path, "body": body})
        if method == "GET" and re.fullmatch(r"/projects/[0-9]+", path):
            # The one project detail read the legacy runner registration depends on.
            self._send(
                200, {"id": int(path.rsplit("/", 1)[1]), "runners_token": REGISTRATION_TOKEN}
            )
        elif method == "POST" and path in {"/runners", "/user/runners"}:
            self._send(201, {"id": self.next_identity(), "token": "glrt-runner-token"})
        elif (method, path) in {("GET", "/application/settings"), ("PUT", "/application/settings")}:
            if method == "PUT" and isinstance(body, dict):
                type(self).settings.update(body)
                type(self).settings_updates += 1
            self._send(200, self._settings_body())
        elif method == "POST":
            identity = {"id": self.next_identity()}
            if "personal_access_tokens" in path:
                identity["token"] = _credential("glpat-seeded-")
            if "triggers" in path:
                identity["token"] = _credential("glptt-trigger-")
            self._send(201, identity)
        else:
            self._send(200, {})

    def _send(self, status: int, body: JsonValue) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


SEED_COMPOSE: list[tuple[str, ...]] = []


@pytest.fixture
def seed_laboratory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Path, HTTPServer]]:
    """Serve one seedable API on a loopback port over a private state directory."""
    SeedHandler.requests = []
    SeedHandler.identities = iter(range(100, 200))
    SeedHandler.settings = {"outbound_local_requests_whitelist": []}
    SeedHandler.readback_drops_allowlist = False
    SeedHandler.settings_updates = 0
    SEED_COMPOSE.clear()
    server = HTTPServer(("127.0.0.1", 0), SeedHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(lab, "STATE", tmp_path)
    monkeypatch.setattr(lab, "active_port", lambda: server.server_address[1])
    monkeypatch.setattr(lab, "compose", lambda *arguments: SEED_COMPOSE.append(arguments) or b"")
    yield tmp_path, server
    server.shutdown()


def pin_for_seeding(tmp_path: Path, series: str) -> None:
    """Pin one series and provide the admin credential a seed reads."""
    lab.write_state(
        tmp_path / "pin.json",
        {"series": series, "ce_version": series + ".0", "runner_version": series + ".0"},
    )
    (tmp_path / "admin-token").write_text(ADMIN_TOKEN)


def seeding(method: str, fragment: str) -> list[dict[str, JsonValue]]:
    """Return the recorded seed requests of one method whose path carries one fragment."""
    return [
        entry
        for entry in SeedHandler.requests
        if entry["method"] == method and fragment in str(entry["path"])
    ]


def test_an_isolated_modern_lab_on_port_8930_reports_and_seeds_its_own_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lab pinned on another port must never record the default lab's origin."""
    monkeypatch.setattr(lab, "STATE", tmp_path)
    lab.write_state(
        tmp_path / "pin.json",
        {
            "series": "19.4",
            "ce_version": "19.4.0",
            "runner_version": "19.4.0",
            "port": 8930,
        },
    )
    (tmp_path / "admin-token").write_text(ADMIN_TOKEN)

    assert lab.active_server() == "http://127.0.0.1:8930"
    with lab.LabClient() as client:
        # The e2e scenarios construct the client with no arguments, so the origin the
        # client addresses must come from the pin, not from a checked-in constant.
        assert str(client.client.base_url).rstrip("/") == "http://127.0.0.1:8930/api/v4"


def test_lab_client_defaults_to_the_bootstrap_administrator_of_the_active_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``LabClient()`` is what the e2e scenarios use, so it must need no arguments."""
    monkeypatch.setattr(lab, "STATE", tmp_path)
    pin_for_seeding(tmp_path, "19.4")

    with lab.LabClient() as client:
        assert client.pinned == lab.release("19.4")
        assert client.client.headers["PRIVATE-TOKEN"] == ADMIN_TOKEN


def test_lab_client_preserves_an_explicitly_resolved_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seeding still speaks the dialect of the release it already resolved."""
    monkeypatch.setattr(lab, "STATE", tmp_path)
    pin_for_seeding(tmp_path, "19.4")

    with lab.LabClient(lab.release("18.4")) as client:
        assert client.pinned == lab.release("18.4")
        assert client.client.headers["PRIVATE-TOKEN"] == ADMIN_TOKEN


def test_lab_client_reports_through_the_credential_in_one_recorded_token_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token path binds that credential, never the lab administrator bootstrap token."""
    monkeypatch.setattr(lab, "STATE", tmp_path)
    reporter = tmp_path / "reporter-token"
    reporter.write_text("glpat-reporter-token")
    pin_for_seeding(tmp_path, "19.4")

    with lab.LabClient(reporter) as client:
        assert client.client.headers["PRIVATE-TOKEN"] == "glpat-reporter-token"
        assert client.pinned == lab.release("19.4")


def test_seed_records_the_active_laboratory_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recorded host origin must follow an isolated pin, not the default port."""
    monkeypatch.setattr(lab, "STATE", tmp_path)
    monkeypatch.setattr(lab, "compose", lambda *arguments: SEED_COMPOSE.append(arguments) or b"")
    (tmp_path / "admin-token").write_text(ADMIN_TOKEN)
    SeedHandler.requests = []
    SeedHandler.identities = iter(range(300, 400))
    SeedHandler.settings = {"outbound_local_requests_whitelist": []}
    SeedHandler.readback_drops_allowlist = False
    SeedHandler.settings_updates = 0
    server = HTTPServer(("127.0.0.1", 0), SeedHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    lab.write_state(
        tmp_path / "pin.json",
        {
            "series": "19.4",
            "ce_version": "19.4.0",
            "runner_version": "19.4.0",
            "port": port,
        },
    )
    try:
        lab.seed()
    finally:
        server.shutdown()

    records = json.loads((tmp_path / "projects.json").read_text())
    assert records["server"] == f"http://127.0.0.1:{port}"
    assert records["internal_server"] == "http://gitlab:8929"


def test_an_execution_only_pilot_seed_creates_no_publisher_access_or_modern_setting(
    seed_laboratory: tuple[Path, HTTPServer],
) -> None:
    """The 16.11 pilot seed stays execution-only: no credential, hook, member or setting."""
    tmp_path, _ = seed_laboratory
    pin_for_seeding(tmp_path, "16.11")

    lab.seed()

    for forbidden in (
        "/users",
        "personal_access_tokens",
        "/triggers",
        "/hooks",
        "/variables",
        "application/settings",
        "/members",
    ):
        assert not seeding("POST", forbidden), forbidden
        assert not seeding("PUT", forbidden), forbidden
    assert seeding("PUT", "") == []
    assert not (tmp_path / "qg-publisher.toml").is_file()
    assert not any("publisher-runner" in " ".join(call) for call in SEED_COMPOSE)
    records = json.loads((tmp_path / "projects.json").read_text())
    assert records["publisher_user"] is None
    assert (tmp_path / "qg-execution.toml").is_file()


def test_an_execution_only_pilot_registers_its_runner_through_the_legacy_registration_api(
    seed_laboratory: tuple[Path, HTTPServer],
) -> None:
    """16.11 documents the registration-token dialect, so the seed must speak that one."""
    tmp_path, _ = seed_laboratory
    pin_for_seeding(tmp_path, "16.11")

    lab.seed()

    assert not seeding("POST", "/user/runners")
    registration = seeding("POST", "/runners")
    assert len(registration) == 1
    body = registration[0]["body"]
    assert isinstance(body, dict)
    assert body["token"] == REGISTRATION_TOKEN
    assert "access_level" not in body
    assert "runner_type" not in body
    assert seeding("GET", "/projects/")


def test_a_publication_release_still_seeds_the_full_publisher_runtime(
    seed_laboratory: tuple[Path, HTTPServer],
) -> None:
    """Only the pilot trims the seed; a maintained pair keeps its qualified publication path."""
    tmp_path, _ = seed_laboratory
    pin_for_seeding(tmp_path, "19.4")

    lab.seed()

    assert seeding("POST", "personal_access_tokens")
    assert seeding("POST", "/triggers")
    assert seeding("POST", "/hooks")
    assert seeding("PUT", "application/settings")
    records = json.loads((tmp_path / "projects.json").read_text())
    assert isinstance(records["publisher_user"], int)


def test_webhook_local_access_is_allowed_only_through_the_instance_allowlist(
    seed_laboratory: tuple[Path, HTTPServer],
) -> None:
    """The internal origin must be allowlisted, never granted by a global setting."""
    tmp_path, _ = seed_laboratory
    pin_for_seeding(tmp_path, "19.4")

    lab.seed()

    updates = seeding("PUT", "application/settings")
    assert len(updates) == 1
    body = updates[0]["body"]
    assert isinstance(body, dict)
    assert body.get("outbound_local_requests_whitelist") == ["gitlab:8929"]
    assert "allow_local_requests_from_web_hooks_and_services" not in body
    # The allowlist write was confirmed by reading the setting back.
    settings_reads = [
        entry
        for entry in SeedHandler.requests
        if entry["method"] == "GET" and str(entry["path"]) == "/application/settings"
    ]
    assert len(settings_reads) == 2


def test_the_webhook_allowlist_preserves_entries_the_instance_already_records(
    seed_laboratory: tuple[Path, HTTPServer],
) -> None:
    """Allowlisting the internal origin must not remove an operator's existing entries."""
    tmp_path, _ = seed_laboratory
    SeedHandler.settings = {"outbound_local_requests_whitelist": ["wheelhouse", "10.0.0.0/24"]}
    pin_for_seeding(tmp_path, "19.4")

    lab.seed()

    body = seeding("PUT", "application/settings")[0]["body"]
    assert isinstance(body, dict)
    assert body.get("outbound_local_requests_whitelist") == [
        "wheelhouse",
        "10.0.0.0/24",
        "gitlab:8929",
    ]
    assert seeding("POST", "/hooks")


def test_a_release_without_the_allowlist_fails_closed_before_creating_the_webhook(
    seed_laboratory: tuple[Path, HTTPServer],
) -> None:
    """No hook may be created when the pinned release exposes no outbound allowlist."""
    tmp_path, _ = seed_laboratory
    pin_for_seeding(tmp_path, "19.4")
    SeedHandler.settings = {}

    with pytest.raises(TypeError, match="outbound_local_requests_whitelist"):
        lab.seed()

    assert not seeding("POST", "/hooks")


def test_an_unconfirmed_allowlist_readback_fails_closed_before_creating_the_webhook(
    seed_laboratory: tuple[Path, HTTPServer],
) -> None:
    """A write the instance does not confirm must stop the seed before any webhook exists."""
    tmp_path, _ = seed_laboratory
    pin_for_seeding(tmp_path, "19.4")
    SeedHandler.readback_drops_allowlist = True

    with pytest.raises(RuntimeError, match="did not confirm"):
        lab.seed()

    assert seeding("PUT", "application/settings")
    assert not seeding("POST", "/hooks")


def test_a_modern_release_registers_its_runners_through_the_current_api(
    seed_laboratory: tuple[Path, HTTPServer],
) -> None:
    """A release that documents the current runner-creation API must not be downgraded."""
    tmp_path, _ = seed_laboratory
    pin_for_seeding(tmp_path, "19.4")

    lab.seed()

    assert not [entry for entry in seeding("POST", "/runners") if entry["path"] == "/runners"]
    registrations = seeding("POST", "/user/runners")
    assert len(registrations) == 2
    assert all(
        isinstance(entry["body"], dict)
        and entry["body"].get("runner_type") == "project_type"
        and isinstance(entry["body"].get("project_id"), int)
        for entry in registrations
    )
    assert {str(entry["body"].get("access_level")) for entry in registrations} == {
        "ref_protected",
        "not_protected",
    }


def test_wheelhouse_dependencies_request_target_only_requirements_explicitly() -> None:
    """Host marker evaluation must not drop requirements the pinned lab target needs."""
    dependencies = lab.wheelhouse_dependencies()
    # anyio requires typing_extensions only below Python 3.13; a host interpreter
    # newer than the 3.12 target would drop it during ``pip download``.
    assert "typing_extensions>=4.16" in dependencies
    assert dependencies.count("typing_extensions>=4.16") == 1
    # Local packages ship as candidate wheels and local paths never reach pip.
    assert not [item for item in dependencies if item.startswith("quality-graph-")]
    # The declared runtime dependencies are still requested.
    assert "anyio>=4.9" in dependencies


def test_wheels_downloads_the_target_only_requirements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pip download invocation carries the target-only wheelhouse requirements."""
    root = tmp_path / "root"
    dist = root / "dist"
    dist.mkdir(parents=True)
    for package in ("core", "gitlab", "cli"):
        (dist / f"quality_graph_{package}-1.0-py3-none-any.whl").touch()
    for package, dependency in (
        ("core", "anyio>=4.9"),
        ("gitlab", "httpx>=0.28.1"),
    ):
        directory = root / "packages" / package
        directory.mkdir(parents=True)
        (directory / "pyproject.toml").write_text(
            f'[project]\ndependencies = ["{dependency}", "quality-graph-core==1.0"]\n'
        )
    monkeypatch.setattr(lab, "ROOT", root)
    monkeypatch.setattr(lab, "STATE", tmp_path / "state")
    downloads: list[list[str]] = []

    def record(arguments: Sequence[str], _data: bytes | None = None) -> bytes:
        downloads.append(list(arguments))
        return b""

    def ignore(*_arguments: str) -> bytes:
        return b""

    monkeypatch.setattr(lab, "run", record)
    monkeypatch.setattr(lab, "compose", ignore)
    lab.wheels()
    assert len(downloads) == 1
    (download,) = downloads
    assert download[:4] == [sys.executable, "-m", "pip", "download"]
    assert "typing_extensions>=4.16" in download
    assert "anyio>=4.9" in download
    assert "httpx>=0.28.1" in download
    assert "quality-graph-core==1.0" not in download

"""Focused helper validation for the GitLab doctor preflight."""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx
import pytest
import yaml

from qg_gitlab import doctor
from qg_gitlab.compiler import starter

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from qg_gitlab.api import HttpGitLab

CONSUMER = 123
SERVICE = 456
SHA = "a" * 40
OPERATOR_ENV = "QG_GITLAB_DOCTOR_TOKEN"
OPERATOR_CREDENTIAL = "operator-credential"


def helper(
    name: str,
) -> Callable[..., doctor.Report | doctor.Check | str | list[str] | tuple[int, ...] | None]:
    """Reach one doctor helper by name for focused validation."""
    return getattr(doctor, name)


class _FailingPreflight:
    """Reject an unexpected value from inside the preflight run."""

    def __init__(self, _api: HttpGitLab, _plan: doctor.Plan, _options: doctor.Options) -> None:
        """Bind the inputs the real preflight would receive."""

    def report(self) -> doctor.Report:
        """Raise the origin problem a rejected transport URL would surface."""
        message = "the transport rejected the configured origin"
        raise ValueError(message)


def _declaration() -> str:
    """Build one minimal compilable publisher declaration on disk."""
    source = yaml.safe_load(starter("main"))
    configuration = source["provider"]["configuration"]
    configuration["publisher-user-id"] = 42
    configuration["server-url"] = "https://gitlab.example.test"
    return yaml.safe_dump(source, sort_keys=False)


def test_run_reports_a_transport_value_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Turn a rejected origin inside the preflight run into a blocked early report."""
    (tmp_path / "qg.yaml").write_text(_declaration())
    monkeypatch.setattr(doctor, "Preflight", _FailingPreflight)
    monkeypatch.setenv(OPERATOR_ENV, OPERATOR_CREDENTIAL)
    options = doctor.Options(
        root=tmp_path,
        consumer_project=CONSUMER,
        service_project=SERVICE,
        token_environment=OPERATOR_ENV,
        api_url=None,
        attestations=frozenset(),
    )
    report = helper("_run")(options, httpx.MockTransport(lambda _request: None))
    assert report.checks[0].capability == "api-origin"
    assert report.checks[0].detail == "the transport rejected the configured origin"


def test_origin_problem_skips_unresolved_origins() -> None:
    """Treat an unresolved origin as undecided rather than insecure."""
    assert helper("_origin_problem")("-", None) is None


def test_canonical_keeps_an_ipv6_host_and_port() -> None:
    """Bracket an IPv6 host while keeping the declared port exactly."""
    assert helper("_canonical")("https://[2001:db8::1]:8443/api/v4/") == (
        "https://[2001:db8::1]:8443/api/v4"
    )


def test_parse_version_rejects_an_unrecognizable_release() -> None:
    """Refuse a release the doctor cannot compare against the minimum."""
    assert helper("_parse_version")("unknown") is None


def test_override_role_maps_a_numeric_role() -> None:
    """Normalize a numeric override role without coercion."""
    boolean_flag = True
    assert helper("_override_role")(30) == "developer"
    assert helper("_override_role")(boolean_flag) is None


def test_tags_report_unset_for_missing_or_mixed_values() -> None:
    """Name a tag list unset when it is missing or not uniformly strings."""
    assert helper("_tags")({}, "publisher-tags") == "unset"
    assert helper("_tags")({"publisher-tags": [1, "publisher"]}, "publisher-tags") == "unset"


class _Api:
    """Serve or refuse one raw file download for the CI layout check."""

    def __init__(self, payload: bytes | None, error: Exception | None = None) -> None:
        """Store the payload to serve or the error to raise."""
        self.payload = payload
        self.error = error

    def download(self, requested_path: str) -> bytes:
        """Answer one pinned repository file read."""
        if self.error is not None:
            raise self.error
        assert requested_path
        assert self.payload is not None
        return self.payload


def test_generated_ci_problem_reports_an_unverified_revision() -> None:
    """Refuse to read the root CI file from an unverified revision."""
    assert helper("_generated_ci_problem")(_Api(b""), CONSUMER, None, ".qg/gitlab-ci.yml") == (
        "consumer branch revision is unverified"
    )


def test_generated_ci_problem_reports_an_unreadable_root_file() -> None:
    """Report the root CI file when the pinned read fails."""
    assert (
        helper("_generated_ci_problem")(
            _Api(None, httpx.HTTPError("disconnected")),
            CONSUMER,
            SHA,
            ".qg/gitlab-ci.yml",
        )
        == "cannot read the protected consumer root CI file"
    )


def test_generated_ci_problem_reports_an_unexpected_include() -> None:
    """Ask for verification when the root CI include is not the single generated one."""
    assert (
        helper("_generated_ci_problem")(
            _Api(b"include:\n  - local: other-ci.yml\n"),
            CONSUMER,
            SHA,
            ".qg/gitlab-ci.yml",
        )
        == "verify a single unconditional local include of .qg/gitlab-ci.yml in .gitlab-ci.yml"
    )


def test_raw_path_rejects_short_sha_and_unknown_files() -> None:
    """Refuse to pin a read to a partial SHA or a non-generated file."""
    with pytest.raises(ValueError, match="full commit SHA"):
        helper("_raw_path")(CONSUMER, "qg.yaml", "abc")
    with pytest.raises(ValueError, match="not a Quality Graph generated file"):
        helper("_raw_path")(CONSUMER, "other.yaml", SHA)


def test_protection_problems_reports_a_non_string_name() -> None:
    """Reject a protection rule whose branch name is not a string."""
    problems = helper("_protection_problems")({"name": 3})
    assert "the protected branch name is not a string" in problems


def test_publisher_problems_reports_an_unusable_configuration() -> None:
    """Reject a deployed publisher that is not even a mapping."""
    assert helper("_publisher_problems")(["publish"], {}) == [
        "the deployed publisher configuration is not a mapping"
    ]


def test_publisher_problems_reports_each_trust_weakness() -> None:
    """Name every weakness of an unpinned, drifting deployed publisher."""
    problems = helper("_publisher_problems")(
        {
            "publish": {
                "variables": {},
                "script": ["echo drifted"],
                "image": "registry.test/publisher",
                "before_script": ["pip install quality-graph-gitlab"],
                "tags": ["other"],
            }
        },
        {"publisher-tags": ["publisher"]},
    )
    assert "repository checkout is not disabled" in problems
    assert "the script is not the pinned publish command" in problems
    assert "the image is not pinned to a tag or digest" in problems
    assert (
        f"the runtime is not pinned to quality-graph-gitlab=={doctor.RUNTIME_VERSION}" in problems
    )
    assert "the job tags do not match the declaration" in problems


def test_projects_distinct_rejects_one_project_used_as_both(tmp_path: Path) -> None:
    """Block a service project that is the consumer itself."""
    shared = doctor.Options(tmp_path, CONSUMER, CONSUMER, OPERATOR_ENV, None, frozenset())
    blocked = helper("_projects_distinct")(shared)
    assert blocked.status is doctor.Status.BLOCKED
    assert blocked.remediation
    otherwise = doctor.Options(tmp_path, CONSUMER, 456, OPERATOR_ENV, None, frozenset())
    assert helper("_projects_distinct")(otherwise).status is doctor.Status.PASS

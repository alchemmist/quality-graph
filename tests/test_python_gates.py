import ast
import json
from collections.abc import Callable
from pathlib import Path
from subprocess import CompletedProcess

import anyio
import pytest

from qg_python import (
    diff,
    flaky,
    no_comments,
    object_annotations,
    suppressions,
    time_bombs,
    triple_quotes,
)
from qg_python.report import Finding, report
from qg_python.triple_quotes import scan_source as scan_triple_quotes


def test_diff_parser_handles_additions_deletions_renames_and_invalid_refs() -> None:
    patch = (
        "diff --git a/old.py b/new.py\n"
        "--- a/old.py\n"
        "+++ b/new.py\n"
        "@@ -1,2 +1,3 @@\n"
        " unchanged\n"
        "-removed\n"
        "+added\n"
        "+more\n"
        "\\ No newline at end of file"
    )

    assert diff.added_lines_by_path(patch) == {"new.py": frozenset({2, 3})}
    quoted = f'+++ "b/ca{chr(102)}\\303\\251.py"\n@@ -0,0 +1 @@\n+value = 1'
    expected_path = f"ca{chr(102)}{chr(233)}.py"
    assert diff.added_lines_by_path(quoted) == {expected_path: frozenset({1})}
    assert diff.added_lines_by_path("+++ /dev/null\n@@ -1 +0,0 @@\n-value") == {}
    with pytest.raises(ValueError, match="invalid base"):
        diff.validated_base("main; unsafe")


def test_diff_loader_filters_missing_and_unselected_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "selected.py").write_text("value = 1\n")
    (tmp_path / "selected.toml").write_text("value = 1\n")
    monkeypatch.setattr(
        "qg_python.diff.patch_for_base",
        lambda _base: (
            "diff --git a/selected.py b/selected.py\n"
            "+++ b/selected.py\n"
            "@@ -0,0 +1 @@\n"
            "+value = 1\n"
            "diff --git a/selected.toml b/selected.toml\n"
            "+++ b/selected.toml\n"
            "@@ -0,0 +1 @@\n"
            "+value = 1\n"
            "diff --git a/missing.py b/missing.py\n"
            "+++ b/missing.py\n"
            "@@ -0,0 +1 @@\n"
            "+missing = 1\n"
            "diff --git a/readme.md b/readme.md\n"
            "+++ b/readme.md\n"
            "@@ -0,0 +1 @@\n"
            "+text"
        ),
    )

    assert diff.changed_files("main", (".py", ".toml")) == (
        diff.ChangedFile("selected.py", "value = 1\n", frozenset({1})),
        diff.ChangedFile("selected.toml", "value = 1\n", frozenset({1})),
    )


def test_diff_loader_honors_python_encoding_cookie(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "encoded.py").write_bytes(b"# coding: latin-1\nvalue = 'caf\xe9'\n")
    monkeypatch.setattr(
        "qg_python.diff.patch_for_base",
        lambda _base: "+++ b/encoded.py\n@@ -0,0 +1,2 @@\n+# coding: latin-1\n+value",
    )

    changed = diff.changed_files("main", (".py",))

    assert changed[0].source.endswith("value = 'café'\n")


def test_patch_runner_uses_validated_argv_and_requires_git(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = []

    def run(
        _function: Callable[..., CompletedProcess[bytes]],
        command: list[str],
    ) -> CompletedProcess[bytes]:
        observed.append(command)
        return CompletedProcess(command, 0, b"patch")

    monkeypatch.setattr("qg_python.diff.anyio.run", run)
    assert diff.patch_for_base("origin/main") == "patch"
    assert observed[0][-2] == "origin/main...HEAD"
    assert diff.base_source("origin/main", "config.yml") == "patch"
    assert observed[1][1:] == ["merge-base", "origin/main", "HEAD"]
    assert observed[2][1:] == ["cat-file", "blob", "patch:config.yml"]

    monkeypatch.setattr("qg_python.diff.GIT", None)
    with pytest.raises(RuntimeError, match="git executable"):
        diff.patch_for_base("main")


def test_suppression_gate_detects_source_and_configuration_directives() -> None:
    directive = "# " + "noqa: S101"
    source = f"value = 1\nunsafe()  {directive}\n"
    config = '[tool.ruff.lint]\nignore = ["S101"]\n'

    source_findings = suppressions.scan_source("app.py", source, frozenset({2}))
    config_findings = suppressions.scan_source("pyproject.toml", config, frozenset({2}))

    expected_directive = directive.partition(":")[0]
    assert source_findings == (
        Finding("app.py", 2, 11, f"new suppression is not allowed: {expected_directive}"),
    )
    assert config_findings == (
        Finding("pyproject.toml", 2, 1, "new suppression is not allowed: ignore ="),
    )
    assert suppressions.scan_source("app.py", source, frozenset({1})) == ()


def test_object_annotation_gate_handles_nested_forward_and_invalid_annotations() -> None:
    source = "value: dict[str, object]\nother: 'list[object]'\n"

    findings = object_annotations.scan_source("app.py", source, frozenset({1, 2}))

    assert findings == (
        Finding(
            "app.py",
            1,
            18,
            "annotation must be more specific than object: dict[str, object]",
        ),
        Finding(
            "app.py",
            2,
            8,
            "annotation must be more specific than object: 'list[object]'",
        ),
    )
    assert object_annotations.scan_source("app.py", "value: [\n", frozenset({1}))[0].line == 1
    assert object_annotations.scan_source("app.py", "value: str\n", frozenset({1})) == ()
    functions = (
        "async def run(value: module.object, *args: object, **kwargs: str) -> object:\n"
        "    return value\n"
    )
    assert len(object_annotations.scan_source("app.py", functions, frozenset({1}))) == 3
    assert object_annotations.object_location(ast_constant("not [valid")) is None
    assert object_annotations.object_location(ast_constant("list[str]")) is None
    assert object_annotations.annotation_nodes(ast.parse("def plain(value: str): pass\n"))


def test_triple_quote_gate_checks_inline_opening_closing_and_token_errors() -> None:
    inline = 'value = """inline"""\n'
    opening = 'value = """content\nnext\n"""\n'
    closing = 'value = """\ncontent"""\n'

    assert scan_triple_quotes("app.py", inline, frozenset({1})) == (
        Finding("app.py", 1, 9, "one-line string must use quotes"),
    )
    assert scan_triple_quotes("app.py", opening, frozenset({1})) == (
        Finding("app.py", 1, 9, "triple quote must open alone"),
    )
    assert scan_triple_quotes("app.py", closing, frozenset({2})) == (
        Finding("app.py", 2, 8, "triple quote must close alone"),
    )
    assert scan_triple_quotes("app.py", 'value = """unterminated', frozenset({1}))
    assert scan_triple_quotes("app.py", opening, frozenset({2})) == ()
    assert scan_triple_quotes("app.py", 'value = "ordinary"\n', frozenset({1})) == ()
    assert scan_triple_quotes("app.py", inline, frozenset()) == ()
    fstring = 'value = f"""content {1}\nnext\n"""\n'
    assert scan_triple_quotes("app.py", fstring, frozenset({1})) == (
        Finding("app.py", 1, 10, "triple quote must open alone"),
    )
    assert scan_triple_quotes("app.py", 'value = f"ordinary"\n', frozenset({1})) == ()
    assert scan_triple_quotes("app.py", '"""Documentation."""\n', frozenset({1})) == ()
    assert scan_triple_quotes("app.py", 'if enabled:\n    """inline"""\n', frozenset({2}))
    assert scan_triple_quotes("app.py", 'r"""Documentation."""\n', frozenset({1})) == ()
    assert scan_triple_quotes("app.py", "", frozenset()) == ()


def test_time_bomb_gate_classifies_units_and_ignores_unrelated_numbers() -> None:
    seconds = "1_700_" + "000_000"
    milliseconds = "1700000" + "000000"
    assert time_bombs.timestamp_unit(seconds) == "seconds"
    assert time_bombs.timestamp_unit("42") is None
    findings = time_bombs.scan_source(
        "app.py",
        f"safe = 42\nexpires = {milliseconds}\n",
        frozenset({2}),
    )
    assert findings == (
        Finding(
            "app.py",
            2,
            11,
            f"possible Unix timestamp in milliseconds: {milliseconds}",
        ),
    )
    assert time_bombs.scan_source("app.py", "value = 9999999999999999999\n", frozenset({1})) == ()


def test_no_comment_gate_allows_directives_and_reports_comments(tmp_path: Path) -> None:
    source = tmp_path / "app.py"
    directive = "# " + "noqa: S101"
    source.write_text(f"#!/usr/bin/env python\nvalue = 1  {directive}\nother = 2  # explanation\n")

    findings = no_comments.scan_file(source)

    assert len(findings) == 1
    assert findings[0].line == 3
    assert no_comments.python_files((tmp_path,)) == (source,)
    assert no_comments.main([str(tmp_path)]) == 1

    malformed = tmp_path / "malformed.py"
    malformed.write_text('value = """unterminated')
    assert "cannot tokenize" in no_comments.scan_file(malformed)[0].message


def test_flaky_gate_selects_and_repeats_changed_python_tests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "test_feature.py").write_text("def test_feature(): pass\n")
    monkeypatch.setattr(
        "qg_python.flaky.patch_for_base",
        lambda _base: (
            "diff --git a/test_feature.py b/test_feature.py\n"
            "+++ b/test_feature.py\n"
            "@@ -0,0 +1 @@\n"
            "+def test_feature(): pass"
        ),
    )
    calls = []

    def run(command: tuple[str, ...], *, check: bool) -> CompletedProcess[str]:
        calls.append((command, check))
        return CompletedProcess(command, 0)

    monkeypatch.setattr(
        "qg_python.flaky.anyio.run",
        lambda _function, command: run(tuple(command), check=False),
    )

    assert flaky.changed_test_files("main") == ("test_feature.py",)
    assert flaky.repeat(("test_feature.py",), 3) == 0
    assert len(calls) == 3


def test_flaky_gate_returns_first_failure_and_report_writes_findings(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "qg_python.flaky.anyio.run",
        lambda _function, command: CompletedProcess(command, 1),
    )
    assert flaky.repeat(("test_feature.py",), 3) == 1
    assert "repeat 1/3" in capsys.readouterr().err

    finding = Finding("app.py", 1, 2, "failure")
    assert report((finding,)) == 1
    assert "app.py:1:2" in capsys.readouterr().out
    assert report(()) == 0


def test_flaky_gate_runs_every_attempt_and_detects_mixed_results(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    results = iter((1, 0, 0))
    calls = []

    def run(
        _function: Callable[..., CompletedProcess[str]],
        command: list[str],
    ) -> CompletedProcess[str]:
        calls.append(command)
        return CompletedProcess(command, next(results))

    monkeypatch.setattr("qg_python.flaky.anyio.run", run)

    assert flaky.repeat(("test_feature.py",), 3) == 1
    assert len(calls) == 3
    assert "flaky across repeated runs" in capsys.readouterr().err


def test_flaky_process_adapter_disables_subprocess_checking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = []

    async def run_process(command: list[str], *, check: bool) -> CompletedProcess[bytes]:
        observed.append((command, check))
        return CompletedProcess(command, 0)

    monkeypatch.setattr("qg_python.flaky.anyio.run_process", run_process)

    result = anyio.run(flaky.run_test, ["python", "-m", "pytest"])

    assert result.returncode == 0
    assert observed == [(["python", "-m", "pytest"], False)]


def test_gate_main_functions_handle_clean_and_failing_changes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    changed = diff.ChangedFile("app.py", "value: object\n", frozenset({1}))
    calls = []

    def selected(base: str, suffixes: tuple[str, ...]) -> tuple[diff.ChangedFile, ...]:
        calls.append((base, suffixes))
        return (changed,)

    for module in (suppressions, object_annotations, time_bombs, triple_quotes):
        monkeypatch.setattr(module, "changed_files", selected)
    assert object_annotations.main(["--base", "main"]) == 1
    assert suppressions.main(["--base", "main"]) == 0
    assert time_bombs.main(["--base", "main"]) == 0
    assert triple_quotes.main(["--base", "main"]) == 0
    assert calls == [
        ("main", (".py",)),
        ("main", suppressions.SUFFIXES),
        ("main", (".py", ".sh")),
        ("main", (".py",)),
    ]

    directive = "# " + "noqa: S101"
    suppression_change = diff.ChangedFile(
        "app.py",
        f"safe = 1\nunsafe()  {directive}\n",
        frozenset({1, 2}),
    )
    monkeypatch.setattr(
        suppressions,
        "changed_files",
        lambda base, suffixes: (
            (suppression_change,)
            if (base, suffixes) == ("origin/main", suppressions.SUFFIXES)
            else ()
        ),
    )
    assert suppressions.main([]) == 1

    monkeypatch.setattr("qg_python.flaky.changed_test_files", lambda _base: ())
    assert flaky.main(["--base", "main"]) == 0
    with pytest.raises(SystemExit):
        flaky.main(["--attempts", "1"])

    empty = tmp_path / "empty"
    empty.mkdir()
    assert no_comments.main([str(empty)]) == 0


def ast_constant(value: str) -> ast.Constant:
    return ast.Constant(value=value, lineno=1, col_offset=0)


@pytest.mark.parametrize("changed", ["tests/conftest.py", "tests/helpers.py", "tests/__init__.py"])
def test_flaky_gate_runs_test_scope_for_fixture_and_helper_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "tests").mkdir()
    (tmp_path / changed).write_text("value = 1\n")
    (tmp_path / "tests/test_sample.py").write_text("def test_sample():\n    assert 1 == 1\n")
    monkeypatch.setattr(
        "qg_python.flaky.patch_for_base",
        lambda _base: (
            f"diff --git a/{changed} b/{changed}\n+++ b/{changed}\n@@ -1 +1 @@\n+value = 1\n"
        ),
    )
    selected = flaky.changed_test_files("main")
    assert selected == ("tests",)
    assert flaky.repeat(selected, 2) == 0


def test_flaky_gate_does_not_collect_application_modules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "application.py").write_text("value = 1\n")
    monkeypatch.setattr(
        "qg_python.flaky.patch_for_base",
        lambda _base: (
            "diff --git a/application.py b/application.py\n"
            "+++ b/application.py\n@@ -1 +1 @@\n+value = 1\n"
        ),
    )
    assert flaky.changed_test_files("main") == ()


def test_flaky_gate_selects_the_directory_containing_a_nested_helper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    changed = "tests/unit/helpers.py"
    (tmp_path / "tests/unit").mkdir(parents=True)
    (tmp_path / changed).write_text("value = 1\n")
    (tmp_path / "tests/unit/test_sample.py").write_text("def test_sample():\n    assert 1 == 1\n")
    monkeypatch.setattr(
        "qg_python.flaky.patch_for_base",
        lambda _base: (
            f"diff --git a/{changed} b/{changed}\n+++ b/{changed}\n@@ -1 +1 @@\n+value = 1\n"
        ),
    )

    assert flaky.changed_test_files("main") == ("tests/unit",)


@pytest.mark.parametrize("source", ["pass\n", "value = 1  # ordinary\n", "value = (\n"])
def test_native_source_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("app.py").write_text(source)
    output = Path("reports/result.json")
    args = [".", "--output", str(output)]
    expected = int(source != "pass\n")
    assert no_comments.main(args) == expected
    snapshot = output.read_bytes()
    payload = json.loads(snapshot)
    assert payload["status"] == ("failed" if expected else "passed")
    assert len(payload["findings"]) == expected
    diagnostics = capsys.readouterr().out
    for finding, annotation in zip(payload["findings"], payload["annotations"], strict=True):
        location = finding["location"]
        assert annotation["location"] == location
        assert diagnostics == (
            f"app.py:{location['startLine']}:{location['startColumn']}: error: "
            f"{annotation['message']}\n"
        )
    assert no_comments.main(args) == expected
    assert output.read_bytes() == snapshot


def test_native_invalid_base(tmp_path: Path) -> None:
    output = tmp_path / "result.json"
    assert suppressions.main(["--base=--bad", "--output", str(output)]) == 2
    payload = json.loads(output.read_bytes())
    assert payload["failureKind"] == "infrastructure"
    assert payload["summary"] == "Cannot scan sources: invalid base ref: --bad"


def test_native_unsupported_location(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    Path("bad\\name.py").write_text("# ordinary\n")
    assert no_comments.main([".", "--output", "result.json"]) == 2
    assert "Unsupported source path" in Path("result.json").read_text()


def test_comment_indentation_error(tmp_path: Path) -> None:
    source = tmp_path / "app.py"
    source.write_text("if True:\n    pass\n  pass\n")
    assert no_comments.scan_file(source)[0].line == 3


def test_native_missing_revision(tmp_path: Path) -> None:
    output = tmp_path / "result.json"
    assert time_bombs.main(["--base", "nonexistent-base-for-qg-test", "--output", str(output)]) == 2
    payload = json.loads(output.read_bytes())
    assert payload["failureKind"] == "infrastructure"
    assert "git diff against nonexistent-base-for-qg-test failed" in payload["summary"]


def test_native_unwritable_destination(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert no_comments.main([str(tmp_path), "--output", str(tmp_path)]) == 2
    assert f"Cannot write native report to {tmp_path}" in capsys.readouterr().err


def test_token_error_without_location(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "app.py"
    source.write_text("pass\n")

    def broken() -> None:
        message = "missing location"
        raise no_comments.tokenize.TokenError(message)

    monkeypatch.setattr(no_comments.tokenize, "generate_tokens", lambda _: broken())
    (finding,) = no_comments.scan_file(source)
    assert (finding.line, finding.column) == (1, 1)


@pytest.mark.parametrize(
    ("previous", "expected"),
    [
        ("paths:\n  workflow:\n    ignore:\n      - old\n", 0),
        ("paths:\n  workflow:\n  ignore:\n    - old\n", 1),
        ("paths:\n  workflow:\n    ignore:\n      - other\n", 1),
        ("paths:\n  workflow:\n ignore:\n      - old\n", 1),
        (None, 1),
    ],
)
def test_yaml_suppression_indentation(
    monkeypatch: pytest.MonkeyPatch, previous: str | None, expected: int
) -> None:
    source = "paths:\n    workflow:\n        ignore:\n            - old\n"
    change = diff.ChangedFile("actionlint.yaml", source, frozenset({2, 3, 4}))
    monkeypatch.setattr(suppressions, "changed_files", lambda *_: (change,))
    monkeypatch.setattr(suppressions, "base_source", lambda *_: previous)
    assert suppressions.main([]) == expected


def test_real_git_patch_tracks_spaces_hunk_headers_and_non_utf8(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)

    def git(*args: str) -> str:
        return (
            anyio.run(
                anyio.run_process,
                [
                    "git",
                    "-c",
                    "user.name=Tester",
                    "-c",
                    "user.email=test@example.org",
                    "-c",
                    "commit.gpgsign=false",
                    *args,
                ],
            )
            .stdout.decode()
            .strip()
        )

    git("init", "-q")
    git("commit", "--allow-empty", "-qm", "base")
    base = git("rev-parse", "HEAD")
    Path("with space.py").write_text("x = 1\n")
    Path("plus.py").write_text("++ x\ny = 2\n")
    Path("notes.txt").write_bytes(b"note: \xe9\n")
    git("add", ".")
    git("commit", "-qm", "changes")
    assert {item.path: item.added_lines for item in diff.changed_files(base, (".py",))} == {
        "plus.py": {1, 2},
        "with space.py": {1},
    }

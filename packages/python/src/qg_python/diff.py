"""Read changed repository lines without depending on a hosting provider."""

from __future__ import annotations

import ast
import re
import shutil
import tokenize
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import anyio

BASE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]*$")
HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
GIT = shutil.which("git")


@dataclass(frozen=True)
class ChangedFile:
    """Carry current source and added destination lines for one changed file."""

    path: str
    source: str
    added_lines: frozenset[int]


def validated_base(value: str) -> str:
    """Return a ref safe to pass as one argv item to Git."""
    if BASE_RE.fullmatch(value) is None:
        message = f"invalid base ref: {value}"
        raise ValueError(message)
    return value


def patch_for_base(base: str) -> str:
    """Return a zero-context patch from the merge base to HEAD."""
    if GIT is None:
        message = "git executable is required"
        raise RuntimeError(message)
    completed = anyio.run(
        partial(anyio.run_process, check=False),
        [
            GIT,
            "diff",
            "--unified=0",
            "--no-ext-diff",
            "--diff-filter=ACMR",
            f"{validated_base(base)}...HEAD",
            "--",
        ],
    )
    if completed.returncode:
        detail = completed.stderr.decode(errors="replace").strip()
        message = f"git diff against {base} failed: {detail}"
        raise RuntimeError(message)
    return completed.stdout.decode(errors="surrogateescape")


def base_source(base: str, path: str) -> str | None:
    """Read the same path at the diff merge base, if it exists."""
    if GIT is None:
        return None
    run = partial(anyio.run_process, check=False)
    ancestor = anyio.run(run, [GIT, "merge-base", validated_base(base), "HEAD"])
    if ancestor.returncode:
        return None
    revision = ancestor.stdout.decode().strip()
    blob = anyio.run(run, [GIT, "cat-file", "blob", f"{revision}:{path}"])
    return None if blob.returncode else blob.stdout.decode()


def added_lines_by_path(patch: str) -> dict[str, frozenset[int]]:
    """Parse added destination line numbers from a unified Git patch."""
    path: str | None = None
    line_number: int | None = None
    result: dict[str, set[int]] = {}
    for line in patch.split("\n"):
        if line.startswith("diff --git "):
            path = None
            line_number = None
            continue
        if line_number is None and line.startswith("+++ "):
            path = _patch_path(line[4:].partition("\t")[0])
            if path is not None:
                result.setdefault(path, set())
            continue
        match = HUNK_RE.match(line)
        if match is not None:
            line_number = int(match.group(1))
            continue
        if path is None or line_number is None or line.startswith("\\ No newline"):
            continue
        if line.startswith("+"):
            result[path].add(line_number)
            line_number += 1
        elif not line.startswith("-"):
            line_number += 1
    return {path: frozenset(lines) for path, lines in result.items() if lines}


def _patch_path(value: str) -> str | None:
    decoded = value
    if value.startswith('"'):
        literal = str(ast.literal_eval(value))
        decoded = literal.encode("latin1").decode("utf-8", errors="surrogateescape")
    return decoded[2:] if decoded.startswith("b/") else None


def changed_files(base: str, suffixes: tuple[str, ...]) -> tuple[ChangedFile, ...]:
    """Load changed existing files matching the selected suffixes."""
    result = []
    for path, lines in added_lines_by_path(patch_for_base(base)).items():
        source_path = Path(path)
        if source_path.suffix.lower() not in suffixes or not source_path.is_file():
            continue
        if source_path.suffix.lower() == ".py":
            with tokenize.open(source_path) as source:
                text = source.read()
        else:
            text = source_path.read_text(encoding="utf-8")
        result.append(ChangedFile(path, text, lines))
    return tuple(sorted(result, key=lambda item: item.path))

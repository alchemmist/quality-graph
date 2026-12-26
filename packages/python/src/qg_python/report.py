"""Render deterministic source diagnostics for local and CI gates."""

from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

MAX_PATH = 4096
MAX_REPORT_BYTES = 10 * 1024 * 1024

type JsonValue = str | int | list[JsonValue] | dict[str, JsonValue]


@dataclass(frozen=True, order=True)
class Finding:
    """Describe one source-located quality violation."""

    path: str
    line: int
    column: int
    message: str

    def diagnostic(self) -> str:
        """Render the shared compiler-style diagnostic format."""
        return f"{self.path}:{self.line}:{self.column}: error: {self.message}"


def report(findings: tuple[Finding, ...]) -> int:
    """Print sorted findings and return the gate exit code."""
    if findings:
        sys.stdout.write("\n".join(finding.diagnostic() for finding in sorted(findings)) + "\n")
    return int(bool(findings))


def run_gate[T](
    rule: str,
    output: Path | None,
    select: Callable[[], tuple[T, ...]],
    scan: Callable[[T], tuple[Finding, ...]],
) -> int:
    """Scan once and render the same diagnostics locally and to the native adapter."""
    payload: dict[str, JsonValue] = {}
    try:
        files = select()
        findings = tuple(sorted({item for file in files for item in scan(file)}))
        code = report(findings)
        if output is not None:
            payload = native_report(rule, findings, len(files))
    except (OSError, ValueError, SyntaxError, RuntimeError) as error:
        message = f"Cannot scan sources: {error}"[:1000]
        sys.stderr.write(message + "\n")
        payload = {
            "reportVersion": 0,
            "status": "failed",
            "failureKind": "infrastructure",
            "summary": message,
            "diagnostics": [{"kind": "infrastructure", "message": message, "detail": ""}],
        }
        code = 2
    if output is not None:
        try:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
        except OSError as error:
            sys.stderr.write(f"Cannot write native report to {output}: {error}\n")
            return 2
    return code


def native_report(rule: str, findings: tuple[Finding, ...], scanned: int) -> dict[str, JsonValue]:
    """Build a producer-v0 report; the collector supplies trusted identity and provenance."""
    items: list[JsonValue] = []
    annotations: list[JsonValue] = []
    occurrences: Counter[tuple[str, str]] = Counter()
    result: dict[str, JsonValue] = {
        "reportVersion": 0,
        "status": "failed" if findings else "passed",
        "summary": f"Scanned {scanned} files; found {len(findings)} violations.",
        "metrics": [
            {"label": "Files scanned", "value": str(scanned)},
            {"label": "Findings found", "value": str(len(findings))},
        ],
        "findings": items,
        "annotations": annotations,
        "omittedFindings": len(findings),
    }
    if findings:
        result["failureKind"] = "quality"
    remaining = MAX_REPORT_BYTES - len(json.dumps(result)) - 1
    for item in findings[:10_000]:
        path = Path(item.path).absolute().relative_to(Path.cwd()).as_posix()
        if ".." in Path(path).parts or "\\" in path or len(path) > MAX_PATH:
            message = f"Unsupported source path: {path}"
            raise ValueError(message)
        key = (path, item.message)
        occurrences[key] += 1
        identity = json.dumps([rule, *key, occurrences[key]])
        fingerprint = hashlib.sha256(identity.encode()).hexdigest()
        location: dict[str, JsonValue] = {
            "path": path,
            "startLine": item.line,
            "endLine": item.line,
            "startColumn": item.column,
            "endColumn": item.column,
        }
        shared: dict[str, JsonValue] = {"message": item.message[:1000], "location": location}
        entry = shared | {
            "severity": "error",
            "ruleId": rule,
            "fingerprint": fingerprint,
            "id": fingerprint,
        }
        annotation = shared | {"level": "error"}
        remaining -= len(json.dumps([entry, annotation]))
        if remaining < 0:
            break
        items.append(entry)
        annotations.append(annotation)
    result["omittedFindings"] = len(findings) - len(items)
    return result

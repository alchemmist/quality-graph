"""Single-repository, single-lane SQLite coordinator behind authenticated handlers."""

import json
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TypedDict


class Admission(TypedDict):
    """Response returned by the admission endpoint."""

    reason: str
    request: dict[str, str]
    base_sha: str


Artifact = dict[str, str | int]
Receipt = Mapping[str, str | Artifact | list[Artifact]]


@dataclass
class Lane:
    """Persist across both verification and publication; never infer deployment from CI."""

    deployed: str
    owner: dict[str, str] | None = None
    artifact: Artifact | None = None
    waiver_record: str = ""
    last: str = ""
    failure: str = ""
    retries: int = 0
    deadline: int = 0

    def admit(self, request: dict[str, str], now: int) -> Admission:
        """Caller authenticates the workflow and current protected tip before entry."""
        head = request["head_sha"]
        if self.owner:
            reason = "busy"
        elif self.deployed == head:
            reason = "unchanged"
        elif head == self.last and self.failure and request["trigger"] != "workflow_dispatch":
            reason = self.failure
        else:
            if head != self.last or request["trigger"] == "workflow_dispatch":
                self.retries = 0
            self.last, self.failure = head, ""
            self.owner = request.copy()
            self.deadline = now + 21600
            reason = "admitted"
        return {"reason": reason, "request": request, "base_sha": self.deployed}

    def failed(self, request: dict[str, str], *, infrastructure: bool = False) -> None:
        """Consume terminal negative evidence. Unknown failures block automatic retries."""
        if self.owner != request or self.artifact is not None:
            raise ValueError("not verifying this candidate")
        self.owner = None
        self.failure = "quality-failed"
        if infrastructure:
            self.retries += 1
            self.failure = "retry-exhausted" if self.retries > 2 else ""

    def recover(self, now: int, *, terminal_without_candidate: bool) -> None:
        """Reconcile overdue verification only after independent provider confirmation."""
        if self.owner and self.deadline <= now and terminal_without_candidate:
            self.failed(self.owner)

    def claim(self, receipt: Receipt) -> None:
        """After evidence validation, fence stale publishers and pin exact retry input."""
        artifact = receipt.get("artifact")
        if not self.owner or not isinstance(artifact, dict) or not artifact:
            raise ValueError("missing candidate")
        expected: dict[str, str | Artifact | list[Artifact]] = {
            **self.owner,
            "base_sha": self.deployed,
            "artifact": artifact,
        }
        if "waivers" in receipt:
            waivers = receipt["waivers"]
            if not isinstance(waivers, list) or not waivers:
                raise ValueError("missing waiver evidence")
            expected["waivers"] = waivers
        record = json.dumps(receipt["waivers"], sort_keys=True) if "waivers" in receipt else ""
        if receipt != expected:
            raise ValueError("stale candidate")
        if self.artifact is not None and artifact != self.artifact:
            raise ValueError("artifact changed")
        if self.artifact is not None and record != self.waiver_record:
            raise ValueError("waiver evidence changed")
        self.waiver_record = record
        self.artifact = artifact.copy()

    def confirmed(self, receipt: Receipt) -> None:
        """Call only with an independent deployment acknowledgement."""
        if not self.artifact:
            raise ValueError("deployment not started")
        self.claim(receipt)
        self.waiver_record = ""
        self.deployed, self.owner, self.artifact = self.last, None, None


@contextmanager
def transaction(path: Path) -> Iterator[Lane]:
    """Acquire the writer before reading, commit before replying; missing state is fatal."""
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        (data,) = db.execute("SELECT data FROM lane WHERE id=1").fetchone()
        lane = Lane(**json.loads(data))
        yield lane
        db.execute("UPDATE lane SET data=? WHERE id=1", (json.dumps(asdict(lane)),))

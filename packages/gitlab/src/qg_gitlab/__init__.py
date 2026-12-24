"""Expose the independently installed GitLab provider."""

from pathlib import Path

from qg_gitlab.compiler import CAPABILITIES, compile_graph, root_merge_problems, starter
from quality_graph_core.graph import Graph
from quality_graph_core.provider import GeneratedProject


class GitLabProvider:
    """Own GitLab compilation and provider-native initialization."""

    name = "gitlab"
    capabilities = CAPABILITIES

    def generate(self, graph: Graph) -> GeneratedProject:
        """Return the complete deterministic GitLab project."""
        return compile_graph(graph)

    def merge_problems(self, root: Path, generated: GeneratedProject) -> tuple[str, ...]:
        """Report include-mode merge hazards without touching hand-owned files."""
        return root_merge_problems(root, generated)

    def starter_configuration(
        self, default_branch: str, preset: str, *, execution_only: bool = False
    ) -> str:
        """Return a GitLab starter for either supported repository preset."""
        if preset not in {"oss", "internal"}:
            message = f"unsupported GitLab preset: {preset}"
            raise ValueError(message)
        return starter(default_branch, execution_only=execution_only)


provider = GitLabProvider()

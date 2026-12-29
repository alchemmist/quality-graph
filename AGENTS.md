# Repository knowledge

Start at [docs/README.md](docs/README.md). Follow only the narrowest relevant route. Check constraints and decisions, then verify important behavior against source, tests and configuration.

Maintain the wiki as part of implementation, without a separate request. Correct errors, capture durable discoveries on canonical pages first and preserve useful history and links. Before committing or finishing, review the whole change against the [maintenance checklist](docs/internal/maintenance.md). Update affected knowledge, indexes and cross-links in the same logical change. A task leaving relevant documentation inaccurate or materially incomplete is unfinished. Skip edits with no durable impact.

# Pull request protocol

1. Open each PR as a draft. Mark it ready for review only after all CI checks pass.
2. Review each bot comment. If valid, fix it in a new commit, reply with the commit link, then resolve the thread. If not applicable, explain why in a reply, then resolve the thread.
3. A PR is ready to merge when CI is green on the latest commit and no review threads remain unresolved.

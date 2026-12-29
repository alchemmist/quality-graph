# Maintaining repository knowledge

## Impact review

Start at the [router](../README.md). Check `git status --short`, `git diff`, `git diff --cached` and the committed range against the actual task base (`git diff <base>...HEAD`). Include new files. Review each affected boundary before committing **and** before finishing:

| If the change affects | Inspect and update as needed |
| --- | --- |
| Architecture, dependencies, domain behavior, state or data models | [Lifecycle](architecture.md), [providers](providers.md), [vocabulary](../../CONTEXT.md), declaration and artifact schemas |
| Public or internal contracts, configuration, defaults, compatibility | Public reference, CLI examples, generated consumers, [migration](../migration.md) and relevant tests |
| Operations, permissions, failure paths, limitations | Provider guides, [security](../security.md), [symptoms](symptoms.md) and recovery evidence |
| Development, tests or validation | [Development](development.md), Make targets, CI placement and [testing](../testing.md) |
| Decisions or newly discovered constraints | Canonical subject first, [decision record](decisions.md) for durable choices with evidence and supersession |
| New, moved, renamed or removed concepts | Inbound links, [entities](entities.md), aliases, symptoms and router if a new task route is needed |

## Resolve contradictions

Compare implementation with representative tests and the generated consumer. Distinguish current source from the release in [docs-release.toml](../../docs-release.toml). Use `git log -- path`, `git blame` and `git show` for the introducing change; don't infer intent from a filename or an open issue. Record the observed constraint, evidence and affected callers. Mark unknown rationale explicitly. Never copy secrets or private incident details.

Keep public instructions in the existing site pages. Put contributor-only notes under `docs/internal/` and link them from the narrowest reachable page. Link past trials as bounded evidence; don't convert historical plans into active instructions. Add a handoff only for real unfinished work with a verified baseline, outstanding question and safe next check. Preserve anchors when changing headings. Skip churn for purely mechanical changes.

## Audit

For a periodic review, compare recently changed source paths and regressions with index coverage. Walk one change and one failure starting only from [AGENTS](../../AGENTS.md). Follow the links to the owning symbol, negative tests and validation command. Fix dead ends and collapse duplicate instructions. Check the [site build](development.md#documentation-site) separately from the repository wiki.

## Validation

Run `make wiki-check` from the root (Python standard library only, no network). The [checker](../../scripts/check_wiki.py) requires agent, skill, router, index and maintenance files. It follows inline relative links from the router through `docs/internal/` to detect isolated pages and checks local targets and simple Markdown headings from wiki and agent pages. Use `[label](path#heading)` with simple paths, unique plain `#` headings and fenced examples. It isn't a general Markdown parser: reference links, complex slugs, raw HTML and external URLs are outside scope. It cannot verify behavior or freshness.

Run `.venv/bin/pytest -q tests/test_check_wiki.py` after checker changes. `make site-build` includes the check in existing documentation jobs and separately validates the public site. Inspect the built site to ensure internal notes remain excluded. Keep skill front matter intact: the optional [staged formatter](../../scripts/format_staged.py) applies mdformat to Markdown, which can rewrite YAML front matter.

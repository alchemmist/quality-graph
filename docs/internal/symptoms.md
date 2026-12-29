# First checks by symptom

These are diagnostic paths from code and tests, not claims about production incidents. Start read-only; compare the exact revision and attempt before rerunning anything.

| Observation | First useful check | Reference |
| --- | --- | --- |
| Provider not installed / multiple installed implementations | Check the selected environment's metadata, not just imports. A doctor registration does not register a compiler. | [Discovery](../../apps/qg/src/qg_cli/providers.py), [install](../troubleshooting.md#provider-is-not-installed) |
| `stale generated file` / `retired generated file` | Run `make graph-validate` at the repository root. Expect no differences. Check provider version and declared outputs before regenerating. | [Ownership](architecture.md#file-ownership) |
| `Refusing to overwrite unmanaged generated file` / malformed block | Inspect file markers, symlinks and paired ignore delimiters. Preserve user content; do not force ownership. | [Project tests](../../tests/test_project.py) |
| `expected one flow` / `event projection excludes dependencies` | Distinguish ambiguous event selection from a legacy prerequisite outside the event. | [Projection](architecture.md#generation) |
| Full selection rejects a route | Check false edges and active joins before changing the condition. | [Selection diagnostics](../troubleshooting.md#full-selection-rejects-a-route) |
| `policy rejection:` / `graphDigest` mismatch | Compare effective PR projections, including relative order and existing false consumers. Not an upload retry problem if governance changed. | [Migration rules](../security.md#graph-evolution), [HTTP tests](../../tests/integration/test_declaration_migration_http.py) |
| `Missing result artifacts` / green native job, red gate | Distinguish a decision marker from an active check. Check upload, exact run/attempt and evidence identity before investigating policy. | [Routing](providers.md#github), [artifact tests](../../tests/test_artifacts.py) |
| Dashboard waiting or older than head | Compare live PR head, latest associated run and attempt. A newer head can exist without a successor run. | [Waiting](../troubleshooting.md#dashboard-says-waiting-for-github-actions), [history](decisions.md#records) |
| Ignore has no effect | Check role, current target ID, policy and failure kind. An adapter failure cannot be approved. | [Commands](../commands.md), [policy](../../tests/test_policy.py) |
| `Lua script differs from the compiled declaration` | Compare file at execution revision to compiled source; distinguish worker timeout from command failure. | [Collection](../../packages/core/src/quality_graph_core/collection.py), [Lua tests](../../tests/test_lua.py) |
| `Publisher did not acknowledge the current job execution` / `Trusted Quality Graph status was not installed` | Distinguish job retry from pipeline gate. Check current MR SHA, pipeline ID and trusted publisher note before looking for a report that might not yet exist. | [Gate acknowledgements](providers.md#gate-acknowledgements) |
| Required checks configured in both classic protection and a repository ruleset | Inspect both surfaces read-only. This is ambiguous ownership, not a stale generated file. | [Branch settings](providers.md#presentation-and-branch-settings) |
| GitLab summary absent after retry | Compare MR head pipeline and job IDs/statuses. A changed snapshot can abort publication; check bot identity and protected target separately. | [Reconciliation](providers.md#gitlab), [incident response](../gitlab-doctor.md#incident-response) |
| GitLab result small but bundle rejected | Measure whole job archive before expanded Result bytes. Conflicting duplicate paths also fail. | [Limits](../gitlab-evidence.md#limits), [transport tests](../../tests/test_gitlab_transport.py) |
| Diff gate cannot find base or misses local edits | `git merge-base origin/main HEAD` should print a commit; `git diff --stat origin/main...HEAD` excludes uncommitted edits. | [Python gates](development.md#python-gates) |
| Pilot fixture raises `FileNotFoundError` for `python` | Direct invocation of a venv pytest executable need not put Python on `PATH`. Use `make t-fast` or run pytest via uv. | [Fixture subprocess](../../tests/test_gitlab_pilot.py), [validation](development.md#choose-validation-by-boundary) |
| Site builds locally but smoke fails | Check rendered markers, tag target and documented release, not just workspace package metadata. | [Site checks](development.md#documentation-site) |

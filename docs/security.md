# Permissions and fork security

Quality Graph separates execution from publication.

Keep `pull_request` execution read-only and secret-free for both forks and same-repository
branches. Explicitly set `persist-credentials: "false"` on checkout steps: the compiler
passes through setup inputs rather than disabling checkout credentials for you.

By default the publisher runs trusted code from the default branch through `workflow_run`. It never
checks out pull-request code. Downloaded artifacts are treated as untrusted data and checked
for metadata digest, archive size, file count, ZIP traversal and symlinks before JSON parsing.
The parsed result is then checked for node identity, pull request, head SHA, run, attempt and graph digest.

For [native checks](configuration.md#native-github-checks), the publisher verifies
that the workflow at the immutable PR head exactly matches trusted compilation of
an admissible declaration. It checks the physical job, run, attempt and head SHA,
then requires one successful command step in a successful job. An avoided command
requires a successful approval gate and current authorization, and stays skipped.
A green job cannot replace an explicit report. No log parsing is involved.

For reruns, result admission uses the last execution of each declared job at or before the
publication attempt, resolved through GitHub attempt-specific job history. Retained artifacts
are accepted only for that execution; a rerun with no result cannot reuse an older success.
Future attempts and conflicting results for the same node and attempt fail validation. Identical
duplicate results are accepted. Missing, ambiguous, or incomplete job evidence fails closed.
Raw passed results cannot override failed or cancelled job evidence. Approval policy is applied
only after admission, preserving approvals of valid quality findings. The publisher, watcher, and
administrator commands share this admission path. First attempts accept only attempt-1 evidence. Native and routed checks require job metadata even on the first attempt.

The event publisher serializes associated runs by PR number, falling back to head SHA for
empty associations. The queue includes live observation, so a newer job can wait for an
older watcher to notice supersession. This is not a transaction across GitHub resources.
Do not run two publisher modes in parallel. Inconsistent run pages and missing attempts
defer publication rather than authorize a write.

One publisher invocation owns the live dashboard for the complete workflow run. It polls
authoritative GitHub job state and merges every node by its stable graph identity, so parallel
jobs cannot overwrite each other's lifecycle. The watcher finalizes verified state when
all declared jobs are terminal, while the completed event shares the same concurrency group and
independently repairs the final state. Both paths update the same check run through its stable
workflow-run identity.

Governance configuration always comes from the pull request base SHA. A pull request may
propose graph changes for review, but proposed roles, labels, and controls do not receive
trusted authority before merge.

In [scheduled mode](configuration.md#scheduled-github-publication-opt-in), a default-branch
schedule or input-free operator dispatch reconciles publication. Both jobs have `contents: read`,
`issues: write` and `pull-requests: write`; the reconciler also needs `actions: read` and
`checks: write`, while
the separate issue-comment command job needs `actions: write` for authorized reruns.
Neither job checks out a PR. The reconciler rechecks the current PR and workflow run attempt
after reading evidence and before updating the dashboard, labels and aggregate. The completed
check, written last, is the checkpoint for the next tick.

Default event-publisher permissions are job-specific:

- execution: read-only; the pending node approval gate defaults `pull-requests` to `read` unless specified;
- publication: `actions: read`, `checks: write`, `issues: write`, `contents: read`, `pull-requests: write`;
- commands: `contents: read`, `pull-requests: write`, `issues: write` for command feedback and the ledger, and `actions: write` for authorized reruns.

The dashboard is a conversation comment on a PR, not a review comment. GitHub's
[issue-comment endpoints](https://docs.github.com/en/rest/issues/comments#create-an-issue-comment)
and [label endpoints](https://docs.github.com/en/rest/issues/labels#add-labels-to-an-issue)
are shared between issues and PRs; their permission tables list alternative write permissions.
The `/issues/` URL does not mean that Issues write reliably authorizes a PR write. Grant
Pull requests write on the trusted jobs for PR comments and PR label assignments. Retain
Issues write for repository label management and the command handler's issue-comment reactions.
Neither permission belongs on execution jobs.

Dashboard Markdown is not an authorization source. Checkbox edits are converted to canonical
commands, rolled back, authorized through current collaborator permission, and persisted as
append-only, bot-owned, unedited ledger records.

Do not add secret-bearing PR jobs or replace the trusted publisher with `pull_request_target`.
Credential-bearing execution requires a separate threat-model design.

## Graph evolution

A passing native job alone proves neither command execution (a pending approval can
avoid it) nor preservation of required checks. The publisher can admit additional checks when the existing PR contracts and
base governance are unchanged. Renaming, removing, or rewiring an existing required
check is not additive. Neither editing generated YAML nor retrying the same run grants
approval. A `graphDigest` mismatch compares the expected declaration digest with the
one reported by the execution; it is not a checksum failure in the downloaded ZIP.

One routing edit is additive: keep every literal `condition.changed` selector and
add positive repository-relative Git globs (use `**` only as a whole segment).
For example, expand `['server/tests/**']` to `['server/tests/**', 'server/fixtures/**']`.
Every edited decision must have no existing `.false` consumer, even through a join.
A true edge can only gain paths, and both ordinary dependencies (all) and active
joins (any) preserve that property. Blocked work still fails publication. Exclusions,
selector replacements and changes to existing commands, profiles, edges or policy
are not admitted by this rule. Regenerate the workflow and manifest as usual.

If Actions is green but **Quality Graph** is red on the same SHA, read the aggregate
diagnostic. The publisher may have admitted the results and found a blocking issue,
such as a warning that fails the base policy. Admission can also fail:
`policy rejection: decision route condition.changed ...` calls for a
contract review, whereas `Missing result artifacts` calls for checking result uploads.
Native success cannot substitute for a required report artifact.

Until single-PR topology promotion is supported, use two reviewed changes for a DAG
replacement:

1. Prepare a base migration whose **pull-request** projection contains the intended final
   nodes, dependencies, commands and profiles. Keep the current **push** checks in a
   separate push-only configuration if their replacements need code not yet on main.
   Generate and validate the workflows (`qg generate`, then `qg validate`). Review this
   change as a replacement of required checks. If branch protection requires Quality
   Graph, the old contract will block a non-additive migration. Isolate the migration
   from application changes and have the responsible maintainers review the exact
   commit, including generated workflow and permission changes. Only an actor already
   authorized by repository policy to make this exception should merge that reviewed
   revision; record the approval, commit SHA and expected rejection in the migration PR.
   If policy provides no such procedure, stop: this migration cannot proceed under
   the current rules. Do not disable branch protection or relax artifact admission.
1. Update the application PR against that base. Its push graph can now use the new
   implementation and drop the bootstrap checks. Verify that the effective PR contracts
   match (`pr_contract(project_graph(graph, "pull-request"))` for each declaration),
   regenerate and validate, and run the checks on the updated PR head. If governance or
   a required PR contract still differs, update the reviewed base rather than bypassing
   provenance validation.

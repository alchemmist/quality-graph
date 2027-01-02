# Administrator commands

Commands are complete pull-request comments:

```text
/qg status
/qg help
/qg ignore <finding-or-node>[,<target>...]
/qg remove-ignore <finding-or-node>[,<target>...]
/qg ignore-file <path>[,<path>...]
/qg remove-ignore-file <path>[,<path>...]
```

State-changing commands require a configured collaborator role. The base graph policy must allow the target.
Finding and file targets require current evidence; whole-node approvals can also target eligible base nodes
without an admitted result during an active run. Submit pending approvals separately from
result-level targets. Adding a pending approval normally leaves active work running.

An accepted command creates a transparent immutable authorization record and normally reruns
failed jobs. Removing approval for a skipped node can require a full rerun; recovery can
be deferred until the current run completes. Reactions show acknowledgement, success, invalid input, or forbidden authorization.

Approvals suppress matching quality findings without deleting them. They remain visible,
support exact inverse commands, survive reruns and line movement, and disappear from effective
state when their finding, file, or node target no longer exists.

With `policy.approvals.node: true`, `/qg ignore <node>` marks the node **skipped** for this PR,
including when it reports approvable quality findings. A skipped node does not block the
aggregate `Quality Graph` check. Command, adapter, protocol, infrastructure and cancellation
failures stay failed: whole-node approval applies only to quality failures and passing
executions. `/qg remove-ignore <node>` restores normal evaluation.
For a pending node the generated approval gate runs after setup and can prevent the command
from executing. For completed work an approval does not rewrite native job history. Require the [aggregate check](required-checks.md),
not individual jobs, for merge protection. Missing evidence, cancellation and framework errors still block
blocking nodes.

Editing a hidden marker, a pull-request body, or ordinary Markdown cannot create approval.

The dashboard and any collected Job Summary render controls from the same semantic control model and
canonical command encoder. Job Summary controls are placed at the bottom under a collapsed **For
repository administrators** section. If the summary limit omits actions, the complete semantic
control set remains available in the uploaded result artifact.

# GitHub release train

Use this instead of verification on every push. The generated workflows are checked in here;
`publisher.yml` is a **separate**, adopter-owned `workflow_run` example. The example packages a
source archive, not a deployment. It needs a state service and a deployment service before use.

## Migrate

1. Keep the PR flow. Replace the push flow with `trigger: release-train` as in [qg.yaml](qg.yaml).
   Set `provider.configuration.release-train.repository` to the canonical `owner/repo`. Use a
   reviewed runtime pin, protect the default branch and require review for the declaration,
   generated files and actions. Run `qg generate` and commit the manifest, workflows and removal
   of the old push workflow. Never edit generated files. The PR publisher's schedule is independent.
2. Use either or both triggers. `schedule` accepts one hourly UTC minute list (including a single
   minute), at least five minutes apart including across the hour. GitHub may delay/drop ticks;
   there is no catch-up queue. A superseded event SHA fails preflight instead of executing a
   different declaration. A fresh tick evaluates the then-current tip. Pushes after admission do
   not cancel or change it. Dispatch has no inputs; restrict write access to authorized operators.
   Use a new dispatch, **not** Re-run jobs: attempts other than 1 are ineligible.
3. Set up a default-branch-only `qg-admission` environment (no tags), with HTTPS `QG_RESOLVER`
   variable and admission-only `QG_LEASE_TOKEN` secret. Do not put that secret at repository scope.
   Only the hosted preflight uses it. Restrict self-hosted runner groups to the trusted workflow
   at the protected ref; job conditions alone cannot protect against someone changing workflow
   YAML on another branch. Replace push-only profile routing, for example:

   ```yaml
   runner: ${{ (github.event_name == 'schedule' || github.event_name == 'workflow_dispatch') && vars.TRAIN_RUNNERS == 'enabled' && 'socrat' || 'ubuntu-latest' }}
   ```

   Leave `TRAIN_RUNNERS` unset to use hosted fallback. Disable the train workflow to pause new
   admissions. Do not put production credentials in any project profile.
4. Use `selection: full` for shared DAGs. No change-routing decisions may remain. Keep explicit
   acceptance and build dependencies. Replace `github.event.before` with `QG_BASE_SHA` and use
   `QG_HEAD_SHA` for the other end of **all** differential checks (mutation, coverage, bundle size,
   performance and guardrails). For example `git diff "$QG_BASE_SHA" "$QG_HEAD_SHA"`. Direct
   `actions/checkout` steps get full history and the event/workflow SHA automatically. Don't
   switch branches in scripts or composite actions. Include both SHAs in range-sensitive cache
   keys and native reports. PR semantics do not change. Upload one immutable bundle named
   `${{ env.QG_ARTIFACT }}` (configured prefix plus run ID and attempt); include image digests
   inside it. Reserve `qg-admission-*` and `qg-candidate-*` for QG.

## State and HTTP contract

[lease.py](lease.py) implements the transactional part of a reference coordinator. Use one
persistent SQLite file (single host) per repository and production lane. Initialize **once**
with the independently confirmed production SHA, never a tag, green run or guessed initial
revision. Bootstrap the first deployment separately. Missing state is an error.

```sql
CREATE TABLE lane(id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL);
INSERT INTO lane VALUES(1, '{"deployed":"REPLACE_WITH_CONFIRMED_SHA"}');
```

Implement these authenticated handlers outside the checkout. Do not expose arbitrary mutation
of the lane. Use separate identities for admission, reconciliation and publication.

- Admission: bearer-authenticated HTTPS POST with JSON `repository`, `flow`, `trigger`, `base_ref`
  (full default ref), `head_sha`, `graph_digest`, `run_id`, `attempt` (strings). Independently
  validate repository, source workflow path, event, protected default ref, current head, attempt 1,
  live run and authorized manual actor via GitHub. Refuse replays of completed requests. Require
  actual deployment to match stored state; conflicting or unavailable evidence must return a
  non-2xx error. Serialize all requests with the same transaction, e.g.:

  ```python
  with transaction(path) as lane:
      response = lane.admit(request, int(time.time()))
  return response  # only after commit
  ```

  Reply with `{request: <exact echoed object>, base_sha: <40 lowercase hex>, reason: ...}`.
  Reasons: `admitted`, `busy`, `unchanged`, `quality-failed`, `retry-exhausted`. QG checks ancestry
  using GitHub compare before fan-out. Unknown history, rollback or force push requires operator
  reconciliation, not an automatic baseline reset. Inspect `qg-admission-1` and the run summary.
  A skip may be green; it is **never** publication authority.
- Reconcile completed runs via authenticated webhook plus periodic polling. Match the exact
  stored owner, including run ID, not just SHA. On failure/cancellation or terminal missing
  evidence call `lane.failed(request)`; unknown causes block until a change or authorized fresh
  dispatch. Only positively identified infrastructure failures get `infrastructure=True` (two
  automatic retries). Poll overdue leases every five minutes: after six hours cancel stuck
  verification and call `recover` only after independently confirming terminal state without a
  valid candidate. Never unlock just because time elapsed. Alert on unreachable state, lost
  responses or ambiguous deployment. Successful verification **retains** the lease, even if the
  publisher hasn't started. Reconcile missed publication events against the same run.
- Copy [publisher.yml](publisher.yml) into `.github/workflows/` and change the repository, flow
  and bundle prefix to match. Configure the protected `production` environment's `QG_PUBLISHER`
  URL and `QG_PUBLISH_TOKEN`. This replaces the old push-only release filter. Validate evidence
  from the exact successful attempt, including the candidate manifest (not today's main), and
  never execute the downloaded archive in the privileged workflow.
- The deployment endpoint accepts multipart `receipt` and `archive`. Authenticate, independently
  check digest and current production, then `lane.claim(receipt)` in a transaction **before**
  side effects. Serialize deployment by owner and artifact ID with an idempotency key and a
  durable work record. Fence every mutation against that owner and expected deployed SHA. A
  duplicate claim resumes the same work, never starts a second promotion. Keep the lease through
  partial failures. After independent confirmation call `lane.confirmed(receipt)` transactionally,
  before release notes. Retry notes independently. If artifacts expire, recover identical bytes
  from a verified mirror or fence the old worker, reconcile production and explicitly invalidate
  the old owner before authorizing a fresh build. Never use a newer run's artifact as a substitute.

From the repository root run `qg validate --root examples/train`, `pytest tests/test_train.py`
and `bash examples/train/smoke.sh` (Bash and jq, stub GitHub and resolver).

### Retry with snapshot checks (unreleased)

Use [reuse.yaml](reuse.yaml) instead of `qg.yaml` and regenerate with the source
compiler. Only `bash -n smoke.sh` is eligible: it parses the script without running
it. Keep the history check, range comparison and archive fresh. See the
[trust requirements](../../docs/release-trains.md#reuse-a-passing-check).

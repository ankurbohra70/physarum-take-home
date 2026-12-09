# Update 3 · Judge

## J1 · Reviewing the dependency proposal

Keep `depends_on` as an explicit submission field. A periodic job is useful for recovering expired claims or missed dispatches. A job that scans every task each minute reads unrelated records as the backlog grows, adds up to a minute of release latency, and leaves two overlapping scans free to start the same child after reading the same state.

Store immutable edges with a reverse index. When a prerequisite finishes, reevaluate its waiting children and persist each eligible attempt and its Git base in the same transaction as the verdict. Workers atomically claim a ready attempt before execution. Use the attempt ID and claim token to fence late results. A retry after abandonment gets a fresh attempt ID and its own Git refs. Use periodic recovery for expired claims. Keep reconciliation bounded for large fan-outs in a production deployment.

`COMPLETED` needs a defined contract. An open PR establishes that work is available for inspection. A merge applies the change to a target branch and may produce a different SHA. Human review supplies evidence of acceptance. For E1, release B when A publishes a commit and the configured checks pass on **that exact SHA**. Preserve the commit and use it as B's starting point even if A's display branch moves. A failed, cancelled, or abandoned prerequisite skips its waiting descendants.

I would require three regression tests before trusting the proposal.

1. **Concurrent prerequisite completions.** In a real SQLite database, one finished prerequisite leaves B waiting. The remaining prerequisites complete concurrently. B is released once with the verified SHA of the selected parent. [`test_j1_simultaneous_parent_completions_release_one_child`](../tests/e1/test_scheduler.py)
2. **Competing workers.** Two workers race for the same durable ready attempt. Exactly one worker runs it, and Git contains one published attempt. [`test_j1_competing_workers_only_one_claims_ready_attempt`](../tests/e1/test_scheduler.py)
3. **Completion evidence.** Feed the scheduler an unpublished commit, missing or failing checks, and a checked SHA different from the published SHA. Each case leaves the dependent skipped with a blocker and no claimable attempt. [`test_j1_rejects_incorrect_completion_criteria`](../tests/e1/test_scheduler.py)

## J3 · “All 40 tests pass”

A clean lint run and 40 passing tests tell me the code satisfied the assertions for the mocked inputs. I still need evidence that the real database can persist and query the metrics, that retries and concurrent writes count each logical event correctly, and that elapsed time is measured correctly when the system clock changes. The mocked model also leaves open how the implementation handles missing usage, usage reported at the end of a stream, and provider errors.

### Verification order

1. **Read the diff and the assertions.** Define what each metric counts and check its dimensions, units and source. Rerun lint and the suite on the PR revision. Disable an emission or count it twice and confirm that a test fails for the expected reason. Check that essential assertions actually ran.
2. **Run end-to-end checks.** If the PR adds a migration, apply it on a fresh database and one with existing data. Drive the normal entry point and compare the stored or exported metrics with the counts and usage for a small, known workload. Use provider-shaped success, streaming and error fixtures. If the change relies on behavior those fixtures cannot establish, verify it against the actual provider before sign-off.
3. **Force the failure windows.** Use a controlled clock for deadline edges, then exercise elapsed-time measurement with a real clock. Race two requests, retry after an ambiguous result, and crash and restart a worker around the database write. Repeat the full suite in the supported environment.

I would reject a PR that silently skips verification, drops or double-counts events, reports misleading usage or latency, or exposes sensitive payloads. I would withhold approval for an unexplained failure in a supported environment. An isolated rerun helps narrow the investigation. A regression that reproduces the defect and a passing full suite are the evidence I’d look for after the fix.

### Who reviews what

- **Original AI agent.** Explain the metric contract, run checks, and provide reproducible commands and evidence. Its self-check is sufficient for routine, low-risk fixes with a clear expected result.
- **Independent AI reviewer.** Challenge the assumptions, trace the real entry points, and try to make the assertions fail. For a low-risk, bounded change with clear acceptance criteria, an independent AI review can provide sufficient technical evidence when it reproduces the results at the relevant boundaries. Human approval remains subject to repository policy.
- **Human reviewer.** Decide whether the metrics answer the product question, whether the privacy and operational trade-offs are acceptable, and whether the evidence justifies merging. I would require human sign-off where the change affects billing, sensitive data or deployment.

### Evidence from this assignment

The initial 16 passing tests missed two E1 defects. A delayed cancellation could affect a replacement attempt, and a test run that skipped every check could still record success. The later 40 passing tests also missed an E5 worker losing its lease during a slow effect. A targeted regression exposed each gap. [Stale cancellation](../tests/e1/test_api.py#L75) · [Skipped verification](../tests/e1/test_scheduler.py#L122) · [Lease renewal](../tests/e5/test_recovery.py#L242)

### What I verified myself

After an earlier 42-test pass, my independent Windows run ended with **41 passed and 1 failed**. The failure was `WinError 5` during Git repository initialization. The failing test passed in isolation in **5.89 seconds**. After bounded retries and regression tests were added, I independently reran the full suite on Windows and observed **48 passed, 0 failed in 101.28 seconds**. [Update 2 verification](update-2-extend.md#what-i-verified-myself)

## Reflection

I initially focused on whether a prerequisite completed successfully, but learned that the verification evidence itself can be unreliable.\
Our first E1 implementation accepted a run that skipped every check.\
I would revise E1 to explicitly require evidence that the expected checks ran and passed on the published commit.\
My independent Windows test failure also reinforced the importance of testing outside the AI's environment.

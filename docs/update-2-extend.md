# Update 2 · Extend

The three extensions run as standalone Python implementations with FastAPI, SQLite and pytest. P2 adds the OpenTelemetry Python SDK. The [README](../README.md) includes setup, API examples and local demos. The detailed notes identify the upstream interfaces and files at the reviewed revisions.

## E1 · Run tasks with dependencies

`POST /v1/tasks` accepts immutable `depends_on` edges, an optional same-repository `base_from`, and a requester-scoped idempotency key. The edge table supports indexed lookup of either prerequisites or dependents. Referencing only existing owned tasks rules out cycles through the single-submit API. When all parents succeed, a SQLite transaction makes the child ready and pins its Git base. A worker claims the ready attempt atomically. Failure, abandonment or cancellation skips waiting descendants. An explicit retry starts a new attempt and its own Git refs.

For the demo, A adds `orders.delivery_status`. B adds and tests an endpoint that reads the column. B starts from A’s exact verified, published commit before merge, even after the display branch moves or is removed. A retained ref preserves the object. A stale worker cannot release dependents or overwrite another attempt’s artifact. A process exit between Git publication and SQLite completion can leave an isolated orphan. The suite verifies that this orphan does not release the child. [Design and ABCA seams](e1.md) · [Scheduler](../src/physarum/e1/service.py) · [Git runner](../src/physarum/e1/git_runner.py)

## E5 · Pause for approval and resume elsewhere

The API stores an immutable typed proposal, a versioned continuation, and the review digest together. It requires a different resource-scoped reviewer. A refund binds account, charge, currency and integer amount. A CI edit binds the repository, target ref, expected base and exact readable text patch. The first committed execution claim is the cutoff for expiry and cancellation. The worker renews its claim during execution. A replacement can finish or reconcile the same authorized action after the deadline.

The refund simulator enforces an action-keyed outcome and the remaining refundable balance in a separate SQLite transaction. The CI adapter prepares and retains a commit, pins the SHA in the approval store, and conditionally updates the protected ref against the original base. Both adapters reconcile uncertain outcomes. Tests kill workers immediately after the writes and confirm that recovery preserves one refund and the same prepared commit. [Design and upstream seams](e5.md) · [Approval service](../src/physarum/e5/service.py) · [Recovery worker](../src/physarum/e5/worker.py)

## P2 · Investigate a request and safely replay it

The API and fixture gateway run in separate processes. The date tool, memory lookup, and simulated model run over HTTP with W3C trace context. The historical API searches the authenticated user’s requests by session, request ID or timestamp window and reports execution status, trace completeness, and replay eligibility separately. In the fixture incident, memory revision 1 says Friday and the source correction in revision 2 says Monday. The model uses revision 1, so the resulting Friday answer is attributable to the retrieved context.

The SQLite exporter stores allowlisted span metadata by default. Explicit synthetic capture stores separate, integrity-checked step snapshots. Replay validates the complete supported read-only sequence, then reconstructs the original answer from recorded results under a linked trace. A reproduction can still disagree with the fixture reference. There are no live model, tool, payment, or Git adapters in playback. [Telemetry gaps and upstream seams](p2.md) · [Gateway](../src/physarum/p2/gateway.py) · [Inspection](../src/physarum/p2/investigate.py) · [Playback](../src/physarum/p2/replay.py)

## Local verification

The clean Windows installation using `pip install -e '.[test]'` passed `pip check`. The documented E1 handoff, both E5 approval examples, and P2 inspection and offline replay also passed from that installed copy.

A Windows probe reproduced `WinError 5` by holding open a file inside the staged repository without delete sharing. Closing the handle let the same rename succeed. E1 and E5 now share bounded retries for Windows errors 5, 32 and 33, with at most six rename attempts and 1.55 seconds of total backoff. Publication still uses one successful same-filesystem rename of the fully seeded repository. Long-lived locks and permanent permission errors still surface. [Shared rename handling](../src/physarum/local_git.py) · [Initialization tests](../tests/test_repository_initialization.py)

E1 and E5 exercise real SQLite and local Git, including competing workers, lease renewal and crash recovery. P2 starts separate Uvicorn processes and checks HTTP parent-span linkage, owner-scoped lookup, missing spans, invalid recordings, and replay with the gateway stopped. The demos use synthetic inputs and trusted single-host storage. Production would require workload identities, restricted write credentials and persistent telemetry and artifact retention.

### What I verified myself

My first independent run on Windows hit `WinError 5` during Git repository initialization. I reran the failing test in isolation, and it passed in **5.89 seconds**. My final independent run of the complete E1, E5 and P2 suite finished with **48 passed, 0 failed** in **101.28 seconds**.

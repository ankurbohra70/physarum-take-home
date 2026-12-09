# Physarum take-home

E1 runs dependent coding tasks against a local Git repository. A scripted task adds `orders.delivery_status`. A second task adds `GET /orders/{order_id}/delivery`, starting from the exact commit that passed A's checks. The API and worker share a SQLite database and run as separate processes.

E5 pauses a simulated refund or a local CI workflow edit for human review. A separate worker resumes the approved action from SQLite. [E5 design and runnable CI example](docs/e5.md)

P2 follows a stale-memory incident across actual HTTP calls and reconstructs the recorded request with local OpenTelemetry spans. [P2 design](docs/p2.md) · [Consolidated Update 2](docs/update-2-extend.md)

## Setup

Use Python 3.11 or newer with SQLite 3.35 or newer, and Git 2.30 or newer. Run these commands from the project root in PowerShell.

```powershell
python -m venv .venv
$taskPython = '.\.venv\Scripts\python.exe'
& $taskPython -m pip install -e '.[test]'
& $taskPython -m physarum.e1.worker init-demo
```

The examples below use Windows PowerShell. On macOS or Linux, use `.venv/bin/python` and run each Uvicorn command in its own terminal so you can stop it with Ctrl+C. Install the `test` extra to run pytest.

The default data directory is `.local/e1`. To use another directory inside this project, set `PHYSARUM_DATA_DIR` to the same path in both processes. `PHYSARUM_LEASE_SECONDS` defaults to `30` and `PHYSARUM_POLL_SECONDS` to `0.5`.

## Run the API and worker

Generate a demo token and start the API in the background. Keep this terminal open for the API requests.

```powershell
$demoToken = & $taskPython -c 'import secrets; print(secrets.token_urlsafe(32))'
$env:PHYSARUM_OWNER_TOKENS = @{ demo = $demoToken } | ConvertTo-Json -Compress
$apiProcess = Start-Process -FilePath (Resolve-Path $taskPython) -PassThru -WindowStyle Hidden `
    -ArgumentList '-m uvicorn physarum.app:create_app --factory --host 127.0.0.1 --port 8000'
```

## Submit the dependency chain

From a client with the generated token in `$demoToken`, submit A and B. `/docs` also exposes the API. Use fresh idempotency keys for a new pair.

```powershell
$api = 'http://127.0.0.1:8000/v1/tasks'
$headersA = @{ Authorization = "Bearer $demoToken"; 'Idempotency-Key' = 'demo-column-1' }
$headersB = @{ Authorization = "Bearer $demoToken"; 'Idempotency-Key' = 'demo-endpoint-1' }
$a = Invoke-RestMethod $api -Method Post -Headers $headersA -ContentType 'application/json' `
    -Body (@{ recipe = 'add_column' } | ConvertTo-Json)
$b = Invoke-RestMethod $api -Method Post -Headers $headersB -ContentType 'application/json' `
    -Body (@{ recipe = 'add_endpoint'; depends_on = @($a.id); base_from = $a.id } | ConvertTo-Json)
& $taskPython -m physarum.e1.worker run --once
& $taskPython -m physarum.e1.worker run --once
$auth = @{ Authorization = "Bearer $demoToken" }
$a = Invoke-RestMethod "$api/$($a.id)" -Headers $auth
$b = Invoke-RestMethod "$api/$($b.id)" -Headers $auth
$a.attempts[-1] | Select-Object state, checked_sha, published_sha, retained_ref
$b.attempts[-1] | Select-Object state, base_sha, started_sha, checked_sha
```

Once both tasks succeed, A's `checked_sha` equals B's `base_sha` and `started_sha`. `POST /v1/tasks/{id}/cancel` cancels an active attempt. `POST /v1/tasks/{id}/retry` creates a fresh attempt for an unsuccessful task. Both actions take `{"attempt_id": "<current attempt UUID>"}` from the task response. A request targeting a superseded attempt returns `409`. Retry unsuccessful prerequisites before retrying a skipped dependent.

For continuous processing, run `python -m physarum.e1.worker run` in the project environment and stop it with Ctrl+C. To stop the background API before starting another demo, stop the Windows venv launcher and its child interpreter together.

```powershell
taskkill.exe /PID $apiProcess.Id /T /F
```

## Run the E5 refund demo

Set the following environment in the shell that launches the API. Use a fresh API process so it loads the E5 principals and resource scopes.

```powershell
$requesterToken = & $taskPython -c 'import secrets; print(secrets.token_urlsafe(32))'
$reviewerToken = & $taskPython -c 'import secrets; print(secrets.token_urlsafe(32))'
$env:PHYSARUM_OWNER_TOKENS = @{ requester = $requesterToken; reviewer = $reviewerToken } | ConvertTo-Json -Compress
$env:PHYSARUM_E5_PROPOSERS = @{ requester = @('refund:demo-account', 'ci:ci-demo') } | ConvertTo-Json -Compress
$env:PHYSARUM_E5_REVIEWERS = @{ reviewer = @('refund:demo-account', 'ci:ci-demo') } | ConvertTo-Json -Compress
$env:PHYSARUM_E5_DATA_DIR = '.local/e5'
& $taskPython -m physarum.e5.worker init-demo
$apiProcess = Start-Process -FilePath (Resolve-Path $taskPython) -PassThru -WindowStyle Hidden `
    -ArgumentList '-m uvicorn physarum.app:create_app --factory --host 127.0.0.1 --port 8000'
```

Once `/docs` loads, submit and review the action. `run --once` uses a separate process and can find the approved action from disk. Use a fresh idempotency key for a new proposal.

```powershell
$actions = 'http://127.0.0.1:8000/v1/approval-actions'
$requesterAuth = @{ Authorization = "Bearer $requesterToken"; 'Idempotency-Key' = 'demo-refund-1' }
$reviewerAuth = @{ Authorization = "Bearer $reviewerToken" }
$proposal = @{ source_ref = 'demo-chat-1'; payload = @{
    kind = 'refund.v1'; charge_id = 'charge-001'; account_id = 'demo-account'; currency = 'USD'; amount_minor = 5000
} }
$action = Invoke-RestMethod $actions -Method Post -Headers $requesterAuth -ContentType 'application/json' `
    -Body ($proposal | ConvertTo-Json -Depth 5)
$url = "$actions/$($action.id)"
$review = Invoke-RestMethod $url -Headers $reviewerAuth
$review.proposal.payload
$decision = @{ decision = 'approve'; review_digest = $review.review_digest }
Invoke-RestMethod "$url/decision" -Method Post -Headers $reviewerAuth -ContentType 'application/json' `
    -Body ($decision | ConvertTo-Json)
& $taskPython -m physarum.e5.worker run --once
Invoke-RestMethod $url -Headers $requesterAuth | Select-Object state, receipt
```

Use `python -m physarum.e5.worker run` for continuous processing, with the same E5 data directory as the API. The default is `e5` under `PHYSARUM_DATA_DIR` or `.local/e1/e5` when neither directory is configured. The local approval window defaults to 900 seconds and can be set through `PHYSARUM_E5_APPROVAL_SECONDS`.

To try the CI workflow, keep this API process running while you follow the [E5 CI example](docs/e5.md). Stop it before starting P2.

```powershell
taskkill.exe /PID $apiProcess.Id /T /F
```

## Run the P2 investigation demo

Use a fresh PowerShell terminal. Start the gateway first, then the API. Both processes use the same P2 directory and gateway token. The API also has a separate token for the requester. The demo runs with two local Python processes and an ignored SQLite file.

```powershell
$taskPython = '.\.venv\Scripts\python.exe'
$env:PHYSARUM_P2_DATA_DIR = '.local/p2'
$env:PHYSARUM_P2_GATEWAY_URL = 'http://127.0.0.1:8001'
$env:PHYSARUM_P2_GATEWAY_TOKEN = & $taskPython -c 'import secrets; print(secrets.token_urlsafe(32))'
$gatewayProcess = Start-Process -FilePath (Resolve-Path $taskPython) -PassThru -WindowStyle Hidden `
    -ArgumentList '-m uvicorn physarum.p2.gateway:create_gateway --factory --host 127.0.0.1 --port 8001'
$traceOwnerToken = & $taskPython -c 'import secrets; print(secrets.token_urlsafe(32))'
$env:PHYSARUM_OWNER_TOKENS = @{ investigator = $traceOwnerToken } | ConvertTo-Json -Compress
$p2ApiProcess = Start-Process -FilePath (Resolve-Path $taskPython) -PassThru -WindowStyle Hidden `
    -ArgumentList '-m uvicorn physarum.app:create_app --factory --host 127.0.0.1 --port 8000'
```

Once the gateway’s `/health` and the API’s `/docs` are reachable, submit the synthetic incident. Set `capture` to `metadata` to inspect the same workflow without storing playback inputs and outputs.

```powershell
$p2Requests = 'http://127.0.0.1:8000/v1/p2/requests'
$investigatorAuth = @{ Authorization = "Bearer $traceOwnerToken" }
$capture = @{ capture = 'synthetic'; retry_model_once = $true } | ConvertTo-Json
$original = Invoke-RestMethod $p2Requests -Method Post -Headers $investigatorAuth -ContentType 'application/json' -Body $capture
$originalUrl = "$p2Requests/$($original.request_id)"
$evidence = Invoke-RestMethod $originalUrl -Headers $investigatorAuth
$evidence.assessment
$evidence.spans | Select-Object service, name, span_id, parent_span_id, status, duration_ms
$reportedTime = ([DateTimeOffset]$evidence.started_at).ToOffset([TimeSpan]::FromHours(5.5))
$start = [Uri]::EscapeDataString($reportedTime.AddMinutes(-1).ToString('o'))
$end = [Uri]::EscapeDataString($reportedTime.AddMinutes(1).ToString('o'))
Invoke-RestMethod "${p2Requests}?start=$start&end=$end" -Headers $investigatorAuth
```

The answer is Friday. The investigation shows that the model used revision 1 while the fixture’s reference revision 2 says Monday. Stop the gateway and replay to check that playback can reproduce the wrong answer without a live upstream call.

```powershell
taskkill.exe /PID $gatewayProcess.Id /T /F
Invoke-RestMethod "$originalUrl/replays" -Method Post -Headers $investigatorAuth
taskkill.exe /PID $p2ApiProcess.Id /T /F
```

## Test

```powershell
& $taskPython -m pytest -q
```

The final independent Windows run completed with **48 passed, 0 failed** in **101.28 seconds**.

The suite uses real SQLite databases, disposable bare Git repositories, separate worker invocations, and loopback HTTP between separate P2 processes. [E1 design and ABCA integration](docs/e1.md) · [E5 approval and recovery design](docs/e5.md) · [P2 investigation and replay](docs/p2.md)

### Windows Git initialization

A file handle held open without delete sharing can make Windows return `WinError 5` when initialization renames the staged repository. E1 and E5 both seed the repository privately and publish it with one same-filesystem directory rename. Windows errors 5, 32 and 33 receive up to five retries, with 1.55 seconds of total backoff. The regression tests cover a simulated lock that clears, a persistent permission error, and an invalid existing destination. Locks that outlast the retry budget and permanent permission errors still surface. [Shared rename handling](src/physarum/local_git.py) · [Initialization tests](tests/test_repository_initialization.py)

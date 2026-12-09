# Assignment guidelines

Apply these guidelines throughout the assignment, including E1, E5, P2, and the J1 review. Build and test the features in this repository as standalone implementations.

## Architecture and code

- Use Python, FastAPI, SQLite, and pytest. Introduce OpenTelemetry with P2.
- Keep API handlers, business logic, persistence, and worker execution separate. Keep E1, E5, and P2 independently testable. Share infrastructure where the features have the same needs.
- Keep modules focused and apply SOLID principles where they improve clarity. Use descriptive names, type hints, and consistent exception handling. Add abstractions only when they simplify the code.
- Load settings from configuration outside the code. Keep secrets and credentials out of source. Use local fixtures for tests and demos. Avoid AWS dependencies, paid LLM calls, and unnecessary external services.

## Correctness and verification

- Define transaction boundaries, atomic state transitions, idempotency keys, and recovery behavior. Check what happens when callers race, requests repeat, or workers fail between steps.
- For E1, release B only after A publishes a commit and the configured checks pass on that exact commit. Start B from the verified commit SHA.
- Prefer pytest integration tests with real SQLite and local Git where applicable. Cover the happy path, edge cases, concurrent operations, and crash recovery.
- Report what was actually verified, including the commands, results, failures, and gaps. Support J1 judgments with evidence from the code or tests.

## Documentation and repository boundaries

- For each feature, document how it would integrate into the original AWS repositories. Name the relevant files and interfaces and describe the API and data changes, assumptions, trade-offs, and known limitations.
- Keep the README current with setup steps, API examples, and commands to run the application and tests.
- Get the user's approval before executing unreviewed scripts, modifying files outside this project, committing, or pushing. Keep the assignment PDF, private handoff notes, credentials, and local database files out of Git.

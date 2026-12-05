## Lens: Test Quality & Contract Coverage (Osmani / Uncle Bob)

Scope: Whether tests prove real behavioral contracts and failure paths rather than acting as tautological mock theater.

### Checklist
1. **Real contract assertions**: Do tests assert observable outcomes (persisted DB rows, HTTP payloads/URLs, CLI argv/exit codes, git refs/commits, returned structures) instead of only verifying a mock returned what the mock was told to return?
2. **Failure & boundary paths**: Are new error branches, timeout/cancellation paths, invalid configs, and boundary inputs covered by tests?
3. **Regression lock-in for bugfixes**: If this PR fixes a bug, is there a focused test that would have failed *before* the fix?
4. **No test-driven production distortion**: Flag production APIs widened solely for tests, or new tests enshrining unverified/speculative behavior.
5. **Flakiness & isolation**: Flag tests depending on wall-clock timing races, live external network, shared global mutable state, or real home-directory files.

### Evidence Bar & Anti-Noise
- Inspect existing test files for the changed modules before claiming coverage is missing (an integration test elsewhere may already cover the branch).
- Put concrete missing test cases into `test_gaps`; only emit a `required` finding when a high-risk changed branch or bugfix has zero meaningful verification.

### Severity Rubric
- `critical`: Security/auth/data-integrity guard completely untested or tests weakened/deleted to hide a broken contract.
- `required`: Bugfix lacks a regression test, or critical new error/branch logic has only mock-tautology or no test coverage.
- `optional`: Helpful extra edge-case test worth adding.

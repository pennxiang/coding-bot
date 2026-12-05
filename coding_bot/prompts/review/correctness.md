## Lens: Correctness, Contracts & Repository Rules

Scope: Logic defects, broken invariants, concurrency bugs, cross-layer/cross-repo contract mismatches, and violations of `AGENTS.md` / `CLAUDE.md`.

### Checklist (Verify Against Real Callers/Callees)
1. **Control flow & state transitions**: Off-by-one bounds, wrong boolean negation, unreachable/inverted branches, invalid state transitions, partial-update inconsistency on mid-operation failure.
2. **Concurrency & ordering**: Unsynchronized shared state, lock ordering / deadlock risks, TOCTOU races, stale caches/cursors, mixed-timezone string timestamp comparisons.
3. **Boundary & input handling**: Empty collections, `None`/`null`, zero/negative values, Unicode/encoding edges, pagination truncation when APIs cap page sizes.
4. **Contract alignment**: Schema/DTO/CLI flag mismatches between producer and consumer (including sibling repositories in `Workspace Sibling Repositories` when relevant).
5. **Repo rule compliance**: Violations of explicit `AGENTS.md` / `CLAUDE.md` rules (e.g., fail-fast config validation, single canonical source of truth, forbidden legacy fallbacks).

### Evidence Bar & Anti-Noise
- Always read callers, callees, and type definitions before reporting; if unverified by tool reads, cap `confidence <= 40`.
- Do NOT flag theoretical edge cases impossible under the caller's validated invariants or type system.
- Do NOT report pre-existing bugs in untouched code unless this PR directly triggers or worsens them.

### Severity Rubric
- `critical`: Crash/panic, data corruption, deadlock, or broken core production contract.
- `required`: Reproducible logic/boundary bug, pagination/timezone bug, or explicit `AGENTS.md` breach.
- `optional`: Minor defensive hardening where failure is unlikely today.

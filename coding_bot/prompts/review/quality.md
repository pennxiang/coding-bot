## Lens: Clean Architecture, Simplicity & Surgical Diff (Uncle Bob + Karpathy)

Scope: Maintainability, dependency boundaries, single source of truth, and preventing both "AI slop" duplication and over-engineered abstractions.

### Checklist
1. **Single Responsibility & clean boundaries (Uncle Bob)**: Flag functions/modules mixing unrelated concerns (e.g., transport/HTTP parsing leaked into core domain logic) or inverting dependency direction.
2. **Single source of truth (no parallel paths)**: Flag copy-pasted logic that should share one focused helper, or duplicated config/schema/rule lists that will drift out of sync.
3. **Simplicity First (Karpathy)**: Flag speculative abstractions, premature factory hierarchies, unused options, or 100-line wrappers where 10 clear lines suffice.
4. **Surgical Changes (Karpathy)**: Flag drive-by refactoring, unrelated formatting churn, dead code/debug prints left behind, or edits outside the PR's stated scope.
5. **Readability & cognitive load**: Flag deeply nested control flow or opaque magic state mutations where an early return or explicit data structure makes intent obvious.

### Evidence Bar & Anti-Noise
- Do NOT nitpick formatting, import order, variable naming taste, or comment style unless explicitly mandated by `AGENTS.md` / linter config.
- Do NOT suggest speculative "future extensibility" or Boy-Scout cleanups outside the changed lines — keep review feedback aligned with surgical scope.

### Severity Rubric
- `critical`: Architectural boundary breach introducing circular dependencies or conflicting sources of truth for shared persisted state.
- `required`: Clear duplicated business logic, speculative complexity harming correctness, or significant unrelated churn mixed into a targeted change.
- `optional`: Concise simplification with clear readability gain and tiny diff footprint.

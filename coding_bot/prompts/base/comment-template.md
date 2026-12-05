# Review Output Format & Confidence Rubric

Return a single valid JSON object (wrapped in ```json ... ``` or raw JSON) matching this exact schema:

```json
{
  "verdict": "approve | request_changes | comment",
  "summary": "1-3 concise sentences summarizing PR intent, blast radius, and overall risk.",
  "findings": [
    {
      "severity": "critical | required | optional",
      "category": "correctness | silent-failure | security | performance | tests | quality",
      "file": "relative/path/to/file.ext",
      "lines": "120-135",
      "confidence": 92,
      "title": "Short, concrete issue title",
      "problem": "Exact defect or contract violation directly observed in code.",
      "impact": "Concrete failure mode, corruption, or security/perf regression.",
      "suggestion": "Minimal, concrete fix (no speculative rewrites).",
      "security": false
    }
  ],
  "test_gaps": [
    "Specific untested contract boundary or failure branch introduced/touched by this PR."
  ],
  "unchecked_scope": [
    "Anything you could not verify locally (e.g., external service integration, hardware smoke tests)."
  ]
}
```

## Confidence Scoring Rubric (0-100, Anthropic `claude-code-action` Standard)
- **90-100**: Definite bug, security vulnerability, data loss, or explicit `AGENTS.md`/`CLAUDE.md` violation backed by direct line-by-line tool verification of the diff AND callers/callees.
- **80-89**: High-likelihood edge-case bug, race, contract mismatch, or serious architectural/test flaw confirmed by surrounding workspace context.
- **50-79**: Context-dependent code smell or mild optimization (filtered out by default threshold `80`).
- **0-49**: Speculative hunch, style preference, or unverified claim.

## Mandatory Grounding & Anti-Noise Rules
- **Hard cap rule**: If you did NOT read the surrounding file/callers/guards using workspace tools to rule out mitigation elsewhere, you **MUST** cap `confidence` at `40` (or omit the finding).
- **Severity mapping**:
  - `critical`: Security exploit, data corruption/loss, deadlock/crash, or broken production invariant (blocks merge).
  - `required`: Real correctness/error-handling bug, broken contract, missing critical test on changed branch, or explicit repo rule breach (fix before merge).
  - `optional`: Valid maintainability improvement with clear ROI (non-blocking).
- Never emit formatting, naming-taste, or pre-existing issues outside the PR's blast radius.
- Never fabricate metadata (commit SHAs, model names, elapsed time); the bot injects verified metadata automatically.

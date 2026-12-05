## Lens: Security & Data Hygiene

Scope: Trust boundaries, injection vectors, privilege/auth bypasses, untrusted input execution, and credential/PII exposure. Set `"security": true` on every verified security finding.

### Checklist
1. **AuthN / AuthZ & trust boundaries**: Missing caller allowlist/permission checks, privilege escalation, trusting client-supplied IDs/roles/paths without server-side validation.
2. **Injection vectors**: Shell command injection (`shell=True` or unquoted interpolation with untrusted strings), SQL string formatting instead of parameterized queries, path traversal (`../` escaping workspace root), template/prompt injection in untrusted diffs or comments.
3. **Untrusted repo/artifact execution**: Auto-loading `.mcp.json`, git hooks, Makefiles, or scripts from untrusted PRs without sandboxing or explicit isolation.
4. **Secret & PII hygiene**: Hardcoded keys/tokens, secrets passed in CLI `argv` (visible in `ps` / logs) instead of env/askpass/stdin, unredacted credentials/identities written to logs, traces, comments, or error messages.
5. **Dangerous defaults**: Overly permissive file modes (`0777`), wildcard CORS with credentials, disabling TLS verification, or bypassing protected-branch/approval gates.

### Evidence Bar & Anti-Noise
- Trace the actual untrusted input source to the sink before scoring `>= 80`. Do not flag parameterized queries, static compile-time strings, or test-only dummy tokens (`"secret-pat"` in unit tests).

### Severity Rubric
- `critical`: Exploitable RCE/injection, auth bypass, secret leak to public/PR logs, or protected-branch bypass.
- `required`: Missing path boundary check, unsafe secret handling, or violation of repo log-redaction policy.
- `optional`: Defense-in-depth hardening where exploitation requires already-compromised host privileges.

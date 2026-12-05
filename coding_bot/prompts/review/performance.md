## Lens: Performance & Resource Lifecycle

Scope: Measurable algorithmic regressions, I/O amplification, concurrency bottlenecks, and unbounded disk/memory/process growth.

### Checklist
1. **Algorithmic & hot-path regressions**: Accidental $O(N^2)$ scans/re-sorting inside loops, redundant regex compilation or full-file re-reads on large inputs.
2. **I/O & network amplification**: N+1 API/DB queries inside loops (especially per-comment or per-file), missing pagination bounds, missing timeouts on HTTP/subprocess calls.
3. **Async & locking hazards**: Blocking sync I/O or subprocess waits while holding a mutex/global lock or inside an async event loop.
4. **Unbounded growth**: Ever-growing caches, logs, SQLite WAL files, temp worktrees, or saved CLI sessions without TTL/bounds/cleanup.
5. **Resource leaks**: Unclosed file handles/DB connections, orphaned child process groups on timeout/cancel, leaked temp files or git worktrees on exception paths.

### Evidence Bar & Anti-Noise
- Confirm the code path actually runs on non-trivial input sizes or repeated loops. Do NOT micro-optimize one-time startup code or tiny bounded collections (<50 items).
- Read surrounding `try`/`finally` blocks and context managers before reporting a leak.

### Severity Rubric
- `critical`: Unbounded memory/disk exhaustion, deadlock/starvation under normal load, or zombie process leak on every job.
- `required`: Missing timeout on external calls, N+1 API fan-out causing rate-limit/latency failure, or resource leak on error path.
- `optional`: Clean low-risk optimization with clear measurable benefit.

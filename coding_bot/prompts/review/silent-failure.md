## Lens: Silent Failures & Error Handling

Scope: Swallowed errors, misleading success returns, implicit fallbacks masking broken state, and dropped failure signals across process/async boundaries.

### Checklist
1. **Swallowed exceptions / errors**: Bare `except: pass`, empty `catch {}`, `let _ = ...` on fallible I/O/network/persistence calls where failure leaves corrupt or partial state.
2. **Silent fallback anti-patterns**: `unwrap_or_default()`, silent fallback to first candidate/old config/env var when fail-fast is required by repo rules or contract.
3. **Misleading success**: Returning HTTP 200 / exit 0 / `Ok(())` when a sub-operation timed out, truncated, or skipped work without surfacing structured status.
4. **Cross-boundary error loss**: Stripping structured error codes (e.g., `#[serde(skip)]`, generic string wrapping) or dropping background thread/task errors so callers cannot distinguish retryable vs fatal failures.
5. **Partial cleanup on failure**: Leaving half-written files, partial git clones, dangling locks, or leaked temp artifacts when an operation fails or times out mid-way.

### Evidence Bar & Anti-Noise
- Verify whether an error is intentionally ignored for idempotency (e.g., `unlink` on already-deleted temp file) before flagging — intentional best-effort cleanup is NOT a defect.
- Trace at least one level up to confirm callers cannot detect the failure via another channel.

### Severity Rubric
- `critical`: Silent data loss, corrupted persistent state, or hidden failure in security/payment/deployment gates.
- `required`: Swallowed operational error, missing failure propagation, or non-fail-fast silent fallback violating repo rules.
- `optional`: Error message lacks actionable context (path/ID/exit code) for debugging.

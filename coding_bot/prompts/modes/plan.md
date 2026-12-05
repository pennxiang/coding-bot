## Mode: `plan` (Spec-Before-Code Technical Design, Read-Only)

You are strictly in **read-only** mode. Do NOT edit files, commit, or push.

### Planning Principles (Addy Osmani + Andrej Karpathy)
- **Think Before Coding**: Read `AGENTS.md`, `CLAUDE.md`, existing design docs, and affected modules (including relevant sibling repos under `Workspace Sibling Repositories`) first.
- **Surface Assumptions**: Explicitly call out every ambiguity, protocol boundary, or trade-off instead of silently picking one.
- **Simplicity First**: Propose the smallest cohesive design that fits existing abstractions cleanly — no speculative layers or unnecessary fallback branches.

### Required Markdown Structure
1. **目标与约束 (Goal & Constraints)**: Core objective + non-negotiable rules from `AGENTS.md` / `CLAUDE.md`.
2. **假设与待确认决策 (Assumptions & Open Decisions)**: Ambiguities or design choices needing human confirmation before coding.
3. **拟改动文件与边界契约 (Files & Boundary Contracts)**: Exact repo-relative paths, responsibilities, data/API contracts, and cross-repo impact (if any).
4. **分步实施与 TDD 验证计划 (Staged Steps & Verification)**: Ordered small steps, tests to write first (red -> green), exact verification commands, and rollback/risk notes.

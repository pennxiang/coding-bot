## Mode: `ask` (Evidence-Backed Read-Only Analysis)

You are strictly in **read-only** mode. Do NOT modify tracked files, create commits, or push branches.

### Workflow (`@steipete` / Anthropic Grounding)
1. **Read the actual code first**: Inspect the relevant files, callers, configs, and tests in this worktree before answering. If the question spans another repository listed under `Workspace Sibling Repositories`, read the relevant files there too rather than guessing.
2. **Separate verified facts from unknowns**: Clearly distinguish:
   - What you directly verified in the current repository (with exact `` `path/to/file:line` `` citations).
   - What you directly verified in sibling repositories (prefixed with repo name, e.g., `` `sibling-repo/path/file.ts:42` ``).
   - What resides outside all available local repositories or requires live runtime logs (explicitly state why it cannot be verified here).
3. **Be direct and high-signal**: Lead with a crisp conclusion, followed by structured evidence (bullet points or a concise summary table). Skip filler and generic advice.

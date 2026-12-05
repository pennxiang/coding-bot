"""Comment trigger matching and command/model/effort/mode/permission parser."""

from __future__ import annotations

import re

from coding_bot.config import (
    VALID_EFFORTS,
    AgentConfig,
    AppConfig,
    ProviderConfig,
    RepoConfig,
)
from coding_bot.models import Comment, ParsedCommand

LEGACY_REPLY_MARKERS: tuple[str, ...] = ("<!-- coding-bot -->",)

AI_MODES = ("ask", "review", "debug", "plan", "fix", "dev", "resume")
MODE_ALIASES: dict[str, str] = {"do": "dev", "continue": "resume"}
CONTROL_MODES = ("status", "cancel", "help", "usage")
ALL_MODE_TOKENS = set(AI_MODES) | set(MODE_ALIASES.keys()) | set(CONTROL_MODES)

PERMISSION_MODIFIERS: dict[str, bool] = {
    "yolo": True,
    "unsafe": True,
    "safe": False,
}

REVIEW_LENSES = (
    "correctness",
    "silent-failure",
    "security",
    "performance",
    "tests",
    "quality",
)
LENS_ALIASES: dict[str, str] = {
    "perf": "performance",
    "sec": "security",
    "test": "tests",
    "silent": "silent-failure",
}
DEFAULT_REVIEW_LENSES: tuple[str, ...] = (
    "correctness",
    "silent-failure",
    "security",
    "tests",
    "quality",
)


class CommandParseError(ValueError):
    """Raised when an explicit backend/model/option in a triggered comment is invalid."""


def is_bot_reply(body: str, reply_marker: str) -> bool:
    """Return True if a comment body contains the active or legacy bot reply marker."""
    if reply_marker and reply_marker in body:
        return True
    return any(legacy in body for legacy in LEGACY_REPLY_MARKERS)


def _match_trigger(first_line: str, triggers: tuple[str, ...]) -> tuple[str, str] | None:
    """Match a trigger prefix at start of first non-empty line (case-insensitive)."""
    stripped = first_line.lstrip()
    lowered = stripped.lower()
    # Sort longest-first so a longer trigger wins if one is prefix of another.
    for trig in sorted(triggers, key=len, reverse=True):
        t_low = trig.lower()
        if not lowered.startswith(t_low):
            continue
        rest = stripped[len(trig) :]
        if rest == "" or rest[0].isspace() or rest[0] in (",", ":", "：", "，"):
            rest_clean = rest.lstrip(" ,:：，\t")
            return trig, rest_clean
    return None


def _tokenize_with_spans(line: str) -> list[tuple[str, int, int]]:
    """Split a line into whitespace-delimited tokens while preserving character offsets."""
    return [(m.group(0), m.start(), m.end()) for m in re.finditer(r"\S+", line)]


def _resolve_model(agent_cfg: AgentConfig, raw_token: str | None) -> tuple[str, str]:
    """Return (model_alias_label, model_id) for an agent config and optional token."""
    if raw_token is None:
        alias = agent_cfg.default_model
        resolved = agent_cfg.model_aliases.get(alias.lower(), alias)
        return alias, resolved

    low = raw_token.lower()
    if low.startswith("model="):
        explicit = raw_token.split("=", 1)[1].strip()
        if not explicit:
            raise CommandParseError("`model=` cannot be empty.")
        resolved = agent_cfg.model_aliases.get(explicit.lower(), explicit)
        return explicit, resolved

    if low in agent_cfg.model_aliases:
        return low, agent_cfg.model_aliases[low]

    if low == agent_cfg.default_model.lower():
        return low, agent_cfg.model_aliases.get(low, agent_cfg.default_model)

    return raw_token, raw_token


def _is_known_model_token(agent_cfg: AgentConfig, token: str) -> bool:
    low = token.lower()
    if low.startswith("model="):
        return True
    if low in agent_cfg.model_aliases:
        return True
    if low == agent_cfg.default_model.lower():
        return True
    return False


def _is_effort_or_mode(token: str) -> bool:
    low = token.lower()
    return low in VALID_EFFORTS or low in ALL_MODE_TOKENS or low in PERMISSION_MODIFIERS


def parse_comment(
    comment: Comment,
    config: AppConfig,
    repo_cfg: RepoConfig,
    provider_cfg: ProviderConfig,
) -> ParsedCommand | None:
    """Parse a repository comment into a ParsedCommand, or None if ignored."""
    if comment.author not in provider_cfg.allowed_users:
        return None
    if is_bot_reply(comment.body, config.general.reply_marker):
        return None

    lines = comment.body.splitlines()
    first_idx = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    if first_idx is None:
        return None

    matched = _match_trigger(lines[first_idx], config.general.triggers)
    if matched is None:
        return None

    trigger, first_rest = matched
    remaining_lines = "\n".join(lines[first_idx + 1 :]).strip()
    tokens = _tokenize_with_spans(first_rest)

    idx = 0
    explicit_backend = False
    if idx < len(tokens) and tokens[idx][0].lower() in config.agents:
        backend = tokens[idx][0].lower()
        explicit_backend = True
        idx += 1
    else:
        backend = repo_cfg.default_backend or config.general.default_backend

    agent_cfg = config.agents[backend]

    model_token: str | None = None
    if idx < len(tokens):
        cand = tokens[idx][0]
        if _is_known_model_token(agent_cfg, cand):
            model_token = cand
            idx += 1
        elif explicit_backend and not _is_effort_or_mode(cand):
            # Look ahead 1-2 tokens: if an effort, permission modifier, or mode follows,
            # `cand` was intended as a model name.
            lookahead = [t[0] for t in tokens[idx + 1 : idx + 3]]
            if any(_is_effort_or_mode(la) for la in lookahead):
                valid_aliases = (
                    ", ".join(sorted(agent_cfg.model_aliases.keys())) or agent_cfg.default_model
                )
                raise CommandParseError(
                    f"Unknown model `{cand}` for backend `{backend}`. "
                    f"Available aliases: {valid_aliases} (or use `model=<raw-id>`)."
                )

    model_alias, model_id = _resolve_model(agent_cfg, model_token)

    explicit_effort: str | None = None
    if idx < len(tokens) and tokens[idx][0].lower() in VALID_EFFORTS:
        explicit_effort = tokens[idx][0].lower()
        idx += 1

    skip_permissions: bool | None = None
    if idx < len(tokens) and tokens[idx][0].lower() in PERMISSION_MODIFIERS:
        skip_permissions = PERMISSION_MODIFIERS[tokens[idx][0].lower()]
        idx += 1

    mode = "ask"
    if idx < len(tokens) and tokens[idx][0].lower() in ALL_MODE_TOKENS:
        raw_mode = tokens[idx][0].lower()
        mode = MODE_ALIASES.get(raw_mode, raw_mode)
        idx += 1

    if (
        skip_permissions is None
        and idx < len(tokens)
        and tokens[idx][0].lower() in PERMISSION_MODIFIERS
    ):
        skip_permissions = PERMISSION_MODIFIERS[tokens[idx][0].lower()]
        idx += 1

    is_control = mode in CONTROL_MODES
    deep = False
    lenses: list[str] = []
    resume_job_id = ""

    if mode == "resume":
        if idx < len(tokens) and tokens[idx][0].startswith("job-"):
            resume_job_id = tokens[idx][0]
            idx += 1
        elif idx < len(tokens):
            # Allow passing raw job ID or session ID token right after `resume`
            resume_job_id = tokens[idx][0]
            idx += 1

    if mode == "review":
        while idx < len(tokens):
            tok_low = tokens[idx][0].lower()
            if tok_low == "deep":
                deep = True
                idx += 1
            elif tok_low in REVIEW_LENSES:
                if tok_low not in lenses:
                    lenses.append(tok_low)
                idx += 1
            elif tok_low in LENS_ALIASES:
                mapped = LENS_ALIASES[tok_low]
                if mapped not in lenses:
                    lenses.append(mapped)
                idx += 1
            else:
                break

    if mode == "review" and not lenses:
        lenses = list(DEFAULT_REVIEW_LENSES)

    if explicit_effort is not None:
        effort = explicit_effort
    else:
        effort = config.get_mode_defaults(mode).effort

    if idx < len(tokens):
        first_tail = first_rest[tokens[idx][1] :].strip()
    else:
        first_tail = ""

    if first_tail and remaining_lines:
        instruction = f"{first_tail}\n{remaining_lines}"
    elif first_tail:
        instruction = first_tail
    else:
        instruction = remaining_lines

    return ParsedCommand(
        trigger=trigger,
        backend=backend,
        model_alias=model_alias,
        model_id=model_id,
        effort=effort,
        mode=mode,
        deep=deep,
        lenses=tuple(lenses),
        instruction=instruction,
        is_control=is_control,
        skip_permissions=skip_permissions,
        resume_job_id=resume_job_id,
    )

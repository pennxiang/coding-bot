"""Decoupled PR/branch-to-session tracking, Local-First ledger sync, and cross-machine resume."""

from coding_bot.sessions.adapters import (
    DetectionContext,
    SessionAdapter,
    detect_active_session,
    get_session_adapter,
    register_session_adapter,
    registered_session_adapters,
    unregister_session_adapter,
)
from coding_bot.sessions.attach import AttachPlan, build_attach_plan, prepare_safe_worktree
from coding_bot.sessions.cli import (
    configure_install_git_hook_parser,
    dispatch_session_command,
    format_sessions_text,
    register_session_subcommands,
)
from coding_bot.sessions.hook import (
    DEFAULT_HOOK_CONFIG_PATH,
    DEFAULT_HOOKS_DIR,
    install_global_pre_push_hook,
    load_hook_config,
    save_hook_config,
    verify_bidirectional_ssh,
)
from coding_bot.sessions.ledger import SessionLedger, parse_repo_slug_from_remote
from coding_bot.sessions.models import (
    BranchSession,
    DetectedSession,
    HookConfig,
    PreparedWorktree,
    PushRecord,
    TrackedBranch,
)
from coding_bot.sessions.sync import SessionSyncService
from coding_bot.sessions.transport import (
    LocalSqliteTransport,
    SessionTransport,
    SshTransport,
    TransportError,
    build_transport,
)

__all__ = [
    "AttachPlan",
    "BranchSession",
    "DEFAULT_HOOKS_DIR",
    "DEFAULT_HOOK_CONFIG_PATH",
    "DetectedSession",
    "DetectionContext",
    "HookConfig",
    "LocalSqliteTransport",
    "PreparedWorktree",
    "PushRecord",
    "SessionAdapter",
    "SessionLedger",
    "SessionSyncService",
    "SessionTransport",
    "SshTransport",
    "TrackedBranch",
    "TransportError",
    "build_attach_plan",
    "build_transport",
    "configure_install_git_hook_parser",
    "detect_active_session",
    "dispatch_session_command",
    "format_sessions_text",
    "get_session_adapter",
    "install_global_pre_push_hook",
    "load_hook_config",
    "parse_repo_slug_from_remote",
    "prepare_safe_worktree",
    "register_session_adapter",
    "register_session_subcommands",
    "registered_session_adapters",
    "save_hook_config",
    "unregister_session_adapter",
    "verify_bidirectional_ssh",
]

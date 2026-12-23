"""Stable string identifiers for engram doctor checks.

Each constant names exactly one row in ``engram doctor`` output AND one
probe in :mod:`engram.sync.startup_probes`. The 1:1 mapping is deliberate:
the same logic surfaces at startup (where a FAIL refuses to serve) and
under ``engram doctor`` (where an operator can inspect issues outside
the serve loop).

Constants are plain strings - they appear in user-facing CLI output and in
test assertions, so changing one is a user-visible breaking change. Do not
re-letter or rename without a CHANGELOG entry.

Each ``ALL_<GROUP>_CHECK_CODES`` tuple lists one group's codes and no other's.
"""

from __future__ import annotations

from typing import Final

GIT_VERSION_FLOOR: Final[str] = "git_version_floor"
BRANCH_ALIGNMENT: Final[str] = "branch_alignment"
CONFLICT_MARKERS_PRESENT: Final[str] = "conflict_markers_present"
CLOUD_SYNC_UNDER_DOTGIT: Final[str] = "cloud_sync_under_dotgit"
GITIGNORE_INDEXES: Final[str] = "gitignore_indexes"
SIGNED_COMMITS_REQUIRED: Final[str] = "signed_commits_required"
LFS_DRIFT: Final[str] = "lfs_drift"
AUTOCRLF_DRIFT: Final[str] = "autocrlf_drift"
SUBMODULE_UNDER_VAULT: Final[str] = "submodule_under_vault"
GPG_AGENT_REACHABLE: Final[str] = "gpg_agent_reachable"
VAULT_IDENTITY_REMOTE_MATCH: Final[str] = "vault_identity_remote_match"
SYNC_USER_IDENTITY_SET: Final[str] = "sync_user_identity_set"
WORKING_TREE_DIRTY_AT_STARTUP: Final[str] = "working_tree_dirty_at_startup"
READ_ONLY_ROLE_CONTRADICTS_AUTO_PUSH: Final[str] = "read_only_role_contradicts_auto_push"

#: The sync codes, in the order they appear at startup.
ALL_SYNC_CHECK_CODES: Final[tuple[str, ...]] = (
    GIT_VERSION_FLOOR,
    BRANCH_ALIGNMENT,
    CONFLICT_MARKERS_PRESENT,
    CLOUD_SYNC_UNDER_DOTGIT,
    GITIGNORE_INDEXES,
    SIGNED_COMMITS_REQUIRED,
    LFS_DRIFT,
    AUTOCRLF_DRIFT,
    SUBMODULE_UNDER_VAULT,
    GPG_AGENT_REACHABLE,
    VAULT_IDENTITY_REMOTE_MATCH,
    SYNC_USER_IDENTITY_SET,
    WORKING_TREE_DIRTY_AT_STARTUP,
    READ_ONLY_ROLE_CONTRADICTS_AUTO_PUSH,
)


# Multi-vault check codes ---------------------------------------------------

#: At most one vault may declare role=primary. FAIL when count > 1.
MULTIPLE_PRIMARY_VAULTS: Final[str] = "multiple_primary_vaults"
#: Two vaults resolve to the same realpath. FAIL.
VAULT_PATH_COLLISION: Final[str] = "vault_path_collision"
#: At least two configured vaults declare different embedding models. FAIL
#: (cross-vault similarity scores would not be comparable).
EMBEDDING_MODEL_MISMATCH_ACROSS_VAULTS: Final[str] = "embedding_model_mismatch_across_vaults"
#: INFO-only row reporting the active aggregator mode (ATTACH or SEQUENTIAL).
AGGREGATOR_MODE: Final[str] = "aggregator_mode"
#: FAIL when a friend-imported (read-only) vault carries a portability=block
#: thought; refuse to mount that vault.
FRIEND_VAULT_BLOCK_THOUGHT_PRESENT: Final[str] = "friend_vault_block_thought_present"
#: WARN when a user-config vault ``name:`` differs from the vault's own
#: ``vault_name:`` in its ``engram.config.yaml``. The mismatch causes
#: ``engram serve`` to attempt a second primary mount and log a VaultError.
USER_CONFIG_VAULT_NAME_MISMATCH: Final[str] = "user_config_vault_name_mismatch"

#: The multi-vault codes.
ALL_MULTIVAULT_CHECK_CODES: Final[tuple[str, ...]] = (
    MULTIPLE_PRIMARY_VAULTS,
    VAULT_PATH_COLLISION,
    EMBEDDING_MODEL_MISMATCH_ACROSS_VAULTS,
    AGGREGATOR_MODE,
    FRIEND_VAULT_BLOCK_THOUGHT_PRESENT,
    USER_CONFIG_VAULT_NAME_MISMATCH,
)


# Team-vault check codes ----------------------------------------------------

#: INFO row counting team-write mounts. Always present; informational.
MULTIPLE_TEAM_WRITE_VAULTS_OK: Final[str] = "multiple_team_write_vaults_ok"
#: FAIL when the local GPG primary fingerprint is missing from any
#: team-vault's members.yaml.
TEAM_MEMBER_NOT_ENROLLED: Final[str] = "team_member_not_enrolled"
#: INFO row reporting persistent push queue depth + last-attempt timestamp.
TEAM_PENDING_PUSHES: Final[str] = "team_pending_pushes"
#: FAIL when ``git ls-remote`` returns 403 / permission-denied for a
#: team-vault remote (revoked membership).
TEAM_MEMBERSHIP_REVOKED: Final[str] = "team_membership_revoked"
#: WARN listing orphan tarballs under ``.engram/orphans/`` awaiting
#: operator triage via ``engram orphan-recover``.
TEAM_POLICY_VIOLATION_QUARANTINED: Final[str] = "team_policy_violation_quarantined"
#: WARN when serve's loaded config is older than ``~/.config/engram/config.yaml``
#: file mtime (newly-joined team-vault won't surface until restart).
SERVE_CONFIG_STALE: Final[str] = "serve_config_stale"
#: WARN when two routing rules tie on prefix-length + priority.
ROUTING_RULE_PRIORITY_COLLISION: Final[str] = "routing_rule_priority_collision"
#: WARN when a team-write vault's ``required_embedding_model`` differs
#: from the local engram's configured model.
TEAM_VAULT_EMBEDDING_MISMATCH: Final[str] = "team_vault_embedding_mismatch"
#: WARN when a vault's git branch HEAD has changed since mount time
#: (someone ran ``git checkout`` outside engram's awareness).
GIT_BRANCH_DRIFTED: Final[str] = "git_branch_drifted"

#: The team-vault codes.
ALL_TEAM_CHECK_CODES: Final[tuple[str, ...]] = (
    MULTIPLE_TEAM_WRITE_VAULTS_OK,
    TEAM_MEMBER_NOT_ENROLLED,
    TEAM_PENDING_PUSHES,
    TEAM_MEMBERSHIP_REVOKED,
    TEAM_POLICY_VIOLATION_QUARANTINED,
    SERVE_CONFIG_STALE,
    ROUTING_RULE_PRIORITY_COLLISION,
    TEAM_VAULT_EMBEDDING_MISMATCH,
    GIT_BRANCH_DRIFTED,
)


# Config-sanity check codes. Check implementation lives in `doctor.py`.

#: WARN when the resolved ``default_user`` is still an angle-bracket
#: placeholder (``<your-username>``) pasted verbatim from the quickstart
#: config example. The value validates (it is a non-empty, path-safe
#: string) and every capture would stamp it into frontmatter ``source:``,
#: which is never rewritten - so without this row the paste leaves no
#: trace until the vault is full of it.
DEFAULT_USER_PLACEHOLDER: Final[str] = "default_user_placeholder"


# Daemon-mode check codes. Check implementations live in
# `daemon_checks.py`.
DAEMON_RUNNING: Final[str] = "daemon_running"
DAEMON_SOCKET_PERMISSIONS: Final[str] = "daemon_socket_permissions"
DAEMON_SOCKET_STALE: Final[str] = "daemon_socket_stale"
DAEMON_LOG_ROTATION_HEALTHY: Final[str] = "daemon_log_rotation_healthy"
DAEMON_UPTIME_EXCESSIVE: Final[str] = "daemon_uptime_excessive"
DAEMON_SOCKET_PATH_TOO_LONG: Final[str] = "daemon_socket_path_too_long"
DAEMON_VERSION_MATCHES_CLI: Final[str] = "daemon_version_matches_cli"
DAEMON_CONFIG_DRIFTED: Final[str] = "daemon_config_drifted"

#: Canonical daemon-mode check tuple. Tests iterate this to assert the
#: codes are unique snake_case strings.
ALL_DAEMON_CHECK_CODES: Final[tuple[str, ...]] = (
    DAEMON_RUNNING,
    DAEMON_SOCKET_PERMISSIONS,
    DAEMON_SOCKET_STALE,
    DAEMON_LOG_ROTATION_HEALTHY,
    DAEMON_UPTIME_EXCESSIVE,
    DAEMON_SOCKET_PATH_TOO_LONG,
    DAEMON_VERSION_MATCHES_CLI,
    DAEMON_CONFIG_DRIFTED,
)


# Consolidation check codes. Check implementations live in
# `consolidate_checks.py`.

#: WARN when an apply journal under ``.indexes/consolidate/`` has entries
#: but no terminal state for every cluster (interrupted apply; resumable).
CONSOLIDATE_JOURNAL_ORPHAN: Final[str] = "consolidate_journal_orphan"
#: WARN when git conflict markers appear in files under ``<vault>/archive/``
#: (the thoughts_dir conflict scan does not cover the archive).
ARCHIVE_CONFLICT_MARKERS: Final[str] = "archive_conflict_markers"

#: Canonical consolidation check tuple. Tests iterate this to assert the
#: codes are unique snake_case strings.
ALL_CONSOLIDATE_CHECK_CODES: Final[tuple[str, ...]] = (
    CONSOLIDATE_JOURNAL_ORPHAN,
    ARCHIVE_CONFLICT_MARKERS,
)


# Retrieval check codes. Check implementations live in `doctor.py`.

#: WARN when ``thought_fts`` (the keyword index) holds a different number of
#: rows than ``thoughts``, so keyword search misses thoughts or returns ones
#: that are gone.
FTS_INDEX_CONSISTENCY: Final[str] = "fts_index_consistency"

#: WARN when ``thought_links`` (the link index) differs from the links of a known type
#: the thoughts' markdown records, so ``fetch``, ``filter.unresolved`` and link
#: expansion answer from stale rows, or when a link names a superseded thought that has a
#: live replacement.
LINK_INDEX_CONSISTENCY: Final[str] = "link_index_consistency"

#: Canonical retrieval check tuple. Tests iterate this to assert the codes
#: are unique snake_case strings.
ALL_RETRIEVAL_CHECK_CODES: Final[tuple[str, ...]] = (
    FTS_INDEX_CONSISTENCY,
    LINK_INDEX_CONSISTENCY,
)


# Collection check codes. Check implementations live in `collections_checks.py`.

#: One row over every configured collection (ADR 014): FAIL when one overlaps a vault, WARN
#: when one's folder is missing or its index cannot be searched (never built, built by
#: another engram version or for another folder), OK otherwise. No row at all when no
#: collection is configured, so ``--strict`` does not fail for people who never set one up.
COLLECTION_INDEXES: Final[str] = "collection_indexes"

#: WARN when this machine keeps memory files or configures collections but leaves the
#: ``mcp.serve_*`` flag of the tool that serves them unset, so no client sees that tool
#: (ADR 002). Setting the flag to true or false answers it; no row at all otherwise.
OPTIONAL_TOOLS: Final[str] = "optional_tools"

#: Canonical collection check tuple.
ALL_COLLECTION_CHECK_CODES: Final[tuple[str, ...]] = (COLLECTION_INDEXES,)


__all__ = [
    "AGGREGATOR_MODE",
    "ALL_COLLECTION_CHECK_CODES",
    "ALL_CONSOLIDATE_CHECK_CODES",
    "ALL_DAEMON_CHECK_CODES",
    "ALL_MULTIVAULT_CHECK_CODES",
    "ALL_RETRIEVAL_CHECK_CODES",
    "ALL_SYNC_CHECK_CODES",
    "ALL_TEAM_CHECK_CODES",
    "ARCHIVE_CONFLICT_MARKERS",
    "AUTOCRLF_DRIFT",
    "BRANCH_ALIGNMENT",
    "CLOUD_SYNC_UNDER_DOTGIT",
    "COLLECTION_INDEXES",
    "CONFLICT_MARKERS_PRESENT",
    "CONSOLIDATE_JOURNAL_ORPHAN",
    "DAEMON_CONFIG_DRIFTED",
    "DAEMON_LOG_ROTATION_HEALTHY",
    "DAEMON_RUNNING",
    "DAEMON_SOCKET_PATH_TOO_LONG",
    "DAEMON_SOCKET_PERMISSIONS",
    "DAEMON_SOCKET_STALE",
    "DAEMON_UPTIME_EXCESSIVE",
    "DAEMON_VERSION_MATCHES_CLI",
    "DEFAULT_USER_PLACEHOLDER",
    "EMBEDDING_MODEL_MISMATCH_ACROSS_VAULTS",
    "FRIEND_VAULT_BLOCK_THOUGHT_PRESENT",
    "FTS_INDEX_CONSISTENCY",
    "GITIGNORE_INDEXES",
    "GIT_BRANCH_DRIFTED",
    "GIT_VERSION_FLOOR",
    "GPG_AGENT_REACHABLE",
    "LFS_DRIFT",
    "LINK_INDEX_CONSISTENCY",
    "MULTIPLE_PRIMARY_VAULTS",
    "MULTIPLE_TEAM_WRITE_VAULTS_OK",
    "OPTIONAL_TOOLS",
    "READ_ONLY_ROLE_CONTRADICTS_AUTO_PUSH",
    "ROUTING_RULE_PRIORITY_COLLISION",
    "SERVE_CONFIG_STALE",
    "SIGNED_COMMITS_REQUIRED",
    "SUBMODULE_UNDER_VAULT",
    "SYNC_USER_IDENTITY_SET",
    "TEAM_MEMBERSHIP_REVOKED",
    "TEAM_MEMBER_NOT_ENROLLED",
    "TEAM_PENDING_PUSHES",
    "TEAM_POLICY_VIOLATION_QUARANTINED",
    "TEAM_VAULT_EMBEDDING_MISMATCH",
    "USER_CONFIG_VAULT_NAME_MISMATCH",
    "VAULT_IDENTITY_REMOTE_MATCH",
    "VAULT_PATH_COLLISION",
    "WORKING_TREE_DIRTY_AT_STARTUP",
]

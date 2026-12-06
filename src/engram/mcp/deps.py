"""Dependencies the multi-vault MCP server is built from.

``engram serve`` and the daemon build one :class:`HandlerDeps` at startup and
pass it to :func:`engram.mcp.server.build_multivault_server`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from engram.config.models import EffectiveConfig
    from engram.embedding.protocol import EmbeddingProvider
    from engram.multivault.registry import VaultRegistry


@dataclass(slots=True)
class HandlerDeps:
    """What the server's tools need beyond the request itself."""

    registry: VaultRegistry
    embedder: EmbeddingProvider
    config: EffectiveConfig
    #: Per-team-vault policy lookup (alias -> TeamVaultPolicy). Populated
    #: at serve startup from each team-write vault's
    #: ``.engram/team-policy.yaml``. Empty when no team-write vaults are
    #: mounted; the routing dispatcher and capture gate consult this
    #: map for ``accept_sensitive`` and allowlist enforcement.
    team_policies: dict[str, object] = field(default_factory=dict)
    #: Per-team-vault members lookup (alias -> MembersList). Populated
    #: at serve startup from each team-write vault's
    #: ``.engram/members.yaml``. Empty when no team-write vaults are
    #: mounted; the capture gate consults this map for the
    #: ``assert_member_enrolled`` check.
    team_members: dict[str, object] = field(default_factory=dict)
    #: GPG identity wrapper used to discover the operator's primary
    #: signing fingerprint for ``captured_by`` stamping. None when no
    #: team-write vaults are mounted (no need for GPG without team work).
    gpg_identity: object | None = None


__all__ = ["HandlerDeps"]

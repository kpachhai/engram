"""Portability gate tests.

* ``strip_block_thoughts`` removes block rows from a list (read paths).
* ``split_portabilities`` partitions rows by portability.
* the aggregator's cross-vault output carries no block row.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from engram.models import Thought
from engram.multivault.aggregator import aggregate_search
from engram.multivault.portability import (
    split_portabilities,
    strip_block_thoughts,
)
from engram.multivault.registry import VaultRegistry
from tests.multivault.conftest import (
    fixed_query_vec,
    make_vault_storage,
    populate_vault,
)


def _thought_dict(portability: str, *, content: str = "x") -> Thought:
    now = datetime.now(UTC)
    return Thought.model_validate(
        {
            "id": uuid4(),
            "schema_version": 1,
            "prefix": "Pattern",
            "portability": portability,
            "source": "test",
            "created_at": now,
            "updated_at": now,
            "fingerprint": "deadbeef",
            "tags": [],
            "vault": "default",
            "legacy_id": None,
            "content": content,
            "file_path": Path("/tmp/x.md"),
        }
    )


def test_strip_block_drops_block_rows() -> None:
    rows = [
        _thought_dict("portable"),
        _thought_dict("block"),
        _thought_dict("sensitive"),
    ]
    out = strip_block_thoughts(rows)
    assert len(out) == 2
    assert all(t.portability != "block" for t in out)


def test_strip_block_returns_input_when_no_block_present() -> None:
    rows = [_thought_dict("portable"), _thought_dict("sensitive")]
    out = strip_block_thoughts(rows)
    assert out == rows


def test_split_portabilities_partitions_correctly() -> None:
    rows = [
        _thought_dict("portable"),
        _thought_dict("sensitive"),
        _thought_dict("block"),
        _thought_dict("portable"),
    ]
    portable, sensitive, block = split_portabilities(rows)
    assert len(portable) == 2
    assert len(sensitive) == 1
    assert len(block) == 1


def test_aggregator_output_carries_no_block_row(tmp_path: Path) -> None:
    """The aggregator pushes ``portability != 'block'`` down to SQL.

    A vault holding a block thought still yields cross-vault results with
    zero block rows.
    """
    primary = make_vault_storage(base=tmp_path, name="primary")
    populate_vault(
        primary,
        thoughts=[
            ("[Decision] block", "block", 0),
            ("[Pattern] portable", "portable", 0),
        ],
    )
    registry = VaultRegistry()
    registry.mount(name="primary", storage=primary, role="primary")

    result = aggregate_search(
        registry=registry,
        query_embedding=fixed_query_vec(0),
        k=10,
    )
    # The aggregator output carries NO block rows.
    underlying = [r.thought for r in result.rows]
    assert underlying
    assert all(row.portability != "block" for row in underlying)

    primary.close()

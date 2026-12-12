"""A rough token count for sizing text against a budget.

Character-based on purpose: no tokenizer download, no model-specific vocabulary.
English prose runs near four characters a token, so the estimate errs high for
code and low for dense non-Latin text; callers use it to bound output, never to
bill anything.
"""

from __future__ import annotations

from typing import Final

_TOKENS_PER_CHAR: Final[float] = 0.25


def estimate_tokens(text: str) -> int:
    """Return a rough token count for ``text``; at least 1."""
    return max(1, int(len(text) * _TOKENS_PER_CHAR))


__all__ = ["estimate_tokens"]

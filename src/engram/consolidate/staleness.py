"""Age math for the stale-candidate pass.

engram records no retrieval/access data, so staleness is age-only by design
(an honest signal beats an invented one). The anchor rules:

* A thought edited after capture anchors on ``updated_at`` - the edit
  re-validated it.
* Everything else anchors on ``created_at``.
* Whichever of those applies, a later ``checked_at`` on one of the thought's sources
  wins: someone confirmed the evidence still says what the thought says, which
  re-validates it the way an edit does.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from engram.consolidate.models import StaleAnchor

#: Clocks across synced machines may skew; only beyond this is a thought
#: considered future-dated (a data-quality finding, excluded from age math).
FUTURE_TOLERANCE = timedelta(hours=24)


def _require_aware(value: datetime, name: str) -> None:
    if value.tzinfo is None:
        msg = f"{name} must be timezone-aware (UTC)"
        raise ValueError(msg)


def effective_age(
    *,
    created_at: datetime,
    updated_at: datetime,
    now: datetime,
    last_checked: datetime | None = None,
) -> tuple[int, StaleAnchor]:
    """Return (age_days, anchor) for staleness; age is floored at 0."""
    _require_aware(created_at, "created_at")
    _require_aware(updated_at, "updated_at")
    _require_aware(now, "now")
    if last_checked is not None:
        _require_aware(last_checked, "last_checked")

    if updated_at > created_at:
        anchor_time, anchor = updated_at, StaleAnchor.UPDATED
    else:
        anchor_time, anchor = created_at, StaleAnchor.CREATED
    if last_checked is not None and last_checked > anchor_time:
        anchor_time, anchor = last_checked, StaleAnchor.CHECKED

    age_days = max(0, (now - anchor_time).days)
    return age_days, anchor


def is_future_dated(
    created_at: datetime,
    *,
    now: datetime,
    tolerance: timedelta = FUTURE_TOLERANCE,
) -> bool:
    """True when ``created_at`` is beyond clock-skew tolerance into the future."""
    _require_aware(created_at, "created_at")
    _require_aware(now, "now")
    return created_at > now + tolerance


__all__ = ["FUTURE_TOLERANCE", "effective_age", "is_future_dated"]

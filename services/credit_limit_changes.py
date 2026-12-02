"""Pure date calculations for credit limit change eligibility."""

from calendar import monthrange
from datetime import datetime


def credit_limit_change_cooldown_expires_at(approved_at: datetime) -> datetime:
    """Return the timestamp 12 calendar months after an approval.

    The original time of day is retained. If the destination month has fewer
    days, the day is clamped to that month's final day. Timestamps follow the
    application's UTC-naive convention.
    """
    if approved_at.tzinfo is not None and approved_at.utcoffset() is not None:
        raise ValueError("approved_at must be a UTC-naive datetime")

    target_year = approved_at.year + 1
    target_month = approved_at.month
    target_day = min(
        approved_at.day,
        monthrange(target_year, target_month)[1],
    )
    return approved_at.replace(
        year=target_year,
        month=target_month,
        day=target_day,
    )


def is_credit_limit_change_cooldown_active(
    latest_approved_at: datetime | None,
    checked_at: datetime,
) -> bool:
    """Return whether a prior approved request still blocks a new request.

    Pass the timestamp of the latest APPROVED request, or ``None`` if there is
    no approved request. Rejected requests do not consume the allowance and
    therefore must not be passed here. Eligibility begins exactly at expiry.
    """
    if checked_at.tzinfo is not None and checked_at.utcoffset() is not None:
        raise ValueError("checked_at must be a UTC-naive datetime")
    if latest_approved_at is None:
        return False
    return checked_at < credit_limit_change_cooldown_expires_at(latest_approved_at)

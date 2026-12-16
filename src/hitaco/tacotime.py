"""The "taco day" runs from 6am to 6am in New Zealand (see config.ROLLOVER_HOUR)."""

from datetime import date, datetime, time, timedelta

from .config import ROLLOVER_HOUR, TIMEZONE


def taco_day(unix_ts: float) -> date:
    # Compare the local wall-clock hour (rather than subtracting elapsed
    # hours) so daylight-saving changes don't move the rollover.
    local = datetime.fromtimestamp(unix_ts, TIMEZONE)
    if local.hour >= ROLLOVER_HOUR:
        return local.date()
    return local.date() - timedelta(days=1)


def next_reset(unix_ts: float) -> int:
    """Unix timestamp of the next rollover."""
    day = taco_day(unix_ts) + timedelta(days=1)
    return int(datetime.combine(day, time(ROLLOVER_HOUR), TIMEZONE).timestamp())

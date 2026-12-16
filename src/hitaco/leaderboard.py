"""Leaderboard periods, measured in NZ taco days (rollover at config.ROLLOVER_HOUR)."""

from datetime import date, timedelta

from . import tacotime

PERIODS = {
    "week": "Last 7 days",
    "this_week": "This week",  # Monday onwards
    "month": "This month",
    "year": "This year",
    "all": "All time",
}

# The two boards on the home page.
BOARDS: dict[str, str] = {"given": "Top givers", "received": "Top receivers"}
HOME_PERIODS = ("all", "week", "month", "year")
DEFAULT_PERIOD = "month"
SIZE = 5

# The full leaderboard page.
FULL_BOARDS = {"given": "Given", "received": "Received", "combined": "Combined"}
FULL_PERIODS = ("all", "this_week", "month", "year")


def period_start(period: str, now: float) -> date:
    today = tacotime.taco_day(now)
    if period == "week":
        return today - timedelta(days=6)
    if period == "this_week":
        return today - timedelta(days=today.weekday())
    if period == "month":
        return today.replace(day=1)
    if period == "year":
        return today.replace(month=1, day=1)
    if period == "all":
        return date.min
    raise ValueError(f"unknown period: {period}")

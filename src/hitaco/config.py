import os
from dataclasses import dataclass
from zoneinfo import ZoneInfo

DAILY_TACOS = 5  # default daily giving limit
ADMIN_DAILY_TACOS = 10  # default for admins
MAX_DAILY_TACOS = 100  # the most an admin can set for someone
MAX_BALANCE = 1_000_000
TIMEZONE = ZoneInfo("Pacific/Auckland")
ROLLOVER_HOUR = 6  # the daily allowance resets at 6am NZ time

TACO_CHANNEL = "tacos"


@dataclass(frozen=True)
class Settings:
    bot_token: str
    app_token: str
    db_path: str

    @classmethod
    def from_env(cls) -> "Settings":
        missing = [k for k in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN") if not os.environ.get(k)]
        if missing:
            raise SystemExit(f"Missing environment variables: {', '.join(missing)}")
        return cls(
            bot_token=os.environ["SLACK_BOT_TOKEN"],
            app_token=os.environ["SLACK_APP_TOKEN"],
            db_path=os.environ.get("HITACO_DB", "hitaco.db"),
        )

# HiTaco

A HeyTaco-style bot that runs entirely inside Slack. Python, Bolt (async Socket Mode), SQLite.

## Slack setup

1. https://api.slack.com/apps → **Create New App** → **From a manifest** → paste `manifest.yaml`.
2. **Basic Information → App-Level Tokens**: create one with `connections:write` (`xapp-…`).
3. **Install App** and copy the Bot User OAuth Token (`xoxb-…`).
4. Create `#tacos`, then `/invite @HiTaco` to it.

## Run

    cp .env.example .env    # fill in both tokens (the file says what to change for the server, see DEPLOY.md)
    uv sync
    uv run --env-file .env hitaco

Commit the `uv.lock` that `uv sync` creates. Run **one** instance only, on a persistent disk.

To run it as a service on a server, see [DEPLOY.md](DEPLOY.md) (systemd units in `deploy/`).

## Develop

    uv run pytest
    uv run ruff check
    uv run ruff format
    uv run basedpyright

**Git hooks.** Checks run before each commit through [pre-commit](https://pre-commit.com): after
cloning, run `uv run pre-commit install` once. `.pre-commit-config.yaml` refuses `.env` files,
databases, logs, zips and anything that looks like a Slack token or private key, then runs
`ruff check`, `ruff format --check`, `basedpyright` and `pytest` through `uv` (the same locked
versions GitHub Actions uses). Run everything by hand with `uv run pre-commit run --all-files`;
skip in an emergency with `git commit --no-verify`.

`tests/test_blocks_real_sdk.py` checks every screen with the real `slack_sdk` Block Kit validation. GitHub Actions (`.github/workflows/test.yml`) runs lint, type checks and the tests on every push and pull request. Dependabot (`.github/dependabot.yml`) opens a weekly pull request of minor and patch updates (major versions are ignored on purpose; upgrade those by hand).

## Logging

Everything logs to stderr (the systemd journal when deployed), with New Zealand timestamps.

| Variable | Meaning |
|---|---|
| `HITACO_LOG_LEVEL` | `DEBUG`, `INFO` (default), `WARNING` or `ERROR` |
| `HITACO_LOG_DIR` | where `hitaco.log` is written (default `logs`), rotated every day at NZ midnight to `hitaco.log.YYYY-MM-DD`; set it empty for stderr only |
| `HITACO_LOG_KEEP_DAYS` | rotated files to keep (default 30; `0` keeps all) |

`INFO` records every Slack request (event, button or form, who, how long), every gift, redemption,
refund and admin action, refused or denied attempts, background jobs (catch-up, user sync,
reminders, year-end), database upgrades, and every time Slack **rate limits** the app (the call,
the `Retry-After` wait and the attempt number; nothing is logged if there is no rate limit).
`DEBUG` adds searches, paging, lookups and cache refreshes. Failures log a stack trace. Only IDs,
counts and statuses are logged: never message text, notes, refund reasons or tokens.

**Session IDs.** Each line has a `[connection/envelope]` ID in brackets, taken from the Socket
Mode connection session and the envelope Slack sent for that click, message or form. Every line
produced while handling it (handler, database, DMs, rate limits) carries it, so
`grep 5f3a9c1d/ hitaco.log` shows one interaction from start to finish. Startup catch-up shows
`catchup`, and background jobs show `-`. If the library gives no connection session, the
envelope ID alone is used.

## Startup, outages and shutdown

**Startup self-check** (one log line each, then `Self-check passed: ready` or a warning count):
database integrity (`PRAGMA integrity_check`) and that it can be written, the Slack token and
its scopes (against `manifest.yaml`), and that the bot is in `#tacos`. A damaged or unwritable
database, or a token Slack rejects, stops the service with a clear `CRITICAL` line. Slack merely
being unreachable does not: it warns and keeps trying, so an outage at boot can't crash-loop the
service into systemd's start limit. The database also waits up to 5 s for a lock (for example a
manual backup running beside it) instead of failing.

**Slack outages.** Web API calls that fail to reach Slack are retried (3 times, logged, as are
rate limits), the Socket Mode connection is opened with a growing retry, and the connection is
watched every 5 s: each disconnect and reconnect is logged, and on reconnect the app replays
`#tacos` since the last message it handled (the same safe-to-repeat catch-up as at startup). The
same catch-up also runs every 15 minutes in case a short disconnect slipped through. Gifts are
counted once however often a message is replayed. A retried DM that did reach Slack before the
connection dropped could in rare cases be delivered twice.

**Shutdown.** On `SIGTERM` or Ctrl-C the app stops its background jobs, stops receiving from
Slack, waits up to 20 s for requests already running to finish, then closes the database.

## How it behaves

**Giving** (only in `#tacos`, including threads)

| Message | Result |
| --- | --- |
| `@alice 🌮🌮 @bob @charlie @dave 🌮` | alice 2, bob 1, charlie 1, dave 1 (uses all 5) |
| `great job @alice and @bob 🌮` | 1 each |
| `🌮🌮 @alice` | alice 2 |
| `@alice 🌮 cc @bob` | alice 1, bob nothing |

- 5 per person per day, resetting at **6am** Pacific/Auckland (daylight saving handled).
- A message that needs more than you have left sends **nothing**; the giver is told privately.
- Self-gifts, bots and deactivated users are skipped. Code and quoted text are ignored.
- Editing or deleting a message does not change tacos already sent.

**Bonus tacos**: admins press **Give bonus tacos** (admin screen → **Users**) and pick a person, an amount
(1 to 1000) and an optional reason. The person is messaged. Daily allowances aren't affected.

**Home page**, top to bottom: admin buttons, your stats, a top-5 leaderboard (one table, with Given/Received and time-frame selectors; a button opens the full leaderboard page with given/received/combined), your pending rewards (only
when you have some), then rewards.

**Search and filters**: search rewards by title or description, or by price if the search is only a number (results update
after a short pause in typing). The search box is emptied when you return to a page. Filtering by location shows rewards tagged with it plus rewards with no location tag, which are available everywhere. Managers can also filter by
hidden/visible and by location tag.

**Audit log** (admin screen): who did what and when, filterable by action and by admin. The admin
list includes former and deactivated admins; choose **Everyone** to see all entries.
Shows bonuses, reward changes (added, edited, hidden, unhidden, removed) and redemptions
reopened or refunded, and admins and handlers being added or removed. Redemptions requested and completed are recorded but not shown. Taco gifts
between people are in the `gifts` table.

**Rewards**: each has one or more varieties (a reward with a single variety has no variety name field; the name field appears for every variety once there are two or more) and optional location
tags, chosen in a searchable **Locations** selector (type a new name to add a location nobody has used yet).
Under a **Location details** header, each location picked adds a **<name> location details** field
(e.g. "Main branch"): the filter only offers "Dunedin", and the details are shown beside the tag on
the reward. With no locations, a single field still takes details such as "All Amigos sites". The
**Varieties** header only appears with two or more varieties. "Remove" is a soft delete.

**Redemptions**: tacos are deducted immediately and the redemption is *pending*. Admins mark it
complete (or reopen it) on the app's Redemptions screen, which is paginated (pending first) and searchable by person, reward, or request note. Redemption records are kept indefinitely; nothing is ever purged. Who did it and when is recorded, with
full history in `redemption_status_history`. The redemption handlers are messaged about each new one, and the person who redeemed gets a DM when it is marked complete (not on reopen). Handlers are reminded once if it is still pending after 3 days (checked hourly; same routing as new redemptions: the reward's location handlers, global handlers, or admins as a fallback). **Refund / cancel** (admin screen) needs a reason,
returns the tacos, tells the person, and can hide the reward until unhidden. It is final.

**Admins and handlers** (admin screen → **Users**): workspace owners and admins are always HiTaco
admins and can't be removed. Any admin can add other admins with the selector under the table, and remove added admins or handlers with the "Remove…" dropdowns; added
admins are messaged. Redemption handlers are the people messaged about each new redemption; add them
with the **Add / edit handler** button, which opens a popup with a **User** selector and a **Locations** selector
(type to search; type a new name to add a location nobody has used yet; picking someone who is already a handler loads their locations, so the same popup edits them). No locations = a global handler who hears about everything; with locations they only hear about
rewards tagged with one of them (adding someone again updates their locations). A reward with no location tag
goes to global handlers only. If nobody fits, every admin is messaged. The same screen lists
everyone in a table, 20 per page, searchable by name and sortable by taco count; pick someone in the "Edit user…" dropdown to change their daily limit and tacos to spend. **Give bonus tacos** is on this screen too.

**Daily limits and balances**: everyone gives up to 5 tacos a day, and admins up to 10, unless an admin
sets a custom limit (0 to 100) for someone. Pick a person under the table to set their limit, or to
set their tacos to spend to an exact number (kept separate from the leaderboards). A cleared limit
returns to the default. Both changes are recorded in the audit log, and the limit shows in the table
(`*` marks a custom one). Adding and removing are in the audit log.

**Leavers**: `user_change` deactivates them, with a re-sync at startup and every 6 hours.
History and balance are kept, so a returning user picks up where they left off.

**Downtime.** On startup, before reconnecting, the bot reads `#tacos` history (including thread replies) since the last
message it handled and records any gifts it missed, oldest first, against the right taco day and allowance. Nothing is
posted for replayed gifts except first-taco welcomes. Re-running is harmless. The first ever start begins from "now".
Not covered: edits or deletions made during the outage, and gifts older than Slack's history limits.

## Layout

    src/hitaco/
      schema.sql      database schema
      db.py           all queries
      debounce.py     waits for typing to pause
      leaderboard.py  boards and time periods
      yearly.py       year-end winners announcement
      people.py       names for the audit log's admin filter
      audit.py        audit actions and change descriptions
      parser.py       message → who gets how many
      tacotime.py     6am NZ rollover
      forms.py        reward form validation
      ui.py           Block Kit screens and modals
      slack_lookup.py channels, admin membership, users
      handlers/       giving, bonus, home, redemptions, admin, people, users

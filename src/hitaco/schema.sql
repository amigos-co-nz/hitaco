-- Slack is the source of truth for names and avatars; we only store IDs.
CREATE TABLE IF NOT EXISTS users (
    slack_id        TEXT PRIMARY KEY,
    is_active       INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    welcomed_at     TEXT,            -- set when the "first taco" DM is claimed
    deactivated_at  TEXT,
    daily_limit     INTEGER,         -- custom daily giving limit; NULL means the default
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- One row per recipient per message.
CREATE TABLE IF NOT EXISTS gifts (
    id            INTEGER PRIMARY KEY,
    giver_id      TEXT NOT NULL REFERENCES users (slack_id),
    recipient_id  TEXT NOT NULL REFERENCES users (slack_id),
    quantity      INTEGER NOT NULL CHECK (quantity > 0),
    message_ts    TEXT NOT NULL,
    taco_day      TEXT NOT NULL,     -- NZ taco day (rollover hour to rollover hour), YYYY-MM-DD
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (message_ts, recipient_id),   -- Slack may redeliver events
    CHECK (giver_id <> recipient_id)
);
CREATE INDEX IF NOT EXISTS gifts_giver_day ON gifts (giver_id, taco_day);
CREATE INDEX IF NOT EXISTS gifts_recipient ON gifts (recipient_id);

CREATE TABLE IF NOT EXISTS rewards (
    id           INTEGER PRIMARY KEY,
    name         TEXT NOT NULL,
    description  TEXT NOT NULL DEFAULT '',
    location_details TEXT NOT NULL DEFAULT '',  -- shown when no location is tagged
    is_hidden    INTEGER NOT NULL DEFAULT 0 CHECK (is_hidden IN (0, 1)),
    deleted_at   TEXT,               -- soft delete keeps redemption history intact
    created_by   TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Every reward has at least one variety; the taco cost lives here.
CREATE TABLE IF NOT EXISTS reward_variants (
    id          INTEGER PRIMARY KEY,
    reward_id   INTEGER NOT NULL REFERENCES rewards (id),
    name        TEXT NOT NULL,
    cost        INTEGER NOT NULL CHECK (cost > 0),
    position    INTEGER NOT NULL DEFAULT 0,
    deleted_at  TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS variant_name_per_reward
    ON reward_variants (reward_id, name COLLATE NOCASE) WHERE deleted_at IS NULL;

CREATE TABLE IF NOT EXISTS locations (
    id    INTEGER PRIMARY KEY,
    name  TEXT NOT NULL UNIQUE COLLATE NOCASE
);

-- A reward with no rows here is available everywhere.
CREATE TABLE IF NOT EXISTS reward_locations (
    reward_id    INTEGER NOT NULL REFERENCES rewards (id),
    location_id  INTEGER NOT NULL REFERENCES locations (id),
    note         TEXT NOT NULL DEFAULT '',   -- shown beside the tag, e.g. "Main branch"
    PRIMARY KEY (reward_id, location_id)
);

CREATE TABLE IF NOT EXISTS redemptions (
    id               INTEGER PRIMARY KEY,
    user_id          TEXT NOT NULL REFERENCES users (slack_id),
    variant_id       INTEGER NOT NULL REFERENCES reward_variants (id),
    -- Snapshots, so later edits to a reward don't rewrite history.
    reward_name      TEXT NOT NULL,
    variant_name     TEXT NOT NULL,
    cost             INTEGER NOT NULL CHECK (cost > 0),
    note             TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'complete', 'refunded')),
    completed_by     TEXT,
    completed_at     TEXT,
    refunded_by      TEXT,
    refunded_at      TEXT,
    refund_reason    TEXT NOT NULL DEFAULT '',
    log_message_ts   TEXT,           -- unused; once the #taco-redemptions post
    idempotency_key  TEXT NOT NULL UNIQUE,
    reminded_at      TEXT,           -- when handlers were reminded it was still pending
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (
        (status = 'pending' AND completed_by IS NULL AND completed_at IS NULL
            AND refunded_by IS NULL)
        OR (status = 'complete' AND completed_by IS NOT NULL AND completed_at IS NOT NULL
            AND refunded_by IS NULL)
        OR (status = 'refunded' AND refunded_by IS NOT NULL AND refunded_at IS NOT NULL
            AND refund_reason <> '')
    )
);
CREATE INDEX IF NOT EXISTS redemptions_user ON redemptions (user_id);
CREATE INDEX IF NOT EXISTS redemptions_status ON redemptions (status, id);

-- Audit trail of every status change.
CREATE TABLE IF NOT EXISTS redemption_status_history (
    id             INTEGER PRIMARY KEY,
    redemption_id  INTEGER NOT NULL REFERENCES redemptions (id),
    status         TEXT NOT NULL CHECK (status IN ('pending', 'complete', 'refunded')),
    changed_by     TEXT NOT NULL,
    changed_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Tacos handed out by admins. These don't touch anyone's daily allowance.
CREATE TABLE IF NOT EXISTS bonus_tacos (
    id               INTEGER PRIMARY KEY,
    admin_id         TEXT NOT NULL,
    recipient_id     TEXT NOT NULL REFERENCES users (slack_id),
    quantity         INTEGER NOT NULL CHECK (quantity > 0),
    reason           TEXT NOT NULL DEFAULT '',
    idempotency_key  TEXT NOT NULL UNIQUE,
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (admin_id <> recipient_id)
);
CREATE INDEX IF NOT EXISTS bonus_tacos_recipient ON bonus_tacos (recipient_id);

-- The location each user last filtered the rewards by.
CREATE TABLE IF NOT EXISTS user_preferences (
    user_id   TEXT PRIMARY KEY,
    location  TEXT NOT NULL
);

-- Admins added in the app. Workspace owners and admins are admins too, but live in Slack.
CREATE TABLE IF NOT EXISTS admins (
    user_id     TEXT PRIMARY KEY,
    removed_at  TEXT               -- NULL while they are an admin
);

-- Small bits of bot state, e.g. the last #tacos message handled (for catching up after downtime).
CREATE TABLE IF NOT EXISTS sync_state (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);

-- People messaged about new redemptions.
CREATE TABLE IF NOT EXISTS handlers (
    user_id  TEXT PRIMARY KEY
);

-- Locations a handler is dedicated to. A handler with no rows here is a global handler.
CREATE TABLE IF NOT EXISTS handler_locations (
    user_id      TEXT NOT NULL REFERENCES handlers (user_id),
    location_id  INTEGER NOT NULL REFERENCES locations (id),
    PRIMARY KEY (user_id, location_id)
);

-- Who did what. `details` is a snapshot, so it stays accurate after later changes.
CREATE TABLE IF NOT EXISTS audit_log (
    id              INTEGER PRIMARY KEY,
    actor_id        TEXT NOT NULL,
    action          TEXT NOT NULL,
    target_user_id  TEXT,
    details         TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS audit_log_time ON audit_log (created_at, id);
CREATE INDEX IF NOT EXISTS audit_log_action ON audit_log (action, created_at, id);

CREATE INDEX IF NOT EXISTS gifts_day ON gifts (taco_day);

-- The period each user last chose on each leaderboard.
CREATE TABLE IF NOT EXISTS leaderboard_preferences (
    user_id  TEXT NOT NULL,
    board    TEXT NOT NULL CHECK (board IN ('given', 'received')),
    period   TEXT NOT NULL,
    PRIMARY KEY (user_id, board)
);

-- Years whose winners have been announced in #tacos.
CREATE TABLE IF NOT EXISTS yearly_announcements (
    year          INTEGER PRIMARY KEY,
    announced_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- An admin setting someone's tacos to spend: stored as the difference.
CREATE TABLE IF NOT EXISTS balance_adjustments (
    id          INTEGER PRIMARY KEY,
    admin_id    TEXT NOT NULL,
    user_id     TEXT NOT NULL REFERENCES users (slack_id),
    delta       INTEGER NOT NULL CHECK (delta <> 0),
    reason      TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Balances are derived, never stored, so they can't drift.
-- Dropped and recreated so that existing databases pick up changes.
DROP VIEW IF EXISTS user_balances;
CREATE VIEW user_balances AS
SELECT u.slack_id,
       COALESCE((SELECT SUM(quantity) FROM gifts WHERE recipient_id = u.slack_id), 0)
     + COALESCE((SELECT SUM(quantity) FROM bonus_tacos WHERE recipient_id = u.slack_id), 0)
     + COALESCE((SELECT SUM(delta) FROM balance_adjustments WHERE user_id = u.slack_id), 0)
     - COALESCE((SELECT SUM(cost) FROM redemptions WHERE user_id = u.slack_id AND status <> 'refunded'), 0) AS balance
FROM users u;

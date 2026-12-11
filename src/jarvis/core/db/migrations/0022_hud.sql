-- ============================================================================
-- src/jarvis/core/db/migrations/0022_hud.sql
--
-- Migration 0022: the HUD, JARVIS's screen.
--
-- hud_scenes keeps every scene he has shown: the scene as he described it
-- (spec) and as it was drawn (resolved - the numbers filled in from the
-- records at that moment), so history shows what was true then. Pinned
-- scenes stay at the top; cleared ones are hidden, not deleted, until the
-- owner deletes them.
--
-- hud_places caches place-name lookups for maps, found or not, so the
-- same name is never looked up twice.
-- ============================================================================

CREATE TABLE hud_scenes (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    spec        TEXT NOT NULL,                     -- JSON, as JARVIS wrote it
    resolved    TEXT NOT NULL,                     -- JSON, as drawn
    pinned      INTEGER NOT NULL DEFAULT 0,
    hidden      INTEGER NOT NULL DEFAULT 0,
    created_ts  TEXT NOT NULL,
    updated_ts  TEXT NOT NULL
);

CREATE INDEX hud_scenes_recent ON hud_scenes (hidden, updated_ts);

CREATE TABLE hud_places (
    query       TEXT PRIMARY KEY,                  -- lowercased place name
    lat         REAL,
    lon         REAL,
    label       TEXT,
    looked_up_ts TEXT NOT NULL
) WITHOUT ROWID;

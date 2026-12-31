-- ============================================================================
-- src/jarvis/core/db/migrations/0023_plan.sql
--
-- Migration 0023: the owner's Claude plan, and saved HUD scenes.
--
-- plan_state holds what JARVIS knows about the owner's Claude usage -
-- the last reading of each window, whether the owner has said yes (or
-- no) to going past the budget this window, and the jobs waiting on
-- that answer - as small JSON values under fixed keys.
--
-- hud_saved keeps scenes the owner liked, by name. A saved scene is its
-- description with data references, so showing it again draws today's
-- numbers and costs no model call at all.
-- ============================================================================

CREATE TABLE plan_state (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_ts  TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE hud_saved (
    name        TEXT PRIMARY KEY,                  -- lowercased
    title       TEXT NOT NULL,
    spec        TEXT NOT NULL,                     -- JSON scene, as described
    created_ts  TEXT NOT NULL,
    used_ts     TEXT
) WITHOUT ROWID;

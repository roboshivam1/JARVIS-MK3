# =============================================================================
# src/jarvis/core/db/repos/hud.py - the HUD's scenes and place cache
# =============================================================================

from __future__ import annotations

import json
from typing import Any

from jarvis.common.ids import utc_now
from jarvis.core.db.database import Database


class HudRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    @staticmethod
    def _scene(row: Any) -> dict[str, Any]:
        return {"id": row["id"], "title": row["title"], "spec": json.loads(row["spec"]),
                "resolved": json.loads(row["resolved"]), "pinned": bool(row["pinned"]),
                "created_ts": row["created_ts"], "updated_ts": row["updated_ts"]}

    async def save(self, scene_id: str, title: str, spec: dict[str, Any],
                   resolved: dict[str, Any]) -> dict[str, Any]:
        now = utc_now().isoformat()
        await self._db.execute(
            "INSERT INTO hud_scenes (id, title, spec, resolved, created_ts, updated_ts) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET title = excluded.title, "
            "spec = excluded.spec, resolved = excluded.resolved, hidden = 0, "
            "updated_ts = excluded.updated_ts",
            (scene_id, title, json.dumps(spec), json.dumps(resolved), now, now))
        scene = await self.get(scene_id)
        assert scene is not None
        return scene

    async def get(self, scene_id: str) -> dict[str, Any] | None:
        row = await self._db.query_one("SELECT * FROM hud_scenes WHERE id = ?", (scene_id,))
        return self._scene(row) if row else None

    async def recent(self, limit: int = 30) -> list[dict[str, Any]]:
        rows = await self._db.query(
            "SELECT * FROM hud_scenes WHERE hidden = 0 "
            "ORDER BY pinned DESC, updated_ts DESC LIMIT ?", (limit,))
        return [self._scene(r) for r in rows]

    async def set_pinned(self, scene_id: str, pinned: bool) -> None:
        await self._db.execute("UPDATE hud_scenes SET pinned = ? WHERE id = ?",
                               (int(pinned), scene_id))

    async def hide(self, scene_id: str) -> None:
        await self._db.execute("UPDATE hud_scenes SET hidden = 1, pinned = 0 WHERE id = ?",
                               (scene_id,))

    async def hide_unpinned(self) -> list[str]:
        rows = await self._db.query(
            "SELECT id FROM hud_scenes WHERE hidden = 0 AND pinned = 0")
        ids = [r["id"] for r in rows]
        await self._db.execute("UPDATE hud_scenes SET hidden = 1 WHERE hidden = 0 AND pinned = 0")
        return ids

    async def delete(self, scene_id: str) -> None:
        await self._db.execute("DELETE FROM hud_scenes WHERE id = ?", (scene_id,))

    async def place(self, query: str) -> dict[str, Any] | None:
        row = await self._db.query_one("SELECT * FROM hud_places WHERE query = ?", (query,))
        return dict(row) if row else None

    async def save_place(self, query: str, lat: float | None, lon: float | None,
                         label: str | None) -> None:
        await self._db.execute(
            "INSERT OR REPLACE INTO hud_places (query, lat, lon, label, looked_up_ts) "
            "VALUES (?, ?, ?, ?, ?)", (query, lat, lon, label, utc_now().isoformat()))

    # -- saved scenes: recalled by name, drawn again with today's numbers ------

    async def save_named(self, name: str, title: str, spec: dict[str, Any]) -> None:
        now = utc_now().isoformat()
        await self._db.execute(
            "INSERT INTO hud_saved (name, title, spec, created_ts, used_ts) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(name) DO UPDATE SET title = excluded.title, "
            "spec = excluded.spec, used_ts = excluded.used_ts",
            (name, title, json.dumps(spec), now, now))

    async def get_named(self, name: str) -> dict[str, Any] | None:
        row = await self._db.query_one("SELECT * FROM hud_saved WHERE name = ?", (name,))
        if row is None:
            return None
        await self._db.execute("UPDATE hud_saved SET used_ts = ? WHERE name = ?",
                               (utc_now().isoformat(), name))
        return {"name": row["name"], "title": row["title"], "spec": json.loads(row["spec"])}

    async def named(self, limit: int = 20) -> list[dict[str, str]]:
        rows = await self._db.query(
            "SELECT name, title FROM hud_saved ORDER BY used_ts DESC LIMIT ?", (limit,))
        return [{"name": r["name"], "title": r["title"]} for r in rows]

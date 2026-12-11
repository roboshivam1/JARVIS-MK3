# =============================================================================
# src/jarvis/core/gateway/hud_routes.py - the HUD page's API
# =============================================================================
#
#   GET    /hud-data/scenes                 what is on the HUD (page load)
#   POST   /hud-data/scenes/{id}/refresh    draw again with today's numbers
#   POST   /hud-data/scenes/{id}/pin        {"pinned": true|false}
#   DELETE /hud-data/scenes/{id}            close it
#   POST   /hud-data/clear                  close everything not pinned
#   GET    /hud-data/image?url=...          a web picture, fetched by the Core
#
# Scenes themselves arrive live over the client socket; this is for
# loading the page and for the buttons on each scene.
# =============================================================================

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict

from jarvis.core.gateway.auth import BearerAuth
from jarvis.core.hud.fetch import FetchRefused, fetch_image
from jarvis.core.hud.service import HudService, SceneRejected
from jarvis.core.hud.views import ViewError


class _Pin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pinned: bool


def hud_router(hud: HudService, auth: BearerAuth) -> APIRouter:
    router = APIRouter(prefix="/hud-data", dependencies=[Depends(auth)])

    @router.get("/scenes")
    async def scenes() -> dict[str, Any]:
        return {"scenes": await hud.recent()}

    @router.post("/scenes/{scene_id}/refresh")
    async def refresh(scene_id: str) -> dict[str, Any]:
        try:
            scene = await hud.refresh(scene_id)
        except (ViewError, SceneRejected) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if scene is None:
            raise HTTPException(status_code=404, detail="no such scene")
        return {"scene": scene}

    @router.post("/scenes/{scene_id}/pin")
    async def pin(scene_id: str, body: _Pin) -> dict[str, Any]:
        scene = await hud.pin(scene_id, body.pinned)
        if scene is None:
            raise HTTPException(status_code=404, detail="no such scene")
        return {"scene": scene}

    @router.delete("/scenes/{scene_id}")
    async def close(scene_id: str) -> dict[str, Any]:
        await hud.close(scene_id)
        return {"ok": True}

    @router.post("/clear")
    async def clear() -> dict[str, Any]:
        return {"closed": await hud.clear()}

    @router.get("/image")
    async def image(url: str = Query(max_length=1000)) -> Response:
        try:
            data, kind = await fetch_image(url)
        except FetchRefused as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return Response(content=data, media_type=kind,
                        headers={"Cache-Control": "private, max-age=86400"})

    return router

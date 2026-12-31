# =============================================================================
# tests/integration/test_hud.py - the HUD, JARVIS's screen
# =============================================================================
#
# The promises: JARVIS can only draw while a HUD is open and visible
# somewhere - otherwise his drawing tools and instructions do not exist
# and cost nothing; every display is told whether it is live; scenes are
# checked before anything is drawn, and a bad one comes back to him with
# the reason; numbers named by a data view come from the records, and
# what he is told back is a summary, never the rows; web pictures are
# fetched by the Core and only from public addresses.
# =============================================================================

from __future__ import annotations

import asyncio
import json
import socket
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator
from zoneinfo import ZoneInfo

import httpx
import pytest
import uvicorn
from pydantic import BaseModel

from jarvis.common.settings import CoreSettings
from jarvis.core.db.database import Database
from jarvis.core.db.repos.health import HealthRepo
from jarvis.core.db.repos.hud import HudRepo
from jarvis.core.db.repos.life import LifeRepo
from jarvis.core.db.repos.money import MoneyRepo
from jarvis.core.db.repos.projects import ProjectsRepo
from jarvis.core.db.repos.sessions import SessionsRepo
from jarvis.core.gateway.clients import ClientRegistry
from jarvis.core.gateway.http import GatewayDeps, create_app
from jarvis.core.health.service import HealthService
from jarvis.core.hud.fetch import FetchRefused, Places, fetch_image
from jarvis.core.hud.service import HudService
from jarvis.core.hud.views import Sources
from jarvis.core.life.service import LifeService
from jarvis.core.money.service import MoneyService
from jarvis.core.observability.traces import TracesRepo
from jarvis.core.orchestrator.prompts import assemble_system_prompt
from tests.integration.test_money import alert

JAIPUR = ZoneInfo("Asia/Kolkata")
AUTH = {"Authorization": "Bearer test-token"}


class Screen:
    """A HUD page: records what the Core sends it."""

    def __init__(self, name: str = "screen") -> None:
        self.id = name
        self.frames: list[tuple[str, dict[str, Any]]] = []

    async def send(self, kind: str, payload: BaseModel) -> None:
        self.frames.append((kind, payload.model_dump()))

    def kinds(self) -> list[str]:
        return [k for k, _ in self.frames]


class NoPlaces(Places):
    def __init__(self, known: dict[str, tuple[float, float, str]]) -> None:
        self.known = known

    async def find(self, name: str) -> tuple[float, float, str] | None:
        return self.known.get(name)


@pytest.fixture
async def world(db: Database) -> SimpleNamespace:
    money = MoneyService(MoneyRepo(db), JAIPUR)
    health = HealthService(HealthRepo(db), None, JAIPUR, money=money.repo)  # type: ignore[arg-type]
    life = LifeService(LifeRepo(db), None, JAIPUR)  # type: ignore[arg-type]
    projects = ProjectsRepo(db)
    hud = HudService(HudRepo(db), Sources(tz=JAIPUR, money=money, health=health, life=life,
                                          projects=projects),
                     places=NoPlaces({"Nehru Bazaar, Jaipur": (26.92, 75.82, "Nehru Bazaar")}))
    return SimpleNamespace(db=db, money=money, health=health, life=life, hud=hud)


async def test_live_only_while_a_screen_is_visible(world: SimpleNamespace) -> None:
    hud, laptop, phone = world.hud, Screen("laptop"), Screen("phone")
    assert not hud.live
    await hud.set_display(laptop, True)
    assert hud.live and laptop.frames[-1] == ("core.hud.presence", {"live": True})
    await hud.set_display(phone, False)
    assert phone.frames[-1] == ("core.hud.presence", {"live": False})
    await hud.set_display(laptop, False)                  # tab hidden: not live at once
    assert not hud.live
    await hud.set_display(laptop, True)
    hud.drop("laptop")                                    # page closed
    assert not hud.live


async def test_no_screen_means_no_tools_and_no_instructions(world: SimpleNamespace,
                                                            settings: CoreSettings) -> None:
    from jarvis.core.orchestrator.agent import Orchestrator

    seen: list[tuple[str, list[str]]] = []

    class LLM:
        async def complete(self, tier: Any, system: str, messages: Any, **kw: Any) -> Any:
            seen.append((system, [t.name for t in kw["tools"]]))
            return SimpleNamespace(call_id="c", text="Sir.", wants_tools=False, tool_calls=[])

    o = Orchestrator(LLM(), settings, None, None, None, None,  # type: ignore[arg-type]
                     hud=world.hud)
    await o.respond([{"role": "user", "content": "how's my month?"}], session_id="s",
                    rolling_summary="", trace_id="t")
    system, tools = seen[-1]
    assert "hud_show" not in tools and "HUD" not in system

    await world.hud.set_display(Screen(), True)
    await o.respond([{"role": "user", "content": "how's my month?"}], session_id="s",
                    rolling_summary="", trace_id="t")
    system, tools = seen[-1]
    assert tools[-3:] == ["hud_recall", "hud_clear", "hud_show"]   # last, after the stable tools
    assert system.endswith(system.split("\n\n")[-1]) and "The HUD - your screen" in system
    assert "money.by_day(period='month')" in system
    assert system.index("The HUD") > system.index("You are")


def test_the_hud_section_goes_last() -> None:
    prompt = assemble_system_prompt(persona="P", profile_doc="prof", retrieved_memory="mem",
                                    hud="HUD here")
    assert prompt.endswith("HUD here") and prompt.index("prof") < prompt.index("mem")


async def test_a_scene_from_the_records(world: SimpleNamespace) -> None:
    today = datetime.now(JAIPUR).date()
    stamp = today.strftime("%d-%m-%Y")
    await world.money.ingest_text(alert("Swiggy", "349.00", "11", f"{stamp} 13:39:21"))
    await world.money.ingest_text(alert("Campus P", "120.00", "12", f"{stamp} 09:10:00"))
    await world.health.set_profile("weight_kg", "65")
    screen = Screen()
    await world.hud.set_display(screen, True)

    said = await world.hud.show("December so far", layout="grid", blocks=[
        {"type": "stat", "data": {"view": "money.total", "period": "month"}},
        {"type": "chart", "kind": "bar", "title": "Per day",
         "data": {"view": "money.by_day", "period": "month"}},
        {"type": "table", "data": {"view": "money.top_payees", "period": "month", "n": 3}},
        {"type": "chart", "data": {"view": "health.nutrient", "nutrient": "protein_g",
                                   "days": 7}},
        {"type": "stat", "data": {"view": "health.today", "nutrient": "sodium_mg"}},
        {"type": "table", "data": {"view": "projects.board"}},
        {"type": "note", "text": "**Food** is most of it."},
    ])
    assert said.startswith("Shown on the HUD as "), said
    assert "Spent, December so far: ₹469." in said or "so far: ₹469." in said
    assert "highest ₹469 on" in said
    assert "Table: 2 row(s), starting Swiggy, Campus P." in said
    assert "target 104 g" in said and "of 2,000 mg limit" in said
    # A summary, never the rows: no transaction references or raw alert text.
    assert "UPI" not in said and "@" not in said

    kind, payload = screen.frames[-1]
    assert kind == "core.hud.scene"
    scene = payload["scene"]
    assert scene["layout"] == "grid" and scene["refreshable"] is True
    by_day = scene["blocks"][1]
    assert by_day["kind"] == "bar" and by_day["title"] == "Per day"
    assert by_day["series"][0]["values"][-1] == 469 and by_day["unit"] == "₹"
    protein = scene["blocks"][3]
    assert protein["goal"] == 104 and len(protein["labels"]) == 7
    assert scene["blocks"][4]["limit"] is True


async def test_bad_scenes_come_back_with_the_reason(world: SimpleNamespace) -> None:
    show = world.hud.show
    said = await show("x", [{"type": "chart", "data": {"view": "money.by_week"}}])
    assert said.startswith("Not shown") and "unknown view 'money.by_week'" in said
    said = await show("x", [{"type": "chart", "data": {"view": "health.nutrient",
                                                       "nutrient": "vitamins"}}])
    assert "nutrient must be one of protein_g" in said
    said = await show("x", [{"type": "stat", "data": {"view": "money.by_day"}}])
    assert "cannot fill a stat" in said
    said = await show("x", [{"type": "chart", "labels": ["a", "b"],
                             "series": [{"name": "s", "values": [1]}]}])
    assert "has 1 values for 2 labels" in said
    said = await show("x", [{"type": "diagram", "mermaid": "flowchart LR\nclick A call x()"}])
    assert "may not contain" in said
    said = await show("x", [{"type": "image", "images": [{"url": "javascript:alert(1)"}]}])
    assert "http or https" in said
    said = await show("x", [{"type": "hologram"}])
    assert said.startswith("Not shown")
    said = await show("x", [{"type": "map", "pins": [{"place": "Atlantis"}]}])
    assert "none of the places could be found: Atlantis" in said
    assert await world.hud.repo.recent() == []           # nothing half-drawn was kept


async def test_maps_tables_and_follow_ups(world: SimpleNamespace) -> None:
    screen = Screen()
    await world.hud.set_display(screen, True)
    said = await world.hud.show("Where to buy parts", [
        {"type": "map", "path": True, "pins": [
            {"place": "Nehru Bazaar, Jaipur", "note": "electronics"},
            {"place": "Nowhere Lane"}, {"lat": 26.85, "lon": 75.81, "label": "LNMIIT"}]},
        {"type": "table", "columns": ["Part", "₹"], "rows": [["INMP441", 250], ["MAX98357A", 180]]},
    ])
    assert "Map: 2 pin(s). Not found: Nowhere Lane." in said
    scene_id = said.split(" as ")[1].split(" ")[0]
    pins = screen.frames[-1][1]["scene"]["blocks"][0]["pins"]
    assert pins[0] == {"lat": 26.92, "lon": 75.82, "label": "Nehru Bazaar", "note": "electronics"}

    said = await world.hud.show("Where to buy parts", replace=scene_id, blocks=[
        {"type": "note", "text": "Go after 4 pm."}])
    assert said.startswith(f"Updated on the HUD as {scene_id}")
    assert len(await world.hud.repo.recent()) == 1

    await world.hud.show("Other", [{"type": "note", "text": "x"}])
    await world.hud.pin(scene_id, True)
    assert await world.hud.clear() == 1
    assert [s["id"] for s in await world.hud.recent()] == [scene_id]
    assert screen.frames[-1][0] == "core.hud.removed"
    assert scene_id in await world.hud.instructions()


async def test_scenes_wait_for_the_next_screen(world: SimpleNamespace) -> None:
    said = await world.hud.show("Later", [{"type": "note", "text": "x"}])
    assert said.endswith("(No HUD is open right now; it will be there next time.)")


# -- the web side ---------------------------------------------------------------

@pytest.fixture
async def client(settings: CoreSettings, world: SimpleNamespace) -> AsyncIterator[httpx.AsyncClient]:
    deps = GatewayDeps(settings=settings, db=world.db, traces=TracesRepo(world.db),
                       started_monotonic=time.monotonic(), hud=world.hud)
    transport = httpx.ASGITransport(app=create_app(deps))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_the_scene_api(client: httpx.AsyncClient, world: SimpleNamespace) -> None:
    assert (await client.get("/hud-data/scenes")).status_code == 401
    said = await world.hud.show("Sleep", [{"type": "chart",
                                           "data": {"view": "health.sleep", "nights": 7}}])
    scene_id = said.split(" as ")[1].split(" ")[0]
    [scene] = (await client.get("/hud-data/scenes", headers=AUTH)).json()["scenes"]
    assert scene["id"] == scene_id and scene["blocks"][0]["goal"] == 7.0
    assert (await client.post(f"/hud-data/scenes/{scene_id}/refresh",
                              headers=AUTH)).status_code == 200
    pinned = await client.post(f"/hud-data/scenes/{scene_id}/pin", headers=AUTH,
                               json={"pinned": True})
    assert pinned.json()["scene"]["pinned"] is True
    assert (await client.delete(f"/hud-data/scenes/{scene_id}", headers=AUTH)).status_code == 200
    assert (await client.get("/hud-data/scenes", headers=AUTH)).json()["scenes"] == []
    refused = await client.get("/hud-data/image", headers=AUTH,
                               params={"url": "http://127.0.0.1:8321/status"})
    assert refused.status_code == 422 and "not a public address" in refused.text


async def test_web_pictures_are_fetched_carefully() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/cat.jpg":
            return httpx.Response(200, content=b"\xff\xd8\xff", headers={"content-type": "image/jpeg"})
        if request.url.path == "/sneaky":
            return httpx.Response(302, headers={"location": "http://internal.example/x"})
        if request.url.path == "/logo.svg":
            return httpx.Response(200, content=b"<svg/>", headers={"content-type": "image/svg+xml"})
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    def public(host: str) -> bool:
        return host != "internal.example"

    data, kind = await fetch_image("https://pics.example/cat.jpg", client, public)
    assert (data, kind) == (b"\xff\xd8\xff", "image/jpeg")
    for url, reason in (("https://pics.example/sneaky", "not a public address"),
                        ("https://pics.example/logo.svg", "not a picture"),
                        ("https://pics.example/gone", "answered 404"),
                        ("file:///etc/passwd", r"not an http\(s\) link")):
        with pytest.raises(FetchRefused, match=reason):
            await fetch_image(url, client, public)


async def test_places_are_looked_up_once(db: Database) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.params["q"])
        assert "JARVIS" in request.headers["user-agent"]
        if "Atlantis" in request.url.params["q"]:
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[{"lat": "26.9", "lon": "75.8",
                                          "display_name": "Nehru Bazaar, Jaipur, India"}])

    places = Places(HudRepo(db), httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert await places.find("Nehru Bazaar, Jaipur") == (26.9, 75.8, "Nehru Bazaar")
    assert await places.find("nehru  bazaar, JAIPUR") == (26.9, 75.8, "Nehru Bazaar")
    assert await places.find("Atlantis") is None
    assert await places.find("Atlantis") is None
    assert calls == ["Nehru Bazaar, Jaipur", "Atlantis"]


async def test_a_page_tells_the_core_it_is_on_screen(db: Database, settings: CoreSettings,
                                                     world: SimpleNamespace) -> None:
    websockets = pytest.importorskip("websockets")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    deps = GatewayDeps(settings=settings, db=db, traces=TracesRepo(db),
                       started_monotonic=time.monotonic(), clients=ClientRegistry(),
                       session_mgr=SimpleNamespace(), sessions=SessionsRepo(db),  # type: ignore[arg-type]
                       hud=world.hud)
    server = uvicorn.Server(uvicorn.Config(create_app(deps), host="127.0.0.1", port=port,
                                           log_level="warning"))
    serving = asyncio.create_task(server.serve())
    try:
        while not server.started:
            await asyncio.sleep(0.02)
        async with websockets.connect(f"ws://127.0.0.1:{port}/ws/client") as ws:
            await ws.send(json.dumps({"kind": "client.hello", "payload": {
                "token": "test-token", "client_kind": "web.hud", "label": "hud"}}))
            assert json.loads(await ws.recv())["kind"] == "core.ready"
            await ws.send(json.dumps({"kind": "client.display", "payload": {"visible": True}}))
            frame = json.loads(await ws.recv())
            assert frame["kind"] == "core.hud.presence" and frame["payload"] == {"live": True}
            assert world.hud.live
            await world.hud.show("Hi", [{"type": "note", "text": "x"}])
            assert json.loads(await ws.recv())["kind"] == "core.hud.scene"
        for _ in range(50):
            if not world.hud.live:
                break
            await asyncio.sleep(0.02)
        assert not world.hud.live                          # the page went away
    finally:
        server.should_exit = True
        await serving


async def test_every_view_draws_from_an_empty_start(world: SimpleNamespace) -> None:
    from jarvis.core.hud.views import available, resolve
    today = datetime.now(JAIPUR).date()
    await world.life._repo.set_day(today.isoformat(), "wake", "07:30", None)
    await world.life._repo.set_setting("wake_by", "07:00")
    names = []
    for v in available(world.hud.sources):
        names.append(v.name)
        data = await resolve(world.hud.sources, {"view": v.name}, v.shapes[0])
        assert data, v.name
    assert len(names) == 13
    wake = await resolve(world.hud.sources, {"view": "life.wake", "days": 7}, "series")
    assert wake["series"][0]["values"][-1] == 7.5 and wake["goal"] == 7.0
    menu = await resolve(world.hud.sources, {"view": "health.menu"}, "table")
    assert [r[0] for r in menu["rows"]] == ["Breakfast", "Lunch", "Snack", "Dinner"]


async def test_the_pages_and_their_files(client: httpx.AsyncClient) -> None:
    page = await client.get("/app/hud")
    assert page.status_code == 200 and "client.display" in page.text
    for path in ("/app/static/hud.js", "/app/static/hud.css",
                 "/app/static/vendor/chart.umd.min.js", "/app/static/vendor/leaflet/leaflet.js",
                 "/app/static/vendor/mermaid.min.js"):
        assert (await client.get(path)).status_code == 200, path
    conversation = (await client.get("/app")).text
    assert 'href="/app/hud"' in conversation and "/app/static/hud.js" in conversation
    for other in ("life", "health", "money", "projects", "people"):
        assert 'href="/app/hud"' in (await client.get(f"/app/{other}")).text, other

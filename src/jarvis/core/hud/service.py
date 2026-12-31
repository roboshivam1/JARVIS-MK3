# =============================================================================
# src/jarvis/core/hud/service.py - the HUD: who is watching, and what is shown
# =============================================================================
#
# PRESENCE. A HUD exists only while a screen shows it. Every open HUD
# page (the full page, or the panel in the web client) tells the Core
# whether it is visible; the moment it is hidden, closed or disconnected
# it stops counting. JARVIS is given his drawing tools ONLY on turns
# where at least one HUD is visible - with no screen, they do not exist
# for him and cost no tokens. Each display is told, by the Core, whether
# it is live; that answer is what its LIVE / NOT LIVE indicator shows.
#
# SCENES. JARVIS describes a scene in the HUD language (spec.py). This
# checks it, fills data references from the records (views.py), looks
# up map places, saves it with the numbers as drawn, and pushes it to
# every open display. He gets back one line per block of what appeared -
# enough to talk about it, never the underlying rows.
# =============================================================================

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from typing import TYPE_CHECKING, Any, Protocol

from pydantic import BaseModel, ValidationError

from jarvis.common.client_protocol import (
    CORE_HUD_PRESENCE,
    CORE_HUD_REMOVED,
    CORE_HUD_SCENE,
    CoreHudPresence,
    CoreHudRemoved,
    CoreHudScene,
)
from jarvis.common.ids import new_ulid
from jarvis.common.log import get_logger
from jarvis.core.db.repos.hud import HudRepo
from jarvis.core.hud import spec as S
from jarvis.core.hud.fetch import Places
from jarvis.core.hud.views import Sources, ViewError, catalogue, resolve

if TYPE_CHECKING:
    from jarvis.core.db.repos.artifacts import ArtifactsRepo

log = get_logger("core.hud")


class Display(Protocol):
    id: str

    async def send(self, kind: str, payload: BaseModel) -> None: ...


class SceneRejected(Exception):
    """A scene that cannot be shown; the message is for the model."""


class HudService:
    def __init__(self, repo: HudRepo, sources: Sources, *, places: Places | None = None,
                 artifacts: "ArtifactsRepo | None" = None) -> None:
        self.repo = repo
        self.sources = sources
        self._places = places
        self._artifacts = artifacts
        self._displays: dict[str, tuple[Display, bool]] = {}
        # Signs the one-job tokens the Claude Code runner draws with. New
        # each start: a restart simply voids tokens of jobs in flight.
        self._key = secrets.token_bytes(32)

    # -- presence ---------------------------------------------------------------

    @property
    def live(self) -> bool:
        """Is any HUD on a screen and visible right now?"""
        return any(visible for _, visible in self._displays.values())

    async def set_display(self, display: Display, visible: bool) -> None:
        was = self.live
        self._displays[display.id] = (display, visible)
        try:
            await display.send(CORE_HUD_PRESENCE, CoreHudPresence(live=visible))
        except Exception:
            log.debug("presence answer failed - the display will reconnect")
        if was != self.live:
            log.info("hud is %s", "live" if self.live else "not live")

    def drop(self, display_id: str) -> None:
        if self._displays.pop(display_id, None) is not None and not self.live:
            log.info("hud is not live")

    async def _push(self, kind: str, payload: BaseModel) -> None:
        for display, _ in list(self._displays.values()):
            try:
                await display.send(kind, payload)
            except Exception:
                log.debug("hud push failed - the display will reconnect")

    # -- what JARVIS is told ------------------------------------------------------

    async def instructions(self, *, delegate: bool = False) -> str:
        """The HUD section of his system prompt - only on live turns.

        delegate: scenes are drawn by Claude Code on the owner's plan, so
        JARVIS needs only the short guide, not the language and views."""
        on_screen = await self.repo.recent(limit=5)
        lines = ([DELEGATE_GUIDE] if delegate
                 else [HUD_GUIDE, "Views:", catalogue(self.sources)])
        saved = await self.repo.named(limit=12)
        if saved:
            lines.append("Saved scenes (hud_recall): " + "; ".join(
                f"{s['name']} ({s['title']})" for s in saved))
        if on_screen:
            lines.append("On the HUD now (newest first): " + "; ".join(
                f"{s['id']} \"{s['title']}\"" for s in on_screen))
        return "\n".join(lines)

    # -- drawing on the owner's plan ------------------------------------------------

    def job_token(self, job_id: str) -> str:
        """A token that lets one HUD job draw - and nothing else."""
        return hmac.new(self._key, job_id.encode(), hashlib.sha256).hexdigest()

    def check(self, job_id: str, token: str) -> bool:
        return bool(token) and hmac.compare_digest(self.job_token(job_id), token)

    def language(self) -> str:
        """What the drawer is told: the language and today's views."""
        return "\n".join([HUD_LANGUAGE, "Views:", catalogue(self.sources)])

    async def peek(self, ref: dict[str, Any], shape: str | None = None) -> str:
        """A view's numbers, for the drawer to decide what to show. The
        same summaries the HUD draws - never the rows under them."""
        error = ""
        for each in ([shape] if shape else ["table", "chart", "stat"]):
            try:
                data = await resolve(self.sources, ref, each)
                break
            except ViewError as exc:
                error = str(exc)
        else:
            return f"error: {error}"
        text = json.dumps(data, ensure_ascii=False, default=str)
        return text[:4000]

    async def save_as(self, name: str, scene_id: str) -> str:
        name = _slug(name)
        saved = await self.repo.get(scene_id)
        if not name or saved is None:
            return "error: give a short name and a scene id that is on the HUD"
        await self.repo.save_named(name, saved["title"], saved["spec"])
        return f"Saved as {name}; JARVIS can recall it with no drawing."

    async def recall(self, name: str) -> str:
        saved = await self.repo.get_named(_slug(name))
        if saved is None:
            names = ", ".join(s["name"] for s in await self.repo.named()) or "none yet"
            return f"No saved scene called {name}. Saved: {names}."
        spec = saved["spec"]
        return await self.show(spec.get("title", saved["title"]), spec.get("blocks", []),
                               layout=spec.get("layout", "stack"))

    # -- showing ------------------------------------------------------------------

    async def show(self, title: str, blocks: list[dict[str, Any]], *, layout: str = "stack",
                   replace: str | None = None) -> str:
        """Check, fill, save and push a scene. Returns what JARVIS is told."""
        try:
            scene = S.Scene.model_validate({"title": title, "layout": layout, "blocks": blocks})
        except ValidationError as exc:
            return f"Not shown - fix and try again: {S.problems(exc)}"
        try:
            resolved, notes = await self._resolve(scene)
        except SceneRejected as exc:
            return f"Not shown - fix and try again: {exc}"
        existing = await self.repo.get(replace) if replace else None
        scene_id = existing["id"] if existing else new_ulid()
        saved = await self.repo.save(scene_id, scene.title,
                                     scene.model_dump(mode="json", exclude_none=True), resolved)
        await self._push(CORE_HUD_SCENE, CoreHudScene(scene=self.public(saved)))
        verb = "Updated" if existing else "Shown"
        tail = "" if self.live else " (No HUD is open right now; it will be there next time.)"
        return (f"{verb} on the HUD as {scene_id} \"{scene.title}\". "
                + " ".join(notes) + tail).strip()

    async def refresh(self, scene_id: str) -> dict[str, Any] | None:
        """Draw a saved scene again with today's numbers."""
        saved = await self.repo.get(scene_id)
        if saved is None:
            return None
        scene = S.Scene.model_validate(saved["spec"])
        resolved, _ = await self._resolve(scene)
        saved = await self.repo.save(scene_id, scene.title, saved["spec"], resolved)
        await self._push(CORE_HUD_SCENE, CoreHudScene(scene=self.public(saved)))
        return self.public(saved)

    async def pin(self, scene_id: str, pinned: bool) -> dict[str, Any] | None:
        await self.repo.set_pinned(scene_id, pinned)
        saved = await self.repo.get(scene_id)
        if saved is not None:
            await self._push(CORE_HUD_SCENE, CoreHudScene(scene=self.public(saved)))
        return self.public(saved) if saved else None

    async def close(self, scene_id: str) -> None:
        await self.repo.hide(scene_id)
        await self._push(CORE_HUD_REMOVED, CoreHudRemoved(scene_ids=[scene_id]))

    async def clear(self) -> int:
        ids = await self.repo.hide_unpinned()
        if ids:
            await self._push(CORE_HUD_REMOVED, CoreHudRemoved(scene_ids=ids))
        return len(ids)

    async def recent(self) -> list[dict[str, Any]]:
        return [self.public(s) for s in await self.repo.recent()]

    @staticmethod
    def public(saved: dict[str, Any]) -> dict[str, Any]:
        """A saved scene as a display draws it."""
        return {"id": saved["id"], "title": saved["title"], "pinned": saved["pinned"],
                "updated_ts": saved["updated_ts"],
                "refreshable": any("data" in b for b in saved["spec"].get("blocks", [])),
                **saved["resolved"]}

    # -- filling a scene ----------------------------------------------------------

    async def _resolve(self, scene: S.Scene) -> tuple[dict[str, Any], list[str]]:
        blocks, notes, errors = [], [], []
        for index, block in enumerate(scene.blocks):
            try:
                drawn, note = await self._block(block)
            except (ViewError, SceneRejected) as exc:
                errors.append(f"blocks.{index} ({block.type}): {exc}")
                continue
            blocks.append(drawn)
            if note:
                notes.append(note)
        if errors:
            raise SceneRejected("; ".join(errors))
        return {"layout": scene.layout, "blocks": blocks}, notes

    async def _block(self, block: Any) -> tuple[dict[str, Any], str]:
        base: dict[str, Any] = {"type": block.type}
        if block.title:
            base["title"] = block.title

        if isinstance(block, S.Note):
            return {**base, "text": block.text}, ""

        if isinstance(block, S.Stat):
            data = await self._data(block.data, "stat") if block.data else {}
            stat = {k: data.get(k) for k in ("label", "value", "unit", "target", "limit",
                                             "change")}
            for key in ("label", "value", "unit", "target", "change"):
                mine = getattr(block, key)
                if mine is not None:
                    stat[key] = mine
            stat["limit"] = bool(block.limit or stat.get("limit"))
            out = {**base, **{k: v for k, v in stat.items() if v is not None}}
            return out, _stat_note(out)

        if isinstance(block, S.Chart):
            if block.data:
                data = await self._data(block.data, "series")
                chart = {"labels": data["labels"], "series": data["series"],
                         "goal": data.get("goal"), "goal_label": data.get("goal_label"),
                         "y_label": data.get("y_label"), "unit": data.get("unit")}
            else:
                chart = {"labels": block.labels,
                         "series": [s.model_dump(exclude_defaults=True) for s in block.series]}
            for key in ("goal", "goal_label", "x_label", "y_label"):
                mine = getattr(block, key)
                if mine is not None:
                    chart[key] = mine
            out = {**base, "kind": block.kind, **{k: v for k, v in chart.items()
                                                  if v is not None}}
            return out, _chart_note(out)

        if isinstance(block, S.Table):
            if block.data:
                data = await self._data(block.data, "table")
                table = {"columns": data["columns"], "rows": data["rows"][:S.MAX_ROWS]}
            else:
                table = {"columns": block.columns, "rows": block.rows}
            out = {**base, **table}
            return out, _table_note(out)

        if isinstance(block, S.Map):
            pins, missing = [], []
            for pin in block.pins:
                if pin.lat is not None and pin.lon is not None:
                    pins.append({"lat": pin.lat, "lon": pin.lon,
                                 "label": pin.label or pin.place or "", "note": pin.note})
                    continue
                assert pin.place is not None
                found = await self._places.find(pin.place) if self._places else None
                if found is None:
                    missing.append(pin.place)
                    continue
                lat, lon, label = found
                pins.append({"lat": lat, "lon": lon, "label": pin.label or label,
                             "note": pin.note})
            if not pins:
                raise SceneRejected("none of the places could be found: "
                                    + ", ".join(missing) + " - try fuller names with the city")
            note = f"Map: {len(pins)} pin(s)."
            if missing:
                note += " Not found: " + ", ".join(missing) + "."
            return {**base, "pins": [{k: v for k, v in p.items() if v is not None}
                                     for p in pins], "path": block.path}, note

        if isinstance(block, S.Diagram):
            return {**base, "mermaid": block.mermaid}, ""

        if isinstance(block, S.Image):
            images = []
            for picture in block.images:
                if picture.artifact is not None and self._artifacts is not None:
                    if await self._artifacts.get(picture.artifact) is None:
                        raise SceneRejected(f"no artifact {picture.artifact}")
                images.append(picture.model_dump(exclude_none=True))
            return {**base, "images": images}, ""

        raise SceneRejected(f"unknown block {block.type}")   # pragma: no cover

    async def _data(self, ref: S.DataRef, shape: str) -> dict[str, Any]:
        return await resolve(self.sources, {"view": ref.view, **ref.params()}, shape)


def _num(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, (int, float)):
        return f"{value:,.1f}".rstrip("0").rstrip(".") if isinstance(value, float) \
            else f"{value:,}"
    return str(value)


def _amount(value: Any, unit: str | None) -> str:
    if unit == "₹":
        return f"₹{_num(value)}"
    return f"{_num(value)} {unit}" if unit else _num(value)


def _stat_note(stat: dict[str, Any]) -> str:
    unit = stat.get("unit")
    text = f"{stat.get('label') or 'Stat'}: {_amount(stat.get('value'), unit)}"
    if stat.get("target"):
        text += f" of {_amount(stat['target'], unit)}" + (" limit" if stat.get("limit") else "")
    if stat.get("change"):
        text += f" ({stat['change']})"
    return text + "."


def _chart_note(chart: dict[str, Any]) -> str:
    labels = chart.get("labels") or []
    parts = []
    for series in chart.get("series", []):
        values = [v for v in series.get("values", []) if v is not None]
        if not values:
            parts.append(f"{series['name']}: no data")
            continue
        top = max(range(len(series["values"])),
                  key=lambda i: -1e18 if series["values"][i] is None else series["values"][i])
        where = f" on {labels[top]}" if top < len(labels) else ""
        unit = chart.get("unit")
        text = (f"{series['name']}: {len(values)} point(s), highest "
                f"{_amount(series['values'][top], unit)}{where}, latest "
                f"{_amount(values[-1], unit)}")
        if unit in ("₹", "min"):
            text += f", total {_amount(sum(values), unit)}"
        parts.append(text)
    if chart.get("goal") is not None:
        parts.append(f"{chart.get('goal_label') or 'goal'} "
                     f"{_amount(chart['goal'], chart.get('unit'))}")
    return "Chart - " + "; ".join(parts) + "."


def _table_note(table: dict[str, Any]) -> str:
    rows = table.get("rows", [])
    first = ", ".join(str(r[0]) for r in rows[:3] if r)
    return f"Table: {len(rows)} row(s)" + (f", starting {first}." if first else ".")


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40]


DELEGATE_GUIDE = """\
The HUD - your screen - is open in front of the owner right now. Use it when a
picture beats words: more than three numbers, trends, comparisons, places,
structure, things to look at. Not for single facts or chat.
- A saved scene that fits: hud_recall(name) - instant, today's numbers.
- Otherwise hud_request(brief): say what to show, for which period, and what
  matters; a designer draws it from his records in a few seconds.
  replace=<scene id> to change a scene already shown.
Then reply with ONE short line ("Putting it on the HUD, sir."); never read a
visual out. hud_clear removes scenes."""


HUD_LANGUAGE = """\
hud_show(title, blocks, layout="stack"|"grid", replace=null). Each block is an
object with "type" and an optional "title":
- note {text}: a few lines; **bold**, *italic*, "- " lists
- stat {label, value, unit, target, limit: true if a ceiling, change} or {label, data}
- chart {kind: line|bar|scatter, labels, series: [{name, values}], goal, goal_label,
  y_label} or {kind, data}; scatter series use points: [[x, y], ...]
- table {columns, rows} or {data}
- map {pins: [{place: "Nehru Bazaar, Jaipur"} or {lat, lon}, with label, note],
  path: true to join them as a route}
- diagram {mermaid: "flowchart LR\\n  A[Mic] --> B[Pi]"}
- image {images: [{artifact: "<id>"} or {url: "https://..."}, with caption]}
"data": {"view": "<name>", ...params} fills a block from his records - always
prefer it to typing numbers you were told. hud_clear removes scenes."""


HUD_GUIDE_HEAD = """\
The HUD - your screen - is open in front of the owner right now. Use it when a
picture beats words: more than three numbers, trends, comparisons, places,
structure, things to look at. Not for single facts or chat. After hud_show,
reply with ONE short line ("It's on the HUD, sir - spending's up 18%."); never
read the visual out. To change something already shown, pass replace=<its id>.

"""

HUD_GUIDE = HUD_GUIDE_HEAD + HUD_LANGUAGE

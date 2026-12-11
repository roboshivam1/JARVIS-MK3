# =============================================================================
# src/jarvis/core/hud/spec.py - the HUD's visual language
# =============================================================================
#
# JARVIS never writes HTML or plotting code for the HUD. He describes a
# SCENE - a title and a few typed blocks - and the HUD page draws it.
# A scene is a hundred or two tokens where a web page would be thousands,
# and because only these block types exist, nothing he (or a web page he
# read) writes can ever run as code on the owner's screen.
#
# Blocks:
#   note     a few lines of text (**bold**, *italic*, "- " lists)
#   stat     one headline number, optionally against a target or limit
#   chart    line, bar or scatter; series inline or from a data view
#   table    columns and rows, inline or from a data view
#   map      pins by place name or coordinates, optionally joined in order
#   diagram  a Mermaid flowchart or sequence, as text
#   image    files JARVIS has (artifact ids) or picture links from the web
#
# Numbers can come INLINE (small things he already knows) or BY REFERENCE:
# `"data": {"view": "money.by_day", "period": "month"}` and the server
# fills them in from the owner's records. The model never sees or retypes
# them - cheaper, exact, and the money and health walls stay up.
# =============================================================================

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_BLOCKS = 8
MAX_POINTS = 400
MAX_ROWS = 50
MAX_PINS = 30
MAX_IMAGES = 8


class _Block(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(None, max_length=80, description="Optional heading.")


class DataRef(BaseModel):
    """A named view of the owner's records, plus its parameters."""

    model_config = ConfigDict(extra="allow")

    view: str = Field(description="A view name from the list in your instructions.")

    def params(self) -> dict[str, Any]:
        return dict(self.model_extra or {})


class Note(_Block):
    type: Literal["note"]
    text: str = Field(max_length=1500)


class Stat(_Block):
    type: Literal["stat"]
    label: str | None = Field(None, max_length=60)
    value: float | str | None = None
    unit: str | None = Field(None, max_length=12)
    target: float | None = Field(None, description="Shown as 'value of target' with a meter.")
    limit: bool = Field(False, description="True if target is a ceiling, not a goal.")
    change: str | None = Field(None, max_length=24, description="e.g. '+18% vs last month'.")
    data: DataRef | None = None

    @model_validator(mode="after")
    def _filled(self) -> "Stat":
        if self.data is None and self.value is None:
            raise ValueError("a stat needs a value or data")
        return self


class Series(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=40)
    values: list[float | None] = Field(default_factory=list, max_length=MAX_POINTS)
    points: list[tuple[float, float]] = Field(
        default_factory=list, max_length=MAX_POINTS,
        description="Scatter only: [x, y] pairs.")


class Chart(_Block):
    type: Literal["chart"]
    kind: Literal["line", "bar", "scatter"] = "line"
    labels: list[str] = Field(default_factory=list, max_length=MAX_POINTS,
                              description="X-axis labels, one per value.")
    series: list[Series] = Field(default_factory=list, max_length=6)
    goal: float | None = Field(None, description="A dashed target line.")
    goal_label: str | None = Field(None, max_length=30)
    x_label: str | None = Field(None, max_length=30)
    y_label: str | None = Field(None, max_length=30)
    data: DataRef | None = None

    @model_validator(mode="after")
    def _filled(self) -> "Chart":
        if self.data is None:
            if not self.series:
                raise ValueError("a chart needs series or data")
            for s in self.series:
                if self.kind != "scatter" and self.labels and len(s.values) != len(self.labels):
                    raise ValueError(f"series '{s.name}' has {len(s.values)} values "
                                     f"for {len(self.labels)} labels")
        return self


Cell = str | float | int | bool | None


class Table(_Block):
    type: Literal["table"]
    columns: list[str] = Field(default_factory=list, max_length=8)
    rows: list[list[Cell]] = Field(default_factory=list, max_length=MAX_ROWS)
    data: DataRef | None = None

    @model_validator(mode="after")
    def _filled(self) -> "Table":
        if self.data is None:
            if not self.columns:
                raise ValueError("a table needs columns and rows, or data")
            for row in self.rows:
                if len(row) != len(self.columns):
                    raise ValueError(f"a row has {len(row)} cells for "
                                     f"{len(self.columns)} columns")
        return self


class Pin(BaseModel):
    model_config = ConfigDict(extra="forbid")

    place: str | None = Field(None, max_length=120,
                              description="A findable place name, with the city.")
    lat: float | None = Field(None, ge=-90, le=90)
    lon: float | None = Field(None, ge=-180, le=180)
    label: str | None = Field(None, max_length=60)
    note: str | None = Field(None, max_length=200)

    @model_validator(mode="after")
    def _located(self) -> "Pin":
        if self.place is None and (self.lat is None or self.lon is None):
            raise ValueError("a pin needs a place name or lat and lon")
        return self


class Map(_Block):
    type: Literal["map"]
    pins: list[Pin] = Field(min_length=1, max_length=MAX_PINS)
    path: bool = Field(False, description="Join the pins in order, like a route.")


_MERMAID_START = re.compile(
    r"^\s*(flowchart|graph|sequenceDiagram|classDiagram|stateDiagram(-v2)?|erDiagram|"
    r"gantt|pie|mindmap|timeline|journey)\b")


class Diagram(_Block):
    type: Literal["diagram"]
    mermaid: str = Field(max_length=4000, description="Mermaid source, e.g. 'flowchart LR ...'.")

    @field_validator("mermaid")
    @classmethod
    def _plain(cls, text: str) -> str:
        if not _MERMAID_START.match(text):
            raise ValueError("diagram must start with a Mermaid type such as 'flowchart LR'")
        lowered = text.lower()
        # Mermaid's own escape hatches: config overrides and click handlers.
        if "%%{" in text or re.search(r"^\s*click\s", lowered, re.M) or "<script" in lowered:
            raise ValueError("diagram may not contain init directives, click or script")
        return text


class Picture(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact: str | None = Field(None, max_length=40, description="An artifact id you have.")
    url: str | None = Field(None, max_length=1000, description="An http(s) link to an image.")
    caption: str | None = Field(None, max_length=120)

    @model_validator(mode="after")
    def _one(self) -> "Picture":
        if (self.artifact is None) == (self.url is None):
            raise ValueError("a picture needs exactly one of artifact or url")
        if self.url is not None and not re.match(r"^https?://", self.url):
            raise ValueError("picture url must be http or https")
        return self


class Image(_Block):
    type: Literal["image"]
    images: list[Picture] = Field(min_length=1, max_length=MAX_IMAGES)


Block = Annotated[Note | Stat | Chart | Table | Map | Diagram | Image,
                  Field(discriminator="type")]


class Scene(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=80)
    layout: Literal["stack", "grid"] = Field(
        "stack", description="stack: one column. grid: two columns on wide screens.")
    blocks: list[Block] = Field(min_length=1, max_length=MAX_BLOCKS)


def problems(error: Exception) -> str:
    """A validation error as short lines the model can act on."""
    errors = getattr(error, "errors", None)
    if not callable(errors):
        return str(error)
    lines = []
    for e in errors()[:6]:
        where = ".".join(str(p) for p in e.get("loc", ()))
        lines.append(f"{where}: {e.get('msg', '')}".strip(": "))
    return "; ".join(lines)

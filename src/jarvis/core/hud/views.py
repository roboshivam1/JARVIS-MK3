# =============================================================================
# src/jarvis/core/hud/views.py - the owner's records, as data for the HUD
# =============================================================================
#
# A view is a named, parameterised summary of one part of the owner's
# records: "money.by_day", "health.nutrient", "life.wake"... A HUD block
# names a view instead of carrying numbers, and the server fills it in
# here. The model never sees the rows - only a one-line summary of what
# was drawn, so he can talk about it.
#
# Views return SUMMARIES ONLY - totals, counts, per-day points - never
# raw transactions or meal rows. Each returns one or more shapes:
#
#   series  {"labels": [...], "series": [{"name", "values"}], "goal",
#            "goal_label", "unit", "y_label"}
#   table   {"columns": [...], "rows": [[...]]}
#   stat    {"label", "value", "unit", "target", "limit", "change"}
#
# A chart takes a series; a table takes a table, or a series turned into
# rows; a stat takes a stat.
# =============================================================================

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from jarvis.core.db.repos.projects import ProjectsRepo
    from jarvis.core.health.service import HealthService
    from jarvis.core.life.service import LifeService
    from jarvis.core.money.service import MoneyService


class ViewError(ValueError):
    """A view that cannot be drawn; the message is for the model."""


@dataclass
class Sources:
    tz: ZoneInfo
    money: "MoneyService | None" = None
    health: "HealthService | None" = None
    life: "LifeService | None" = None
    projects: "ProjectsRepo | None" = None

    def today(self) -> date:
        return datetime.now(self.tz).date()


Fetch = Callable[[Sources, dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass
class View:
    name: str
    shapes: tuple[str, ...]
    params: dict[str, Any]                 # name -> default
    describe: str
    fetch: Fetch
    needs: str
    choices: dict[str, tuple[str, ...]] = field(default_factory=dict)


VIEWS: dict[str, View] = {}


def view(name: str, shapes: tuple[str, ...], params: dict[str, Any], describe: str,
         needs: str, choices: dict[str, tuple[str, ...]] | None = None
         ) -> Callable[[Fetch], Fetch]:
    def register(fetch: Fetch) -> Fetch:
        VIEWS[name] = View(name, shapes, params, describe, fetch, needs, choices or {})
        return fetch
    return register


def _short(day: str) -> str:
    return date.fromisoformat(day).strftime("%d %b").lstrip("0")


def _days(end: date, count: int) -> list[date]:
    return [end - timedelta(days=count - 1 - i) for i in range(count)]


def _int(params: dict[str, Any], key: str, low: int, high: int) -> int:
    try:
        value = int(params[key])
    except (TypeError, ValueError):
        raise ViewError(f"{key} must be a whole number") from None
    if not low <= value <= high:
        raise ViewError(f"{key} must be between {low} and {high}")
    return value


# -- money (PLUTUS) -------------------------------------------------------------

async def _money_summary(src: Sources, period: str) -> tuple[dict[str, Any], str]:
    assert src.money is not None
    try:
        start, end, label = src.money.period(period)
    except Exception as exc:
        raise ViewError(str(exc)) from None
    summary = await src.money.summary(start, end)
    return summary, label


@view("money.by_day", ("series", "table"), {"period": "month"},
      "spending per day (₹)", "money")
async def _money_by_day(src: Sources, p: dict[str, Any]) -> dict[str, Any]:
    s, label = await _money_summary(src, p["period"])
    first, last = date.fromisoformat(s["start"]), date.fromisoformat(s["end"])
    span = (last - first).days + 1
    if span > 92:
        raise ViewError("by_day covers at most 92 days; use a shorter period")
    days = _days(last, span)
    return {"labels": [_short(d.isoformat()) for d in days],
            "series": [{"name": "Spent", "values": [
                round(s["by_day"].get(d.isoformat(), 0) / 100) for d in days]}],
            "unit": "₹", "y_label": "₹", "period": label}


@view("money.by_category", ("series", "table"), {"period": "month"},
      "spending by category (₹)", "money")
async def _money_by_category(src: Sources, p: dict[str, Any]) -> dict[str, Any]:
    s, label = await _money_summary(src, p["period"])
    items = list(s["by_category"].items())
    return {"labels": [k for k, _ in items],
            "series": [{"name": "Spent", "values": [round(v / 100) for _, v in items]}],
            "unit": "₹", "y_label": "₹", "period": label}


@view("money.top_payees", ("table", "series"), {"period": "month", "n": 8},
      "where the money went, biggest first", "money")
async def _money_top_payees(src: Sources, p: dict[str, Any]) -> dict[str, Any]:
    s, label = await _money_summary(src, p["period"])
    n = _int(p, "n", 1, 8)
    top = s["top_payees"][:n]
    return {"labels": [k for k, _ in top],
            "series": [{"name": "Spent", "values": [round(v / 100) for _, v in top]}],
            "columns": ["Payee", "₹"],
            "rows": [[k, round(v / 100)] for k, v in top],
            "unit": "₹", "period": label}


@view("money.total", ("stat",), {"period": "month"},
      "total spent, with change against the period before", "money")
async def _money_total(src: Sources, p: dict[str, Any]) -> dict[str, Any]:
    s, label = await _money_summary(src, p["period"])
    first, last = date.fromisoformat(s["start"]), date.fromisoformat(s["end"])
    span = (last - first).days + 1
    assert src.money is not None
    before = await src.money.summary((first - timedelta(days=span)).isoformat(),
                                     (first - timedelta(days=1)).isoformat())
    change = None
    if before["total_paise"]:
        pct = (s["total_paise"] - before["total_paise"]) / before["total_paise"] * 100
        change = f"{pct:+.0f}% vs the {span} days before"
    return {"label": f"Spent, {label}", "value": round(s["total_paise"] / 100),
            "unit": "₹", "change": change}


# -- health (HYGIEIA) -----------------------------------------------------------

_NUTRIENTS = ("protein_g", "kcal", "fibre_g", "sodium_mg", "sugar_g", "carbs_g", "fat_g")
_LIMITS = {"sodium_mg", "sugar_g"}
_UNITS = {"protein_g": "g", "kcal": "kcal", "fibre_g": "g", "sodium_mg": "mg",
          "sugar_g": "g", "carbs_g": "g", "fat_g": "g"}
_NAMES = {"protein_g": "Protein", "kcal": "Calories", "fibre_g": "Fibre",
          "sodium_mg": "Sodium", "sugar_g": "Added sugar", "carbs_g": "Carbs", "fat_g": "Fat"}


async def _target(src: Sources, nutrient: str) -> float | None:
    assert src.health is not None
    value = (await src.health.targets()).as_dict().get(nutrient)
    return float(value) if value else None


@view("health.nutrient", ("series", "table"), {"nutrient": "protein_g", "days": 14},
      "one nutrient per day against its target or limit", "health",
      {"nutrient": _NUTRIENTS})
async def _health_nutrient(src: Sources, p: dict[str, Any]) -> dict[str, Any]:
    assert src.health is not None
    nutrient, days = p["nutrient"], _int(p, "days", 3, 60)
    values: list[float | None] = []
    dates = _days(src.health.today(), days)
    for d in dates:
        totals = await src.health.day_totals(d.isoformat())
        values.append(totals["totals"][nutrient] if totals["logged"] else None)
    goal = await _target(src, nutrient)
    return {"labels": [_short(d.isoformat()) for d in dates],
            "series": [{"name": _NAMES[nutrient], "values": values}],
            "goal": goal, "goal_label": ("limit" if nutrient in _LIMITS else "target"),
            "unit": _UNITS[nutrient], "y_label": _UNITS[nutrient]}


@view("health.today", ("stat",), {"nutrient": "protein_g"},
      "today's total of one nutrient against its target or limit", "health",
      {"nutrient": _NUTRIENTS})
async def _health_today(src: Sources, p: dict[str, Any]) -> dict[str, Any]:
    assert src.health is not None
    nutrient = p["nutrient"]
    totals = await src.health.day_totals(src.health.today().isoformat())
    return {"label": f"{_NAMES[nutrient]} today", "value": totals["totals"][nutrient],
            "unit": _UNITS[nutrient], "target": await _target(src, nutrient),
            "limit": nutrient in _LIMITS}


@view("health.sleep", ("series", "table"), {"nights": 14},
      "hours slept per night, with a 7-hour line", "health")
async def _health_sleep(src: Sources, p: dict[str, Any]) -> dict[str, Any]:
    assert src.health is not None
    nights = _int(p, "nights", 3, 60)
    end = src.health.today() - timedelta(days=1)
    rows = await src.health.sleep(end - timedelta(days=nights - 1), end)
    return {"labels": [_short(r["night_of"]) for r in rows],
            "series": [{"name": "Sleep", "values": [
                round(r["minutes"] / 60, 1) if r["minutes"] else None for r in rows]}],
            "goal": 7.0, "goal_label": "goal", "unit": "h", "y_label": "hours"}


@view("health.menu", ("table",), {"date": "today"},
      "the mess menu for a day; known high-protein dishes starred", "health")
async def _health_menu(src: Sources, p: dict[str, Any]) -> dict[str, Any]:
    assert src.health is not None
    from jarvis.core.db.repos.health import food_key
    from jarvis.core.health.service import SLOTS, menu_names
    day = src.health.today() if p["date"] == "today" else _date(p["date"])
    rows = []
    for slot in SLOTS:
        names = menu_names(await src.health.repo.menu(day.weekday(), slot))
        marked = []
        for name in names:
            food = await src.health.repo.food(food_key(name))
            rich = food is not None and food["protein_g"] >= 8 and not food["junk"]
            marked.append(("★ " if rich else "") + name)
        rows.append([slot.capitalize(), ", ".join(marked) or "-"])
    return {"columns": [day.strftime("%A"), "Menu"], "rows": rows}


def _date(value: Any) -> date:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise ViewError("date must be 'today' or YYYY-MM-DD") from None


# -- life log -------------------------------------------------------------------

def _clock(value: str | None) -> float | None:
    if not value:
        return None
    hour, minute = value.split(":")[:2]
    return round(int(hour) + int(minute) / 60, 2)


@view("life.wake", ("series", "table"), {"days": 14},
      "wake-up time per day (hours, 7.5 = 7:30), with his wake-by time", "life")
async def _life_wake(src: Sources, p: dict[str, Any]) -> dict[str, Any]:
    assert src.life is not None
    stats = await src.life.stats(_int(p, "days", 3, 60))
    return {"labels": [_short(d["date"]) for d in stats["days"]],
            "series": [{"name": "Woke", "values": [_clock(d["wake"]) for d in stats["days"]]}],
            "goal": _clock(stats["wake_by"]), "goal_label": "wake by",
            "unit": "h", "y_label": "time of day"}


@view("life.time", ("series", "table"), {"kind": "study", "days": 14},
      "minutes per day spent on gym, study, project or learning", "life",
      {"kind": ("gym", "study", "project", "learning")})
async def _life_time(src: Sources, p: dict[str, Any]) -> dict[str, Any]:
    assert src.life is not None
    stats = await src.life.stats(_int(p, "days", 3, 60))
    return {"labels": [_short(d["date"]) for d in stats["days"]],
            "series": [{"name": p["kind"].capitalize(),
                        "values": [d["minutes"][p["kind"]] for d in stats["days"]]}],
            "unit": "min", "y_label": "minutes"}


@view("life.gym", ("series", "table"), {"weeks": 6},
      "gym days per week (Mon-Sun), against six a week", "life")
async def _life_gym(src: Sources, p: dict[str, Any]) -> dict[str, Any]:
    assert src.life is not None
    weeks = _int(p, "weeks", 2, 12)
    today = src.today()
    monday = today - timedelta(days=today.weekday())
    first = monday - timedelta(weeks=weeks - 1)
    stats = await src.life.stats((today - first).days + 1)
    counts = [0] * weeks
    for d in stats["days"]:
        index = (date.fromisoformat(d["date"]) - first).days // 7
        if 0 <= index < weeks and d["gym_done"]:
            counts[index] += 1
    return {"labels": ["wk of " + _short((first + timedelta(weeks=i)).isoformat())
                       for i in range(weeks)],
            "series": [{"name": "Gym days", "values": counts}],
            "goal": 6.0, "goal_label": "plan", "unit": "days", "y_label": "days"}


@view("life.todos", ("table",), {"date": "today"},
      "the day's checklist and targets with their status", "life")
async def _life_todos(src: Sources, p: dict[str, Any]) -> dict[str, Any]:
    assert src.life is not None
    day = src.today() if p["date"] == "today" else _date(p["date"])
    if p["date"] == "today":
        await src.life.prepare()           # makes today's checklist if it is not there yet
    detail = await src.life.day_detail(day.isoformat())
    rows = [[item["text"], item["status"]] for item in detail.get("checklist", [])][:50]
    return {"columns": ["To do", "Status"], "rows": rows}


# -- projects -------------------------------------------------------------------

@view("projects.board", ("table",), {"status": "all"},
      "projects with status, open tasks and days since last activity", "projects",
      {"status": ("all", "active", "idea", "paused", "done")})
async def _projects_board(src: Sources, p: dict[str, Any]) -> dict[str, Any]:
    assert src.projects is not None
    today = src.today()
    rows = []
    for r in await src.projects.directory():
        if p["status"] != "all" and r["status"] != p["status"]:
            continue
        last = r["last_activity_ts"]
        idle = (today - date.fromisoformat(last[:10])).days if last else None
        rows.append([r["name"], r["status"], r["open_tasks"], idle])
    return {"columns": ["Project", "Status", "Open tasks", "Idle days"], "rows": rows[:50]}


# -- resolving ------------------------------------------------------------------

def available(src: Sources) -> list[View]:
    have = {"money": src.money, "health": src.health, "life": src.life,
            "projects": src.projects}
    return [v for v in VIEWS.values() if have.get(v.needs) is not None]


def catalogue(src: Sources) -> str:
    """The views, one line each, for JARVIS's instructions."""
    lines = []
    for v in available(src):
        params = ", ".join(
            f"{k}={'|'.join(v.choices[k]) if k in v.choices else repr(d)}"
            for k, d in v.params.items())
        lines.append(f"- {v.name}({params}) -> {'/'.join(v.shapes)}: {v.describe}")
    return "\n".join(lines)


async def resolve(src: Sources, ref: dict[str, Any], shape: str) -> dict[str, Any]:
    """Fill a block's data reference. Raises ViewError with a reason."""
    name = str(ref.get("view", ""))
    v = VIEWS.get(name)
    if v is None or v not in available(src):
        raise ViewError(f"unknown view '{name}'")
    if shape not in v.shapes:
        raise ViewError(f"{name} cannot fill a {shape} (it gives {'/'.join(v.shapes)})")
    params = dict(v.params)
    for key, value in ref.items():
        if key == "view":
            continue
        if key not in v.params:
            raise ViewError(f"{name} has no parameter '{key}'")
        if key in v.choices and value not in v.choices[key]:
            raise ViewError(f"{key} must be one of {', '.join(v.choices[key])}")
        params[key] = value
    data = await v.fetch(src, params)
    if shape == "table" and "rows" not in data:
        data = {**data, "columns": ["", data["series"][0]["name"]],
                "rows": [[label, value] for label, value
                         in zip(data["labels"], data["series"][0]["values"])]}
    return data

"""MCP server for DTEK power outage schedules.

dtek-*.com.ua rejects non-browser clients, so data comes from Yasno's public API
(Kyiv, Dnipro) and the outage-data-ua GitHub mirror of DTEK (Kyiv oblast, Odesa).
"""

import json
import os
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import httpx
from mcp.server.fastmcp import FastMCP

KYIV_TZ = ZoneInfo("Europe/Kyiv")
YASNO = "https://app.yasno.ua/api/blackout-service/public/shutdowns"
MIRROR = "https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/data"

Region = Literal["kyiv", "dnipro", "dnipro-cek", "kyiv-region", "odesa"]
YASNO_IDS = {"kyiv": (25, 902), "dnipro": (3, 301), "dnipro-cek": (3, 303)}

# Mirror hour codes -> (first half-hour, second half-hour)
HALVES = {
    "yes": (None, None),
    "no": ("definite", "definite"),
    "first": ("definite", None),
    "second": (None, "definite"),
    "maybe": ("possible", "possible"),
    "mfirst": ("possible", None),
    "msecond": (None, "possible"),
}

CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
PLACES_FILE = CONFIG_HOME / "dtek-mcp" / "places.json"

INSTRUCTIONS = """\
Power outage schedules for Kyiv, Kyiv oblast, Dnipro and Odesa. Which tool to use:
- The user's own power, or a saved place or group: get_saved_outages (no list_places first)
- Region and outage group known: get_outages
- Address in kyiv, dnipro or dnipro-cek: find_group, then get_outages
- Address in kyiv-region or odesa: ask the user for their group, then get_outages
"""

mcp = FastMCP("dtek", instructions=INSTRUCTIONS)


def load_places() -> dict[str, dict]:
    return json.loads(PLACES_FILE.read_text()) if PLACES_FILE.exists() else {}


def select_places(places: dict[str, dict], name: str) -> dict[str, dict]:
    """Pick the place called `name`, plus every place in the group `name`/..."""
    key = name.strip().casefold()
    selected = {k: v for k, v in places.items() if k == key or k.startswith(f"{key}/")}
    if not selected:
        raise ValueError(f"No saved place or group {name!r}. Saved: {', '.join(places)}")
    return selected


def store_places(places: dict[str, dict]) -> None:
    PLACES_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = PLACES_FILE.with_suffix(".tmp")
    temp.touch(mode=0o600)
    temp.write_text(json.dumps(places, ensure_ascii=False, indent=2) + "\n")
    temp.replace(PLACES_FILE)


async def fetch(url: str, **params: Any) -> Any:
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.get(url, params=params or None)
        response.raise_for_status()
        return response.json()


def merge(slots: list[tuple[datetime, datetime, str]]) -> list[tuple[datetime, datetime, str]]:
    merged: list[tuple[datetime, datetime, str]] = []
    for start, end, kind in sorted(slots):
        if merged and merged[-1][1] == start and merged[-1][2] == kind:
            merged[-1] = (merged[-1][0], end, kind)
        else:
            merged.append((start, end, kind))
    return merged


def parse_yasno(group_data: dict) -> dict[date, dict]:
    days = {}
    for key in ("today", "tomorrow"):
        raw = group_data.get(key)
        if not raw:
            continue
        day = datetime.fromisoformat(raw["date"]).date()
        midnight = datetime.combine(day, time())
        slots = [
            (
                midnight + timedelta(minutes=s["start"]),
                midnight + timedelta(minutes=s["end"]),
                s["type"].lower(),
            )
            for s in raw["slots"]
            if s["type"] != "NotPlanned"
        ]
        days[day] = {"status": raw["status"], "slots": merge(slots)}
    return days


def parse_mirror(fact: dict, group: str) -> dict[date, dict]:
    days = {}
    for timestamp, groups in fact["data"].items():
        hours = groups.get(f"GPV{group}")
        if hours is None:
            continue
        day = datetime.fromtimestamp(int(timestamp), KYIV_TZ).date()
        midnight = datetime.combine(day, time())
        slots = []
        for hour, code in hours.items():
            for half, kind in enumerate(HALVES[code]):
                if kind:
                    start = midnight + timedelta(hours=int(hour) - 1, minutes=30 * half)
                    slots.append((start, start + timedelta(minutes=30), kind))
        days[day] = {"status": "ScheduleApplies", "slots": merge(slots)}
    return days


def current_state(days: dict[date, dict], now: datetime) -> dict:
    """Scheduled power state at `now` (naive Kyiv time)."""
    today = days.get(now.date())
    if today is None or today["status"] != "ScheduleApplies":
        reason = today["status"] if today else "no schedule for today"
        return {"power": "unknown", "reason": reason}

    applied = [d for d in days.values() if d["status"] == "ScheduleApplies"]
    slots = merge([s for d in applied for s in d["slots"]])
    power, change = "on", None
    for start, end, kind in slots:
        if start <= now < end:
            power, change = ("off" if kind == "definite" else f"{kind} outage"), end
            break
        if start > now:
            change = start
            break

    # An outage touching the end of published data may continue past it.
    horizon = datetime.combine(now.date() + timedelta(days=1), time())
    if days.get(horizon.date(), {}).get("status") == "ScheduleApplies":
        horizon += timedelta(days=1)
    if change is None or change >= horizon:
        return {"power": power, "next_change": None, "known_until": f"{horizon:%Y-%m-%d %H:%M}"}
    return {"power": power, "next_change": f"{change:%Y-%m-%d %H:%M}"}


def render(days: dict[date, dict]) -> list[dict]:
    def clock(moment: datetime, day: date) -> str:
        return f"{moment:%H:%M}" if moment.date() == day else "24:00"

    return [
        {
            "date": day.isoformat(),
            "status": info["status"],
            "outages": [
                {"from": clock(start, day), "to": clock(end, day), "type": kind}
                for start, end, kind in info["slots"]
            ],
        }
        for day, info in sorted(days.items())
    ]


@mcp.tool()
async def get_outages(region: Region, group: str) -> dict:
    """Get the DTEK outage schedule (today, and tomorrow once published) and the scheduled state now.

    Regions: kyiv (city), kyiv-region (oblast), odesa, dnipro (DTEK), dnipro-cek (CEK grid).
    `group` is the outage queue, e.g. "1.1". For kyiv/dnipro, find_group resolves it from an address.
    Times are Kyiv local. This is the plan, not live grid telemetry: status "EmergencyShutdowns"
    means the schedule does not apply. Status "WaitingForSchedule" means not published yet,
    not that there are no outages. For the user's own places, use get_saved_outages instead.
    """
    group = group.strip()
    extra = {}
    if region in YASNO_IDS:
        region_id, dso_id = YASNO_IDS[region]
        data = await fetch(f"{YASNO}/regions/{region_id}/dsos/{dso_id}/planned-outages")
        available = list(data)
        days = parse_yasno(data[group]) if group in data else {}
        updated = data.get(group, {}).get("updatedOn")
        source = "yasno"
    else:
        data = await fetch(f"{MIRROR}/{region}.json")
        available = [name.removeprefix("GPV") for name in data["preset"]["sch_names"]]
        days = parse_mirror(data["fact"], group)
        updated = data["lastUpdated"]
        source = "outage-data-ua"
        extra = {
            "dtek_notice": (data.get("attention") or {}).get("text"),
            "caveat": "This source does not report emergency shutdowns.",
        }
    if group not in available:
        raise ValueError(f"Unknown group {group!r} in {region}. Available: {', '.join(available)}")

    now = datetime.now(KYIV_TZ).replace(tzinfo=None)
    return {
        "region": region,
        "group": group,
        "checked_at": f"{now:%Y-%m-%d %H:%M}",
        "now": current_state(days, now),
        "days": render(days),
        "source": source,
        "source_updated": updated,
        **extra,
    }


def pick(items: list[dict], query: str, what: str) -> dict:
    """Pick the item matching `query`, ignoring a type prefix such as "вул."."""
    wanted = query.strip().casefold()
    exact = [
        i
        for i in items
        if wanted in (i["value"].casefold(), i["value"].casefold().partition(" ")[2])
    ]
    candidates = exact or items
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise ValueError(f"No {what} matches {query!r}. Use the Ukrainian spelling.")
    names = ", ".join(i["value"] for i in candidates[:20])
    raise ValueError(f"Several {what} options match {query!r}, be more specific: {names}")


@mcp.tool()
async def find_group(
    region: Literal["kyiv", "dnipro", "dnipro-cek"],
    street: str,
    house: str,
    city: str | None = None,
) -> dict:
    """Resolve an address to its outage group. Names must be in Ukrainian, e.g. "Хрещатик", "36".

    `city` is required for dnipro and dnipro-cek. The address is sent to Yasno's API.
    kyiv-region and odesa have no address lookup: ask the user for their group.
    """
    region_id, dso_id = YASNO_IDS[region]
    base = {"regionId": region_id, "dsoId": dso_id}
    address = []
    if region != "kyiv":
        if not city:
            raise ValueError(f"city is required for {region}")
        cities = await fetch(f"{YASNO}/addresses/v2/cities", **base, query=city)
        found = pick(cities, city, "city")
        base["cityId"] = found["id"]
        address.append(found["value"])

    streets = await fetch(f"{YASNO}/addresses/v2/streets", **base, query=street)
    found_street = pick(streets, street, "street")
    base["streetId"] = found_street["id"]
    houses = await fetch(f"{YASNO}/addresses/v2/houses", **base, query=house)
    found_house = pick(houses, house, "house")
    result = await fetch(f"{YASNO}/addresses/v2/group", **base, houseId=found_house["id"])
    address += [found_street["value"], found_house["value"]]
    return {
        "region": region,
        "address": ", ".join(address),
        "group": f"{result['group']}.{result['subgroup']}",
    }


# Claude Code defers MCP tools behind a search step unless they are marked like this.
@mcp.tool(meta={"anthropic/alwaysLoad": True})
async def get_saved_outages(name: str | None = None) -> dict[str, dict]:
    """Get outages for the user's saved places: one by name, or all of them if name is omitted.

    A group name such as "family" returns every place saved as "family/...".
    Use this for "when is my power off?". Results have the same format as get_outages.
    """
    places = load_places()
    if not places:
        raise ValueError("No saved places. Add one with save_place.")
    if name is not None:
        places = select_places(places, name)
    results = {}
    for key, place in places.items():
        try:
            outages = await get_outages(place["region"], place["group"])
        except (httpx.HTTPError, ValueError) as error:
            outages = {"error": str(error) or type(error).__name__}
        results[key] = {"address": place.get("address"), **outages}
    return results


@mcp.tool()
async def save_place(
    name: str,
    region: Region,
    group: str | None = None,
    street: str | None = None,
    house: str | None = None,
    city: str | None = None,
) -> dict:
    """Save a place under a short name such as "home", replacing any place with that name.

    Use "group/name", such as "family/mom", to look up several places together.
    Give either `group`, or `street` and `house` (kyiv, dnipro, dnipro-cek only; see find_group).
    """
    key = name.strip().casefold()
    if not key:
        raise ValueError("name must not be empty")
    if group:
        checked = await get_outages(region, group)
        place = {"region": region, "group": checked["group"]}
    elif region not in YASNO_IDS:
        raise ValueError(f"{region} has no address lookup: give the group")
    elif street and house:
        place = await find_group(region, street, house, city)
    else:
        raise ValueError("Give either group, or street and house")
    places = load_places()
    places[key] = place
    store_places(places)
    return {key: place}


@mcp.tool()
def list_places() -> dict[str, dict]:
    """List the user's saved places with their regions and groups."""
    return load_places()


@mcp.tool()
def remove_place(name: str) -> str:
    """Remove a saved place by name."""
    places = load_places()
    key = name.strip().casefold()
    if key not in places:
        raise ValueError(f"No saved place {name!r}. Saved: {', '.join(places) or 'none'}")
    del places[key]
    store_places(places)
    return f"Removed {key}"


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()

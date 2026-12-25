"""MCP server for DTEK power outage schedules.

Schedules and outages at a specific house come from DTEK's own sites. Yasno's public API adds the
general status, such as emergency shutdowns, and the schedule where DTEK has none.
"""

import asyncio
import base64
import json
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import httpx
from mcp.server.fastmcp import FastMCP

KYIV_TZ = ZoneInfo("Europe/Kyiv")
YASNO = "https://app.yasno.ua/api/blackout-service/public/shutdowns"

Region = Literal["kyiv", "dnipro", "dnipro-cek", "kyiv-region", "odesa"]
YASNO_IDS = {"kyiv": (25, 902), "dnipro": (3, 301), "dnipro-cek": (3, 303)}
DTEK_SITES = {
    "kyiv": "https://www.dtek-kem.com.ua",
    "dnipro": "https://www.dtek-dnem.com.ua",
    "kyiv-region": "https://www.dtek-krem.com.ua",
    "odesa": "https://www.dtek-oem.com.ua",
}
# DTEK sends the schedule only if the client's copy has a different timestamp.
STALE = "01.01.2000 00:00"

# DTEK hour codes -> (first half-hour, second half-hour)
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
- Address: find_group, then get_outages
- Repairs or emergency outages at an address (not dnipro-cek): find_group reports them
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


@asynccontextmanager
async def dtek_session(region: str) -> AsyncIterator[Callable[..., Awaitable[dict]]]:
    """Open a DTEK session and yield `call(method, fields, **params)`.

    Only the HTML pages are behind a bot challenge. /ua/ajax needs just a Yii2 CSRF token,
    which it issues in a cookie when it rejects a request without one.
    """
    async with httpx.AsyncClient(base_url=DTEK_SITES[region], timeout=20) as client:
        client.headers["X-Requested-With"] = "XMLHttpRequest"
        await client.post("/ua/ajax", data={"method": "getHomeNum"})
        cookies = {c.name: unquote(c.value or "") for c in client.cookies.jar}
        cookie = next((v for k, v in cookies.items() if k.startswith("_csrf")), "")
        token = re.search(r'i:1;s:\d+:"([^"]+)"', cookie)
        if not token:
            raise ValueError("DTEK did not issue a CSRF token, try again later")
        # Yii2 expects mask + (mask XOR token); a zero mask leaves the token as is.
        raw = token[1].encode()
        client.headers["X-CSRF-Token"] = base64.urlsafe_b64encode(bytes(len(raw)) + raw).decode()

        async def call(method: str, fields: dict[str, str] | None = None, **params: str) -> dict:
            form = {"method": method, **params}
            for i, (name, value) in enumerate((fields or {}).items()):
                form |= {f"data[{i}][name]": name, f"data[{i}][value]": value}
            response = await client.post("/ua/ajax", data=form)
            response.raise_for_status()
            payload = response.json()
            if not payload.get("result"):
                raise ValueError(f"DTEK rejected {method}: {payload.get('text') or 'no reason'}")
            return payload

        yield call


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
        days[day] = {"status": raw["status"], "source": "yasno", "slots": merge(slots)}
    return days


def parse_dtek(fact: dict, group: str) -> dict[date, dict]:
    days = {}
    for timestamp, groups in (fact.get("data") or {}).items():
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
        days[day] = {"status": "ScheduleApplies", "source": "dtek", "slots": merge(slots)}
    return days


def dtek_time(text: str | None) -> str | None:
    """Convert DTEK's "14:36 23.12.2026" or "23.12.2026 14:36" to "2026-12-23 14:36"."""
    for layout in ("%H:%M %d.%m.%Y", "%d.%m.%Y %H:%M"):
        try:
            return f"{datetime.strptime((text or '').strip(), layout):%Y-%m-%d %H:%M}"
        except ValueError:
            continue
    return None


def parse_house(entry: dict | list[dict]) -> tuple[list[str], list[dict]]:
    """Return a house's outage groups and the outages DTEK reports for it."""
    records = entry if isinstance(entry, list) else [entry]
    groups = [g.removeprefix("GPV") for r in records for g in r.get("sub_type_reason") or []]
    outages = [
        {
            "reason": r.get("sub_type") or "not specified",
            "from": dtek_time(r.get("start_date")),
            "to": dtek_time(r.get("end_date")),
            "groups": [g.removeprefix("GPV") for g in r.get("sub_type_reason") or []],
        }
        for r in records
        if r.get("sub_type") or r.get("type")
    ]
    return list(dict.fromkeys(groups)), outages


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


def back_after(days: dict[date, dict], end: str | None) -> str | None:
    """Return when power is due after a repair ends, which may be during a scheduled outage."""
    state = current_state(days, datetime.fromisoformat(end)) if end else {}
    return state["next_change"] if state.get("power") == "off" else end


def render(days: dict[date, dict]) -> list[dict]:
    def clock(moment: datetime, day: date) -> str:
        return f"{moment:%H:%M}" if moment.date() == day else "24:00"

    return [
        {
            "date": day.isoformat(),
            "status": info["status"],
            "source": info["source"],
            "outages": [
                {"from": clock(start, day), "to": clock(end, day), "type": kind}
                for start, end, kind in info["slots"]
            ],
        }
        for day, info in sorted(days.items())
    ]


async def house_outages(
    call: Callable[..., Awaitable[dict]], place: dict, **fields: str
) -> tuple[dict, list[dict] | None]:
    """Return DTEK's response for the street, and the outages at the house.

    The outages are None if DTEK does not list the house, because they are then unknown.
    """
    address = {key: place[key] for key in ("city", "street") if key in place}
    data = await call("getHomeNum", address | fields)
    entry = (data.get("data") or {}).get(place["house"])
    return data, parse_house(entry)[1] if entry else None


async def yasno_data(region: str) -> dict[str, dict]:
    region_id, dso_id = YASNO_IDS[region]
    return await fetch(f"{YASNO}/regions/{region_id}/dsos/{dso_id}/planned-outages")


async def dtek_data(region: str, place: dict) -> tuple[dict, dict]:
    """Return DTEK's schedule response and the result fields that apply to the whole place."""
    async with dtek_session(region) as call:
        if "street" in place:
            data, outages = await house_outages(call, place, updateFact=STALE)
            return data, {"address_outages": outages}
        data = await call("checkDisconUpdate", update=STALE)
    missing = "Repairs are" if region in YASNO_IDS else "Repairs and emergency shutdowns are"
    return data, {"caveat": f"{missing} reported only for an address."}


async def attempt(request: Awaitable[Any]) -> tuple[Any, str | None]:
    """Return the result, or why it failed, so that one source can fail without the other."""
    try:
        return await request, None
    except (httpx.HTTPError, ValueError) as error:
        return None, str(error) or type(error).__name__


async def nothing() -> None:
    return None


def line_state(
    group: str, dtek: dict[date, dict], yasno: dict | None, outages: list[dict], now: datetime
) -> dict:
    """Describe one power line: its state now, Yasno's general status and the schedule."""
    general = parse_yasno(yasno) if yasno else {}
    days = general | dtek
    state = current_state(days, now)
    emergency = general.get(now.date(), {}).get("status") == "EmergencyShutdowns"
    if emergency and state["power"] != "unknown":
        state["warning"] = "Emergency shutdowns are in effect, DTEK's schedule may not be followed."
    if outages:
        last = max(outages, key=lambda o: o["to"] or "")
        state = {
            "power": "off",
            "reason": last["reason"],
            "expected_back": back_after(days, last["to"]),
        }
    line: dict[str, Any] = {"group": group, "now": state}
    if yasno:
        line["general_status"] = {
            "source": "yasno",
            "source_updated": yasno.get("updatedOn"),
            "days": {day.isoformat(): info["status"] for day, info in sorted(general.items())},
        }
    return line | {"days": render(days)}


async def look_up(region: str, group: str, place: dict | None = None) -> dict:
    place = place or {}
    groups = list(dict.fromkeys(g.strip() for g in [group, *place.get("extra_groups", [])]))
    (dtek, dtek_error), (yasno, yasno_error) = await asyncio.gather(
        attempt(dtek_data(region, place) if region in DTEK_SITES else nothing()),
        attempt(yasno_data(region) if region in YASNO_IDS else nothing()),
    )
    if dtek is None and yasno is None:
        raise ValueError(dtek_error or yasno_error)

    data, extra = dtek or ({}, {})
    fact = data.get("fact") or {}
    names = (data.get("preset") or {}).get("sch_names") or {}
    available = list(dict.fromkeys([*(n.removeprefix("GPV") for n in names), *(yasno or {})]))
    for name in groups:
        if available and name not in available:
            raise ValueError(f"Unknown group {name!r} in {region}. Available: {', '.join(available)}")

    caveats = [extra.pop("caveat")] if "caveat" in extra else []
    if dtek_error:
        extra["address_outages"] = None
        caveats.append(f"DTEK failed, so repairs are unknown and the schedule is Yasno's: {dtek_error}")
    if yasno_error:
        caveats.append(f"Emergency status is unknown, Yasno failed: {yasno_error}")

    now = datetime.now(KYIV_TZ).replace(tzinfo=None)
    checked_at = f"{now:%Y-%m-%d %H:%M}"
    active = [o for o in extra.get("address_outages") or [] if (o["from"] or "") <= checked_at]
    lines = []
    for name in groups:
        # With several lines, an outage that names its groups affects only those.
        own = [o for o in active if len(groups) == 1 or not o["groups"] or name in o["groups"]]
        lines.append(line_state(name, parse_dtek(fact, name), (yasno or {}).get(name), own, now))
    result = {"region": region, "checked_at": checked_at}
    result |= lines[0] if len(lines) == 1 else {"lines": lines}
    if dtek:
        result["dtek_updated"] = dtek_time(fact.get("update"))
    if caveats:
        extra["caveat"] = " ".join(caveats)
    return result | extra


@mcp.tool()
async def get_outages(region: Region, group: str) -> dict:
    """Get the DTEK outage schedule (today, and tomorrow once published) and the scheduled state now.

    Regions: kyiv (city), kyiv-region (oblast), odesa, dnipro (DTEK), dnipro-cek (CEK grid).
    `group` is the outage queue, e.g. "1.1"; find_group resolves it from an address.
    Times are Kyiv local. This is the plan, not live grid telemetry. `days` is DTEK's schedule,
    or Yasno's for a day DTEK lacks; `general_status` is Yasno's. If that is "EmergencyShutdowns",
    DTEK's times may or may not be followed: report both. "WaitingForSchedule" means not published
    yet, not that there are no outages. For the user's own places, use get_saved_outages instead.
    """
    return await look_up(region, group)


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


def search(names: Iterable[str], query: str, what: str) -> str:
    """Pick the one name that matches `query` from a full DTEK list."""
    originals = {" ".join(name.split()): name for name in names}
    query = " ".join(query.split())
    items = [{"value": n} for n in originals if query.casefold() in n.casefold()]
    return originals[pick(items, query, what)["value"]]


def house_key(house: str) -> str:
    """Reduce a house number to the part that Yasno and DTEK spell alike.

    Yasno's "12А ввод 2" (a feed into the building) is "12/А" at DTEK.
    """
    key = re.sub(r"ввод\d+$", "", "".join(house.split()).casefold())
    return re.sub(r"/(?=\D)", "", key)


async def dtek_address(region: str, street: str, house: str, city: str | None) -> dict:
    """Resolve an address on DTEK's site to its exact names, groups and current outages."""
    async with dtek_session(region) as call:
        streets = (await call("getStreets"))["streets"]
        place = {}
        if isinstance(streets, dict):
            place["city"] = search(streets, city or "", "city")
            streets = streets[place["city"]]
        place["street"] = search(streets, street, "street")
        houses = (await call("getHomeNum", place)).get("data") or {}
    same = [h for h in houses if house_key(h) == house_key(house)]
    place["house"] = same[0] if len(same) == 1 else search(houses, house, "house")
    groups, outages = parse_house(houses[place["house"]])
    return {**place, "groups": groups, "address_outages": outages}


@mcp.tool()
async def find_group(
    region: Region,
    street: str,
    house: str,
    city: str | None = None,
) -> dict:
    """Resolve an address to its outage group. Names must be in Ukrainian, e.g. "Хрещатик", "36".

    `city` is required everywhere except kyiv. The address is sent to Yasno (kyiv, dnipro,
    dnipro-cek), and its city and street to DTEK (all but dnipro-cek). In kyiv-region and odesa
    a house can have several `groups`: ask the user which one is theirs. `address_outages` lists
    repairs and emergency outages at the house; null means unknown.
    """
    if region != "kyiv" and not city:
        raise ValueError(f"city is required for {region}")
    if region not in YASNO_IDS:
        found = await dtek_address(region, street, house, city)
        address = ", ".join(found[key] for key in ("city", "street", "house"))
        return {"region": region, "address": address, **found}
    region_id, dso_id = YASNO_IDS[region]
    base = {"regionId": region_id, "dsoId": dso_id}
    address = []
    if city and region != "kyiv":
        cities = await fetch(f"{YASNO}/addresses/v2/cities", **base, query=city)
        found_city = pick(cities, city, "city")
        base["cityId"] = found_city["id"]
        address.append(found_city["value"])

    streets = await fetch(f"{YASNO}/addresses/v2/streets", **base, query=street)
    found_street = pick(streets, street, "street")
    base["streetId"] = found_street["id"]
    houses = await fetch(f"{YASNO}/addresses/v2/houses", **base, query=house)
    found_house = pick(houses, house, "house")
    result = await fetch(f"{YASNO}/addresses/v2/group", **base, houseId=found_house["id"])
    address += [found_street["value"], found_house["value"]]
    place = {
        "region": region,
        "address": ", ".join(address),
        "group": f"{result['group']}.{result['subgroup']}",
    }
    if region in DTEK_SITES:
        try:
            found = await dtek_address(region, address[-2], address[-1], address[0])
            del found["groups"]
        except (httpx.HTTPError, ValueError):
            found = {"address_outages": None}
        place |= found
    return place


# Claude Code defers MCP tools behind a search step unless they are marked like this.
@mcp.tool(meta={"anthropic/alwaysLoad": True})
async def get_saved_outages(name: str | None = None) -> dict[str, dict]:
    """Get outages for the user's saved places: one by name, or all of them if name is omitted.

    A group name such as "family" returns every place saved as "family/...".
    Use this for "when is my power off?". Results have the same format as get_outages, plus
    `address_outages` (repairs, emergency outages) for places saved by address. If one is active,
    `now` reflects it instead of the schedule. Null means unknown, not that there are none.
    A place fed by several power lines has `lines`, one entry per group: report every line.
    """
    places = load_places()
    if not places:
        raise ValueError("No saved places. Add one with save_place.")
    if name is not None:
        places = select_places(places, name)
    results = {}
    for key, place in places.items():
        try:
            outages = await look_up(place["region"], place["group"], place)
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
    extra_groups: list[str] | None = None,
) -> dict:
    """Save a place under a short name such as "home", replacing any place with that name.

    Use "group/name", such as "family/mom", to look up several places together.
    Give either `group`, or `street` and `house` (see find_group). Prefer the address:
    it also reports repairs. Add `group` to it if the house has several. If more power lines feed
    the house, pass their groups as `extra_groups`, even if DTEK does not list them for it.
    """
    key = name.strip().casefold()
    if not key:
        raise ValueError("name must not be empty")
    if street and house:
        place = await find_group(region, street, house, city)
        place.pop("address_outages", None)
        groups = place.pop("groups") if "groups" in place else [place["group"]]
        if group is None and len(groups) == 1:
            group = groups[0]
        if group is None or group.strip() not in groups:
            raise ValueError(f"Pass the house's group, one of: {', '.join(groups) or 'none'}")
        place["group"] = group.strip()
    elif group:
        checked = await get_outages(region, group)
        place = {"region": region, "group": checked["group"]}
    else:
        raise ValueError("Give either group, or street and house")
    extra = {g.strip() for g in extra_groups or []} - {place["group"]}
    if extra:
        place["extra_groups"] = sorted(extra)
        await look_up(region, place["group"], place)  # rejects unknown groups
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

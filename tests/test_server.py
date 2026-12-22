import asyncio
from datetime import date, datetime

import pytest

from ua_power_outage_mcp import server
from ua_power_outage_mcp.server import current_state, parse_mirror, parse_yasno, pick, render

DAY = date(2026, 12, 22)


def yasno(slots, status="ScheduleApplies", tomorrow=None):
    def day(d, s, st):
        return {
            "date": f"2026-12-{d}T00:00:00+02:00",
            "status": st,
            "slots": [{"start": a, "end": b, "type": "Definite"} for a, b in s],
        }

    waiting = tomorrow is None
    return parse_yasno({
        "today": day(22, slots, status),
        "tomorrow": day(23, tomorrow or [], "WaitingForSchedule" if waiting else "ScheduleApplies"),
    })


def at(hour, minute=0):
    return datetime(2026, 12, 22, hour, minute)


def test_state_on_and_off():
    days = yasno([(210, 390)])
    assert current_state(days, at(1)) == {"power": "on", "next_change": "2026-12-22 03:30"}
    assert current_state(days, at(3, 30)) == {"power": "off", "next_change": "2026-12-22 06:30"}
    assert current_state(days, at(6, 30))["next_change"] is None


def test_outage_to_midnight_has_unknown_end_until_tomorrow_is_published():
    assert current_state(yasno([(1200, 1440)]), at(21))["next_change"] is None
    days = yasno([(1200, 1440)], tomorrow=[(0, 120)])
    assert current_state(days, at(21)) == {"power": "off", "next_change": "2026-12-23 02:00"}


def test_emergency_and_missing_day_are_unknown():
    assert current_state(yasno([], "EmergencyShutdowns"), at(1))["power"] == "unknown"
    assert current_state({}, at(1))["power"] == "unknown"


def test_mirror_half_hours_merge():
    hours = {str(h): "yes" for h in range(1, 25)} | {"4": "second", "5": "no", "6": "first", "24": "no"}
    days = parse_mirror({"data": {"1797890400": {"GPV1.1": hours}}}, "1.1")
    assert render(days)[0]["date"] == DAY.isoformat()
    assert render(days)[0]["outages"] == [
        {"from": "03:30", "to": "05:30", "type": "definite"},
        {"from": "23:00", "to": "24:00", "type": "definite"},
    ]


def test_pick():
    items = [{"id": 1, "value": "36"}, {"id": 2, "value": "36А"}]
    assert pick(items, "36", "house")["id"] == 1
    assert pick([{"id": 6, "value": "м. Дніпро"}, {"id": 9, "value": "с. Дніпрове"}], "дніпро", "city")["id"] == 6
    with pytest.raises(ValueError):
        pick(items, "3", "house")


def test_select_places_by_name_or_group():
    places = {"home": {}, "family/mom": {}, "family/dad": {}, "familyfriend": {}}
    assert list(server.select_places(places, "Family")) == ["family/mom", "family/dad"]
    assert list(server.select_places(places, "family/mom")) == ["family/mom"]
    with pytest.raises(ValueError):
        server.select_places(places, "fam")


def test_places_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "PLACES_FILE", tmp_path / "dtek-mcp" / "places.json")
    assert server.list_places() == {}
    server.store_places({"home": {"region": "kyiv", "group": "1.1"}, "дача": {"region": "odesa", "group": "2.1"}})
    assert server.PLACES_FILE.stat().st_mode & 0o777 == 0o600
    server.remove_place("Home")
    assert list(server.list_places()) == ["дача"]
    with pytest.raises(ValueError):
        server.remove_place("home")


def test_agents_are_told_which_tool_to_use():
    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert "get_saved_outages" in server.mcp.instructions
    assert [name for name, tool in tools.items() if tool.meta] == ["get_saved_outages"]
    assert tools["get_saved_outages"].meta == {"anthropic/alwaysLoad": True}

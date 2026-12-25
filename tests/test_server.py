import asyncio
import base64
from datetime import date, datetime
from urllib.parse import parse_qsl, quote

import httpx
import pytest

from ua_power_outage_mcp import server
from ua_power_outage_mcp.server import current_state, parse_dtek, parse_house, parse_yasno, pick, render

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


def test_repair_ending_in_a_scheduled_outage_lasts_until_that_outage_ends():
    days = yasno([(660, 900)])
    assert server.back_after(days, "2026-12-22 14:36") == "2026-12-22 15:00"
    assert server.back_after(days, "2026-12-22 16:00") == "2026-12-22 16:00"
    assert server.back_after(days, None) is None


def test_emergency_and_missing_day_are_unknown():
    assert current_state(yasno([], "EmergencyShutdowns"), at(1))["power"] == "unknown"
    assert current_state({}, at(1))["power"] == "unknown"


def test_dtek_half_hours_merge():
    hours = {str(h): "yes" for h in range(1, 25)} | {"4": "second", "5": "no", "6": "first", "24": "no"}
    days = parse_dtek({"data": {"1797890400": {"GPV1.1": hours}}}, "1.1")
    assert render(days)[0]["date"] == DAY.isoformat()
    assert render(days)[0]["outages"] == [
        {"from": "03:30", "to": "05:30", "type": "definite"},
        {"from": "23:00", "to": "24:00", "type": "definite"},
    ]


CSRF_COOKIE = quote('abc123a:2:{i:0;s:15:"_csrf-dtek-krem";i:1;s:8:"tok-en_1";}')
REPAIR = {
    "sub_type": "Аварійні ремонтні роботи",
    "start_date": "06:36 23.12.2020",
    "end_date": "14:36 23.12.2099",
    "type": "2",
    "sub_type_reason": ["GPV5.2"],
}
QUIET = {"sub_type": "", "start_date": "", "end_date": "", "type": "", "sub_type_reason": ["GPV1.1", "GPV5.2"]}


EMERGENCY = {"date": "2020-12-23T00:00:00+02:00", "status": "EmergencyShutdowns", "slots": []}
YASNO_REPLIES = {
    "streets": [{"id": 1, "value": "вул. Хрещатик"}],
    "houses": [{"id": 1, "value": "12А ввод 2"}],
    "group": {"group": 5, "subgroup": 2},
    "planned-outages": {"5.2": {"today": EMERGENCY, "tomorrow": None, "updatedOn": "x"}},
}


@pytest.fixture
def dtek(monkeypatch):
    """Fake DTEK site that enforces the CSRF handshake; returns the forms it accepted."""
    forms = []
    schedule = {
        "fact": {"data": [], "update": "23.12.2026 09:24"},
        "preset": {"sch_names": {"GPV1.1": "", "GPV5.2": ""}},
    }

    def handle(request):
        if request.url.host == "app.yasno.ua":
            return httpx.Response(200, json=YASNO_REPLIES[request.url.path.rpartition("/")[2]])
        if "down" in forms:
            return httpx.Response(503)
        kyiv = request.url.host == "www.dtek-kem.com.ua"
        token = base64.urlsafe_b64decode(request.headers.get("X-CSRF-Token", ""))
        half = len(token) // 2
        if bytes(a ^ b for a, b in zip(token[:half], token[half:])) != b"tok-en_1":
            return httpx.Response(400, headers={"Set-Cookie": f"_csrf-dtek-krem={CSRF_COOKIE}; path=/"})
        form = dict(parse_qsl(request.content.decode()))
        forms.append(form)
        body = {
            "getStreets": {"streets": ["вул.  Хрещатик"] if kyiv else {"м. Біла Церква": ["вул. Героїв Крут", "вул. Героїв"], "с. Біла": []}},
            "getHomeNum": {"data": {"2": REPAIR, "29": QUIET, "12/А": REPAIR}, **schedule},
            "checkDisconUpdate": schedule,
        }[form["method"]]
        return httpx.Response(200, json={"result": True, **body})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        server.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw)
    )
    return forms


def test_house_can_have_several_records_and_groups():
    groups, outages = parse_house([QUIET, REPAIR])
    assert groups == ["1.1", "5.2"]
    assert outages == [
        {
            "reason": "Аварійні ремонтні роботи",
            "from": "2020-12-23 06:36",
            "to": "2099-12-23 14:36",
            "groups": ["5.2"],
        }
    ]


def test_dtek_address_lookup_never_sends_the_house(dtek):
    found = asyncio.run(server.find_group("kyiv-region", "Героїв", "2", "біла церква"))
    assert (found["address"], found["groups"]) == ("м. Біла Церква, вул. Героїв, 2", ["5.2"])
    assert "2" not in dtek[-1].values()
    with pytest.raises(ValueError, match="No house"):
        asyncio.run(server.find_group("kyiv-region", "Героїв", "77", "біла церква"))


def test_saved_dtek_address_reports_repairs_over_the_schedule(dtek, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "PLACES_FILE", tmp_path / "places.json")
    asyncio.run(server.save_place("mom", "kyiv-region", street="Героїв", house="2", city="Біла Церква"))
    result = asyncio.run(server.get_saved_outages("mom"))["mom"]
    assert result["now"] == {
        "power": "off", "reason": "Аварійні ремонтні роботи", "expected_back": "2099-12-23 14:36"
    }


def test_yasno_place_gets_repairs_from_dtek(dtek, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "PLACES_FILE", tmp_path / "places.json")
    saved = asyncio.run(server.save_place("home", "kyiv", street="Хрещатик", house="12А"))["home"]
    assert (saved["address"], saved["group"]) == ("вул. Хрещатик, 12А ввод 2", "5.2")
    assert (saved["street"], saved["house"]) == ("вул.  Хрещатик", "12/А")
    result = asyncio.run(server.get_saved_outages("home"))["home"]
    assert result["now"]["power"] == "off"
    assert result["now"]["expected_back"] == "2099-12-23 14:36"


def test_yasno_schedule_survives_a_dtek_failure(dtek, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "PLACES_FILE", tmp_path / "places.json")
    asyncio.run(server.save_place("home", "kyiv", street="Хрещатик", house="12А"))
    dtek.append("down")
    result = asyncio.run(server.get_saved_outages("home"))["home"]
    assert result["address_outages"] is None
    assert "DTEK failed" in result["caveat"]
    assert result["days"][0]["status"] == "EmergencyShutdowns"
    asyncio.run(server.save_place("new", "kyiv", street="Хрещатик", house="12А"))


NOW = datetime(2026, 12, 22, 20)
YASNO_EMERGENCY = {
    "today": {"date": "2026-12-22T00:00:00+02:00", "status": "EmergencyShutdowns", "slots": []},
    "tomorrow": {"date": "2026-12-23T00:00:00+02:00", "status": "EmergencyShutdowns", "slots": []},
    "updatedOn": "x",
}


def dtek_days(*off_hours):
    hours = {str(h): "no" if h in off_hours else "yes" for h in range(1, 25)}
    return parse_dtek({"data": {"1797890400": {"GPV5.2": hours}}}, "5.2")


def test_emergency_shows_the_dtek_schedule_and_the_yasno_status():
    line = server.line_state("5.2", dtek_days(21, 22), YASNO_EMERGENCY, [], NOW)
    assert (line["now"]["power"], line["now"]["next_change"]) == ("off", "2026-12-22 22:00")
    assert "Emergency" in line["now"]["warning"]
    assert set(line["general_status"]["days"].values()) == {"EmergencyShutdowns"}
    assert [(d["source"], d["status"]) for d in line["days"]] == [
        ("dtek", "ScheduleApplies"), ("yasno", "EmergencyShutdowns")
    ]


def test_emergency_without_a_dtek_schedule_is_unknown():
    now = server.line_state("5.2", {}, YASNO_EMERGENCY, [], NOW)["now"]
    assert now == {"power": "unknown", "reason": "EmergencyShutdowns"}


def test_dtek_schedule_wins_over_yasno():
    raw = {"today": {"date": "2026-12-22T00:00:00+02:00", "status": "ScheduleApplies", "slots": []}}
    line = server.line_state("5.2", dtek_days(21), raw, [], NOW)
    assert line["now"] == {"power": "off", "next_change": "2026-12-22 21:00"}


def test_place_with_two_lines_reports_both(dtek, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "PLACES_FILE", tmp_path / "places.json")
    address = {"street": "Хрещатик", "house": "12А"}
    asyncio.run(server.save_place("home", "kyiv", **address, extra_groups=["1.1"]))
    result = asyncio.run(server.get_saved_outages("home"))["home"]
    # The repair names only 5.2, so the other line keeps its scheduled state.
    assert [(n["group"], n["now"]["power"]) for n in result["lines"]] == [("5.2", "off"), ("1.1", "unknown")]
    with pytest.raises(ValueError, match="Unknown group"):
        asyncio.run(server.save_place("home", "kyiv", **address, extra_groups=["9.9"]))
    assert server.load_places()["home"]["extra_groups"] == ["1.1"]


def test_house_key():
    assert server.house_key("12А ввод 2") == server.house_key("12/а") == "12а"
    assert server.house_key("15/1") != server.house_key("151")


def test_house_with_several_groups_needs_a_choice(dtek, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "PLACES_FILE", tmp_path / "places.json")
    address = {"street": "Героїв", "house": "29", "city": "Біла Церква"}
    with pytest.raises(ValueError, match="1.1, 5.2"):
        asyncio.run(server.save_place("mom", "kyiv-region", **address))
    saved = asyncio.run(server.save_place("mom", "kyiv-region", group="5.2", **address))
    assert saved["mom"]["group"] == "5.2"


def test_dtek_group_without_address(dtek):
    result = asyncio.run(server.get_outages("odesa", "1.1"))
    assert result["dtek_updated"] == "2026-12-23 09:24"
    assert result["now"]["power"] == "unknown"
    with pytest.raises(ValueError, match="Unknown group"):
        asyncio.run(server.get_outages("odesa", "9.9"))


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

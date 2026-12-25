"""AEMO: reading NEMWeb's figures and notices; judging real grid events; the adapter end to end.

The fixtures (tests/fixtures/aemo) are AEMO's own data, used under AEMO's copyright
permissions notice:

- dispatch_202612250750.csv: the regions' figures from one of NEMWeb's 5-minute files;
- live_summary.json, live_5min_nsw.json, listing.html, notices/: AEMO and NEMWeb as of
  29 October 2026, about 3 pm market time (a quiet day, apart from a NSW SCADA outage).
  The .json files come from AEMO's old dashboard, which has since gone;
- feb2024_*.json: 13 February 2024, when transmission towers fell in Victoria and AEMO
  directed load shedding (the notices that day, and Victorian and NSW demand);
- jun2022_notices.json: NSW reserve, price-cap and suspension notices from 13 to 24
  June 2022, when AEMO suspended the whole market.
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import zipfile
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from sitrep.adapters.aemo import (
    AemoAdapter,
    AemoSettings,
    MARKET_TIME,
    MAX_UNZIPPED_BYTES,
    Notice,
    RegionNow,
    active_conditions,
    assess,
    classify,
    current_conditions,
    find_drop,
    make_notice,
    market_day,
    market_time,
    notice_regions,
    notice_summary,
    parse_dispatch,
    parse_dispatch_listing,
    parse_history,
    parse_listing,
    parse_notice_file,
    unzip,
    worth_showing,
)
from sitrep.adapters.base import AdapterContext, SourceError, retry_delay
from sitrep.alerts import AlertPolicy
from sitrep.config import Config, load_config
from sitrep.db import Database
from sitrep.models import INTERNET_DOWN, Assessment, Category, Level, Overall
from sitrep.runtime import build_adapter_specs
from sitrep.scoring import OverallTracker, alerting_views, score_overall
from sitrep.state import StatusBoard

FIXTURES = Path(__file__).parent / "fixtures" / "aemo"
ROOT = Path(__file__).parent.parent
SETTINGS = AemoSettings()
LISTING_URL = SETTINGS.notices_url


def load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def notices_from(rows) -> list[Notice]:
    rows = load(rows) if isinstance(rows, str) else rows
    return [make_notice(int(n["NOTICEID"]), market_time(n["EFFECTIVEDATE"]), n["TYPEID"], n["EXTERNALREFERENCE"],
                        n["REASON"]) for n in rows]


def history_from(name: str, region: str):
    """AEMO's 5-minute figures for one region, as the adapter keeps them."""
    return {market_time(r["SETTLEMENTDATE"]): (float(r["TOTALDEMAND"]), r.get("RRP"))
            for r in load(name)["5MIN"] if r["REGIONID"] == region}


def live():
    """The regions and the 10 latest notices on 29 October 2026."""
    data = load("live_summary.json")
    regions = {r["REGIONID"]: RegionNow(r["REGIONID"], market_time(r["SETTLEMENTDATE"]), r["TOTALDEMAND"], r["PRICE"],
                                        False, False) for r in data["ELEC_NEM_SUMMARY"]}
    return regions, notices_from(data["ELEC_NEM_SUMMARY_MARKET_NOTICE"])


def at(text: str) -> float:
    return market_time(text)


def region_now(region: str, when: float, **flags) -> RegionNow:
    return RegionNow(region, when - 60, 7000.0, 90.0, flags.get("suspended", False), flags.get("apc", False))


def replay(notices, when: str, home: str = "NSW1", history=None, **flags):
    """Judge a moment from history, as if sitrep had been running then."""
    now = at(when)
    regions = {r: region_now(r, now, **(flags if r == home else {})) for r in ("NSW1", "QLD1", "VIC1", "SA1", "TAS1")}
    return judge(regions, notices, history or {}, now, AemoSettings(region=home))


def judge(regions, notices, history, now: float, settings=SETTINGS):
    """Judge with both halves read just now."""
    conditions = current_conditions(regions, notices, settings.region, now, listed_at=now)
    return assess(regions, notices, history, settings, now, conditions=conditions, listed_at=now, notices_at=now)


# --- Reading AEMO's data ---


DISPATCH = (FIXTURES / "dispatch_202612250750.csv").read_text(encoding="utf-8")


def test_a_real_5_minute_file_gives_every_regions_figures():
    regions = parse_dispatch(DISPATCH)
    assert sorted(regions) == ["NSW1", "QLD1", "SA1", "TAS1", "VIC1"]
    nsw = regions["NSW1"]
    assert (nsw.demand, nsw.price, nsw.suspended, nsw.apc) == (6175.06, 12.52, False, False)
    assert nsw.at == 1798149000  # 2026-12-25 07:50 market time (24 December, 21:50 UTC)
    assert regions["VIC1"].price == -33.18


def dispatch_with(**changes) -> str:
    """The real file with some of NSW's values changed."""
    out, header = [], []
    for line in DISPATCH.splitlines():
        cells = line.split(",")
        if cells[0] == "I":
            header = cells
        elif cells[0] == "D" and "NSW1" in cells:
            cells = [str(changes.get(name, cell)) for name, cell in zip(header, cells)]
        out.append(",".join(cells))
    return "\n".join(out)


def test_columns_are_found_by_name():
    moved = "\n".join(re.sub(r"^([ID],DISPATCH,(?:PRICE|REGIONSUM),\d+),", r"\1,NEW,", line) for line in DISPATCH.splitlines())
    assert moved != DISPATCH and parse_dispatch(moved) == parse_dispatch(DISPATCH)


def test_market_flags_are_read_from_the_figures():
    assert parse_dispatch(dispatch_with(MARKETSUSPENDEDFLAG=1))["NSW1"].suspended
    assert parse_dispatch(dispatch_with(APCFLAG=5))["NSW1"].apc  # capped (1) and something else (4)
    assert not parse_dispatch(dispatch_with(APCFLAG=4))["NSW1"].apc


def test_the_second_run_of_an_interval_is_ignored():
    second = [line for line in dispatch_with(INTERVENTION=1, RRP=9999, TOTALDEMAND=1).splitlines() if "NSW1" in line]
    assert parse_dispatch("\n".join([DISPATCH, *second]))["NSW1"].price == 12.52


def zipped(text: str) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("PUBLIC_DISPATCHIS.CSV", text)
    return out.getvalue()


def test_zips_are_opened_in_memory_and_bad_ones_refused():
    assert unzip(zipped(DISPATCH)) == DISPATCH
    empty = io.BytesIO()
    zipfile.ZipFile(empty, "w").close()
    for bad in (b"<html>not a zip</html>", zipped(DISPATCH)[:900], empty.getvalue()):
        with pytest.raises(SourceError, match="can't be opened"):
            unzip(bad)
    with pytest.raises(SourceError, match="far too big"):
        unzip(zipped("0" * (MAX_UNZIPPED_BYTES + 1)))


def test_the_end_of_a_monthly_file_is_history():
    # The real end of December's file on 25 December 2026, starting partway through a row.
    tail = ("06.99,67.69,TRADE\r\nNSW1,2026/12/24 23:50:00,6644.21,66.06,TRADE\r\n"
            "NSW1,2026/12/24 23:55:00,6596.84,65.25,TRADE\r\nNSW1,2026/12/25 00:00:00,6596.57,76.77,TRADE\r\n")
    history = parse_history(tail, "NSW1")
    assert history == {at("2026-12-24T23:50:00"): (6644.21, 66.06), at("2026-12-24T23:55:00"): (6596.84, 65.25),
                       at("2026-12-25T00:00:00"): (6596.57, 76.77)}
    assert parse_history(tail, "VIC1") == {}


def test_nemweb_files_say_the_same_as_the_summary():
    _, notices = live()
    by_id = {n.id: n for n in notices}
    for path in sorted((FIXTURES / "notices").glob("*R14586*")):
        from_file = parse_notice_file(path.read_text(encoding="utf-8"))
        same = by_id[from_file.id]
        assert (from_file.type, from_file.title, from_file.time, from_file.regions) == \
            (same.type, same.title, same.time, same.regions)
        assert from_file.body.split() == same.body.split()


def test_the_5_minute_folders_page_gives_each_file():
    # Two rows as NEMWeb writes them.
    page = ('<br>    Friday, December 25, 2026 07:42 AM        19729 <A HREF="/Reports/CURRENT/DispatchIS_Reports/'
            'PUBLIC_DISPATCHIS_202612250745_0000000555938755.zip">PUBLIC_DISPATCHIS_202612250745_0000000555938755.zip</A>'
            '<br>    Friday, December 25, 2026 07:45 AM        19749 <A HREF="/Reports/CURRENT/DispatchIS_Reports/'
            'PUBLIC_DISPATCHIS_202612250750_0000000555939301.zip">PUBLIC_DISPATCHIS_202612250750_0000000555939301.zip</A><br></pre>')
    files = parse_dispatch_listing(page, SETTINGS.figures_url)
    assert list(files) == [at("2026-12-25T07:45:00"), at("2026-12-25T07:50:00")]
    assert files[at("2026-12-25T07:50:00")] == ("https://nemweb.com.au/Reports/CURRENT/DispatchIS_Reports/"
                                               "PUBLIC_DISPATCHIS_202612250750_0000000555939301.zip")


def test_listing_gives_each_notice_file():
    files = parse_listing((FIXTURES / "listing.html").read_text(encoding="utf-8"), LISTING_URL)
    assert [f.id for f in files] == list(range(145858, 145870))
    assert files[0].day == "20261028" and files[-1].day == "20261029"
    assert files[-1].url == "https://nemweb.com.au/Reports/CURRENT/Market_Notice/NEMITWEB1_MKTNOTICE_20261029.R145869"


def test_broken_notice_file_is_a_source_error():
    with pytest.raises(SourceError, match="missing"):
        parse_notice_file("Notice ID : 5\nnothing else")


def test_regions_come_from_the_title_or_else_the_text():
    assert notice_regions("Load Shedding Direction in the Vic Region", "") == ("VIC1",)
    assert notice_regions("[EventId:147] AP STARTED for ENERGY in NSW1 at 13 June 2022 18:25", "") == ("NSW1",)
    feb = {n.id: n for n in notices_from("feb2024_notices.json")}
    assert feb[114577].regions == ("VIC1",)  # "Significant power system event - 13 Feb 2024": the text says Vic
    jun = {n.id: n for n in notices_from("jun2022_notices.json")}
    assert set(jun[97704].regions) == {"NSW1", "QLD1", "VIC1", "SA1", "TAS1"}  # the whole market
    assert notice_regions("A note", "sa is not a region, nor is vicinity or Tasty") == ()


@pytest.mark.parametrize("type_, title, expected", [
    ("RESERVE NOTICE", "Actual Lack Of Reserve Level 2 (LOR2) in the NSW Region on 13/06/2022", ("lor2", "start")),
    ("RESERVE NOTICE", "Update - Actual Lack Of Reserve Level 2 (LOR2) in the NSW Region on 18/06/2022", ("lor2", "start")),
    ("RESERVE NOTICE", "Cancellation of Actual (LOR2) condition in the NSW region - 17/06/2022", ("lor2", "end")),
    ("RESERVE NOTICE", "Actual Lack Of Reserve Level 3 (LOR3) in the VIC region - 13/02/2024", ("lor3", "start")),
    ("RESERVE NOTICE", "PDPASA - Forecast Lack Of Reserve Level 3 (LOR3) in the NSW Region on 17/06/2022", ("forecast_lor3", "start")),
    ("RESERVE NOTICE", "PDPASA - Cancellation of the Forecast Lack Of Reserve Level 3 (LOR3) in the NSW Region on 17/06/2022", ("forecast_lor3", "end")),
    ("RESERVE NOTICE", "PDPASA - Forecast Lack Of Reserve Level 2 (LOR2) in the VIC Region on 13/02/2024", None),
    ("RESERVE NOTICE", "RESERVE NOTICE MT PASA PUBLICATION 13 February 2024", None),
    ("LOAD SHED", "Load Shedding Direction in the Vic Region", ("load_shed", "start")),
    ("LOAD RESTORE", "Load Restoration Direction in the Vic Region", ("load_shed", "end")),
    ("MARKET SUSPENSION", "Declaration of electricity market suspension", ("suspension", "start")),
    ("MARKET SUSPENSION", "Update - Market suspension - FCAS prices", None),
    ("MARKET SUSPENSION", "Declaration of electricity market resumption", ("suspension", "end")),
    ("ADMINISTERED PRICE CAP", "[EventId:150] AP STARTED for ENERGY in NSW1 at 14 June 2022 03:55", ("apc", "start")),
    ("ADMINISTERED PRICE CAP", "AP ENDED for ENERGY in NSW1 at 15 June 2022 14:05", ("apc", "end")),
    ("POWER SYSTEM EVENTS", "Significant power system event - Victoria region - 13/02/2024", ("significant_event", "start")),
    ("POWER SYSTEM EVENTS", "Non-credible contingency event - NSW region - 05/06/2022", None),
    ("NEM SYSTEMS", "SERVICE INTERRUPTION - NSW SCADA", None),
])
def test_real_titles_are_classified(type_, title, expected):
    assert classify(make_notice(1, 0, type_, title, "")) == expected


# --- Judging real events ---


def test_quiet_live_day_is_normal():
    regions, notices = live()
    history = history_from("live_5min_nsw.json", "NSW1")
    result = judge(regions, notices, history, regions["NSW1"].at + 60)
    assert result.level == Level.NORMAL
    assert result.reason == "NSW grid normal (demand 5,741 MW, price $67/MWh); no supply warnings from AEMO"
    shown = [(n["id"], n["level"]) for n in result.details["notices"]]
    assert shown == [(145869, "info"), (145867, "info")]  # the SCADA outage, then AEMO's all-clear for it
    assert result.details["notices_total"] == 10
    chart = result.details["chart"]
    assert len(chart["today"]) == 288 and None not in chart["today"] and None not in chart["yesterday"]
    assert result.details["drop"] is None


def test_feb_2024_from_nsw_load_shedding_in_victoria_is_elevated():
    feb = notices_from("feb2024_notices.json")
    before = replay(feb, "2024-02-13T13:00:00")
    assert before.level == Level.NORMAL
    during = replay(feb, "2024-02-13T14:40:00")
    assert during.level == Level.ELEVATED
    assert during.reason == ("AEMO directed load shedding in Victoria 5 minutes ago; AEMO declared an actual LOR3 "
                             "in Victoria 12 minutes ago: there isn't enough supply, so some customers are being cut off")
    assert replay(feb, "2024-02-13T15:30:00").level == Level.NORMAL  # LOR3 cancelled, load restored


def test_feb_2024_in_victoria_itself():
    feb = notices_from("feb2024_notices.json")
    history = history_from("feb2024_5min.json", "VIC1")
    event = replay(feb, "2024-02-13T13:30:00", home="VIC1", history=history)
    assert event.level == Level.ELEVATED
    assert event.reason == ("AEMO reported a significant power system event in Victoria 8 minutes ago: "
                            "Multiple tripping of generation and transmission lines in the Vic region")
    shedding = replay(feb, "2024-02-13T14:40:00", home="VIC1", history=history)
    assert shedding.level == Level.CRITICAL
    after = replay(feb, "2024-02-13T15:30:00", home="VIC1", history=history)
    assert after.level == Level.ELEVATED  # still a significant event, and demand fell by more than a quarter
    assert after.reason.endswith("Victoria demand fell 27% in half an hour (7,533 MW to 5,533 MW, 30 minutes ago), "
                                 "which usually means a large area has lost power")
    assert replay(feb, "2024-02-13T20:00:00", home="VIC1", history=history).level == Level.NORMAL


def test_jun_2022_reserves_prices_and_suspension():
    jun = notices_from("jun2022_notices.json")
    lor2 = replay(jun, "2022-06-13T18:00:00")
    assert lor2.level == Level.ELEVATED
    assert "AEMO declared an actual LOR2 in NSW 9 minutes ago: the grid is one big failure away from load shedding" in lor2.reason
    assert "Prices in NSW are capped" not in lor2.reason  # administered pricing started at 18:25
    capped = replay(jun, "2022-06-13T19:00:00")
    assert "Prices in NSW are capped after a long run of extreme ones" in capped.reason
    suspended = replay(jun, "2022-06-15T14:10:00")
    assert suspended.level == Level.CRITICAL
    assert ("AEMO suspended the electricity market in NSW, Queensland, Victoria, South Australia and Tasmania "
            "6 minutes ago") in suspended.reason
    still = replay(jun, "2022-06-23T12:00:00")
    assert still.level == Level.CRITICAL  # nine days later, still suspended
    resumed = replay(jun, "2022-06-24T11:00:00")
    assert "suspended" not in resumed.reason


def test_a_forecast_lor3_is_shown_but_not_counted():
    forecast = make_notice(10, at("2022-06-17T05:39:04"), "RESERVE NOTICE",
                           "PDPASA - Forecast Lack Of Reserve Level 3 (LOR3) in the NSW Region beginning on 17/06/2022", "")
    result = replay([forecast], "2022-06-17T06:00:00")
    assert result.level == Level.NORMAL
    assert result.reason.endswith("; AEMO forecasts a possible LOR3 (a supply shortfall) in NSW; nothing has happened yet")
    assert [(c["label"], c["level"]) for c in result.details["conditions"]] == [("Forecast LOR3", "watch")]


def test_market_flags_count_without_a_notice():
    suspended = replay([], "2026-10-29T15:00:00", suspended=True)
    assert suspended.level == Level.CRITICAL and suspended.reason == "The electricity market is suspended in NSW"
    capped = replay([], "2026-10-29T15:00:00", apc=True)
    assert capped.level == Level.ELEVATED


def test_another_regions_suspended_flag_is_elevated():
    regions = {"NSW1": region_now("NSW1", NOW), "VIC1": region_now("VIC1", NOW, suspended=True)}
    result = judge(regions, [], {}, NOW)
    assert result.level == Level.ELEVATED and result.reason == "The electricity market is suspended in Victoria"


def test_conditions_without_an_ending_fade_after_twelve_hours():
    lor3 = make_notice(1, at("2026-10-29T08:00:00"), "RESERVE NOTICE", "Actual Lack Of Reserve Level 3 (LOR3) in the NSW region", "")
    assert replay([lor3], "2026-10-29T19:00:00").level == Level.CRITICAL
    assert replay([lor3], "2026-10-29T20:30:00").level == Level.NORMAL


def test_notices_dated_in_the_future_are_ignored():
    lor3 = make_notice(1, at("2026-10-29T16:00:00"), "RESERVE NOTICE", "Actual Lack Of Reserve Level 3 (LOR3) in the NSW region", "")
    assert active_conditions([lor3], at("2026-10-29T15:00:00")) == []


def test_follow_ups_to_a_shown_notice_are_shown():
    _, notices = live()
    shown = [n.title for n, _ in worth_showing(notices, "NSW1")]
    assert shown == ["SERVICE INTERRUPTION - NSW SCADA", "SERVICE RESUMPTION"]
    assert [n.title for n, _ in worth_showing(notices, "QLD1")] == []  # not your region, not severe


def test_notice_summaries_drop_aemo_boilerplate():
    _, notices = live()
    scada = next(n for n in notices if n.id == 145867)
    assert notice_summary(scada).startswith(
        "AEMO is experiencing a service interruption relating to NSW SCADA. AEMO is working on restoring the service.")
    feb = {n.id: n for n in notices_from("feb2024_notices.json")}
    assert notice_summary(feb[114632]) == ("The Actual LOR3 Condition in the VIC region advised in AEMO Electricity "
                                           "Market Notice No.114604 is cancelled at 1515 hrs 13/02/2024.")
    # A sentence AEMO wrapped onto a second line stays one sentence.
    assert notice_summary(feb[114607]).startswith(
        "AEMO has directed load shedding commencing at 1420 hrs 13/02/2024 in the Victoria region to restore")
    assert len(notice_summary(feb[114577])) <= 221 and notice_summary(feb[114577]).endswith("…")


def test_dashboard_notices_carry_a_badge_and_summary():
    regions, notices = live()
    result = judge(regions, notices, {}, regions["NSW1"].at + 60)
    badges = [(n["label"], n["title"]) for n in result.details["notices"]]
    assert badges == [("Follow-up", "SERVICE RESUMPTION"), ("AEMO systems", "SERVICE INTERRUPTION - NSW SCADA")]
    assert all(n["summary"] for n in result.details["notices"])


def test_figures_carry_their_own_time_so_a_frozen_feed_shows():
    regions, notices = live()
    result = judge(regions, notices, {}, regions["NSW1"].at + 25 * 60)
    assert result.content_at == regions["NSW1"].at  # the board compares this with the 20-minute budget


# --- Demand drops ---


def test_tower_collapse_drop_is_found_and_ordinary_days_are_not():
    vic = history_from("feb2024_5min.json", "VIC1")
    drop = find_drop(vic, SETTINGS, at("2024-02-13T15:10:00"))
    assert drop is not None and drop.share > 0.25
    nsw = history_from("feb2024_5min.json", "NSW1")
    days = history_from("live_5min_nsw.json", "NSW1")
    for history in (nsw, days):
        assert all(find_drop(history, SETTINGS, t) is None for t in history)
    assert all(find_drop(vic, SETTINGS, t) is None for t in vic if t < at("2024-02-13T14:30:00"))


def test_one_odd_reading_is_not_a_drop():
    start = at("2026-10-29T12:00:00")
    history = {start + i * 300: (7000.0, None) for i in range(12)}
    history[start + 10 * 300] = (3000.0, None)
    assert find_drop(history, SETTINGS, start + 11 * 300) is None
    history[start + 11 * 300] = (3000.0, None)  # two in a row is
    assert find_drop(history, SETTINGS, start + 11 * 300).share == pytest.approx(4 / 7)


def test_small_demand_swings_are_ignored():
    start = at("2026-10-29T12:00:00")
    history = {start + i * 300: (600.0 if i < 8 else 100.0, None) for i in range(10)}  # South Australia at noon
    assert find_drop(history, SETTINGS, start + 9 * 300) is None


def test_shipped_config_is_valid():
    cfg = load_config(ROOT / "config.yaml", env_file=None)
    aemo = next(s for cls, s in build_adapter_specs(cfg) if cls.id == "aemo")
    assert (aemo.region, aemo.demand_drop, aemo.interval_seconds) == ("NSW1", 0.25, 300)


# --- The adapter against a fake NEMWeb ---

NOW = market_time("2026-10-29T15:01:00")
MIN = 60


def stamp(ts: float, fmt: str) -> str:
    return datetime.fromtimestamp(ts, MARKET_TIME).strftime(fmt)


def notice_file(notice_id: int, ts: float, type_: str, title: str, body: str = "") -> str:
    return (f"Creation Date :     {stamp(ts, '%d/%m/%Y     %H:%M:%S')}\n\nNotice ID               :         {notice_id}\n"
            f"Notice Type ID          :         {type_}\nExternal Reference      :         {title}\n\n"
            f"Reason :\n\n{body}\n{'-' * 67}\nEND OF REPORT\n")


class FakeNemweb:
    """NEMWeb as it was at 15:01 market time on 29 October 2026, with parts that can be broken."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.now = NOW
        self.broken: dict[str, httpx.Response | Exception] = {}  # part of an address: what it answers instead
        self.newest: float | None = None  # stop publishing figures at this interval
        self.suspended = lambda ts: False  # the market flag
        self.internet = True
        self.demand = lambda ts: 7000.0
        self.notices = {}  # id: (date in the file name, text)
        for n in notices_from(load("live_summary.json")["ELEC_NEM_SUMMARY_MARKET_NOTICE"]):
            self.add_notice(n.id, n.time, n.type, n.title, n.body)
        for path in (FIXTURES / "notices").iterdir():
            self.notices[int(path.suffix[2:])] = (path.stem[-8:], path.read_text(encoding="utf-8"))

    def add_notice(self, notice_id: int, ts: float, type_: str, title: str, body: str = "") -> None:
        self.notices[notice_id] = (market_day(ts), notice_file(notice_id, ts, type_, title, body))

    def paths(self) -> list[str]:
        return [r.url.path.rsplit("/", 1)[-1] or r.url.path.split("/")[-2] for r in self.requests]

    def intervals(self) -> list[float]:
        """The ends of the intervals listed: NEMWeb keeps two days, and each file appears as its interval starts."""
        newest = self.newest or self.now - self.now % 300 + 300
        return [newest - i * 300 for i in range(576)]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.host == "nemweb.com.au"
        if not self.internet:
            raise httpx.ConnectError("no route")
        path = request.url.path
        for part, answer in self.broken.items():
            if part in path:
                if isinstance(answer, Exception):
                    raise answer
                return answer
        if path.endswith("/Market_Notice/"):
            return httpx.Response(200, text="".join(
                f'<A HREF="/Reports/CURRENT/Market_Notice/NEMITWEB1_MKTNOTICE_{day}.R{i}">x</A>' for i, (day, _) in self.notices.items()))
        if path.endswith("/DispatchIS_Reports/"):
            return httpx.Response(200, text="".join(
                f'<A HREF="/Reports/CURRENT/DispatchIS_Reports/PUBLIC_DISPATCHIS_{stamp(ts, "%Y%m%d%H%M")}_0000000555939301.zip">x</A>'
                for ts in self.intervals()))
        if match := re.search(r"PUBLIC_DISPATCHIS_(\d{12})_", path):
            ts = datetime.strptime(match[1], "%Y%m%d%H%M").replace(tzinfo=MARKET_TIME).timestamp()
            return httpx.Response(200, content=zipped(
                dispatch_with(SETTLEMENTDATE=stamp(ts, "%Y/%m/%d %H:%M:%S"), TOTALDEMAND=self.demand(ts),
                              MARKETSUSPENDEDFLAG=int(self.suspended(ts)))))
        if match := re.search(r"PRICE_AND_DEMAND_(\d{6})_NSW1\.CSV$", path):
            assert request.headers["Range"] == "bytes=-40000"
            end = market_time(f"{market_day(self.now)[:4]}-{market_day(self.now)[4:6]}-{market_day(self.now)[6:]}T00:00:00")
            days = [end - i * 300 for i in range(900)]
            rows = [f"NSW1,{stamp(ts, '%Y/%m/%d %H:%M:%S')},{self.demand(ts)},50,TRADE" for ts in reversed(days)
                    if stamp(ts - 1, "%Y%m") == match[1]]
            return httpx.Response(206, text="\r\n".join(rows)) if rows else httpx.Response(404)
        if match := re.search(r"\.R(\d+)$", path):
            return httpx.Response(200, text=self.notices[int(match[1])][1])
        return httpx.Response(404)


LOR3 = ("RESERVE NOTICE", "Actual Lack Of Reserve Level 3 (LOR3) in the NSW region - 29/10/2026")
LOR2 = ("RESERVE NOTICE", "Actual Lack Of Reserve Level 2 (LOR2) in the NSW region - 29/10/2026")
CANCELLED = ("RESERVE NOTICE", "Cancellation of Actual (LOR3) condition in the NSW region")


@pytest.fixture
def fake():
    return FakeNemweb()


@pytest.fixture
def make_adapter(fake):
    made = []

    def make(settings=SETTINGS):
        db = Database(":memory:")
        made.append(db)
        clock = lambda: fake.now  # noqa: E731
        http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
        adapter = AemoAdapter(AdapterContext(Config(), db, StatusBoard(db, clock), http, clock), settings)
        adapter.register()
        return adapter, db

    yield make
    for db in made:
        db.close()


async def look(adapter, fake, minutes: float = 0):
    """Poll as sitrep would after some more minutes, and return how the board sees the source."""
    fake.now += minutes * MIN
    try:
        adapter.report(await adapter.poll())
    except (SourceError, httpx.HTTPError) as exc:
        adapter.report_failure(exc)
    return seen(adapter)


def seen(adapter):
    """How the board sees AEMO right now."""
    return next(v for v in adapter.ctx.board.views() if v.id == "aemo")


async def test_first_poll_reads_the_last_day_and_later_ones_only_whats_new(fake, make_adapter):
    for i in range(1700):  # NEMWeb keeps two months of notices
        fake.add_notice(140000 + i, NOW - 3 * 86400 - i * 1800, *LOR3)
    adapter, _ = make_adapter()
    view = await look(adapter, fake)
    assert view.level == Level.NORMAL
    assert view.reason == "NSW grid normal (demand 7,000 MW, price $13/MWh); no supply warnings from AEMO"
    paths = fake.paths()
    assert sorted(p[-6:] for p in paths if "MKTNOTICE" in p) == [str(i) for i in range(145858, 145870)]
    assert sum("DISPATCHIS" in p for p in paths) == AemoAdapter.figures_per_poll
    assert [p for p in paths if "PRICE_AND_DEMAND" in p] == ["PRICE_AND_DEMAND_202610_NSW1.CSV"]
    assert view.details["notices_total"] == 12

    fake.requests.clear()
    adapter.figures_per_poll = 1  # leave today's earlier figures out of it
    await look(adapter, fake, minutes=5)
    assert sorted(fake.paths()) == ["DispatchIS_Reports", "Market_Notice",
                                    "PUBLIC_DISPATCHIS_202610291510_0000000555939301.zip"]


async def test_the_chart_fills_in_for_today(fake, make_adapter):
    adapter, _ = make_adapter()
    view = await look(adapter, fake)
    chart = view.details["chart"]
    assert None not in chart["yesterday"]  # all of it comes from the monthly file
    # 15:10 yesterday to midnight, then the 12 newest files.
    assert sum(v is not None for v in chart["today"]) == 107 + 12
    for _ in range(16):
        view = await look(adapter, fake, minutes=5)
    assert None not in view.details["chart"]["today"]
    fake.requests.clear()
    await look(adapter, fake, minutes=5)
    assert len(fake.requests) == 3


@pytest.mark.parametrize("day, months", [
    ("2026-11-01", ["202610"]), ("2026-11-02", ["202610", "202611"]), ("2026-11-03", ["202611"]), ("2027-01-01", ["202612"]),
])
async def test_the_chart_reads_the_right_months(fake, make_adapter, day, months):
    adapter, _ = make_adapter()
    fake.now = at(f"{day}T10:01:00")
    fake.add_notice(150000, fake.now - 3600, "NEM SYSTEMS", "Something routine")
    view = await look(adapter, fake)
    assert [p[17:23] for p in fake.paths() if "PRICE_AND_DEMAND" in p] == months
    assert None not in view.details["chart"]["yesterday"]


async def test_a_missing_chart_doesnt_matter(fake, make_adapter):
    fake.broken["PRICEANDDEMAND"] = httpx.Response(503)
    adapter, _ = make_adapter()
    view = await look(adapter, fake)
    assert view.level == Level.NORMAL and not view.details["feeds_failing"]
    del fake.broken["PRICEANDDEMAND"]
    await look(adapter, fake, minutes=5)
    assert sum("PRICE_AND_DEMAND" in p for p in fake.paths()) == 1  # not again for an hour
    view = await look(adapter, fake, minutes=60)
    assert None not in view.details["chart"]["yesterday"]


def overall(adapter) -> tuple[str, bool]:
    """The overall level on the dashboard, and whether alerts would see a critical too."""
    views, cfg = adapter.ctx.board.views(), adapter.ctx.config.scoring
    shown, alerting = (score_overall(v, cfg)[0].level.value for v in (views, alerting_views(views)))
    return shown, alerting == "critical"


@pytest.mark.parametrize("problem", [httpx.Response(503), httpx.ConnectTimeout("slow"), httpx.Response(200, text="<html>Sorry</html>")])
async def test_an_lor3_counts_without_any_demand_figures(fake, make_adapter, problem):
    fake.broken["DispatchIS_Reports"] = problem
    adapter, _ = make_adapter()
    view = await look(adapter, fake)
    assert view.level == Level.LEARNING  # quiet, but it has never had any figures, so it can't say "normal"
    assert view.reason.startswith("No supply warnings from AEMO; can't read AEMO's demand figures (")
    fake.add_notice(145870, fake.now + 60, *LOR3)
    view = await look(adapter, fake, minutes=5)
    assert view.level == Level.CRITICAL and view.signals[0].emergency and view.signals[0].alertable
    assert view.reason.startswith("AEMO declared an actual LOR3 in NSW 4 minutes ago: there isn't enough supply, "
                                  "so some customers are being cut off; can't read AEMO's demand figures (")
    assert overall(adapter) == ("critical", True)
    for _ in range(8):  # well past the 20 minutes that figures may age
        view = await look(adapter, fake, minutes=5)
    assert overall(adapter) == ("critical", True)
    assert view.details["now"] is None and view.details["region_name"] == "NSW"
    fake.add_notice(145871, fake.now, *CANCELLED)
    assert (await look(adapter, fake, minutes=5)).level == Level.LEARNING


async def test_figures_that_stop_moving_on_show_as_frozen(fake, make_adapter):
    adapter, _ = make_adapter()
    assert (await look(adapter, fake)).level == Level.NORMAL
    fake.newest = NOW - NOW % 300 + 300  # NEMWeb still answers, but publishes no more figures
    levels = [(await look(adapter, fake, minutes=5)).level for _ in range(6)]
    assert levels == [Level.NORMAL] * 4 + [Level.FROZEN] * 2  # the newest figures are for 15:05
    fake.add_notice(145870, fake.now + 60, *LOR3)
    assert (await look(adapter, fake, minutes=5)).level == Level.CRITICAL  # but a warning still counts
    # The same goes for a restart while it's stuck.
    again, _ = make_adapter()
    del fake.notices[145870]
    fake.now += 8 * 3600
    assert (await look(again, fake)).level == Level.FROZEN


NOTICE_PROBLEMS = {
    "error": httpx.Response(503), "slow": httpx.ReadTimeout("slow"),
    "another page": httpx.Response(200, text="<html>Down for maintenance</html>"),
    "stopped": httpx.Response(200, text='<A HREF="/x/NEMITWEB1_MKTNOTICE_20261026.R145800">x</A>'),
}


@pytest.mark.parametrize("problem", NOTICE_PROBLEMS.values(), ids=NOTICE_PROBLEMS)
async def test_unreadable_notices_are_never_called_no_warnings(fake, make_adapter, problem):
    adapter, _ = make_adapter()
    await look(adapter, fake)
    fake.broken["Market_Notice"] = problem
    view = await look(adapter, fake, minutes=5)
    assert view.level == Level.NORMAL and "no supply warnings" not in view.reason and "grid normal" not in view.reason
    assert view.reason.startswith("NSW demand 7,000 MW, price $13/MWh; can't read AEMO's supply warnings (")
    assert view.details["unread"] == ["notices"] and view.details["feeds_failing"]
    for _ in range(4):
        view = await look(adapter, fake, minutes=5)
    assert view.level == Level.FROZEN  # after 20 minutes it can't be called normal
    # Never read at all since the start: not normal either.
    again, _ = make_adapter()
    assert (await look(again, fake)).level == Level.LEARNING


async def test_a_fall_in_demand_counts_without_the_notices(fake, make_adapter):
    fake.broken["Market_Notice"] = httpx.Response(503)
    fake.demand = lambda ts: 7000.0 if ts <= NOW - 600 else 4000.0
    adapter, _ = make_adapter()
    view = await look(adapter, fake)
    assert view.level == Level.ELEVATED and [s.key for s in view.signals] == ["aemo:drop"]
    assert "fell 43% in half an hour" in view.reason and "can't read AEMO's supply warnings (HTTP 503)" in view.reason


async def test_figures_from_the_monthly_file_dont_stand_in_for_the_live_ones(fake, make_adapter):
    midnight = at("2026-10-30T00:00:00")
    fake.now = midnight + 4 * MIN
    fake.demand = lambda ts: 7000.0 if ts < midnight - 300 else 4000.0
    fake.broken["PUBLIC_DISPATCHIS"] = httpx.Response(503)
    adapter, _ = make_adapter()
    view = await look(adapter, fake)  # the monthly file reaches midnight, which is enough to spot the fall
    assert view.level == Level.ELEVATED and view.details["now"] is None
    fake.broken.clear()
    fake.newest = midnight  # it's on the chart already, but its price and market flags have never been read
    assert (await look(adapter, fake, minutes=1)).details["now"]["at"] == midnight


async def test_a_fall_in_demand_just_before_midnight_is_spotted(fake, make_adapter):
    midnight = at("2026-10-30T00:00:00")
    fake.now = midnight + 6 * MIN
    fake.demand = lambda ts: 7000.0 if ts < midnight - 1200 else 4000.0
    fake.broken["PRICEANDDEMAND"] = httpx.Response(503)  # so it has to come from the 5-minute files
    adapter, _ = make_adapter()
    adapter.figures_per_poll = 20
    assert "fell 43% in half an hour" in (await look(adapter, fake)).reason


async def test_one_unreadable_notice_doesnt_hide_the_others(fake, make_adapter):
    fake.add_notice(145870, NOW - 60, *LOR3)
    fake.broken["R145869"] = httpx.Response(503)
    adapter, _ = make_adapter()
    view = await look(adapter, fake)
    assert view.level == Level.CRITICAL and "(1 of 13 new notices: HTTP 503)" in view.reason
    fake.broken.clear()
    fake.requests.clear()
    view = await look(adapter, fake, minutes=5)
    assert [p for p in fake.paths() if "MKTNOTICE" in p] == ["NEMITWEB1_MKTNOTICE_20261029.R145869"]
    assert view.details["feeds_failing"] == []


async def test_a_grid_isnt_called_normal_until_every_notice_is_read(fake, make_adapter):
    fake.broken["R145869"] = httpx.Response(503)
    adapter, _ = make_adapter()
    view = await look(adapter, fake)
    assert view.level == Level.LEARNING and "(1 of 12 new notices: HTTP 503)" in view.reason
    fake.broken["DispatchIS_Reports"] = httpx.Response(503)  # and with no figures either, it still says why
    again, _ = make_adapter()
    view = await look(again, fake)
    assert view.level == Level.LEARNING
    assert view.reason == ("Can't read AEMO's supply warnings (1 of 12 new notices: HTTP 503); "
                           "can't read AEMO's demand figures (HTTP 503)")


async def test_a_flood_of_notices_is_read_newest_first_over_several_checks(fake, make_adapter):
    for i in range(20):
        fake.add_notice(145900 + i, NOW - 3600, "NEM SYSTEMS", "Something routine")
    adapter, _ = make_adapter(AemoSettings(backfill_max_notices=20))
    view = await look(adapter, fake)
    assert sorted(adapter._notices) == list(range(145900, 145920))
    assert view.level == Level.LEARNING and "can't read AEMO's supply warnings (12 older notices still to read)" in view.reason
    view = await look(adapter, fake, minutes=5)
    assert view.level == Level.NORMAL and len(adapter._notices) == 32


async def test_a_warning_says_when_the_figures_have_stopped(fake, make_adapter):
    adapter, _ = make_adapter()
    await look(adapter, fake)
    fake.newest = NOW - NOW % 300 + 300
    fake.add_notice(145870, fake.now, *LOR2)
    view = await look(adapter, fake, minutes=30)
    assert view.level == Level.ELEVATED and "can't read AEMO's demand figures (the newest are 26 minutes old)" in view.reason


async def test_a_notice_that_makes_no_sense_is_dropped_after_three_tries(fake, make_adapter):
    fake.notices[145870] = ("20261029", "")
    adapter, _ = make_adapter()
    for _ in range(3):
        view = await look(adapter, fake, minutes=5)
        assert "1 of" in view.reason
    fake.requests.clear()
    view = await look(adapter, fake, minutes=5)
    assert not any("MKTNOTICE" in p for p in fake.paths()) and view.reason.endswith("no supply warnings from AEMO")


async def test_one_slow_half_doesnt_hold_up_the_other(fake, make_adapter):
    fake.add_notice(145870, NOW - 60, *LOR3)
    adapter, _ = make_adapter()
    adapter.half_timeout_seconds = 0.5

    async def never(now):
        await asyncio.sleep(3600)

    adapter._read_figures = never
    view = await look(adapter, fake)
    assert view.level == Level.CRITICAL and view.reason.endswith("can't read AEMO's demand figures (timed out)")
    assert AemoAdapter.half_timeout_seconds + AemoAdapter.history_timeout_seconds < AemoAdapter.poll_timeout_seconds


async def test_warnings_from_before_the_first_start_show_but_dont_alert(fake, make_adapter):
    fake.add_notice(145870, NOW - 3 * 3600, *LOR3)
    adapter, _ = make_adapter()
    view = await look(adapter, fake)
    assert view.level == Level.CRITICAL and not view.signals[0].alertable
    assert overall(adapter) == ("critical", False)


async def test_nothing_from_nemweb_is_a_failure(fake, make_adapter):
    adapter, _ = make_adapter()
    await look(adapter, fake)
    fake.broken["/"] = httpx.ConnectError("no")
    fake.requests.clear()
    await look(adapter, fake, minutes=5)
    view = await look(adapter, fake, minutes=1)
    assert view.level == Level.FAILING and view.last_error == "couldn't connect"
    assert len(fake.requests) == 4  # each try only asks for the two lists


async def test_shown_notices_go_on_the_timeline_once(fake, make_adapter):
    adapter, db = make_adapter()
    await look(adapter, fake)
    await look(adapter, fake, minutes=5)
    titles = [e["title"] for e in db.events_since(NOW - 86400)]
    assert sorted(titles) == ["AEMO: SERVICE INTERRUPTION - NSW SCADA", "AEMO: SERVICE RESUMPTION"]


async def test_slow_down_carries_retry_after(fake, make_adapter):
    fake.broken["/"] = httpx.Response(429, headers={"Retry-After": "120"})
    adapter, _ = make_adapter()
    with pytest.raises(SourceError, match="slow down") as caught:
        await adapter.poll()
    assert caught.value.retry_after == 120


async def test_figures_without_your_region_are_a_problem(fake, make_adapter):
    adapter, _ = make_adapter(AemoSettings(region="VIC1"))
    vic_missing = "\n".join(line for line in DISPATCH.splitlines() if "VIC1" not in line)
    fake.broken["PUBLIC_DISPATCHIS"] = httpx.Response(200, content=zipped(vic_missing))
    view = await look(adapter, fake)
    assert view.level == Level.LEARNING and "no figures for Victoria" in view.reason


# --- What reaches the phone when NEMWeb is having trouble ---


class Phone:
    """Runs an adapter on a pretend clock through sitrep's real scoring and alert rules, as Runtime does."""

    def __init__(self, adapter, fake) -> None:
        self.adapter, self.fake = adapter, fake
        self.board, self.cfg = adapter.ctx.board, adapter.ctx.config
        # The connection checks always answer, so losing AEMO alone can look like "all clear".
        self.board.register("probes", "Your connection", Category.CONNECTIVITY, None, stale_after=300)
        self.tracker = OverallTracker(self.cfg.scoring, fake.now)
        self.policy = AlertPolicy(self.cfg.alerts, Overall.NORMAL, fake.now)
        self.sent: list[tuple[str, str]] = []  # (kind of message, level)
        self.poll_at = fake.now

    async def wait(self, minutes: float) -> str:
        """Let this much time pass. Returns the source's level on the dashboard at the end."""
        end = self.fake.now + minutes * MIN
        while self.fake.now < end:
            if self.fake.now >= self.poll_at:
                failures = (await look(self.adapter, self.fake)).failures
                self.poll_at = self.fake.now + (300 if not failures else retry_delay(
                    failures, self.cfg.http.retry_first_seconds,
                    min(self.cfg.http.retry_max_seconds, self.adapter.retry_max_seconds), rand=lambda: 0.5))
            self.board.report("probes", Assessment(Level.NORMAL, "Fine") if self.fake.internet else Assessment(
                Level.CRITICAL, "Can't reach the internet", flags=frozenset({INTERNET_DOWN})))
            candidate, _ = score_overall(alerting_views(self.board.views()), self.cfg.scoring)
            before = self.tracker.current.level
            self.tracker.update(candidate, self.fake.now)
            now = self.tracker.current
            if before == Overall.OFFLINE and now.level != before:
                self.poll_at = self.fake.now  # the internet is back: every source looks again
            if alert := self.policy.update(now.level, now.reason, self.fake.now, drivers=now.drivers, summary=now.summary):
                self.sent.append((alert.kind, alert.level.value))
            self.fake.now += self.cfg.scoring.evaluate_every_seconds
        return seen(self.adapter).level.value


    def restart(self, down: float = 1) -> None:
        """Stop sitrep, and start it again this many minutes later with the same database."""
        old, told, cfg = self.adapter.ctx, self.policy, self.cfg.alerts
        self.fake.now += down * MIN
        self.board = StatusBoard(old.db, old.clock)
        self.adapter = AemoAdapter(AdapterContext(old.config, old.db, self.board, old.http, old.clock), SETTINGS)
        self.adapter.register()
        self.adapter.figures_per_poll = 1
        self.board.register("probes", "Your connection", Category.CONNECTIVITY, None, stale_after=300)
        self.tracker = OverallTracker(self.cfg.scoring, self.fake.now)
        self.policy = AlertPolicy(cfg, told.told, told.told_at, started_at=self.fake.now, alerted={
            key: at for key, at in told.alerted.items() if self.fake.now - at < cfg.repeat_after_minutes * MIN})
        self.poll_at = self.fake.now


RAISED = ("raised", "critical")
ALL_CLEAR = ("lowered", "normal")


@pytest.fixture
def phone(fake, make_adapter):
    adapter, _ = make_adapter()
    adapter.figures_per_poll = 1  # the chart for today doesn't matter here
    return Phone(adapter, fake)


async def test_an_lor3_and_its_end_reach_the_phone(fake, phone):
    await phone.wait(10)
    fake.add_notice(145870, fake.now, *LOR3)
    assert await phone.wait(60) == "critical" and phone.sent == [RAISED]
    fake.add_notice(145871, fake.now, *CANCELLED)
    assert await phone.wait(60) == "normal" and phone.sent == [RAISED, ALL_CLEAR]


@pytest.mark.parametrize("warning, level, sent", [(LOR3, "critical", [RAISED]), (LOR2, "elevated", [])], ids=["LOR3", "LOR2"])
async def test_one_unreadable_notice_and_no_figures_dont_hide_a_warning(fake, phone, warning, level, sent):
    await phone.wait(10)
    fake.broken["DispatchIS_Reports"] = fake.broken["R145870"] = httpx.Response(503)
    fake.add_notice(145870, fake.now, "RESERVE NOTICE", "Something routine in the QLD region")
    fake.add_notice(145871, fake.now, *warning)
    assert await phone.wait(10) == level and phone.sent == sent


@pytest.mark.parametrize("part", ["Market_Notice", "/"], ids=["only the notices", "everything"])
async def test_an_lor3_isnt_over_because_aemo_went_quiet(fake, phone, part):
    await phone.wait(10)
    fake.add_notice(145870, fake.now, *LOR3)
    await phone.wait(10)
    fake.broken[part] = httpx.Response(503)
    assert await phone.wait(90) == "critical"
    assert "can't read AEMO's supply warnings (HTTP 503)" in seen(phone.adapter).reason
    fake.now += 10 * 3600
    assert await phone.wait(10) == "critical" and phone.sent == [RAISED]
    fake.now += 3600
    assert await phone.wait(60) in ("frozen", "failing")  # but not for ever
    assert phone.sent == [RAISED, ALL_CLEAR]


SUSPENSION = ("MARKET SUSPENSION", "Declaration of Market Suspension in the NSW region")


@pytest.mark.parametrize("part, resumed, after", [
    ("Market_Notice", True, "frozen"), ("Market_Notice", False, "critical"), ("/", True, "failing"),
], ids=["only the notices, resumed", "only the notices, still suspended", "everything"])
async def test_a_suspended_market_isnt_held_for_days_when_aemo_goes_quiet(fake, phone, part, resumed, after):
    end = fake.now + 60 * MIN if resumed else float("inf")
    fake.suspended = lambda ts: ts < end
    fake.add_notice(145870, fake.now, *SUSPENSION)
    assert await phone.wait(10) == "critical"
    fake.broken[part] = httpx.Response(503)
    await phone.wait(90)
    fake.now += 10 * 3600
    assert await phone.wait(10) == "critical" and phone.sent == [RAISED]
    fake.now += 3600
    assert await phone.wait(60) == after
    assert phone.sent == ([RAISED] if after == "critical" else [RAISED, ALL_CLEAR])


async def test_a_suspension_known_only_from_the_market_flag_is_held_too(fake, phone):
    fake.suspended = lambda ts: True
    assert await phone.wait(10) == "critical"
    fake.broken["/"] = httpx.Response(503)
    await phone.wait(90)
    fake.now += 9 * 3600
    assert await phone.wait(10) == "critical" and phone.sent == [RAISED]
    fake.now += 2 * 3600
    assert await phone.wait(60) == "failing" and phone.sent == [RAISED, ALL_CLEAR]


async def test_going_quiet_doesnt_bring_back_an_old_market_flag(fake, phone):
    fake.suspended = lambda ts: True
    assert await phone.wait(10) == "critical"
    fake.broken["DispatchIS_Reports"] = httpx.Response(503)
    assert await phone.wait(120) == "frozen" and phone.sent == [RAISED, ALL_CLEAR]
    fake.broken["/"] = httpx.Response(503)
    assert await phone.wait(60) == "failing" and phone.sent == [RAISED, ALL_CLEAR]


async def test_nothing_is_held_for_a_quiet_grid_or_an_elevated_one(fake, phone):
    fake.add_notice(145870, fake.now, *LOR2)
    assert await phone.wait(10) == "elevated"
    fake.broken["/"] = httpx.Response(503)
    assert await phone.wait(20) == "failing" and phone.sent == []


async def test_an_lor3_read_late_still_reaches_the_phone(fake, phone):
    await phone.wait(1)
    fake.add_notice(145870, fake.now, *LOR3)
    fake.broken["Market_Notice"] = httpx.Response(503)
    await phone.wait(40)
    assert phone.sent == []
    fake.broken.clear()
    assert await phone.wait(10) == "critical" and phone.sent == [RAISED]


@pytest.mark.parametrize("age, alerts", [(40, True), (59, True), (70, False)])
async def test_only_a_recent_lor3_alerts_when_sitrep_starts(fake, make_adapter, age, alerts):
    fake.add_notice(145870, NOW - age * MIN, *LOR3)
    adapter, _ = make_adapter()
    assert (await look(adapter, fake)).level == Level.CRITICAL
    assert overall(adapter) == ("critical", alerts)


async def test_an_lor3_cancelled_while_your_internet_was_down_isnt_announced(fake, phone):
    await phone.wait(10)
    fake.add_notice(145870, fake.now, *LOR3)
    await phone.wait(20)
    fake.internet = False
    await phone.wait(30)
    fake.add_notice(145871, fake.now, *CANCELLED)
    await phone.wait(32)  # it comes back between two of sitrep's checks
    fake.internet = True
    assert await phone.wait(60) == "normal" and phone.sent == [RAISED, ("summary", "normal")]


@pytest.mark.parametrize("nemweb", [True, False], ids=["NEMWeb fine", "NEMWeb still down"])
async def test_an_lor3_still_on_after_your_internet_was_down_is(fake, phone, nemweb):
    await phone.wait(10)
    fake.add_notice(145870, fake.now, *LOR3)
    await phone.wait(20)
    fake.internet = False
    await phone.wait(62)
    fake.internet = True
    if not nemweb:
        fake.broken["/"] = httpx.Response(503)
    assert await phone.wait(60) == "critical" and phone.sent == [RAISED, ("summary", "critical")]


async def test_a_suspension_whose_notice_is_read_late_isnt_called_over(fake, phone):
    await phone.wait(10)
    fake.broken["Market_Notice"] = httpx.Response(503)
    fake.suspended = lambda ts: True
    fake.add_notice(145870, fake.now, *SUSPENSION)
    assert await phone.wait(75) == "critical" and phone.sent == [RAISED]  # from the market flag
    fake.broken.clear()
    assert await phone.wait(90) == "critical" and phone.sent == [RAISED]


async def test_a_new_lor3_read_late_isnt_called_over(fake, phone):
    await phone.wait(10)
    fake.add_notice(145870, fake.now, *LOR3)
    await phone.wait(20)
    fake.broken["Market_Notice"] = httpx.Response(503)
    fake.add_notice(145871, fake.now + 10 * MIN, *CANCELLED)
    fake.add_notice(145872, fake.now + 25 * MIN, *LOR3)
    await phone.wait(95)
    fake.broken.clear()
    assert await phone.wait(90) == "critical" and phone.sent == [RAISED]
    fake.add_notice(145873, fake.now, *CANCELLED)
    assert await phone.wait(60) == "normal" and phone.sent == [RAISED, ALL_CLEAR]


async def test_a_suspension_of_over_a_week_isnt_called_over_by_housekeeping(fake, phone):
    fake.suspended = lambda ts: True
    fake.add_notice(145870, fake.now, *SUSPENSION)
    db = phone.adapter.ctx.db
    for day in range(9):  # as long as June 2022's
        fake.add_notice(145871 + day, fake.now, "NEM SYSTEMS", "Something routine")
        assert await phone.wait(10) == "critical"
        fake.now += 86400
        db.cleanup(fake.now, phone.cfg.storage)
    assert await phone.wait(60) == "critical" and phone.sent == [RAISED]


async def test_the_end_of_a_suspension_is_read_after_a_long_gap(fake, phone):
    fake.add_notice(145870, fake.now, *SUSPENSION)
    assert await phone.wait(10) == "critical"
    fake.broken["/"] = httpx.Response(503)
    fake.add_notice(145871, fake.now + 20 * 3600, "MARKET SUSPENSION", "Resumption of the market in the NSW region")
    await phone.wait(30)
    fake.now += int(2.5 * 86400)
    fake.add_notice(145872, fake.now, "NEM SYSTEMS", "Something routine")
    await phone.wait(90)
    fake.broken.clear()
    assert await phone.wait(60) == "normal" and phone.sent == [RAISED, ALL_CLEAR]


def routine(fake, first_id: int, start: float, end: float, a_day: int = 60) -> int:
    """Ordinary notices, as many a day as AEMO issues in a busy week. Returns the next free id."""
    while start < end:
        fake.add_notice(first_id, start, "NEM SYSTEMS", "Something routine")
        first_id, start = first_id + 1, start + 86400 / a_day
    return first_id


async def test_a_long_gap_with_many_notices_doesnt_bring_back_a_suspension(fake, phone):
    start = fake.now
    fake.add_notice(145870, start, *SUSPENSION)
    assert await phone.wait(10) == "critical"
    fake.broken["/"] = httpx.Response(503)
    await phone.wait(13 * 60)
    assert phone.sent == [RAISED, ALL_CLEAR]
    resumed = routine(fake, 145871, start, start + 86400)
    fake.add_notice(resumed, start + 86400, "MARKET SUSPENSION", "Resumption of the market in the NSW region")
    fake.now = start + 5 * 86400  # more notices than it reads in one check
    routine(fake, resumed + 1, start + 86400, fake.now)
    fake.broken.clear()
    assert await phone.wait(60) == "normal" and phone.sent == [RAISED, ALL_CLEAR]


async def test_catching_up_after_weeks_doesnt_go_on_for_ever(fake, make_adapter):
    adapter, _ = make_adapter()
    await look(adapter, fake)
    routine(fake, 146000, fake.now, fake.now + 20 * 86400)
    fake.now += 20 * 86400
    assert (await look(adapter, fake)).level == Level.NORMAL
    fake.requests.clear()
    await look(adapter, fake, minutes=5)
    assert not any("MKTNOTICE" in p for p in fake.paths())


async def test_one_notice_that_can_never_be_read_doesnt_mean_reading_the_rest_again(fake, make_adapter):
    adapter, _ = make_adapter()
    await look(adapter, fake)
    fake.broken["R146000"] = httpx.Response(404)
    next_id = 146000
    for day in range(4):
        next_id = routine(fake, next_id, fake.now, fake.now + 86400)
        fake.now += 86400
        await look(adapter, fake)  # reads the day's notices
        fake.requests.clear()
        view = await look(adapter, fake, minutes=5)
        assert sum("MKTNOTICE" in p for p in fake.paths()) == (1 if day < 1 else 0)
    assert view.level == Level.NORMAL


async def test_a_suspension_the_market_flag_confirmed_later_is_held_from_then(fake, phone):
    fake.suspended = lambda ts: True
    fake.add_notice(145870, fake.now, *SUSPENSION)
    await phone.wait(10)
    fake.broken["Market_Notice"] = httpx.Response(503)
    await phone.wait(10)
    fake.now += 11 * 3600
    assert await phone.wait(10) == "critical"  # the figures still say so
    fake.broken["/"] = httpx.Response(503)
    await phone.wait(60)
    fake.now += 10 * 3600
    assert await phone.wait(10) == "critical" and phone.sent == [RAISED]
    fake.now += 3600
    assert await phone.wait(60) == "failing" and phone.sent == [RAISED, ALL_CLEAR]


async def test_a_suspension_isnt_held_once_the_last_figures_say_its_over(fake, phone):
    end = fake.now + 30 * MIN
    fake.suspended = lambda ts: ts < end
    fake.broken["Market_Notice"] = httpx.Response(503)
    assert await phone.wait(10) == "critical"
    fake.broken["DispatchIS_Reports"] = httpx.Response(503)
    assert await phone.wait(60) == "critical"
    del fake.broken["DispatchIS_Reports"]
    fake.newest = end + 5 * MIN - end % 300  # NEMWeb answers again, but its newest figures are old
    assert await phone.wait(60) != "critical" and phone.sent == [RAISED, ALL_CLEAR]


async def test_an_old_market_flag_doesnt_outlast_the_notice_that_ended_it(fake, phone):
    await phone.wait(10)
    end = fake.now + 30 * MIN
    fake.broken["/"] = httpx.Response(503)
    fake.suspended = lambda ts: ts <= end
    fake.add_notice(145870, fake.now + 5 * MIN, *SUSPENSION)
    fake.add_notice(145871, end + 2 * MIN, "MARKET SUSPENSION", "Resumption of the market in the NSW region")
    await phone.wait(33)
    fake.broken.clear()
    fake.newest = end - end % 300  # the figures are stuck at the last ones that say it's suspended
    assert await phone.wait(15) == "normal" and phone.sent == []


@pytest.mark.parametrize("flag_lasts", [6, 90])
async def test_the_end_of_a_suspension_that_was_old_when_sitrep_started_isnt_news(fake, phone, flag_lasts):
    end = fake.now + 60 * MIN
    fake.suspended = lambda ts: ts < end + flag_lasts * MIN
    fake.add_notice(145870, fake.now - 3 * 3600, *SUSPENSION)
    assert await phone.wait(60) == "critical" and phone.sent == []
    # AEMO can announce the end hours ahead, as it did in June 2022.
    fake.add_notice(145871, end, "MARKET SUSPENSION", "Resumption of the market in the NSW region")
    assert await phone.wait(120) == "normal" and phone.sent == []


async def test_a_suspension_counts_when_only_the_newest_figures_cant_be_read(fake, phone):
    await phone.wait(10)
    phone.adapter.figures_per_poll = 12
    fake.broken["Market_Notice"] = httpx.Response(503)
    fake.suspended = lambda ts: True
    for _ in range(12):
        newest = f"DISPATCHIS_{stamp(fake.now - fake.now % 300 + 300, '%Y%m%d%H%M')}"
        fake.broken[newest] = httpx.Response(503)
        await phone.wait(5)
        del fake.broken[newest]
    assert phone.sent == [RAISED]


async def test_a_suspension_isnt_over_because_its_notice_cant_be_read(fake, phone):
    await phone.wait(10)
    fake.suspended = lambda ts: True
    fake.broken["Market_Notice"] = httpx.Response(503)
    fake.add_notice(145870, fake.now, *SUSPENSION)
    assert await phone.wait(30) == "critical"
    fake.broken["DispatchIS_Reports"] = httpx.Response(503)
    await phone.wait(10)
    del fake.broken["Market_Notice"]
    fake.broken["R145870"] = httpx.Response(503)  # the list is back, but not the notice that matters
    assert await phone.wait(120) == "critical" and phone.sent == [RAISED]


async def test_sitrep_looks_again_in_time_after_a_long_outage(fake, phone):
    await phone.wait(10)
    fake.broken["/"] = httpx.Response(503)
    await phone.wait(150)
    fake.add_notice(145870, fake.now, *LOR3)
    await phone.wait(50)
    fake.broken.clear()
    assert await phone.wait(9) == "critical" and phone.sent == [RAISED]


async def test_a_new_lor3_read_late_doesnt_inherit_the_last_ones_alert(fake, phone):
    """Not after a normal end, and not after an outage long enough for the hold to end."""
    await phone.wait(10)
    fake.add_notice(145870, fake.now, *LOR3)
    await phone.wait(20)
    fake.add_notice(145871, fake.now, *CANCELLED)
    assert await phone.wait(60) == "normal" and phone.sent == [RAISED, ALL_CLEAR]
    fake.broken["Market_Notice"] = httpx.Response(503)
    fake.add_notice(145872, fake.now, *LOR3)
    await phone.wait(70)
    fake.broken.clear()
    assert await phone.wait(20) == "critical" and phone.sent == [RAISED, ALL_CLEAR]

    fake.add_notice(145873, fake.now, *CANCELLED)
    await phone.wait(60)
    fake.add_notice(145874, fake.now, *LOR3)
    await phone.wait(10)
    assert phone.sent == [RAISED, ALL_CLEAR, RAISED]
    fake.broken["/"] = httpx.Response(503)
    await phone.wait(14 * 60)
    fake.add_notice(145875, fake.now, *CANCELLED)
    fake.add_notice(145876, fake.now + MIN, *LOR3)
    await phone.wait(3 * 60)
    fake.broken.clear()
    assert await phone.wait(20) == "critical" and phone.sent == [RAISED, ALL_CLEAR] * 2


@pytest.mark.parametrize("list_down", [0, 10], ids=["NEMWeb fine", "the notices down at first"])
@pytest.mark.parametrize("warning", ["suspension", "LOR3"])
async def test_a_restart_doesnt_call_a_warning_over(fake, phone, warning, list_down):
    await phone.wait(10)
    if warning == "LOR3":
        fake.add_notice(145870, fake.now, *LOR3)
        await phone.wait(10)
    fake.broken["Market_Notice"] = httpx.Response(503)
    if warning == "LOR3":
        fake.add_notice(145871, fake.now, *CANCELLED)
        fake.add_notice(145872, fake.now + MIN, *LOR3)
    else:
        fake.suspended = lambda ts: True
        fake.add_notice(145870, fake.now, *SUSPENSION)
    await phone.wait(75)
    fake.broken.clear()
    assert await phone.wait(60) == "critical" and phone.sent == [RAISED]
    if list_down:  # and a second restart before they're back
        fake.broken["Market_Notice"] = httpx.Response(503)
        phone.restart()
        await phone.wait(5)
    phone.restart()
    await phone.wait(list_down)
    fake.broken.clear()
    assert await phone.wait(120) == "critical" and ALL_CLEAR not in phone.sent
    assert overall(phone.adapter) == ("critical", True)


async def test_a_restart_doesnt_bring_back_a_warning_that_has_ended(fake, phone):
    await phone.wait(10)
    fake.add_notice(145870, fake.now, *LOR3)
    await phone.wait(30)
    fake.add_notice(145871, fake.now, *CANCELLED)
    await phone.wait(90)
    assert phone.sent == [RAISED, ALL_CLEAR]
    fake.broken["R145871"] = httpx.Response(503)
    phone.restart()
    assert await phone.wait(9) == "critical"  # it can't tell yet, and says a notice is missing
    assert "can't read AEMO's supply warnings (1 of 1 new notices: HTTP 503)" in seen(phone.adapter).reason
    fake.broken.clear()
    assert await phone.wait(90) == "normal" and phone.sent == [RAISED, ALL_CLEAR]


async def test_an_update_read_late_doesnt_cancel_the_alert(fake, phone):
    await phone.wait(10)
    fake.add_notice(145870, fake.now, *LOR3)
    await phone.wait(10)
    fake.broken["Market_Notice"] = httpx.Response(503)
    fake.add_notice(145871, fake.now + MIN, LOR3[0], f"Update - {LOR3[1]}")
    await phone.wait(75)
    fake.broken.clear()
    assert await phone.wait(120) == "critical" and phone.sent == [RAISED]


async def test_a_restart_doesnt_forget_that_a_warning_could_alert(fake, make_adapter):
    adapter, _ = make_adapter()
    fake.add_notice(145870, NOW - MIN, *LOR3)
    await look(adapter, fake)
    fake.add_notice(145871, NOW + MIN, LOR3[0], f"Update - {LOR3[1]}")
    fake.now += 90 * MIN
    again = AemoAdapter(adapter.ctx, SETTINGS)  # the same database
    assert (await look(again, fake)).level == Level.CRITICAL
    assert overall(again) == ("critical", True)


@pytest.mark.parametrize("restart", ["long before", "just before AEMO is back"])
async def test_a_restart_doesnt_silence_a_warning_that_outlasts_a_long_outage(fake, phone, restart):
    fake.suspended = lambda ts: True
    fake.add_notice(145870, fake.now, *SUSPENSION)
    await phone.wait(60)
    if restart == "long before":
        phone.restart()
        await phone.wait(60)
    fake.broken["/"] = httpx.Response(503)
    await phone.wait(60)
    fake.now += 12 * 3600
    await phone.wait(60)
    assert phone.sent[-1] == ALL_CLEAR  # it's held for 12 hours, and then sitrep can't tell
    if restart != "long before":
        phone.restart()
        await phone.wait(5)
    fake.broken.clear()
    assert await phone.wait(20) == "critical" and phone.sent[-1] == RAISED


async def test_an_ended_warning_isnt_remembered_because_a_notice_cant_be_read(fake, phone):
    await phone.wait(10)
    fake.add_notice(145870, fake.now, *LOR3)
    fake.add_notice(145871, fake.now, "NEM SYSTEMS", "Something routine")
    fake.broken["R145871"] = httpx.Response(404)  # one that never can be
    await phone.wait(10)
    phone.restart()
    await phone.wait(20)
    fake.add_notice(145872, fake.now, *CANCELLED)
    await phone.wait(60)
    assert phone.sent[-1] == ALL_CLEAR
    sent = list(phone.sent)
    fake.broken["Market_Notice"] = httpx.Response(503)
    fake.add_notice(145873, fake.now, *LOR3)
    await phone.wait(70)
    del fake.broken["Market_Notice"]
    assert await phone.wait(20) == "critical" and phone.sent == sent  # a new one, read too late to alert


async def test_a_restart_while_aemo_is_down_doesnt_announce_an_old_suspension(fake, phone):
    fake.suspended = lambda ts: True
    fake.add_notice(145870, fake.now - 3 * 3600, *SUSPENSION)
    assert await phone.wait(60) == "critical" and phone.sent == []
    fake.broken["/"] = httpx.Response(503)
    phone.restart()
    await phone.wait(10)
    fake.broken["Market_Notice"] = fake.broken.pop("/")  # the figures come back first
    assert await phone.wait(30) == "critical" and phone.sent == []


@pytest.mark.parametrize("saved", ["{", "null", "[]", '"x"', "3"])
async def test_a_damaged_saved_value_doesnt_matter(fake, make_adapter, saved):
    adapter, db = make_adapter()
    db.kv_set("aemo:on", saved)
    fake.add_notice(145870, NOW - MIN, *LOR3)
    again = AemoAdapter(adapter.ctx, SETTINGS)
    assert (await look(again, fake)).level == Level.CRITICAL and overall(again) == ("critical", True)
    assert json.loads(db.kv_get("aemo:on")) == {"aemo:lor3:NSW1": True}


async def test_updating_sitrep_during_a_warning_doesnt_lose_it(fake, phone):
    await phone.wait(10)
    fake.add_notice(145870, fake.now, *LOR3)
    assert await phone.wait(100) == "critical"
    db = phone.adapter.ctx.db
    db.execute("DELETE FROM kv WHERE key = 'aemo:on'")  # older versions didn't save which warnings were on
    phone.restart()
    assert await phone.wait(90) == "critical" and ALL_CLEAR not in phone.sent


async def test_an_lor3_that_outlasts_a_long_outage_is_announced_again(fake, phone):
    await phone.wait(10)
    fake.add_notice(145870, fake.now, *LOR3)
    await phone.wait(10)
    fake.broken["/"] = httpx.Response(503)
    await phone.wait(60)
    fake.add_notice(145871, fake.now + 6 * 3600, LOR3[0], f"Update - {LOR3[1]}")
    fake.now += 12 * 3600
    await phone.wait(60)
    assert phone.sent == [RAISED, ALL_CLEAR]  # it's held for 12 hours, and then sitrep can't tell
    fake.broken.clear()
    assert await phone.wait(10) == "critical" and phone.sent == [RAISED, ALL_CLEAR, RAISED]


async def test_a_fresh_update_to_a_warning_from_before_the_start_alerts(fake, phone):
    fake.add_notice(145870, NOW - 3 * 3600, *LOR3)
    assert await phone.wait(10) == "critical" and phone.sent == []
    fake.add_notice(145871, fake.now, LOR3[0], f"Update - {LOR3[1]}")
    await phone.wait(10)
    assert phone.sent == [RAISED]


async def test_critical_doesnt_flicker_as_the_figures_age(fake, phone):
    await phone.wait(1)
    fake.add_notice(145870, fake.now, *LOR3)
    await phone.wait(10)
    fake.broken["Market_Notice"] = httpx.Response(503)
    fake.newest = fake.now - fake.now % 300  # NEMWeb still answers, but publishes no more figures
    assert [await phone.wait(1) for _ in range(40)] == ["critical"] * 40


async def test_an_old_market_flag_doesnt_count_once_the_figures_stop(fake, make_adapter):
    suspended = zipped(dispatch_with(SETTLEMENTDATE="2026/10/29 15:05:00", MARKETSUSPENDEDFLAG=1))
    fake.broken["PUBLIC_DISPATCHIS_202610291505"] = httpx.Response(200, content=suspended)
    fake.newest = NOW - MIN + 300
    adapter, _ = make_adapter()
    assert (await look(adapter, fake)).level == Level.CRITICAL
    fake.broken["DispatchIS_Reports"] = httpx.Response(503)
    assert (await look(adapter, fake, minutes=5)).level == Level.CRITICAL  # one missed read isn't the end of it
    fake.now += 3 * 3600
    fake.add_notice(145870, fake.now, *LOR2)
    view = await look(adapter, fake)
    assert view.level == Level.ELEVATED and "suspended" not in view.reason

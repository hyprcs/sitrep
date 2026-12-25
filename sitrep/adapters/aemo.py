"""AEMO: the Australian Energy Market Operator, which runs the east-coast grid (the NEM).

Everything comes from NEMWeb (nemweb.com.au), AEMO's public file server, which needs
no key. Every 5 minutes sitrep reads two folders there:

- Market_Notice: AEMO's market notices, which carry its supply warnings. sitrep
  fetches the ones from the last day that it hasn't read yet;
- DispatchIS_Reports: each region's demand, price and market flags, one small zip file
  per 5 minutes. sitrep fetches the newest, and any from today that it's missing.

The two are read separately, so if one can't be read sitrep still judges by the other.
For the chart it also reads the days before today from AEMO's monthly demand file.

How it's judged, for your region (NSW unless you change it):

- critical: AEMO declares an actual LOR3 (not enough supply, so customers are
  being cut off), directs load shedding, or suspends the market;
- elevated: an actual LOR2 (one big failure away from load shedding), capped
  prices after a long run of extreme ones, a "significant power system event",
  or demand falling 25% or more within about half an hour, which usually means a
  large area has lost power;
- elsewhere in the NEM, an actual LOR3, load shedding or a suspended market is
  elevated;
- AEMO's forecasts (such as a forecast LOR3) are shown but never raise the level.

Prices are shown but not judged: price spikes are routine on hot evenings.

AEMO is in the "stress" category. "Normal" needs both halves: if the figures stop
moving on, or the notices can't be read, for longer than content_age_budget_minutes (20
by default), a quiet source shows as frozen instead. A warning already in force needs
only one of them, and a critical one still counts for up to HOLD_HOURS when NEMWeb stops
answering altogether: going quiet during an emergency doesn't mean it's over. (Not while
your own internet is down: sitrep looks again as soon as it's back.) A notice sitrep
first sees more than alert_recency_minutes (60) after AEMO issued it still shows, but
can't raise an alert. Which warnings are on, and whether they could alert, is saved. After
a restart, one that's still on can then still alert once AEMO's notices can be read, and
one that has ended isn't announced again.

AEMO's timestamps are "market time", which is AEST (UTC+10) all year round.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import re
import zipfile
import zlib
from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Container, Iterable

import httpx
from pydantic import Field

from ..models import INTERNET_DOWN, Assessment, Category, Level, Signal, national
from ..util import format_duration
from .base import AdapterContext, PollingAdapter, PollingSettings, SourceError, describe_error, retry_after_seconds

MARKET_TIME = timezone(timedelta(hours=10))
STEP = 300  # AEMO's figures are for 5-minute intervals


@dataclass(frozen=True)
class Region:
    id: str
    name: str
    pattern: re.Pattern[str]  # how notices write the region's name


REGIONS = {
    r.id: r
    for r in (
        Region("NSW1", "NSW", re.compile(r"\b(?:NSW1?|New South Wales)\b", re.IGNORECASE)),
        Region("QLD1", "Queensland", re.compile(r"\b(?:QLD1?|Queensland)\b", re.IGNORECASE)),
        Region("VIC1", "Victoria", re.compile(r"\b(?:VIC1?|Victorian?)\b", re.IGNORECASE)),
        # "SA" only in capitals, so the word "sa" in some other sense can't match.
        Region("SA1", "South Australia", re.compile(r"\bSA1?\b|\b(?i:South Australian?)\b")),
        Region("TAS1", "Tasmania", re.compile(r"\b(?:TAS1?|Tasmanian?)\b", re.IGNORECASE)),
    )
}


class AemoSettings(PollingSettings):
    interval_seconds: float = 300
    # Supply warnings last for hours, so one that sitrep reads late is still worth an alert.
    alert_recency_minutes: float | None = 60
    notices_url: str = "https://nemweb.com.au/Reports/Current/Market_Notice/"
    figures_url: str = "https://nemweb.com.au/Reports/Current/DispatchIS_Reports/"
    history_url: str = "https://nemweb.com.au/Reports/CURRENT/WebData/NEM/PRICEANDDEMAND/"
    # Your region: NSW1, QLD1, VIC1, SA1 or TAS1.
    region: str = Field("NSW1", pattern=r"^(NSW1|QLD1|VIC1|SA1|TAS1)$")
    # Notices from this far back are shown, and fetched when sitrep starts (rounded up to
    # whole days). Two busy days in December 2026 had 162.
    notice_hours: float = 24
    backfill_max_notices: int = Field(200, ge=10)
    # Demand falling by this share (compared with the highest reading in the half hour
    # before) for 10 minutes running is elevated, and stays so for drop_hold_minutes.
    demand_drop: float = Field(0.25, gt=0, lt=1)
    drop_hold_minutes: float = 60
    # Below this much demand, swings are too large in proportion to mean anything
    # (South Australia at midday, for example).
    demand_min_mw: float = 1000
    show_notices: int = Field(8, ge=1)


def market_time(text: str) -> float:
    """'2026/10/29 15:00:00' (AEMO market time) as a Unix timestamp."""
    return datetime.fromisoformat(text.strip().replace("/", "-")).replace(tzinfo=MARKET_TIME).timestamp()


def market_day(ts: float) -> str:
    """The market-time date of a timestamp, as NEMWeb writes it in file names: '20261029'."""
    return datetime.fromtimestamp(ts, MARKET_TIME).strftime("%Y%m%d")


def day_start(ts: float) -> float:
    """Midnight (market time) at the start of a timestamp's day."""
    return datetime.strptime(market_day(ts), "%Y%m%d").replace(tzinfo=MARKET_TIME).timestamp()


# --- Market notices ---


@dataclass(frozen=True)
class Notice:
    id: int
    time: float  # when AEMO issued it
    type: str  # AEMO's notice type, such as "RESERVE NOTICE"
    title: str
    body: str
    regions: tuple[str, ...]  # region ids the notice is about


def notice_regions(title: str, body: str) -> tuple[str, ...]:
    """The regions a notice is about: the ones its title names, or failing that its text."""
    for text in (title, body):
        found = tuple(r.id for r in REGIONS.values() if r.pattern.search(text))
        if found:
            return found
    return ()


def make_notice(notice_id: int, time: float, type_: str, title: str, body: str) -> Notice:
    title = re.sub(r"\s+", " ", title).strip()
    body = body.replace("\r\n", "\n").strip()
    return Notice(notice_id, time, type_.strip().upper(), title, body, notice_regions(title, body))


_FILE_FIELDS = {
    "id": re.compile(r"^Notice ID\s*:\s*(\d+)", re.MULTILINE),
    "type": re.compile(r"^Notice Type ID\s*:[ \t]*(.*)$", re.MULTILINE),
    "title": re.compile(r"^External Reference\s*:[ \t]*(.*)$", re.MULTILINE),
    "created": re.compile(r"^Creation Date\s*:\s*(\d{2}/\d{2}/\d{4})\s+(\d{2}:\d{2}:\d{2})", re.MULTILINE),
}
_FILE_BODY = re.compile(r"^Reason\s*:\s*$(.*?)^-{20,}\s*$\s*^END OF REPORT", re.MULTILINE | re.DOTALL)


def parse_notice_file(text: str) -> Notice:
    """One of NEMWeb's plain-text market notice files."""
    found = {name: pattern.search(text) for name, pattern in _FILE_FIELDS.items()}
    if not all(found.values()):
        missing = ", ".join(name for name, m in found.items() if not m)
        raise SourceError(f"A NEMWeb market notice is missing its {missing}")
    day, clock = found["created"].groups()
    created = datetime.strptime(f"{day} {clock}", "%d/%m/%Y %H:%M:%S").replace(tzinfo=MARKET_TIME)
    body = _FILE_BODY.search(text)
    return make_notice(
        int(found["id"].group(1)), created.timestamp(), found["type"].group(1),
        found["title"].group(1), body.group(1) if body else "",
    )


@dataclass(frozen=True)
class ListedNotice:
    id: int
    day: str  # market-time date from the file name, '20261029'
    url: str


_LISTING_ROW = re.compile(r'HREF="([^"]*?MKTNOTICE_(\d{8})\.R(\d+))"', re.IGNORECASE)


def parse_listing(html: str, base: str) -> list[ListedNotice]:
    """NEMWeb's directory page: one link per notice file."""
    root = httpx.URL(base)
    return [ListedNotice(int(n), day, str(root.join(href))) for href, day, n in _LISTING_ROW.findall(html)]


# What a notice says, as (condition, change). Conditions:
#   lor1, lor2, lor3   an actual Lack Of Reserve at that level
#   forecast_lor3      AEMO forecasts an LOR3 (it hasn't happened)
#   load_shed          AEMO has directed load shedding
#   suspension         the market is suspended
#   apc                administered pricing: prices capped after a run of extreme ones
#   significant_event  AEMO reports a "significant power system event"

_LOR_LEVEL = re.compile(r"\bLOR\s*([123])\b|\bLevel\s+([123])\b", re.IGNORECASE)


def _has(word: str, text: str) -> bool:
    return re.search(rf"\b{word}", text, re.IGNORECASE) is not None


def classify(notice: Notice) -> tuple[str, str] | None:
    """(condition, "start" or "end") for the notices sitrep tracks, otherwise None."""
    title = notice.title
    ending = _has("cancel", title)
    if notice.type == "RESERVE NOTICE":
        match = _LOR_LEVEL.search(title)
        if not match:
            return None  # a routine publication, such as "MT PASA PUBLICATION"
        level = int(match.group(1) or match.group(2))
        if _has("actual", title):
            return f"lor{level}", "end" if ending else "start"
        if _has("forecast", title) and level == 3:
            return "forecast_lor3", "end" if ending else "start"
        return None
    if notice.type == "LOAD SHED":
        return "load_shed", "end" if ending else "start"
    if notice.type == "LOAD RESTORE":
        return "load_shed", "end"
    if notice.type == "MARKET SUSPENSION":
        if _has("resumption", title):
            return "suspension", "end"
        if _has("declaration", title) and _has("suspension", title):
            return "suspension", "start"
        return None  # updates about prices during a suspension
    if notice.type == "ADMINISTERED PRICE CAP":
        if re.search(r"\bAP STARTED\b", title, re.IGNORECASE):
            return "apc", "start"
        if re.search(r"\bAP ENDED\b", title, re.IGNORECASE):
            return "apc", "end"
        return None
    if notice.type == "POWER SYSTEM EVENTS" and _has("significant", title):
        return "significant_event", "start"
    return None


# How long a condition counts with no further notice about it, in case sitrep missed
# the notice that ended it. A significant event has no "end" notice, so it simply fades.
CONDITION_HOURS = {
    "lor1": 12, "lor2": 12, "lor3": 12, "load_shed": 12,
    "forecast_lor3": 24, "apc": 26, "suspension": 14 * 24, "significant_event": 3,
}

LABELS = {
    "lor1": ("LOR1", "reserves are lower than AEMO likes"),
    "lor2": ("LOR2", "the grid is one big failure away from load shedding"),
    "lor3": ("LOR3", "there isn't enough supply, so some customers are being cut off"),
    "load_shed": ("Load shedding", "AEMO has told the networks to cut power to some customers"),
    "suspension": ("Market suspended", "AEMO has suspended the electricity market"),
    "apc": ("Prices capped", "prices are capped after a long run of extreme ones"),
    "significant_event": ("Power system event", "AEMO reported a significant power system event"),
    "forecast_lor3": ("Forecast LOR3", "AEMO forecasts a possible shortfall; nothing has happened yet"),
}

SEVERE = {"lor3", "load_shed", "suspension"}  # these count wherever they happen

# How long warnings still count on AEMO's last word, once sitrep can't read its notices.
HOLD_HOURS = 12

ON_KEY = "aemo:on"  # where the database keeps which warnings were on at the last check


def condition_level(name: str, home: bool) -> str:
    """How much a condition matters: a Level value, or "watch"/"info" for ones that don't count."""
    if home:
        if name in SEVERE:
            return Level.CRITICAL.value
        if name in ("lor2", "apc", "significant_event"):
            return Level.ELEVATED.value
        return "watch" if name == "forecast_lor3" else "info"
    return Level.ELEVATED.value if name in SEVERE else "info"


@dataclass
class Condition:
    name: str
    region: str
    since: float
    notice: Notice | None  # the latest notice about it; None when only a market flag says so
    level: str = "info"
    ids: tuple[int, ...] = ()  # every notice that has said it's on

    @property
    def key(self) -> str:
        return f"aemo:{self.name}:{self.region}"


def active_conditions(notices: Iterable[Notice], now: float) -> list[Condition]:
    """Conditions that AEMO has declared and not yet ended, read from its notices in order."""
    state: dict[tuple[str, str], Condition] = {}
    for notice in sorted(notices, key=lambda n: n.id):
        what = classify(notice)
        if not what or notice.time > now + 600:
            continue
        name, change = what
        for region in notice.regions:
            key = (name, region)
            if change == "end":
                state.pop(key, None)
            elif key in state:
                state[key].notice = notice
                state[key].ids += (notice.id,)
            else:
                state[key] = Condition(name, region, notice.time, notice, ids=(notice.id,))
    return [c for c in state.values() if now - c.notice.time <= CONDITION_HOURS[c.name] * 3600]


FLAG_MINUTES = 20  # a market flag older than this no longer says how things are now


def current_conditions(
    regions: dict[str, RegionNow], notices: list[Notice], home: str, now: float, listed_at: float | None,
    held: Container[str] = (),
) -> list[Condition]:
    """What's in force, worst first, going by AEMO's notices and its live market flags.

    listed_at is when sitrep last saw the list of notices. held is what was already on (as
    Condition.key), when the notices that would say it's over can't be read: its market flag
    then counts for HOLD_HOURS, like a notice does.
    """
    listed = listed_at is not None and now - listed_at <= HOLD_HOURS * 3600
    conditions = active_conditions(notices, now) if listed else []
    ended = {}  # when AEMO last said each thing was over
    for notice in sorted(notices, key=lambda n: n.id):
        if (what := classify(notice)) and what[1] == "end":
            ended.update({(what[0], region): notice.time for region in notice.regions})
    # The flags count even without a notice, but only while the figures they came with are current.
    for region in regions.values():
        flags = [("suspension", region.suspended), ("apc", region.apc and region.id == home)]
        for name, flagged in flags:
            found = Condition(name, region.id, region.at, None)
            limit = HOLD_HOURS * 3600 if found.key in held else FLAG_MINUTES * 60
            if (flagged and region.id in REGIONS and now - region.at <= limit
                    and region.at > ended.get((name, region.id), 0) and not any(c.key == found.key for c in conditions)):
                conditions.append(found)
    for c in conditions:
        c.level = condition_level(c.name, c.region == home)
    return sorted(conditions, key=lambda c: (LEVEL_ORDER[c.level], c.region != home, -c.since))


def notice_level(notice: Notice, home: str) -> str | None:
    """How the dashboard marks a notice, or None if it's routine and not worth showing."""
    what = classify(notice)
    if what:
        name, change = what
        if home in notice.regions:
            return condition_level(name, True) if change == "start" else "info"
        if name in SEVERE and notice.regions:
            return condition_level(name, False) if change == "start" else "info"
        return None
    # Not something sitrep scores, but worth seeing when it's about your region.
    if home in notice.regions and notice.type in ("POWER SYSTEM EVENTS", "MARKET INTERVENTION", "NEM SYSTEMS"):
        return "info"
    return None


_TYPE_LABELS = {"NEM SYSTEMS": "AEMO systems", "MARKET INTERVENTION": "Intervention", "POWER SYSTEM EVENTS": "Power system"}


def notice_label(notice: Notice) -> str:
    """A word or two for the dashboard's badge on a notice."""
    what = classify(notice)
    if what:
        name, change = what
        return LABELS[name][0] if change == "start" else "Ended"
    return _TYPE_LABELS.get(notice.type, "Notice")


_BOILERPLATE = re.compile(
    r"^(?:AEMO ELECTRICITY MARKET NOTICE\.?|Manager NEM Real Time Operations|AEMO Operations"
    r"|Refer (?:to )?(?:AEMO )?(?:Electricity )?Market Notice.*)$",
    re.IGNORECASE,
)


def notice_summary(notice: Notice, limit: int = 220) -> str:
    """The gist of a notice in a sentence or two, without AEMO's header, title and signature."""
    lines = []
    for line in (raw.strip() for raw in notice.body.splitlines()):
        heading = (line.isupper() and not any(ch.isdigit() for ch in line)) \
            or notice.title.casefold().startswith(line.casefold())
        if line and not heading and not _BOILERPLATE.match(line):
            lines.append(line)
    # AEMO wraps long sentences across lines, so a line only ends a sentence when the next starts a new one.
    text = ""
    for line, following in zip(lines, lines[1:] + [""]):
        ends = line[-1] in ".!?:" or not following[:1].isupper()
        text += f"{line}{'' if ends else '.'} "
    text = text.strip()
    if text and text[-1] not in ".!?:…":
        text += "."
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(",;:") + "…"


_REFERENCE = re.compile(r"\bNotice\s*(?:No\.?|ID|number)?\s*(\d{5,7})\b", re.IGNORECASE)


def worth_showing(notices: Iterable[Notice], home: str) -> list[tuple[Notice, str]]:
    """The notices the dashboard lists, oldest first, each with how it's marked.

    A notice that refers back to one already shown is shown too, so "SERVICE RESUMPTION"
    follows "SERVICE INTERRUPTION - NSW SCADA" even though it's only a general notice.
    """
    out: list[tuple[Notice, str]] = []
    shown: set[int] = set()
    for notice in sorted(notices, key=lambda n: n.id):
        mark = notice_level(notice, home)
        if not mark and any(int(ref) in shown for ref in _REFERENCE.findall(notice.body)):
            mark = "info"
        if mark:
            out.append((notice, mark))
            shown.add(notice.id)
    return out


# --- Demand and prices ---


@dataclass(frozen=True)
class RegionNow:
    id: str
    at: float  # the end of the 5-minute interval these figures are for
    demand: float | None  # MW drawn from the grid
    price: float | None  # $/MWh
    suspended: bool
    apc: bool


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


_DISPATCH_ROW = re.compile(r'HREF="([^"]*?PUBLIC_DISPATCHIS_(\d{12})_\d+\.zip)"', re.IGNORECASE)


def parse_dispatch_listing(html: str, base: str) -> dict[float, str]:
    """NEMWeb's page of 5-minute files: {the end of each interval: its file's address}."""
    root = httpx.URL(base)
    return {
        datetime.strptime(stamp, "%Y%m%d%H%M").replace(tzinfo=MARKET_TIME).timestamp(): str(root.join(href))
        for href, stamp in _DISPATCH_ROW.findall(html)
    }


MAX_UNZIPPED_BYTES = 5_000_000  # a 5-minute file is about 160 kB unzipped


def unzip(content: bytes) -> str:
    """The one file inside a NEMWeb zip, unzipped in memory, giving up if it's suspiciously big."""
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive, archive.open(archive.namelist()[0]) as file:
            data = file.read(MAX_UNZIPPED_BYTES + 1)
    except (zipfile.BadZipFile, zlib.error, EOFError, IndexError, RuntimeError) as exc:
        raise SourceError("NEMWeb sent a zip file that can't be opened") from exc
    if len(data) > MAX_UNZIPPED_BYTES:
        raise SourceError("NEMWeb sent a zip file that's far too big")
    return data.decode("utf-8", errors="replace")


def parse_dispatch(text: str) -> dict[str, RegionNow]:
    """Each region's figures, from the CSV inside one of NEMWeb's 5-minute files.

    The file holds several tables. A row starting with "I" names a table's columns and the
    "D" rows after it are its data, so columns are found by name, in case AEMO moves them.
    """
    columns: dict[str, list[str]] = {}
    found: dict[str, dict[str, str]] = {}
    for row in csv.reader(io.StringIO(text)):
        if row[1:2] != ["DISPATCH"] or row[2:3] not in (["PRICE"], ["REGIONSUM"]):
            continue
        if row[0] == "I":
            columns[row[2]] = row
        elif row[0] == "D":
            values = dict(zip(columns.get(row[2], []), row))
            # When AEMO steps in, it works each interval out twice; prices come from run 0.
            if _number(values.get("INTERVENTION")) == 0:
                found.setdefault(values.get("REGIONID", ""), {}).update(values)
    regions = {}
    for region, values in found.items():
        try:
            regions[region] = RegionNow(
                id=region,
                at=market_time(values["SETTLEMENTDATE"]),
                demand=_number(values.get("TOTALDEMAND")),
                price=_number(values.get("RRP")),
                suspended=_number(values.get("MARKETSUSPENDEDFLAG")) == 1,
                # A set of bits: 1 means prices are capped, and others can be set as well.
                apc=int(_number(values.get("APCFLAG")) or 0) & 1 == 1,
            )
        except (KeyError, ValueError):
            continue
    return regions


def parse_history(text: str, region: str) -> dict[float, tuple[float, float | None]]:
    """One of AEMO's monthly demand files, or just the end of one: {interval end: (demand MW, price $/MWh)}.

    Its columns are region, time, demand, price and period type. The end of a file starts
    partway through a row, which is skipped because it doesn't fit.
    """
    out = {}
    for row in csv.reader(io.StringIO(text)):
        if len(row) == 5 and row[0] == region and (demand := _number(row[2])) is not None:
            out[market_time(row[1])] = (demand, _number(row[3]))
    return out


@dataclass(frozen=True)
class Drop:
    at: float  # the interval it was spotted at
    before: float  # the highest demand in the half hour before, MW
    after: float  # demand over the 10 minutes since, MW (the higher of two readings)

    @property
    def share(self) -> float:
        return 1 - self.after / self.before


def find_drop(history: dict[float, tuple[float, float | None]], s: AemoSettings, now: float) -> Drop | None:
    """The biggest sudden fall in demand in the last drop_hold_minutes, if any was big enough.

    Two readings in a row (10 minutes) must both be at least demand_drop below the highest
    reading in the half hour before them, so one odd reading can't set it off. On real
    data, clouds passing over rooftop solar moved NSW demand by up to 18.3% this way
    between October and December 2026; the tower collapse in Victoria on 13 February 2024
    moved it by 26%.
    """
    best = None
    for at in sorted(t for t in history if now - s.drop_hold_minutes * 60 <= t <= now + STEP):
        latest = [history.get(at - k * STEP) for k in range(2)]
        before = [history.get(at - k * STEP) for k in range(2, 8)]
        if None in latest or sum(b is not None for b in before) < 4:
            continue  # not enough readings to judge
        peak = max(b[0] for b in before if b)
        after = max(r[0] for r in latest)
        if peak < s.demand_min_mw:
            continue
        drop = Drop(at, peak, after)
        if drop.share >= s.demand_drop and (best is None or drop.share > best.share):
            best = drop
    return best


def chart(history: dict[float, tuple[float, float | None]], latest: float, hours: float = 24) -> dict[str, Any] | None:
    """Demand over the last day, with the same time the day before, at 5-minute steps."""
    n = int(hours * 3600 / STEP)
    start = latest - (n - 1) * STEP
    today = [history.get(start + i * STEP) for i in range(n)]
    if sum(v is not None for v in today) < 2:
        return None
    yesterday = [history.get(start + i * STEP - 86400) for i in range(n)]
    return {
        "from": start,
        "step": STEP,
        "today": [round(v[0]) if v else None for v in today],
        "yesterday": [round(v[0]) if v else None for v in yesterday],
        "price": [round(v[1], 2) if v and v[1] is not None else None for v in today],
    }


# --- Judging ---


def mw(value: float) -> str:
    return f"{value:,.0f} MW"


def dollars(value: float) -> str:
    return f"{'−' if value < 0 else ''}${abs(value):,.0f}/MWh"


def _ago(now: float, then: float) -> str:
    return f"{format_duration(now - then)} ago"


def _places(regions: list[str]) -> str:
    names = [REGIONS[r].name for r in regions]
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _describe(group: list[Condition], now: float) -> str:
    """One sentence for a condition, naming every region it applies to."""
    first = group[0]
    where = _places([c.region for c in group])
    when = f" {_ago(now, first.since)}" if first.notice else ""
    name = first.name
    if name in ("lor1", "lor2", "lor3"):
        return f"AEMO declared an actual {LABELS[name][0]} in {where}{when}: {LABELS[name][1]}"
    if name == "load_shed":
        return f"AEMO directed load shedding in {where}{when}"
    if name == "suspension":
        return f"AEMO suspended the electricity market in {where}{when}" if first.notice \
            else f"The electricity market is suspended in {where}"
    if name == "apc":
        return f"Prices in {where} are capped after a long run of extreme ones"
    if name == "significant_event":
        found = first.notice and re.search(r"Description of event\s*[-:]\s*(.+)", first.notice.body)
        what = f": {found.group(1).strip().rstrip('.')}" if found else ""
        return f"AEMO reported a significant power system event in {where}{when}{what}"
    return f"AEMO forecasts a possible LOR3 (a supply shortfall) in {where}; nothing has happened yet"


def _sentences(conditions: list[Condition], now: float) -> list[str]:
    groups: dict[str, list[Condition]] = {}
    for c in conditions:
        groups.setdefault(c.name, []).append(c)
    return [_describe(group, now) for group in groups.values()]


LEVEL_ORDER = {Level.CRITICAL.value: 0, Level.ELEVATED.value: 1, "watch": 2, "info": 3}

# What sitrep reads from AEMO, in two halves that can fail separately.
HALVES = {"notices": "supply warnings", "figures": "demand figures"}


def assess(
    regions: dict[str, RegionNow],
    notices: list[Notice],
    history: dict[float, tuple[float, float | None]],
    s: AemoSettings,
    now: float,
    alertable: dict[int, bool] | None = None,
    drop_alertable: bool = True,
    *,
    conditions: list[Condition],
    listed_at: float | None,
    notices_at: float | None,
    problems: dict[str, str] | None = None,
) -> Assessment:
    """alertable says, per notice id, whether sitrep saw it soon enough to alert on it.

    conditions are what's in force (from current_conditions).
    listed_at is when sitrep last saw AEMO's list of notices, and notices_at is when it had
    last read everything on the list (None: not since it started). problems is what went
    wrong this time, for each of HALVES that failed.
    """
    home = s.region
    home_name = REGIONS[home].name
    current = regions.get(home)
    figures_at = current.at if current else None
    problems = problems or {}
    unread = [f"can't read AEMO's {HALVES[half]} ({why})" for half, why in problems.items()]

    counted = [c for c in conditions if c.level in (Level.CRITICAL.value, Level.ELEVATED.value)]
    drop = find_drop(history, s, now)

    reasons = _sentences(counted, now)
    if drop:
        reasons.append(
            f"{home_name} demand fell {drop.share:.0%} in half an hour ({mw(drop.before)} to {mw(drop.after)}, "
            f"{_ago(now, drop.at)}), which usually means a large area has lost power"
        )
    if reasons:
        level = Level.CRITICAL if any(c.level == Level.CRITICAL.value for c in counted) else Level.ELEVATED
        reasons += unread
        # One half is enough to keep a warning going, and the reason says what can't be read. A
        # critical one needs neither: HOLD_HOURS ends it, not the age of the figures.
        content_at = max(t for t in (listed_at, figures_at, drop.at if drop else None) if t is not None)
        if level is Level.CRITICAL:
            content_at = now
    else:
        # Normal has to be true of both halves, so it's only as current as the older one.
        known = [t for t in (notices_at, figures_at) if t is not None]
        level = Level.NORMAL if len(known) == 2 else Level.LEARNING
        content_at = min(known, default=listed_at)
        figures = [f"demand {mw(current.demand)}" if current and current.demand is not None else None,
                   f"price {dollars(current.price)}" if current and current.price is not None else None]
        figures = ", ".join(f for f in figures if f)
        if not unread:
            reasons = [f"{home_name} grid normal" + (f" ({figures})" if figures else "")]
        elif figures:
            reasons = [f"{home_name} {figures}"]
        watch = _sentences([c for c in conditions if c.region == home], now)
        if not watch and "notices" not in problems:
            watch = ["no supply warnings from AEMO"]
        reasons += watch + unread
    recent = [n for n in notices if now - n.time <= s.notice_hours * 3600 and n.time <= now + 600]
    shown = [
        {
            **asdict(n), "level": mark, "summary": notice_summary(n),
            "label": notice_label(n) if notice_level(n, home) else "Follow-up",
            "region_names": [REGIONS[r].name for r in n.regions],
        }
        for n, mark in reversed(worth_showing(recent, home))
    ]
    details = {
        "region": home,
        "region_name": home_name,
        "now": asdict(current) if current else None,
        "regions": [
            {**asdict(r), "name": REGIONS[r.id].name}
            for r in sorted(regions.values(), key=lambda r: (r.id != home, r.id)) if r.id in REGIONS
        ],
        "conditions": [
            {
                "name": c.name, "label": LABELS[c.name][0], "meaning": LABELS[c.name][1],
                "region": c.region, "region_name": REGIONS[c.region].name, "home": c.region == home,
                "since": c.since if c.notice else None, "level": c.level,
                "notice_id": c.notice.id if c.notice else None,
            }
            for c in conditions
        ],
        "notices": shown[: s.show_notices],
        "notices_shown_of": len(shown),
        "notices_total": len(recent),
        "notice_hours": s.notice_hours,
        "drop": {**asdict(drop), "share": drop.share} if drop else None,
        "demand_drop": s.demand_drop,
        "chart": chart(history, figures_at or now - now % STEP),
        "unread": list(problems),
        "feeds_failing": unread,
    }
    signals = [
        Signal(
            c.key, Level(c.level), (national("power"),),
            title=f"{LABELS[c.name][0]} in {REGIONS[c.region].name}: {LABELS[c.name][1]}",
            # An update that sitrep read late mustn't cancel the alert for a warning it saw in time.
            # (AemoAdapter._carry_on then allows for what was on before.)
            alertable=not c.ids or any((alertable or {}).get(i, True) for i in c.ids),
            at=c.since, emergency=c.name in ("lor3", "load_shed") and c.region == home,
        )
        for c in counted
    ]
    if drop:
        signals.append(Signal("aemo:drop", Level.ELEVATED, (national("power"),),
                              title=f"{home_name} electricity demand fell {drop.share:.0%} in half an hour",
                              alertable=drop_alertable, at=drop.at))
    reason = "; ".join(reasons)
    return Assessment(level, reason[0].upper() + reason[1:], details, content_at=content_at, signals=tuple(signals))


# --- The adapter ---


class AemoAdapter(PollingAdapter):
    id = "aemo"
    name = "AEMO electricity grid"
    category = Category.STRESS
    scope = national("power")
    content_budget_minutes = 20
    link = "https://www.aemo.com.au/energy-systems/electricity/national-electricity-market-nem/data-nem/data-dashboard-nem"
    Settings = AemoSettings
    settings: AemoSettings

    # Seconds each half of a check may take, so that a slow one can't hold up the other.
    half_timeout_seconds = 50
    # Seconds to wait for the days before today, which only the chart needs.
    history_timeout_seconds = 25
    # Fetch at most this many small files at once.
    file_concurrency = 4
    # A warning first seen over an hour late can't alert, so keep looking every few minutes while NEMWeb is down.
    retry_max_seconds = 300
    # Fetch at most this many 5-minute files per check (about 20 kB each). After a restart
    # the chart's figures for today fill in at this rate, newest first.
    figures_per_poll = 12
    # Try a notice this many times if it makes no sense (it may still be being written).
    garbled_tries = 3

    def __init__(self, ctx: AdapterContext, settings: AemoSettings) -> None:
        super().__init__(ctx, settings)
        self._notices: dict[int, Notice] = {}
        self._garbled: Counter[int] = Counter()
        self._listed_at: float | None = None  # when sitrep last saw the list of notices...
        self._notices_at: float | None = None  # ...and had read everything on it
        self._regions: dict[str, RegionNow] = {}
        self._started_at = ctx.clock()
        # The signals that were on at the last check, and whether each could alert. It's saved,
        # to go by after a restart until all the notices have been read again.
        try:
            self._on: dict[str, bool] = dict(json.loads(ctx.db.kv_get(ON_KEY) or "{}"))
        except (TypeError, ValueError):
            self._on = {}
        # The ones that could alert before the restart, and haven't turned up again yet.
        self._unsure = {key for key, could in self._on.items() if could}
        self._history: dict[float, tuple[float, float | None]] = {}
        self._history_tried_at = float("-inf")

    async def poll(self) -> Assessment:
        now = self.ctx.clock()
        s = self.settings
        results = await asyncio.gather(
            asyncio.wait_for(self._read_notices(now), self.half_timeout_seconds),
            asyncio.wait_for(self._read_figures(now), self.half_timeout_seconds),
            return_exceptions=True,
        )
        errors = {half: r for half, r in zip(HALVES, results) if isinstance(r, BaseException)}
        conditions = current_conditions(self._regions, list(self._notices.values()), s.region, now, self._listed_at,
                                        held=self._on if "notices" in errors else ())
        # A list that was read with some notices missing still counts for the ones it gave.
        if len(errors) == len(HALVES) and self._listed_at != now and not self._holding(conditions, now):
            if self._notices_at is not None:  # otherwise it has only just started, and can't tell what's still on
                self._remember({key: could for key, could in self._on.items() if any(c.key == key for c in conditions)})
            raise max(errors.values(), key=lambda exc: getattr(exc, "retry_after", None) or 0)
        problems = {half: describe_error(exc) for half, exc in errors.items()}
        for half, why in problems.items():
            self.log.warning("Couldn't read AEMO's %s (%s); carrying on without them", HALVES[half], why)
        if self._chart_gap(now) and now - self._history_tried_at >= 3600:
            self._history_tried_at = now
            await self._fill_history(now)

        self._forget(now)
        alertable = {
            n.id: self._read_in_time(n, mark or "info", now)
            for n in self._notices.values()
            if (mark := notice_level(n, s.region)) or classify(n)
        }
        drop = find_drop(self._history, s, now)
        drop_alertable = True
        if drop:
            drop_alertable = self.see_item(
                f"drop:{int(drop.at)}", drop.at, level=Level.ELEVATED.value, now=now,
                title=f"{REGIONS[s.region].name} electricity demand fell {drop.share:.0%} in half an hour",
            ).alertable
        assessment = assess(
            self._regions, list(self._notices.values()), self._history, s, now, alertable, drop_alertable,
            conditions=conditions, listed_at=self._listed_at, notices_at=self._notices_at, problems=problems,
        )
        signals = self._carry_on(assessment.signals, flag_only={c.key for c in conditions if not c.ids})
        self._remember({x.key: x.alertable for x in signals})
        self._add_to_timeline(assessment, now)
        return replace(assessment, signals=signals)

    def _holding(self, conditions: list[Condition], now: float) -> bool:
        """Whether to go on with what was in force when nothing can be read: only if that was critical.

        Calling it over because AEMO stopped answering would be a false all-clear. But if it's your own
        internet that's down, sitrep looks again as soon as it's back, so there's no need to guess.
        """
        return any(c.level == Level.CRITICAL.value for c in conditions) \
            and not any(INTERNET_DOWN in view.flags for view in self.ctx.board.views(now))

    def _read_in_time(self, notice: Notice, level: str, now: float) -> bool:
        """Remember a notice, and say whether it was new enough to alert when sitrep first read it.

        After a restart every notice is read again, and the one that ended a warning may be missing at
        first. So until they've all been read, one from before the restart doesn't count here: self._on
        says if its warning was still on.
        """
        seen = self.see_item(str(notice.id), notice.time, title=f"AEMO: {notice.title}", level=level, now=now)
        return seen.alertable and (self._notices_at is not None or seen.first_seen >= self._started_at)

    def _carry_on(self, signals: tuple[Signal, ...], flag_only: set[str]) -> tuple[Signal, ...]:
        """Let a warning that was already on keep its answer to "can this alert?".

        One that could alert still can for as long as it's on, even if the notice that now carries it
        was read too late to alert by itself: otherwise it would look over. One that couldn't stays
        quiet when only its market flag is left, because that's the end of it and not news.
        """
        def could(x: Signal) -> bool:
            before = self._on.get(x.key)
            return before if before or (before is False and x.key in flag_only) else x.alertable

        return tuple(replace(x, alertable=could(x)) for x in signals)

    def _remember(self, on: dict[str, bool]) -> None:
        """Save which signals are on, and whether each could alert."""
        # Until all the notices have been read, one it hasn't come across since the restart may still be on.
        self._unsure = self._unsure - on.keys() if self._notices_at is None else set()
        self._on = dict.fromkeys(self._unsure, True) | on
        self.ctx.db.kv_set(ON_KEY, json.dumps(self._on))

    async def _get(self, url: str, headers: dict[str, str] | None = None) -> httpx.Response:
        response = await self.ctx.http.get(url, headers=headers)
        if response.status_code == 429:
            raise SourceError("NEMWeb asked sitrep to slow down (HTTP 429)", retry_after_seconds(response))
        response.raise_for_status()
        return response

    async def _each(self, fetch: Callable[[Any], Awaitable[None]], items: Iterable[Any]) -> list[BaseException]:
        """Fetch several small files, a few at a time. Returns what went wrong, if anything did."""
        limit = asyncio.Semaphore(self.file_concurrency)

        async def one(item: Any) -> None:
            async with limit:
                await fetch(item)

        results = await asyncio.gather(*(one(item) for item in items), return_exceptions=True)
        return [r for r in results if isinstance(r, BaseException)]

    async def _read_notices(self, now: float) -> None:
        """Read the recent notices that sitrep doesn't have yet. Raises if any can't be read."""
        s = self.settings
        listed = parse_listing((await self._get(s.notices_url)).text, s.notices_url)
        # AEMO issues notices every day (the longest gap in late 2026 was 20 hours), so an
        # empty or old list means something is wrong, not that there are no warnings.
        if not listed or max(f.day for f in listed) < market_day(now - 2 * 86400):
            raise SourceError("NEMWeb listed no recent notices")
        if self._listed_at is not None and now - self._listed_at > HOLD_HOURS * 3600:
            self._notices.clear()  # what they said may have ended since, so start again as after a restart
        self._listed_at = now
        first_day = market_day(now - s.notice_hours * 3600)
        wanted = [
            f for f in listed
            if f.day >= first_day and f.id not in self._notices and self._garbled[f.id] < self.garbled_tries
        ]
        wanted = sorted(wanted, key=lambda f: f.id, reverse=True)
        wanted, later = wanted[: s.backfill_max_notices], wanted[s.backfill_max_notices:]

        async def fetch(f: ListedNotice) -> None:
            text = (await self._get(f.url)).text
            try:
                self._notices[f.id] = parse_notice_file(text)
            except (SourceError, ValueError):
                self._garbled[f.id] += 1
                if self._garbled[f.id] == self.garbled_tries:
                    self.log.warning("Giving up on AEMO notice %d, which makes no sense to sitrep: %s", f.id, f.url)
                raise

        failed = await self._each(fetch, wanted)
        if failed:
            raise SourceError(f"{len(failed)} of {len(wanted)} new notices: {describe_error(failed[0])}")
        if later:
            raise SourceError(f"{len(later)} older notices still to read")
        self._notices_at = now

    async def _read_figures(self, now: float) -> None:
        """Read the newest 5-minute figures, and some of any that are missing from today.

        Raises if the newest can't be read, or are too old to count.
        """
        s = self.settings
        files = parse_dispatch_listing((await self._get(s.figures_url)).text, s.figures_url)
        if not files:
            raise SourceError("NEMWeb listed no 5-minute files")
        newest = max(files)
        got_newest = s.region in self._regions and self._regions[s.region].at >= newest
        since = min(day_start(now), now - 3600)  # find_drop needs the last hour, even just after midnight
        wanted = [t for t in files if (t >= since and t not in self._history) or (t == newest and not got_newest)]
        wanted = sorted(wanted, reverse=True)[: self.figures_per_poll]

        async def fetch(at: float) -> None:
            regions = parse_dispatch(unzip((await self._get(files[at])).content))
            home = regions.get(s.region)
            if home is None:
                raise SourceError(f"no figures for {REGIONS[s.region].name} in NEMWeb's file")
            if home.demand is not None:
                self._history[home.at] = (home.demand, home.price)
            if s.region not in self._regions or home.at >= self._regions[s.region].at:
                self._regions = regions

        failed = await self._each(fetch, wanted)
        current = self._regions.get(s.region)
        if failed and (current is None or current.at < newest):
            raise failed[0]
        if self.content_budget is not None and now - current.at > self.content_budget:
            raise SourceError(f"the newest are {format_duration(now - current.at)} old")

    def _chart_gap(self, now: float) -> bool:
        """True if sitrep is missing any figures from the part of the last two days before today."""
        midnight = day_start(now)
        steps = int((midnight - (now - 2 * 86400)) // STEP)
        return any(midnight - i * STEP not in self._history for i in range(steps))

    async def _fill_history(self, now: float) -> None:
        """Fill in the days before today from the end of AEMO's monthly file, for the chart.

        AEMO adds each day to that file just after midnight, so today comes from the
        5-minute files instead. On the 2nd of a month the two days are in two files.
        """
        months = {market_day(t)[:6] for t in (now - 2 * 86400, day_start(now) - 1)}
        try:
            async with asyncio.timeout(self.history_timeout_seconds):
                for month in sorted(months):
                    response = await self._get(
                        f"{self.settings.history_url}PRICE_AND_DEMAND_{month}_{self.settings.region}.CSV",
                        headers={"Range": "bytes=-40000"},  # about three days' worth
                    )
                    self._history.update(parse_history(response.text, self.settings.region))
        except Exception as exc:  # only the chart needs it
            self.log.warning("Couldn't read AEMO's demand before today (%s); will try again in an hour",
                             describe_error(exc))

    def _forget(self, now: float) -> None:
        """Keep two days of figures and the notices that can still matter."""
        keep_notices = max(max(CONDITION_HOURS.values()), self.settings.notice_hours, 7 * 24) * 3600
        self._notices = {i: n for i, n in self._notices.items() if now - n.time <= keep_notices}
        self._history = {t: v for t, v in self._history.items() if now - t <= 49 * 3600}

    def _add_to_timeline(self, assessment: Assessment, now: float) -> None:
        """Put each notice worth showing on the timeline once, at the time AEMO issued it."""
        week = [n for n in self._notices.values() if now - n.time <= 7 * 86400]
        for n, level in worth_showing(week, self.settings.region):
            self.ctx.db.add_event(
                n.time, self.id, self.category.value, level, f"AEMO: {n.title}",
                details={"reason": notice_summary(n), "notice_id": n.id},
                dedupe_key=f"aemo:{n.id}",
            )
        drop = assessment.details.get("drop")
        if drop:
            name = REGIONS[self.settings.region].name
            self.ctx.db.add_event(
                drop["at"], self.id, self.category.value, Level.ELEVATED.value,
                f"{name} electricity demand fell {drop['share']:.0%} in half an hour",
                details={"reason": f"{mw(drop['before'])} to {mw(drop['after'])}"},
                dedupe_key=f"aemo:drop:{int(drop['at'])}",
            )

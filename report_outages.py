"""
Turn a connectivity event log into a per-day outage table suitable for handing to
an ISP.

Reads either flavour of event JSONL, and any mix of them in one go: the
reconstruction distill_journal.py makes out of journald dumps, and the log nurin
writes itself with --event-log. Where the two overlap, the same outage is only
counted once.

Usage:
    python report_outages.py events.jsonl --since 2026-06-01 -o outages.tsv
    python report_outages.py distilled.jsonl /var/log/nurin-events.jsonl --format md

One row per day, in local time:

    date  outages  ranges                              minutes_down  notes
    2026-08-10  2  19:04:12-19:07:30, 23:42:51-24:00:00  20.6        continues into next day

Times are local (--tz, default UTC); an outage crossing midnight is
split so each day only counts its own share. Days the monitor did not cover at
all are left out of the table, and partial coverage is called out in `notes`, so
the numbers are never better or worse than what was actually observed.

If the logs hold nurin's speed test and packet loss samples, the typst report gains
a section on connection quality; the tabular formats stay outages only.
"""

from __future__ import annotations

import argparse
import bisect
import contextlib
import csv
import dataclasses
import io
import json
import math
import statistics
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import date as Date
from datetime import datetime, time, timedelta
from typing import Any, TextIO
from zoneinfo import ZoneInfo

DEFAULT_TZ = "UTC"
DEFAULT_DEDUPE_SECONDS = 2.0
# An outage is only noticed at the first failed check, so samples this close to one
# may already (or still) be affected by it.
OUTAGE_MARGIN_SECONDS = 60.0


@dataclasses.dataclass(frozen=True)
class Interval:
    """A closed-open [start, end) span of epoch seconds."""

    start: float
    end: float
    estimated_end: bool = False

    @property
    def seconds(self) -> float:
        return max(0.0, self.end - self.start)


@dataclasses.dataclass(frozen=True)
class SpeedSample:
    epoch: float
    url: str
    mbit: float | None  # None when the download failed


@dataclasses.dataclass(frozen=True)
class LossSample:
    epoch: float
    target: str
    sent: int
    received: int
    rtt_ms: float | None


@dataclasses.dataclass
class HourCell:
    """One cell of the day x hour grid."""

    outages: int = 0
    down_seconds: float = 0.0
    monitored_seconds: float = 0.0
    length_seconds: float = 3600.0  # 0 or 7200 on the two DST days a year


@dataclasses.dataclass
class Day:
    date: Date
    outages: list[tuple[float, float, bool]] = dataclasses.field(default_factory=list)
    down_seconds: float = 0.0
    monitored_seconds: float = 0.0
    day_seconds: float = 86400.0
    hours: list[HourCell] = dataclasses.field(default_factory=lambda: [HourCell() for _ in range(24)])

    @property
    def unmonitored_seconds(self) -> float:
        return max(0.0, self.day_seconds - self.monitored_seconds)


# --- reading ------------------------------------------------------------------


# Samples and actions say nothing about outages, but each one proves the monitor was
# alive when it was written, which is what bounds a run that has no "stop" yet.
LIVENESS_KINDS = frozenset({"speed", "loss", "action"})
EVENT_KINDS = frozenset({"up", "down", "coverage", "gap", "start", "stop"}) | LIVENESS_KINDS


@dataclasses.dataclass
class EventReader:
    """
    Collects outages and coverage spans out of event JSONL.

    Two producers write these logs, and they describe coverage differently:
    distill_journal.py reconstructs "coverage" (and "gap") spans from the journal,
    while nurin's own --event-log brackets each run with "start" and "stop".
    Both shapes are read, in any mix. A run whose "stop" never arrived - the
    monitor was killed, or the log is still being written - is credited only up to
    the last thing it managed to write, and an outage left hanging the same way
    ends there too, flagged as estimated.

    Coverage credibility is tracked over the stretch a log actually talks about
    rather than over the whole log: between its first and last coverage marker a
    log is taken at its word, silences included, while the rest falls back to
    assuming that whatever it has events for was watched - all that this script's
    older output, carrying no markers at all, can tell us. Outages therefore
    survive however the input is arranged, but a marker-less log is only credible
    about its own span, so keep one era per file: concatenated with a newer log,
    its assumption stretches across the join.
    """

    outages: list[Interval] = dataclasses.field(default_factory=list)
    coverage: list[Interval] = dataclasses.field(default_factory=list)
    gaps: list[Interval] = dataclasses.field(default_factory=list)
    # Stretches whose coverage was stated outright, and ones we can only assume.
    stated: list[Interval] = dataclasses.field(default_factory=list)
    assumed: list[Interval] = dataclasses.field(default_factory=list)
    # Keyed by what and when, so overlapping snapshots of one log count each sample once.
    speeds: dict[tuple[str, float], SpeedSample] = dataclasses.field(default_factory=dict)
    losses: dict[tuple[str, float], LossSample] = dataclasses.field(default_factory=dict)
    bad_lines: int = 0

    def read(self, lines: Iterable[str]) -> None:  # noqa: C901
        """Read one file; events within a file are in chronological order."""
        run_start: float | None = None  # a "start" still waiting for its "stop"
        down: float | None = None  # a "down" still waiting for its "up"
        earliest: float | None = None  # first epoch in this file
        latest: float | None = None  # last epoch seen so far in this file
        claim: Interval | None = None  # the stretch this file states coverage for
        for raw in lines:
            raw = raw.strip()
            if not raw:
                continue
            try:
                event: dict[str, Any] = json.loads(raw)
            except ValueError:
                # Most likely a log copied while its last line was being written.
                self.bad_lines += 1
                continue
            kind = event.get("type")
            if kind not in EVENT_KINDS:
                continue
            epoch = float(event["epoch"])
            if kind == "up":
                # The "up" event describes the whole outage, so "down" is redundant here.
                self.outages.append(
                    Interval(
                        start=float(event["down_epoch"]),
                        end=epoch,
                        estimated_end=bool(event.get("end_estimated")),
                    ),
                )
                down = None
            elif kind == "down":
                down = epoch  # only used if no "up" ever follows it
            elif kind == "coverage":
                self.coverage.append(Interval(epoch, float(event["end_epoch"])))
                claim = _widen(claim, epoch, float(event["end_epoch"]))
            elif kind == "gap":
                self.gaps.append(Interval(epoch, float(event["end_epoch"])))
            elif kind == "start":
                self._close_run(run_start, down, latest)
                run_start, down, claim = epoch, None, _widen(claim, epoch)
            elif kind == "stop":
                # A "stop" with no "start" before it means the log begins mid-run;
                # the events we did see are evidence the monitor was up for them.
                self._close_run(run_start if run_start is not None else earliest, down, epoch)
                run_start, down, claim = None, None, _widen(claim, epoch)
            elif kind == "speed":
                mbit = float(event["mbit_per_second"]) if event["success"] else None
                self.speeds[event["url"], epoch] = SpeedSample(epoch, event["url"], mbit)
            elif kind == "loss" and event["loss_pct"] is not None:  # None: nothing could be sent
                self.losses[event["target"], epoch] = LossSample(
                    epoch,
                    event["target"],
                    event["sent"],
                    event["received"],
                    event["rtt_avg_ms"],
                )
            earliest = epoch if earliest is None else min(earliest, epoch)
            latest = epoch if latest is None else max(latest, epoch)
        self._close_run(run_start, down, latest)
        if earliest is None or latest is None:
            return
        whole = Interval(earliest, latest)
        if claim is None:
            self.assumed.append(whole)
        else:
            self.stated.append(claim)
            self.assumed.extend(subtract(whole, [claim]))

    def _close_run(self, run_start: float | None, down: float | None, end: float | None) -> None:
        """End a monitor run at `end`, banking its coverage and any outage left open."""
        if end is None:
            return
        if run_start is not None and end > run_start:
            self.coverage.append(Interval(run_start, end))
        if down is not None:
            # Killed mid-outage: all we know is that it was still down then.
            self.outages.append(Interval(down, end, estimated_end=True))


def _widen(claim: Interval | None, *epochs: float) -> Interval:
    """Grow the stretch a log is taken at its word for, to take in more markers."""
    bounds = epochs if claim is None else (claim.start, claim.end, *epochs)
    return Interval(min(bounds), max(bounds))


def dedupe(outages: Iterable[Interval], tolerance: float) -> list[Interval]:
    """
    Drop repeats of one outage that arrived from two sources.

    Handing over both a journal dump and the monitor's own event log is normal -
    the journal covers the years before --event-log existed, the event log
    everything after - and where the two overlap they describe the same outage to
    within a few milliseconds.

    So is handing over successive snapshots of one growing log. One taken mid-outage
    only has an estimated end for it, so there a matching start alone is enough.
    """
    ordered = sorted(outages, key=lambda i: i.start)
    if tolerance <= 0:
        return ordered
    kept: list[Interval] = []
    for outage in ordered:
        previous = kept[-1] if kept else None
        if (
            previous
            and abs(outage.start - previous.start) <= tolerance
            and (abs(outage.end - previous.end) <= tolerance or previous.estimated_end or outage.estimated_end)
        ):
            # Prefer a measured end; between two estimates, the one that saw more.
            kept[-1] = max(previous, outage, key=lambda i: (not i.estimated_end, i.end))
            continue
        kept.append(outage)
    return kept


def read_events(
    paths: Sequence[str],
    *,
    dedupe_seconds: float = DEFAULT_DEDUPE_SECONDS,
) -> tuple[list[Interval], list[Interval], list[SpeedSample], list[LossSample]]:
    """Return (outages, coverage spans, speed samples, packet loss samples)."""
    reader = EventReader()
    for path in paths:
        with sys.stdin if path == "-" else open(path, encoding="utf-8", errors="replace") as f:
            reader.read(f)
    if reader.bad_lines:
        print(f"warning: skipped {reader.bad_lines} unparseable line(s)", file=sys.stderr)
    if not reader.stated and not reader.assumed:
        raise SystemExit("No events found in input.")
    watched = merge(reader.coverage)
    # Within a stretch whose coverage was stated, anything outside a run is known
    # not to have been watched - that beats another log's assumption about the same
    # hours, and an explicit gap beats both.
    unwatched = merge([*(hole for span in reader.stated for hole in subtract(span, watched)), *reader.gaps])
    coverage = [piece for span in merge([*watched, *reader.assumed]) for piece in subtract(span, unwatched)]
    if not coverage:
        raise SystemExit("No monitored time found in input.")
    return (
        dedupe(reader.outages, dedupe_seconds),
        merge(coverage),
        sorted(reader.speeds.values(), key=lambda s: s.epoch),
        sorted(reader.losses.values(), key=lambda s: s.epoch),
    )


def merge(intervals: Iterable[Interval]) -> list[Interval]:
    merged: list[Interval] = []
    for i in sorted(intervals, key=lambda i: i.start):
        if merged and i.start <= merged[-1].end:
            merged[-1] = Interval(merged[-1].start, max(merged[-1].end, i.end))
        else:
            merged.append(i)
    return merged


def subtract(whole: Interval, holes: Iterable[Interval]) -> list[Interval]:
    pieces = []
    start = whole.start
    for hole in merge(holes):
        if hole.start > start:
            pieces.append(Interval(start, min(hole.start, whole.end)))
        start = max(start, hole.end)
        if start >= whole.end:
            break
    if start < whole.end:
        pieces.append(Interval(start, whole.end))
    return [p for p in pieces if p.seconds > 0]


# --- local-time day slicing ---------------------------------------------------


class Calendar:
    """Local-time day arithmetic (DST-aware, so day lengths can be 23 or 25 h)."""

    def __init__(self, tz_name: str) -> None:
        try:
            self.tz = ZoneInfo(tz_name)
        except Exception as exc:
            raise SystemExit(f"Unknown timezone {tz_name!r}: {exc}") from exc

    def day_of(self, epoch: float) -> Date:
        return datetime.fromtimestamp(epoch, tz=self.tz).date()

    def hour_of(self, epoch: float) -> int:
        return datetime.fromtimestamp(epoch, tz=self.tz).hour

    def midnight(self, day: Date) -> float:
        return datetime.combine(day, time(0, 0), tzinfo=self.tz).timestamp()

    def day_length(self, day: Date) -> float:
        return self.midnight(day + timedelta(days=1)) - self.midnight(day)

    def clock(self, epoch: float, *, day: Date) -> str:
        """HH:MM:SS, rendered as 24:00:00 when it lands on the day's end."""
        if epoch >= self.midnight(day + timedelta(days=1)):
            return "24:00:00"
        return datetime.fromtimestamp(epoch, tz=self.tz).strftime("%H:%M:%S")

    def hour_start(self, day: Date, hour: int) -> float:
        return datetime.combine(day, time(hour), tzinfo=self.tz).timestamp()

    def hour_length(self, day: Date, hour: int) -> float:
        """3600, except on DST days: 0 for the hour that never happens, 7200 for the doubled one."""
        end = datetime.combine(day, time(hour), tzinfo=self.tz) + timedelta(hours=1)
        return end.timestamp() - self.hour_start(day, hour)

    def split_by_hour(self, interval: Interval) -> Iterable[tuple[Date, int, float, float]]:
        for d, day_start, day_end in self.split_by_day(interval):
            for hour in range(24):
                start = self.hour_start(d, hour)
                end = start + self.hour_length(d, hour)
                lo, hi = max(day_start, start), min(day_end, end)
                if hi > lo:
                    yield d, hour, lo, hi

    def split_by_day(self, interval: Interval) -> Iterable[tuple[Date, float, float]]:
        """Chop an interval at local midnights."""
        day = self.day_of(interval.start)
        while True:
            day_end = self.midnight(day + timedelta(days=1))
            end = min(interval.end, day_end)
            if end > interval.start or interval.start == interval.end:
                yield day, max(interval.start, self.midnight(day)), end
            if interval.end <= day_end:
                return
            day += timedelta(days=1)


# --- table building -----------------------------------------------------------


def blank_days(cal: Calendar, window: Interval) -> dict[Date, Day]:
    """Every day in the window, so a quiet day is a row of zeroes rather than a missing row."""
    days: dict[Date, Day] = {}
    day = cal.day_of(window.start)
    while day <= cal.day_of(window.end):
        entry = Day(date=day, day_seconds=cal.day_length(day))
        for hour, cell in enumerate(entry.hours):
            cell.length_seconds = cal.hour_length(day, hour)
        days[day] = entry
        day += timedelta(days=1)
    return days


def build_days(
    cal: Calendar,
    outages: Sequence[Interval],
    coverage: Sequence[Interval],
    window: Interval,
) -> dict[Date, Day]:
    days = blank_days(cal, window)

    def day_for(d: Date) -> Day:
        if d not in days:
            days[d] = Day(date=d, day_seconds=cal.day_length(d))
        return days[d]

    for span in coverage:
        for d, start, end in cal.split_by_day(span):
            day_for(d).monitored_seconds += end - start
        for d, hour, start, end in cal.split_by_hour(span):
            day_for(d).hours[hour].monitored_seconds += end - start

    for outage in outages:
        for d, start, end in cal.split_by_day(outage):
            day = day_for(d)
            day.outages.append((start, end, outage.estimated_end and end == outage.end))
            day.down_seconds += end - start
        for d, hour, start, end in cal.split_by_hour(outage):
            cell = day_for(d).hours[hour]
            cell.outages += 1
            cell.down_seconds += end - start

    return days


def notes_for(cal: Calendar, day: Day) -> str:
    notes = []
    if day.outages:
        starts_at_midnight = any(start <= cal.midnight(day.date) for start, _, _ in day.outages)
        ends_at_midnight = any(end >= cal.midnight(day.date + timedelta(days=1)) for _, end, _ in day.outages)
        if starts_at_midnight:
            notes.append("continues from previous day")
        if ends_at_midnight:
            notes.append("continues into next day")
        if any(estimated for _, _, estimated in day.outages):
            notes.append("end of outage estimated (monitoring stopped)")
    if day.unmonitored_seconds >= 60:
        notes.append(f"{day.unmonitored_seconds / 3600:.1f} h not monitored")
    return "; ".join(notes)


def make_rows(
    cal: Calendar,
    days: dict[Date, Day],
    *,
    all_days: bool,
    dash: str,
) -> list[list[str]]:
    rows = []
    for d in sorted(days):
        day = days[d]
        if not day.outages and (not all_days or day.monitored_seconds <= 0):
            continue  # a quiet day, or one nobody was watching
        ranges = ", ".join(
            f"{cal.clock(start, day=d)}{dash}{cal.clock(end, day=d)}" + ("*" if estimated else "")
            for start, end, estimated in day.outages
        )
        rows.append(
            [
                d.isoformat(),
                str(len(day.outages)),
                ranges,
                f"{day.down_seconds / 60:.1f}",
                notes_for(cal, day),
            ],
        )
    return rows


HEADER = ["date", "outages", "ranges", "minutes_down", "notes"]


@dataclasses.dataclass
class Summary:
    first: Date
    last: Date
    monitored_days: int
    monitored_hours: float
    outages: int
    down_hours: float
    availability: float
    longest_minutes: float


def summarize(days: dict[Date, Day], outages: Sequence[Interval]) -> Summary:
    watched = sorted(d.date for d in days.values() if d.monitored_seconds > 0)
    if not watched:
        raise SystemExit("The requested window contains no monitored time.")
    monitored = sum(d.monitored_seconds for d in days.values())
    down = sum(d.down_seconds for d in days.values())
    return Summary(
        first=watched[0],
        last=watched[-1],
        monitored_days=len(watched),
        monitored_hours=monitored / 3600,
        outages=len(outages),
        down_hours=down / 3600,
        availability=100 * (1 - down / monitored),
        longest_minutes=max((o.seconds for o in outages), default=0.0) / 60,
    )


# --- connection quality --------------------------------------------------------


def percentile(values: Sequence[float], fraction: float) -> float:
    """Nearest-rank percentile, so the answer is always a value that was measured."""
    return sorted(values)[max(0, math.ceil(fraction * len(values)) - 1)]


def loss_percent(samples: Iterable[LossSample]) -> float | None:
    sent = received = 0
    for s in samples:
        sent += s.sent
        received += s.received
    return 100 * (1 - received / sent) if sent else None


@dataclasses.dataclass
class Quality:
    """Speed test and packet loss samples, grouped the ways the report shows them."""

    speeds: list[SpeedSample]
    losses: list[LossSample]
    speed_days: list[Date]  # one per test, failed ones included
    speed_by_day: dict[Date, list[float]]
    speed_by_hour: dict[int, list[float]]
    loss_by_target: dict[str, list[LossSample]]
    loss_by_day: dict[tuple[Date, str], list[LossSample]]
    clear_loss_by_target: dict[str, list[LossSample]]  # away from any outage

    @property
    def mbits(self) -> list[float]:
        return [s.mbit for s in self.speeds if s.mbit is not None]

    @property
    def tests_by_day(self) -> Counter[Date]:
        return Counter(self.speed_days)

    @property
    def dates(self) -> list[Date]:
        return sorted({*self.speed_days, *(day for day, _ in self.loss_by_day)})


def build_quality(
    cal: Calendar,
    speeds: Sequence[SpeedSample],
    losses: Sequence[LossSample],
    outages: Sequence[Interval],
    window: Interval,
) -> Quality | None:
    """`outages` should be all of them, including any too short to be listed."""
    q = Quality(
        speeds=[s for s in speeds if window.start <= s.epoch <= window.end],
        losses=[s for s in losses if window.start <= s.epoch <= window.end],
        speed_days=[],
        speed_by_day=defaultdict(list),
        speed_by_hour=defaultdict(list),
        loss_by_target=defaultdict(list),
        loss_by_day=defaultdict(list),
        clear_loss_by_target=defaultdict(list),
    )
    if not q.speeds and not q.losses:
        return None
    for speed in q.speeds:
        q.speed_days.append(cal.day_of(speed.epoch))
        if speed.mbit is not None:
            q.speed_by_day[cal.day_of(speed.epoch)].append(speed.mbit)
            q.speed_by_hour[cal.hour_of(speed.epoch)].append(speed.mbit)
    affected = merge(Interval(o.start - OUTAGE_MARGIN_SECONDS, o.end + OUTAGE_MARGIN_SECONDS) for o in outages)
    starts = [i.start for i in affected]
    for loss in q.losses:
        q.loss_by_target[loss.target].append(loss)
        q.loss_by_day[cal.day_of(loss.epoch), loss.target].append(loss)
        index = bisect.bisect_right(starts, loss.epoch) - 1
        if index < 0 or loss.epoch > affected[index].end:
            q.clear_loss_by_target[loss.target].append(loss)
    return q


@dataclasses.dataclass
class Report:
    cal: Calendar
    days: dict[Date, Day]
    rows: list[list[str]]
    summary: Summary
    tz_name: str
    title: str
    notes: Sequence[str]
    heatmap_metric: str  # minutes | count
    min_minutes: float
    quality: Quality | None = None
    labels: dict[str, str] = dataclasses.field(default_factory=dict)


def write_tsv(report: Report, out: TextIO) -> None:
    rows = [HEADER, *report.rows]
    out.writelines("\t".join(cell.replace("\t", " ") for cell in row) + "\n" for row in rows)


def write_csv(report: Report, out: TextIO) -> None:
    csv.writer(out, lineterminator="\n").writerows([HEADER, *report.rows])


def write_markdown(report: Report, out: TextIO) -> None:
    rows = report.rows
    widths = [max(len(HEADER[i]), *(len(r[i]) for r in rows)) if rows else len(HEADER[i]) for i in range(len(HEADER))]

    def line(row: Sequence[str]) -> str:
        return "| " + " | ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)) + " |"

    out.write(line(HEADER) + "\n")
    out.write("|" + "|".join("-" * (w + 2) for w in widths) + "|\n")
    out.writelines(line(row) + "\n" for row in rows)


# --- typst ---------------------------------------------------------------------

METHOD_NOTES = (
    (
        "Connectivity was measured by a monitor on the local network that checks one or more hosts or "
        "URLs at regular intervals. A check fails when no valid reply arrives; an outage runs from the first failed check to the "
        "next successful one, so every start and end time below is accurate to within one check interval."
    ),
    (
        "Availability counts only time when the monitor was demonstrably running. Periods when it was not "
        "are excluded from these figures and marked in the tables rather than assumed good."
    ),
)

ORANGE = (230, 126, 34)
MAX_ALPHA = 128  # 50% opaque at the strongest cell
UNMONITORED = "luma(233)"


def _ts(value: str) -> str:
    """A typst string literal, for argument positions."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _tc(value: str) -> str:
    """The same string for content positions, where a bare literal would print its quotes."""
    return "#" + _ts(value)


def _cell_label(cell: HourCell, metric: str) -> str:
    if metric == "count":
        return str(cell.outages) if cell.outages else ""
    minutes = cell.down_seconds / 60
    if minutes <= 0:
        return ""
    return "<1" if minutes < 1 else f"{round(minutes)}"


def _cell_fill(cell: HourCell, *, metric: str, ceiling: float) -> str | None:
    if cell.length_seconds <= 0:
        return None  # the hour that does not exist, on the spring DST day
    if cell.monitored_seconds <= 0:
        return UNMONITORED
    value = cell.outages if metric == "count" else cell.down_seconds / 60
    if value <= 0:
        return None
    # Floor the alpha so a barely-there cell is still visibly shaded.
    intensity = min(1.0, value / ceiling) if ceiling > 0 else 1.0
    alpha = round(MAX_ALPHA * (0.18 + 0.82 * intensity))
    return f"rgb({ORANGE[0]}, {ORANGE[1]}, {ORANGE[2]}, {alpha})"


def write_typst(report: Report, out: TextIO) -> None:
    days, s = report.days, report.summary
    grid_days = [days[d] for d in sorted(days) if days[d].monitored_seconds > 0]
    metric = report.heatmap_metric
    ceiling: float
    if metric == "count":
        ceiling = max((c.outages for day in grid_days for c in day.hours), default=1)
        legend_values = [1, max(2, ceiling // 2), ceiling]
        legend_fmt = "{:.0f}"
        explanation = "Each cell holds the number of separate outages that were in progress during that hour."
    else:
        ceiling = 60.0
        legend_values = [5, 20, 40, 60]
        legend_fmt = "{:.0f} min"
        explanation = "Each cell holds how many of that hour's 60 minutes the connection was down."

    w = out.write
    w(f"""// Generated by report_outages.py -- compile with: typst compile <this file>
#set document(title: {_ts(report.title)})
#set page(
  paper: "a4",
  margin: (x: 1.4cm, top: 1.5cm, bottom: 1.3cm),
  numbering: "1 / 1",
  footer: context [
    #set text(size: 7.5pt, fill: luma(120))
    #grid(columns: (1fr, auto), align: (left, right),
      [{_tc(report.title)}],
      [#counter(page).display("1 / 1", both: true)])
  ],
)
#set text(font: ("Helvetica Neue", "Helvetica", "Libertinus Serif"), size: 9pt)
#set par(justify: false)
#show heading: set block(above: 15pt, below: 7pt)
#show heading: set text(size: 11pt)

#let stat(value, label) = block(width: 100%, inset: 7pt, radius: 3pt, fill: luma(243))[
  #align(center)[
    #text(size: 13pt, weight: "bold")[#value]
    #linebreak()
    #text(size: 7.5pt, fill: luma(95))[#label]
  ]
]

#align(center)[
  #text(size: 17pt, weight: "bold")[{_tc(report.title)}]
  #v(3pt)
  #text(size: 10pt, fill: luma(95))[{_tc(f"{s.first.isoformat()} to {s.last.isoformat()} · all times {report.tz_name}")}]
]
#v(10pt)

#grid(columns: (1fr,) * 4, gutter: 6pt,
  stat({_ts(f"{s.outages}")}, {_ts("outages")}),
  stat({_ts(f"{s.down_hours:.1f} h")}, {_ts("total time without service")}),
  stat({_ts(f"{s.availability:.2f}%")}, {_ts("availability")}),
  stat({_ts(f"{s.longest_minutes / 60:.1f} h")}, {_ts("longest single outage")}),
)
#v(4pt)
#grid(columns: (1fr,) * 2, gutter: 6pt,
  stat({_ts(f"{s.monitored_days}")}, {_ts("days monitored")}),
  stat({_ts(f"{s.monitored_hours:.0f} h")}, {_ts("hours of monitoring behind these figures")}),
)
""")

    w("\n#v(6pt)\n#block(inset: (x: 2pt))[\n#set text(size: 8pt, fill: luma(70))\n")
    for note in report.notes:
        w(f"{_tc(note)}\n\n")
    w("]\n")

    # --- per-day table
    w("""
= Outages by day

#block[
#show table.cell.where(y: 0): strong
#table(
  columns: (auto, auto, 1fr, auto, 6em),
  align: (left, right, left, right, left),
  inset: (x: 5pt, y: 3.5pt),
  stroke: (x, y) => (bottom: 0.4pt + luma(225)),
  table.header([Date], [Outages], [Time of day], [Min. down], [Notes]),
""")
    for date, count, ranges, minutes, notes in report.rows:
        w(
            "  "
            + ", ".join(
                [
                    _ts(date),
                    _ts(count),
                    f'text(font: ("Menlo", "DejaVu Sans Mono"), size: 7pt, {_ts(ranges)})',
                    _ts(minutes),
                    f"text(size: 7.5pt, fill: luma(80), {_ts(notes)})",
                ],
            )
            + ",\n",
        )
    w(")\n]\n")

    # --- hour grid
    w(f"""
#pagebreak()

= When the outages happened

#block[
#set text(size: 6pt)
#show table.cell.where(y: 0): set text(size: 6pt, weight: "bold")
#table(
  columns: (auto,) + (1fr,) * 24,
  align: center + horizon,
  inset: (x: 1pt, y: 2.4pt),
  stroke: 0.3pt + luma(232),
  table.header([Date], {", ".join(f"[{h:02d}]" for h in range(24))}),
""")
    for day in grid_days:
        label = f"{day.date.isoformat()} {day.date.strftime('%a')}"
        cells = [f"table.cell(align: left, {_ts(label)})"]
        for cell in day.hours:
            fill = _cell_fill(cell, metric=metric, ceiling=ceiling)
            label = _cell_label(cell, metric)
            body = f"[{_tc(label)}]" if label else "[]"  # "<1" would otherwise open a typst label
            cells.append(f"table.cell(fill: {fill}){body}" if fill else body)
        w("  " + ", ".join(cells) + ",\n")
    w(")\n]\n")

    # --- legend
    swatches = []
    for value in legend_values:
        probe = HourCell(
            outages=int(value),
            down_seconds=value * 60,
            monitored_seconds=3600,
        )
        fill = _cell_fill(probe, metric=metric, ceiling=ceiling)
        swatches.append(f"box(width: 14pt, height: 8pt, radius: 1pt, fill: {fill}), {_ts(legend_fmt.format(value))}")
    w(f"""
#v(6pt)
#block[
#set text(size: 7.5pt, fill: luma(90))
#grid(columns: (auto,) * {2 * len(swatches) + 1}, column-gutter: 5pt, align: horizon,
  {_ts("Shading:")}, {", ".join(swatches)},
)
#v(3pt)
{_tc(f"{explanation} The shading tracks the same figure.")}
#h(4pt)
#box(width: 14pt, height: 8pt, radius: 1pt, fill: {UNMONITORED})
#h(3pt)
{_tc("marks an hour when the monitor itself was not running, so nothing is known about the connection.")}
]
""")
    if report.quality:
        write_typst_quality(report.quality, report.labels, out)


BLUE = "rgb(42, 120, 214)"
PALE_BLUE = "rgb(42, 120, 214, 90)"


def _percent(value: float | None) -> str:
    if value is None:
        return "–"
    if 0 < value < 0.005:
        return "<0.01%"
    return f"{value:.2f}%"


def _target_name(target: str, labels: dict[str, str]) -> tuple[str, str]:
    """(display name, address); the two are the same for a host nobody has labelled."""
    host = target.removeprefix("ping:")
    return labels.get(host, host), host


def write_typst_quality(q: Quality, labels: dict[str, str], out: TextIO) -> None:
    w = out.write
    dates = q.dates
    w("\n#pagebreak()\n\n= Connection quality\n\n")
    if dates:
        w(f"#text(fill: luma(95))[{_tc(f'Measured {dates[0].isoformat()} to {dates[-1].isoformat()}.')}]\n\n")
    if q.speeds:
        _write_speed_summary(q, w)
    if q.losses:
        _write_loss_summary(q, labels, w)
    if dates:
        _write_quality_days(q, dates, labels, w)


def _write_speed_summary(q: Quality, w: Callable[[str], object]) -> None:
    failed = len(q.speeds) - len(q.mbits)
    tiles = [(f"{len(q.speeds)}", "speed tests"), (f"{failed}", "speed tests that failed")]
    if q.mbits:
        tiles = [
            (f"{statistics.median(q.mbits):.0f} Mbit/s", "median download speed"),
            (f"{percentile(q.mbits, 0.05):.0f} Mbit/s", "slowest 5% at or below"),
            *tiles,
        ]
    stats = ", ".join(f"stat({_ts(value)}, {_ts(label)})" for value, label in tiles)
    w(f"#grid(columns: (1fr,) * {len(tiles)}, gutter: 6pt, {stats})\n")
    w(
        "#block(inset: (x: 2pt))[#set text(size: 8pt, fill: luma(70))\n"
        + _tc(
            "Each test downloads a file. No tests are started during a detected outage, and failed tests "
            "are counted but left out of the speeds, so these figures describe the connection while it was working.",
        )
        + "]\n",
    )
    if not q.mbits:
        return

    medians = {hour: statistics.median(values) for hour, values in q.speed_by_hour.items()}
    top = max(medians.values())
    step = next((s for s in (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000) if top / s <= 5), 5000)
    ceiling = step * max(1, math.ceil(top / step))
    height = 80
    extremes = {min(medians, key=lambda h: medians[h]), max(medians, key=lambda h: medians[h])}
    w("\n#block(breakable: false)[\n== Median download speed by hour of day (Mbit/s)\n")
    w(f"#block(height: {height + 12}pt, width: 100%, inset: (left: 24pt))[\n")
    for tick in range(0, ceiling + 1, step):
        y = height * (1 - tick / ceiling)
        w(f"#place(top + left, dy: {y:.1f}pt, line(length: 100%, stroke: 0.4pt + luma(225)))\n")
        w(
            f"#place(top + left, dx: -24pt, dy: {y - 3:.1f}pt, "
            f"box(width: 20pt, align(right, text(size: 6.5pt, fill: luma(95))[{tick}])))\n",
        )
    columns = []
    for hour in range(24):
        bar = ""
        if hour in medians:
            label = f"#text(size: 6.5pt)[{medians[hour]:.0f}]#v(2pt, weak: true)" if hour in extremes else ""
            size = height * medians[hour] / ceiling
            bar = f"{label}#rect(width: 65%, height: {size:.1f}pt, radius: (top: 2pt), fill: {BLUE})"
        columns.append(
            f"stack(spacing: 3pt, box(height: {height}pt, width: 100%, align(center + bottom)[#set block(spacing: 2pt)\n"
            f"{bar}]), align(center, text(size: 6.5pt, fill: luma(95))[{hour:02d}]))",
        )
    w(f"#place(top + left, grid(columns: (1fr,) * 24, {', '.join(columns)}))\n]\n]\n")


def _write_loss_summary(q: Quality, labels: dict[str, str], w: Callable[[str], object]) -> None:
    w("""
#block(breakable: false)[
== Packet loss and latency by host
#show table.cell.where(y: 0): strong
#table(
  columns: (1fr, auto, auto, auto, auto, auto),
  align: (left, right, right, right, right, right),
  inset: (x: 5pt, y: 3.5pt),
  stroke: (x, y) => (bottom: 0.4pt + luma(225)),
  table.header([Host], [Packets sent], [Lost], [Lost outside outages], [Median latency], [95th percentile]),
""")
    for target, samples in q.loss_by_target.items():
        name, host = _target_name(target, labels)
        rtts = [s.rtt_ms for s in samples if s.rtt_ms is not None]
        cells = [
            name if name == host else f"{name} ({host})",
            f"{sum(s.sent for s in samples):,}",
            _percent(loss_percent(samples)),
            _percent(loss_percent(q.clear_loss_by_target[target])),
            f"{statistics.median(rtts):.1f} ms" if rtts else "–",
            f"{percentile(rtts, 0.95):.1f} ms" if rtts else "–",
        ]
        w("  " + ", ".join(_ts(cell) for cell in cells) + ",\n")
    w(")\n#block(inset: (x: 2pt))[#set text(size: 8pt, fill: luma(70))\n")
    w(
        _tc(
            "Hosts are pinged in short bursts, at the same time, including during outages. "
            f"“Outside outages” leaves out bursts within {OUTAGE_MARGIN_SECONDS:.0f} seconds of a detected outage. "
            "Latency is the average of each burst that got any replies.",
        )
        + "]\n]\n",
    )


def _write_quality_days(q: Quality, dates: Sequence[Date], labels: dict[str, str], w: Callable[[str], object]) -> None:
    targets = list(q.loss_by_target)
    ceiling = 100 * math.ceil(max((percentile(v, 0.95) for v in q.speed_by_day.values()), default=1) / 100) or 100
    columns, aligns, header = ["auto"], ["left"], ["[Date]"]
    if q.mbits:
        columns += ["auto", "auto", "auto", "1fr"]
        aligns += ["right", "right", "right", "left"]
        header += ["[Speed tests]", "[Median Mbit/s]", "[Slowest 5%]", f"[Range (0–{ceiling})]"]
    columns += ["auto"] * len(targets)
    aligns += ["right"] * len(targets)
    header += [f"[Loss: {_tc(_target_name(target, labels)[0])}]" for target in targets]
    w(f"""
== Speed and packet loss by day
#block[
#set text(size: 7.5pt)
#show table.cell.where(y: 0): strong
#table(
  columns: ({", ".join(columns)},),
  align: ({", ".join(f"{a} + horizon" for a in aligns)},),
  inset: (x: 4pt, y: 3pt),
  stroke: (x, y) => (bottom: 0.4pt + luma(225)),
  table.header({", ".join(header)}),
""")
    tests_by_day = q.tests_by_day
    for day in dates:
        cells = [_ts(day.isoformat())]
        if q.mbits:
            cells.append(_ts(str(tests_by_day.get(day, 0))))
            if values := q.speed_by_day.get(day):
                median, low, high = statistics.median(values), percentile(values, 0.05), percentile(values, 0.95)
                cells += [_ts(f"{median:.0f}"), _ts(f"{low:.0f}"), _range_strip(low, median, high, ceiling)]
            else:
                cells += ["[–]", "[–]", "[]"]
        cells += [_ts(_percent(loss_percent(q.loss_by_day.get((day, target), [])))) for target in targets]
        w("  " + ", ".join(cells) + ",\n")
    w(")\n#block(inset: (x: 2pt))[#set text(size: 8pt, fill: luma(70))\n")
    notes = []
    if q.mbits:
        notes.append(
            "The bar spans the middle 90% of that day's speed tests and the dark mark is the median. "
            "Speed test counts include failed tests.",
        )
    if targets:
        notes.append("Loss covers the whole day, outages included.")
    w(_tc(" ".join(notes)) + "]\n]\n")


def _range_strip(low: float, median: float, high: float, ceiling: float) -> str:
    def pct(value: float) -> str:
        return f"{100 * value / ceiling:.2f}%"

    return (
        "box(width: 100%, height: 6pt, fill: luma(243))["
        f"#place(left, dx: {pct(low)}, rect(width: {pct(high - low)}, height: 6pt, fill: {PALE_BLUE}))"
        f"#place(left, dx: {pct(median)}, rect(width: 1.5pt, height: 6pt, fill: rgb(16, 62, 122)))]"
    )


@contextlib.contextmanager
def _open_output(path: str) -> Iterator[TextIO]:
    if path == "-":
        yield sys.stdout
    else:
        with open(path, "w", encoding="utf-8") as f:
            yield f


def compile_pdf(source: str, path: str) -> None:
    try:
        subprocess.run(["typst", "compile", "-", path], input=source, text=True, check=True)
    except FileNotFoundError:
        raise SystemExit("typst is not on PATH; write the .typ with -o report.typ and compile it elsewhere") from None
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"typst failed to compile the report (exit {exc.returncode})") from None


# --- cli ----------------------------------------------------------------------


def parse_day(value: str) -> Date:
    try:
        return Date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {value!r}") from None


def parse_label(value: str) -> tuple[str, str]:
    host, sep, name = value.partition("=")
    if not (sep and host and name):
        raise argparse.ArgumentTypeError(f"expected HOST=NAME, got {value!r}")
    return host.removeprefix("ping:"), name


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument(
        "paths",
        nargs="+",
        metavar="EVENTS",
        help="event JSONL from distill_journal.py or nurin --event-log (- for stdin)",
    )
    ap.add_argument("-o", "--output", default="-", help="output file (default: stdout)")
    ap.add_argument(
        "--format",
        choices=("tsv", "csv", "md", "typst"),
        default="tsv",
        help="output format; typst writes a laid-out report, or a PDF if -o ends in .pdf (default: %(default)s)",
    )
    ap.add_argument(
        "--title",
        default="Internet connectivity report",
        help="heading for the typst report (default: %(default)s)",
    )
    ap.add_argument(
        "--note",
        dest="notes",
        action="append",
        default=[],
        metavar="TEXT",
        help="extra paragraph for the typst report's preamble; repeatable",
    )
    ap.add_argument(
        "--label",
        dest="labels",
        action="append",
        default=[],
        type=parse_label,
        metavar="HOST=NAME",
        help="what to call a packet loss host in the typst report; repeatable",
    )
    ap.add_argument(
        "--heatmap",
        choices=("minutes", "count"),
        default="minutes",
        help="shade the hour grid by minutes down or by number of outages (default: %(default)s)",
    )
    ap.add_argument(
        "--tz",
        default=DEFAULT_TZ,
        help="timezone for dates and clock times, e.g. Europe/Helsinki (default: %(default)s)",
    )
    ap.add_argument("--since", type=parse_day, metavar="YYYY-MM-DD", help="only include days from this date on")
    ap.add_argument(
        "--until", type=parse_day, metavar="YYYY-MM-DD", help="only include days up to and including this date"
    )
    ap.add_argument(
        "--min-minutes",
        type=float,
        default=0.0,
        help="leave out outages shorter than this many minutes (default: %(default)s)",
    )
    ap.add_argument(
        "--dedupe-seconds",
        type=float,
        default=DEFAULT_DEDUPE_SECONDS,
        help=(
            "treat outages whose start and end are this close as the same outage seen twice, "
            "e.g. from a journal dump and an event log covering the same period; "
            "0 counts every copy (default: %(default)s)"
        ),
    )
    ap.add_argument("--all-days", action="store_true", help="also list monitored days that had no outages")
    ap.add_argument("--ascii", action="store_true", help="use '-' instead of an en dash between times")
    args = ap.parse_args()

    cal = Calendar(args.tz)
    outages, coverage, speeds, losses = read_events(args.paths, dedupe_seconds=args.dedupe_seconds)

    window = Interval(coverage[0].start, coverage[-1].end)
    if args.since:
        window = Interval(max(window.start, cal.midnight(args.since)), window.end)
    if args.until:
        window = Interval(window.start, min(window.end, cal.midnight(args.until + timedelta(days=1))))
    if window.end <= window.start:
        raise SystemExit("The requested --since/--until window contains no data.")

    def clip(intervals: Sequence[Interval]) -> list[Interval]:
        clipped = []
        for i in intervals:
            start, end = max(i.start, window.start), min(i.end, window.end)
            # An outage of no length is still worth reporting when its end is only
            # estimated: the monitor saw the connection go down and then died, so
            # how long it stayed down is unknown. Coverage of no length is nothing.
            if end > start or (end == start and i.estimated_end):
                clipped.append(Interval(start, end, i.estimated_end and end == i.end))
        return clipped

    # Filter whole outages, not the per-day pieces they get cut into, so an
    # outage across midnight is either reported in full or not at all.
    in_window = [o for o in clip(outages) if o.seconds / 60 >= args.min_minutes]
    days = build_days(cal, in_window, clip(coverage), window)
    rows = make_rows(
        cal,
        days,
        all_days=args.all_days,
        dash="-" if args.ascii else "–",
    )

    summary = summarize(days, in_window)
    notes = [*METHOD_NOTES, *args.notes]
    if args.min_minutes > 0:
        notes.insert(
            len(METHOD_NOTES),
            f"Outages shorter than {args.min_minutes:g} minutes are left out of this report; "
            f"the figures above cover only the outages listed.",
        )
    report = Report(
        cal=cal,
        days=days,
        rows=rows,
        summary=summary,
        tz_name=args.tz,
        title=args.title,
        notes=notes,
        heatmap_metric=args.heatmap,
        min_minutes=args.min_minutes,
        quality=build_quality(cal, speeds, losses, outages, window),
        labels=dict(args.labels),
    )

    writer = {"tsv": write_tsv, "csv": write_csv, "md": write_markdown, "typst": write_typst}[args.format]
    if args.format == "typst" and args.output.endswith(".pdf"):
        source = io.StringIO()
        writer(report, source)
        compile_pdf(source.getvalue(), args.output)
    else:
        with _open_output(args.output) as out:
            writer(report, out)

    print(
        f"{summary.first} .. {summary.last}: "
        f"{summary.monitored_days} days monitored ({summary.monitored_hours:.1f} h), "
        f"{summary.outages} outages totalling {summary.down_hours:.2f} h "
        f"({summary.availability:.3f} % availability), "
        f"longest {summary.longest_minutes:.1f} min, "
        f"{len(rows)} rows written",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()

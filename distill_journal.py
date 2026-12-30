"""
Distill journalctl JSONL dumps of the nurin service into
connectivity events ("internet went down" / "internet restored").

Usage:
    python distill_journal.py *log*.jsonl -o events.jsonl
    python distill_journal.py *log*.jsonl nurin-events.jsonl -o all-events.jsonl

Lines that are already events - from an earlier run of this script, or from
nurin's own --event-log, which writes the same schema live - are passed straight
through, so a pile of journal dumps and event logs normalizes into one stream.

Output is JSONL, one event per line, in chronological order:

    {"type": "down", "ts": ..., "epoch": ..., "target": ..., "start_estimated": false}
    {"type": "up",   "ts": ..., "epoch": ..., "duration_s": ..., "failed_checks": ...,
     "down_actions": ..., "reason": "recovered", "end_estimated": false, ...}
    {"type": "gap",  "ts": ..., "end_ts": ..., "duration_s": ..., "reason": "monitor_offline"}
    {"type": "coverage", "ts": ..., "end_ts": ..., "duration_s": ...}

Every "down" is followed by exactly one "up"; `reason` says how the outage ended
("recovered" = the monitor actually saw a successful check again), so stage 2 can
tell real recoveries from ones cut short by the monitor going away.

"gap" events mark stretches where the monitor was not running at all - during those
we know nothing about connectivity, and they should not be counted as uptime.
"coverage" events are the flip side: the stretches that were watched, taken from
the service's systemd invocations (a monitor with nothing to report logs nothing
for hours, so its last log line says nothing about when it stopped).
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import gzip
import itertools
import json
import re
import sys
from collections.abc import Iterable, Iterator, Sequence
from datetime import datetime, timezone
from typing import Any, TextIO

# --- journal message parsing -------------------------------------------------

# nurin's own log lines look like:
#   "2023-04-17 19:05:23,186 WARNING: Ping timed out"
LOG_LINE_RE = re.compile(
    r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} (?P<level>[A-Z]+): (?P<text>.*)$",
    re.DOTALL,
)

FAILED_RE = re.compile(r"^Target failed: (?P<target>.+?), counter (?P<counter>\d+)$")
SUCCESS_RE = re.compile(r"^Success: (?P<target>.+?); counter had been (?P<counter>\d+)$")
DOWN_ACTIONS_RE = re.compile(r"^Counter reached (?P<counter>\d+)/(?P<down_count>\d+), running down actions$")
UP_ACTIONS_RE = re.compile(r"^Up again! Running up actions\.$")
HELLO_RE = re.compile(r"^Hello, this is nurin ")
TARGET_RE = re.compile(r"^(?P<cls>\w+)\((?:host|url)='(?P<value>[^']*)'\)$")

CHECK_KINDS = frozenset({"check_failed", "check_ok", "down_actions"})

# Event types written by this script and by nurin's own --event-log.
# The samples and actions matter downstream as proof that the monitor was running.
EVENT_KINDS = frozenset({"down", "up", "gap", "coverage", "start", "stop", "speed", "loss", "action"})


def _clean_target(target: str) -> str:
    """PingTarget(host='8.8.8.8') -> ping:8.8.8.8"""
    m = TARGET_RE.match(target)
    if not m:
        return target
    kind = m.group("cls").removesuffix("Target").lower()
    return f"{kind}:{m.group('value')}"


@dataclasses.dataclass(frozen=True)
class Entry:
    """One interesting journal line, boiled down to what we need."""

    epoch: float
    kind: str  # check_failed | check_ok | down_actions
    target: str | None = None


@dataclasses.dataclass
class Span:
    """A stretch of time the monitor is known to have been running."""

    start: float
    end: float


def parse_monitor_line(message: str) -> tuple[str, str | None] | None:
    """
    Recognize one of nurin's own log lines and boil it down to (kind, target).

    Returns ("other", None) for nurin lines we don't act on, and None for lines
    that aren't nurin's at all (ping output, systemd chatter, aplay noise, ...).
    """
    m = LOG_LINE_RE.match(message)
    if not m:
        return None
    text = m.group("text")
    if HELLO_RE.match(text):
        # The monitor announcing itself: the first line of a fresh run.
        return ("run_start", None)
    if fm := FAILED_RE.match(text):
        return ("check_failed", _clean_target(fm.group("target")))
    if sm := SUCCESS_RE.match(text):
        # Only logged when the down counter was non-zero, i.e. this ends an outage.
        return ("check_ok", _clean_target(sm.group("target")))
    if UP_ACTIONS_RE.match(text):
        # A success too; the only one visible after --reset-after-down-action
        # zeroed the counter mid-outage.
        return ("check_ok", None)
    if DOWN_ACTIONS_RE.match(text):
        return ("down_actions", None)
    return ("other", None)


@contextlib.contextmanager
def _open_output(path: str) -> Iterator[TextIO]:
    if path == "-":
        yield sys.stdout
    else:
        with open(path, "w", encoding="utf-8") as f:
            yield f


def _open(path: str) -> TextIO:
    if path == "-":
        return sys.stdin
    if path.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return open(path, encoding="utf-8", errors="replace")


def is_event_line(record: dict[str, Any]) -> bool:
    """
    Is this line already an event, rather than a journal record?

    Both an earlier run of this script and nurin's own --event-log write these, so
    a mix of journal dumps and event logs can be normalized in one pass.
    """
    return record.get("type") in EVENT_KINDS and isinstance(record.get("epoch"), (int, float))


def read_entries(  # noqa: C901
    paths: Sequence[str],
) -> tuple[list[Entry], list[Span], list[dict[str, Any]], dict[str, int]]:
    """
    Read all files, drop duplicates, return check entries, coverage spans and any
    ready-made events that were passed in.

    Coverage is tracked per systemd invocation of the service: every journal
    record belonging to one run - systemd's "Started ..." line, nurin's own
    output, and systemd's stop/restart lines - bounds the time the monitor was
    up. That matters because a monitor with nothing to report logs nothing for
    hours, so the last log line is a terrible estimate of when a run ended.
    Dumps without any systemd metadata (a monitor run by hand, or in a container)
    fall back to nurin's own "Hello, this is nurin" line to delimit runs.
    """
    stats = {"lines": 0, "bad_json": 0, "duplicates": 0, "entries": 0, "events": 0}
    seen_cursors: set[str] = set()
    entries: list[Entry] = []
    passthrough: list[dict[str, Any]] = []
    bounds: dict[str, list[float]] = {}
    monitor_invocations: set[str] = set()
    run_number = 0
    run_key = f"run{run_number}"
    for path in paths:
        with _open(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                stats["lines"] += 1
                try:
                    record = json.loads(line)
                except ValueError:
                    stats["bad_json"] += 1
                    continue
                cursor = record.get("__CURSOR")
                if cursor is not None:
                    if cursor in seen_cursors:
                        stats["duplicates"] += 1
                        continue
                    seen_cursors.add(cursor)
                if is_event_line(record):
                    passthrough.append(record)
                    stats["events"] += 1
                    continue
                try:
                    epoch = int(record["__REALTIME_TIMESTAMP"]) / 1_000_000
                except (KeyError, TypeError, ValueError):
                    continue
                message = record.get("MESSAGE")
                parsed = parse_monitor_line(message) if isinstance(message, str) else None
                kind, target = parsed if parsed else (None, None)
                if kind == "run_start":
                    run_number += 1  # a fresh run begins on this line
                    run_key = f"run{run_number}"
                # systemd's own lines about the unit carry the invocation they
                # concern in INVOCATION_ID; the service's lines carry it in
                # _SYSTEMD_INVOCATION_ID.
                invocation = record.get("INVOCATION_ID") or record.get("_SYSTEMD_INVOCATION_ID")
                if invocation is None and kind is not None:
                    invocation = run_key
                if invocation:
                    seen = bounds.setdefault(invocation, [epoch, epoch])
                    seen[0] = min(seen[0], epoch)
                    seen[1] = max(seen[1], epoch)
                if kind is None:
                    continue
                if invocation:
                    monitor_invocations.add(invocation)
                if kind in CHECK_KINDS:
                    entries.append(Entry(epoch, kind, target))
    entries.sort(key=lambda e: e.epoch)
    stats["entries"] = len(entries)
    # Only invocations that actually ran the monitor count as coverage; other
    # units' records in the same dump are ignored.
    spans = merge_spans(Span(lo, hi) for invocation, (lo, hi) in bounds.items() if invocation in monitor_invocations)
    return entries, spans, passthrough, stats


def merge_spans(spans: Iterable[Span]) -> list[Span]:
    merged: list[Span] = []
    for span in sorted(spans, key=lambda s: s.start):
        if merged and span.start <= merged[-1].end:
            merged[-1].end = max(merged[-1].end, span.end)
        else:
            merged.append(Span(span.start, span.end))
    return merged


# --- outage state machine ----------------------------------------------------


def _ts(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="milliseconds")


@dataclasses.dataclass
class Outage:
    start_epoch: float
    target: str | None
    failed_checks: int = 0
    down_actions: int = 0
    last_failure_epoch: float = 0.0
    start_estimated: bool = False
    spans_restart: bool = False


def distill(  # noqa: C901
    entries: Iterable[Entry],
    spans: Sequence[Span],
    *,
    max_gap: float,
    min_failures: int,
) -> Iterator[dict[str, Any]]:
    """Turn the entry stream into down/up/gap events (chronological)."""
    events: list[dict[str, Any]] = []
    outage: Outage | None = None
    span_index = 0
    last_epoch: float | None = None

    def close(end_epoch: float, reason: str, *, end_estimated: bool) -> None:
        nonlocal outage
        assert outage is not None
        if outage.failed_checks >= min_failures:
            events.append(
                {
                    "type": "down",
                    "ts": _ts(outage.start_epoch),
                    "epoch": round(outage.start_epoch, 6),
                    "target": outage.target,
                    "start_estimated": outage.start_estimated,
                },
            )
            events.append(
                {
                    "type": "up",
                    "ts": _ts(end_epoch),
                    "epoch": round(end_epoch, 6),
                    "down_ts": _ts(outage.start_epoch),
                    "down_epoch": round(outage.start_epoch, 6),
                    "duration_s": round(end_epoch - outage.start_epoch, 3),
                    "failed_checks": outage.failed_checks,
                    "down_actions": outage.down_actions,
                    "target": outage.target,
                    "reason": reason,
                    "start_estimated": outage.start_estimated,
                    "end_estimated": end_estimated,
                    "spans_restart": outage.spans_restart,
                },
            )
        outage = None

    # Publish what was actually watched, so downstream can tell "no outage" from
    # "nobody was looking".
    for span in spans:
        events.append(
            {
                "type": "coverage",
                "ts": _ts(span.start),
                "epoch": round(span.start, 6),
                "end_ts": _ts(span.end),
                "end_epoch": round(span.end, 6),
                "duration_s": round(span.end - span.start, 3),
            },
        )

    # Every hole between two runs of the monitor is time we know nothing about.
    for previous, following in itertools.pairwise(spans):
        if following.start - previous.end >= max_gap:
            events.append(
                {
                    "type": "gap",
                    "ts": _ts(previous.end),
                    "epoch": round(previous.end, 6),
                    "end_ts": _ts(following.start),
                    "end_epoch": round(following.start, 6),
                    "duration_s": round(following.start - previous.end, 3),
                    "reason": "monitor_offline",
                },
            )

    for entry in entries:
        # Did the monitor go away between the previous entry and this one?
        previous_index = span_index
        while span_index + 1 < len(spans) and entry.epoch >= spans[span_index + 1].start:
            span_index += 1
        if span_index != previous_index and outage is not None:
            biggest_hole = max(
                (spans[i + 1].start - spans[i].end for i in range(previous_index, span_index)),
                default=0.0,
            )
            if biggest_hole >= max_gap:
                close(outage.last_failure_epoch, "monitor_gone", end_estimated=True)
            else:
                # A brief restart in the middle of an outage: connectivity did not
                # change just because the monitor bounced, so keep the outage open.
                outage.spans_restart = True
        last_epoch = entry.epoch

        if entry.kind == "check_failed":
            if outage is None:
                outage = Outage(start_epoch=entry.epoch, target=entry.target)
            outage.failed_checks += 1
            outage.last_failure_epoch = entry.epoch
        elif entry.kind == "check_ok":
            if outage is not None:
                close(entry.epoch, "recovered", end_estimated=False)
        elif entry.kind == "down_actions":
            if outage is None:
                # Log starts mid-outage: we missed the failures that led here.
                outage = Outage(
                    start_epoch=entry.epoch,
                    target=entry.target,
                    start_estimated=True,
                    last_failure_epoch=entry.epoch,
                )
            outage.down_actions += 1

    if outage is not None and last_epoch is not None:
        close(outage.last_failure_epoch or last_epoch, "log_end", end_estimated=True)

    events.sort(key=lambda e: e["epoch"])
    yield from events


# --- cli ---------------------------------------------------------------------


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument(
        "paths",
        nargs="+",
        metavar="JSONL",
        help="journalctl -o json dumps (.gz ok, - for stdin)",
    )
    ap.add_argument("-o", "--output", default="-", help="output JSONL file (default: stdout)")
    ap.add_argument(
        "--max-gap",
        type=float,
        default=300.0,
        help="seconds without the monitor running before it counts as a coverage gap (default: %(default)s)",
    )
    ap.add_argument(
        "--min-failures",
        type=int,
        default=1,
        help="ignore outages with fewer than this many failed checks (default: %(default)s)",
    )
    args = ap.parse_args()

    entries, spans, passthrough, stats = read_entries(args.paths)
    distilled = list(distill(entries, spans, max_gap=args.max_gap, min_failures=args.min_failures))
    # Events that were already events when they came in ride along unchanged.
    events = sorted([*distilled, *passthrough], key=lambda e: e["epoch"])

    with _open_output(args.output) as out:
        for event in events:
            out.write(json.dumps(event, ensure_ascii=False) + "\n")

    # Counted over what this run distilled; passed-through events may describe the
    # same outages from the other side and are reported separately.
    outages = [e for e in distilled if e["type"] == "up"]
    gaps = [e for e in distilled if e["type"] == "gap"]
    downtime = sum(e["duration_s"] for e in outages)
    monitored = sum(s.end - s.start for s in spans)
    print(
        f"{stats['lines']} lines ({stats['bad_json']} unparseable, {stats['duplicates']} duplicate, "
        f"{stats['events']} already events) "
        f"-> {stats['entries']} check events -> {len(outages)} outages "
        f"({downtime / 3600:.1f} h of downtime), "
        f"{len(spans)} monitored spans ({monitored / 3600:.1f} h), "
        f"{len(gaps)} coverage gaps",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()

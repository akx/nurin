import itertools
import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from nurin.__about__ import __version__
from nurin.checks.loss import measure_loss, parse_ping_output
from nurin.checks.speed import measure_download_speed
from nurin.cli import cli
from nurin.event_log import loss_event
from nurin.models.config import Config
from nurin.models.result import CheckResult, LossResult, SpeedResult
from nurin.models.target import URLTarget
from nurin.run import run


def test_ping(runner: CliRunner, run_spy) -> None:
    result = runner.invoke(
        cli,
        [
            "run",
            "--max-cycles=1",
            "--regular-check-interval=0",
            "--ping-target=localhost",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert run_spy.call_count == 1  # ping!


def test_http(runner: CliRunner, http_server, run_spy) -> None:
    _hs, port = http_server
    result = runner.invoke(
        cli,
        [
            "run",
            "--max-cycles=1",
            "--regular-check-interval=0",
            f"--url-target=http://localhost:{port}",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert run_spy.call_count == 1  # wget!


TARGET = URLTarget(url="http://nope.invalid")


def _run_with_event_log(
    monkeypatch: pytest.MonkeyPatch,
    event_log: Path,
    successes: list[bool],
    **config_kwargs,
) -> list[dict]:
    """Run one check per entry in `successes`, return the events that were logged."""
    results = iter(successes)

    def fake_check_url(url_target, timeout=10):
        return CheckResult(
            target=url_target,
            timeout=timeout,
            duration=0.125,
            success=next(results),
        )

    clock = itertools.count(1_000_000, 10)  # start, one per cycle, stop
    monkeypatch.setattr("nurin.run.check_url", fake_check_url)
    monkeypatch.setattr("nurin.run.now_epoch", lambda: float(next(clock)))
    run(
        Config(
            down_actions=[],
            down_check_interval=0,
            event_log=event_log,
            max_cycles=len(successes),
            regular_check_interval=0,
            targets=[TARGET],
            up_actions=[],
            **config_kwargs,
        ),
    )
    return [json.loads(line) for line in event_log.read_text().splitlines()]


def test_event_log_blip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A single failed check never reaches down-count, but is still an outage.
    events = _run_with_event_log(
        monkeypatch,
        tmp_path / "events.jsonl",
        [False, True],
        down_count=3,
    )
    expected_start = {
        "type": "start",
        "ts": "1970-01-12T13:46:40.000+00:00",
        "epoch": 1000000.0,
        "version": __version__,
        "targets": ["url:http://nope.invalid"],
    }
    expected_down = {
        "type": "down",
        "ts": "1970-01-12T13:46:50.000+00:00",
        "epoch": 1000010.0,
        "target": "url:http://nope.invalid",
        "start_estimated": False,
    }
    expected_up = {
        "type": "up",
        "ts": "1970-01-12T13:47:00.000+00:00",
        "epoch": 1000020.0,
        "down_ts": "1970-01-12T13:46:50.000+00:00",
        "down_epoch": 1000010.0,
        "duration_s": 10.0,
        "failed_checks": 1,
        "down_actions": 0,
        "target": "url:http://nope.invalid",
        "reason": "recovered",
        "start_estimated": False,
        "end_estimated": False,
        "spans_restart": False,
    }
    assert [e["type"] for e in events] == ["start", "down", "up", "stop"]
    assert events[0] == expected_start
    assert events[1] == expected_down
    assert events[2] == expected_up
    assert events[3]["reason"] == "done"
    # The keys come out in the same order distill_journal.py writes them, so live
    # and distilled logs read identically.
    assert [list(e) for e in events[1:3]] == [list(expected_down), list(expected_up)]


def test_event_log_counts_down_actions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Six failures at down-count 3 with the counter resetting: two down actions,
    # and one down/up pair for the whole outage.
    events = _run_with_event_log(
        monkeypatch,
        tmp_path / "events.jsonl",
        [False] * 6 + [True],
        down_count=3,
        reset_after_down_action=True,
    )
    assert [e["type"] for e in events] == ["start", "down", "up", "stop"]
    up = events[2]
    assert up["failed_checks"] == 6
    assert up["down_actions"] == 2  # matches failed_checks // down_count
    assert up["duration_s"] == 60.0
    assert up["reason"] == "recovered"


def test_event_log_exit_mid_outage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = _run_with_event_log(
        monkeypatch,
        tmp_path / "events.jsonl",
        [False, False],
        down_count=3,
    )
    assert [e["type"] for e in events] == ["start", "down", "up", "stop"]
    up = events[2]
    assert up["reason"] == "monitor_gone"
    assert up["end_estimated"] is True
    # Ends at the last failed check, not at our own shutdown.
    assert up["epoch"] == 1000020.0
    assert up["duration_s"] == 10.0
    assert events[3]["epoch"] == 1000030.0


def test_event_log_appends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    event_log = tmp_path / "events.jsonl"
    first = _run_with_event_log(monkeypatch, event_log, [True], down_count=3)
    both = _run_with_event_log(monkeypatch, event_log, [True], down_count=3)
    assert [e["type"] for e in first] == ["start", "stop"]
    assert [e["type"] for e in both] == ["start", "stop", "start", "stop"]


def _fake_speed_result(url: str, **kwargs) -> SpeedResult:
    return SpeedResult(
        url=url,
        bytes=1_000_000,
        duration=2.0,
        ttfb=0.25,
        success=True,
        truncated=True,
        **kwargs,
    )


def _run_with_speed_tests(
    monkeypatch: pytest.MonkeyPatch,
    event_log: Path,
    cycles: int,
    **config_kwargs,
) -> tuple[list[dict], list[str]]:
    """Run `cycles` successful checks, return the events logged and the URLs fetched."""
    fetched: list[str] = []

    def fake_measure(url, *, timeout, max_bytes):
        fetched.append(url)
        return _fake_speed_result(url)

    def fake_check_url(url_target, timeout=10):
        return CheckResult(target=url_target, timeout=timeout, duration=0.125, success=True)

    clock = itertools.count(1_000_000, 10)
    monkeypatch.setattr("nurin.run.check_url", fake_check_url)
    monkeypatch.setattr("nurin.run.measure_download_speed", fake_measure)
    monkeypatch.setattr("nurin.run.now_epoch", lambda: float(next(clock)))
    run(
        Config(
            down_actions=[],
            down_check_interval=0,
            event_log=event_log,
            max_cycles=cycles,
            regular_check_interval=0,
            targets=[TARGET],
            up_actions=[],
            **config_kwargs,
        ),
    )
    events = [json.loads(line) for line in event_log.read_text().splitlines()]
    return events, fetched


def test_speed_test_off_without_urls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events, fetched = _run_with_speed_tests(monkeypatch, tmp_path / "events.jsonl", 2)
    assert not fetched
    assert [e["type"] for e in events] == ["start", "stop"]


def test_speed_test_event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events, fetched = _run_with_speed_tests(
        monkeypatch,
        tmp_path / "events.jsonl",
        1,
        speed_test_urls=["http://speed.invalid/file"],
        speed_test_interval=0,
    )
    assert fetched == ["http://speed.invalid/file"]
    assert [e["type"] for e in events] == ["start", "speed", "stop"]
    assert events[1] == {
        "type": "speed",
        "ts": "1970-01-12T13:47:00.000+00:00",
        "epoch": 1000020.0,
        "url": "http://speed.invalid/file",
        "success": True,
        "bytes": 1_000_000,
        "duration_s": 2.0,
        "ttfb_s": 0.25,
        "bytes_per_second": 500000.0,
        "mbit_per_second": 4.0,
        "truncated": True,
        "error": None,
    }


def test_speed_test_interval_is_respected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The fake clock ticks 10 s per epoch call, so an hour-long interval only
    # leaves room for the baseline sample.
    events, fetched = _run_with_speed_tests(
        monkeypatch,
        tmp_path / "events.jsonl",
        4,
        speed_test_urls=["http://speed.invalid/file"],
        speed_test_interval=3600,
    )
    assert len(fetched) == 1  # only the baseline sample is due
    assert [e["type"] for e in events] == ["start", "speed", "stop"]


def test_speed_test_urls_are_shuffled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    urls = [f"http://speed.invalid/{i}" for i in range(4)]
    _events, fetched = _run_with_speed_tests(
        monkeypatch,
        tmp_path / "events.jsonl",
        8,
        speed_test_urls=urls,
        speed_test_interval=0,
    )
    # Every URL is used equally often: two full shuffles of the four URLs.
    assert len(fetched) == 8
    assert sorted(fetched[:4]) == urls
    assert sorted(fetched[4:]) == urls


def test_speed_test_skipped_during_outage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    results = iter([True, False, False, True])

    def fake_check_url(url_target, timeout=10):
        return CheckResult(target=url_target, timeout=timeout, duration=0.125, success=next(results))

    fetched: list[str] = []

    def fake_measure(url, *, timeout, max_bytes):
        fetched.append(url)
        return _fake_speed_result(url)

    clock = itertools.count(1_000_000, 10)
    monkeypatch.setattr("nurin.run.check_url", fake_check_url)
    monkeypatch.setattr("nurin.run.measure_download_speed", fake_measure)
    monkeypatch.setattr("nurin.run.now_epoch", lambda: float(next(clock)))
    event_log = tmp_path / "events.jsonl"
    run(
        Config(
            down_actions=[],
            down_check_interval=0,
            down_count=99,
            event_log=event_log,
            max_cycles=4,
            regular_check_interval=0,
            targets=[TARGET],
            up_actions=[],
            speed_test_urls=["http://speed.invalid/file"],
            speed_test_interval=0,
        ),
    )
    # Cycles 2 and 3 are mid-outage, so only the two successful ones sample.
    assert len(fetched) == 2
    events = [json.loads(line) for line in event_log.read_text().splitlines()]
    assert [e["type"] for e in events] == ["start", "speed", "down", "up", "speed", "stop"]


def test_measure_download_speed(http_server, tmp_path: Path) -> None:
    _hs, port = http_server
    (tmp_path / "blob.bin").write_bytes(b"x" * 262144)
    result = measure_download_speed(f"http://localhost:{port}/blob.bin", timeout=10)
    assert result.success
    assert result.error is None
    assert result.bytes == 262144
    assert not result.truncated
    assert result.bytes_per_second > 0
    assert result.ttfb is not None


def test_measure_download_speed_truncates(http_server, tmp_path: Path) -> None:
    _hs, port = http_server
    (tmp_path / "blob.bin").write_bytes(b"x" * 262144)
    result = measure_download_speed(f"http://localhost:{port}/blob.bin", timeout=10, max_bytes=1024)
    assert result.success
    assert result.truncated
    assert 1024 <= result.bytes < 262144


def test_measure_download_speed_failure(http_server) -> None:
    _hs, port = http_server
    result = measure_download_speed(f"http://localhost:{port}/nope.bin", timeout=10)
    assert not result.success
    assert result.bytes == 0
    assert result.error and "HTTPError" in result.error


def test_speed_test_cli(runner: CliRunner, http_server, tmp_path: Path) -> None:
    _hs, port = http_server
    (tmp_path / "blob.bin").write_bytes(b"x" * 65536)
    event_log = tmp_path / "cli-events.jsonl"
    result = runner.invoke(
        cli,
        [
            "run",
            "--max-cycles=1",
            "--regular-check-interval=0",
            f"--url-target=http://localhost:{port}",
            f"--speed-test-url=http://localhost:{port}/blob.bin",
            "--speed-test-interval=0",
            f"--event-log={event_log}",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    events = [json.loads(line) for line in event_log.read_text().splitlines()]
    speed = next(e for e in events if e["type"] == "speed")
    assert speed["url"] == f"http://localhost:{port}/blob.bin"
    assert speed["success"] is True
    assert speed["bytes"] == 65536
    assert speed["mbit_per_second"] > 0


LINUX_PARTIAL_LOSS = """\
PING 10.20.192.1 (10.20.192.1) 56(84) bytes of data.
64 bytes from 10.20.192.1: icmp_seq=1 ttl=254 time=2.71 ms

--- 10.20.192.1 ping statistics ---
50 packets transmitted, 44 received, 12% packet loss, time 9874ms
rtt min/avg/max/mdev = 2.705/15.350/27.583/7.717 ms
"""

LINUX_TOTAL_LOSS = """\
PING 192.0.2.1 (192.0.2.1) 56(84) bytes of data.

--- 192.0.2.1 ping statistics ---
20 packets transmitted, 0 received, 100% packet loss, time 3805ms
"""

MACOS_PARTIAL_LOSS = """\
PING 1.1.1.1 (1.1.1.1): 56 data bytes

--- 1.1.1.1 ping statistics ---
20 packets transmitted, 19 packets received, 5.0% packet loss
round-trip min/avg/max/stddev = 9.310/21.021/29.586/7.089 ms
"""


def test_parse_ping_output_partial_loss() -> None:
    result = parse_ping_output("10.20.192.1", LINUX_PARTIAL_LOSS)
    assert result == LossResult(
        host="10.20.192.1",
        sent=50,
        received=44,
        rtt_min_ms=2.705,
        rtt_avg_ms=15.35,
        rtt_max_ms=27.583,
        rtt_mdev_ms=7.717,
    )
    assert result.loss_pct == 12.0


def test_parse_ping_output_total_loss() -> None:
    result = parse_ping_output("192.0.2.1", LINUX_TOTAL_LOSS)
    assert result is not None
    assert (result.sent, result.received, result.loss_pct) == (20, 0, 100.0)
    assert result.rtt_avg_ms is None  # no replies, no round-trip times
    assert result.error is None  # total loss is a measurement, not a failure


def test_parse_ping_output_macos() -> None:
    result = parse_ping_output("1.1.1.1", MACOS_PARTIAL_LOSS)
    assert result is not None
    assert (result.sent, result.received, result.loss_pct) == (20, 19, 5.0)
    assert result.rtt_max_ms == 29.586


def test_parse_ping_output_no_summary() -> None:
    assert parse_ping_output("nope.invalid", "ping: nope.invalid: Name or service not known\n") is None


def test_loss_event() -> None:
    result = parse_ping_output("10.20.192.1", LINUX_PARTIAL_LOSS)
    assert result is not None
    assert loss_event(result, 1_000_000.0) == {
        "type": "loss",
        "ts": "1970-01-12T13:46:40.000+00:00",
        "epoch": 1000000.0,
        "target": "ping:10.20.192.1",
        "sent": 50,
        "received": 44,
        "loss_pct": 12.0,
        "rtt_min_ms": 2.705,
        "rtt_avg_ms": 15.35,
        "rtt_max_ms": 27.583,
        "rtt_mdev_ms": 7.717,
        "error": None,
    }


def test_loss_event_unmeasurable() -> None:
    event = loss_event(LossResult(host="nope.invalid", sent=0, received=0, error="Name or service not known"), 0.0)
    assert event["loss_pct"] is None  # not 100: nothing was lost, nothing was sent
    assert event["error"] == "Name or service not known"


def _run_with_loss(
    monkeypatch: pytest.MonkeyPatch,
    event_log: Path,
    successes: list[bool],
    **config_kwargs,
) -> tuple[list[dict], list[tuple[str, int]]]:
    """Run one check per entry in `successes`, return the events logged and the bursts sent."""
    results = iter(successes)
    bursts: list[tuple[str, int]] = []

    def fake_check_url(url_target, timeout=10):
        return CheckResult(target=url_target, timeout=timeout, duration=0.125, success=next(results))

    def fake_measure_loss(host, *, count):
        bursts.append((host, count))
        return LossResult(host=host, sent=count, received=count - 1, rtt_avg_ms=10.0)

    clock = itertools.count(1_000_000, 10)
    monkeypatch.setattr("nurin.run.check_url", fake_check_url)
    monkeypatch.setattr("nurin.run.measure_loss", fake_measure_loss)
    monkeypatch.setattr("nurin.run.now_epoch", lambda: float(next(clock)))
    run(
        Config(
            down_actions=[],
            down_check_interval=0,
            event_log=event_log,
            max_cycles=len(successes),
            regular_check_interval=0,
            targets=[TARGET],
            up_actions=[],
            **config_kwargs,
        ),
    )
    events = [json.loads(line) for line in event_log.read_text().splitlines()]
    return events, bursts


def test_loss_off_without_targets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events, bursts = _run_with_loss(monkeypatch, tmp_path / "events.jsonl", [True, True])
    assert not bursts
    assert [e["type"] for e in events] == ["start", "stop"]


def test_loss_event_per_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events, bursts = _run_with_loss(
        monkeypatch,
        tmp_path / "events.jsonl",
        [True],
        loss_targets=["10.20.192.1", "1.1.1.1"],
        loss_count=10,
        loss_interval=0,
    )
    assert sorted(bursts) == [("1.1.1.1", 10), ("10.20.192.1", 10)]
    assert [e["type"] for e in events] == ["start", "loss", "loss", "stop"]
    # Written in the order given, with the burst's start time on both.
    assert [e["target"] for e in events[1:3]] == ["ping:10.20.192.1", "ping:1.1.1.1"]
    assert events[1]["epoch"] == events[2]["epoch"]
    assert events[1]["loss_pct"] == 10.0


def test_loss_measured_during_outage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Unlike speed tests, loss is measured mid-outage too: that is when it matters most.
    events, bursts = _run_with_loss(
        monkeypatch,
        tmp_path / "events.jsonl",
        [False, False, True],
        down_count=99,
        loss_targets=["1.1.1.1"],
        loss_interval=0,
    )
    assert len(bursts) == 3
    assert [e["type"] for e in events] == ["start", "down", "loss", "loss", "up", "loss", "stop"]


def test_loss_interval_is_respected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events, bursts = _run_with_loss(
        monkeypatch,
        tmp_path / "events.jsonl",
        [True] * 4,
        loss_targets=["1.1.1.1"],
        loss_interval=3600,
    )
    assert len(bursts) == 1  # only the baseline burst is due
    assert [e["type"] for e in events] == ["start", "loss", "stop"]


def test_measure_loss_localhost() -> None:
    result = measure_loss("127.0.0.1", count=3)
    assert result.error is None
    assert (result.sent, result.received, result.loss_pct) == (3, 3, 0.0)
    assert result.rtt_avg_ms is not None


def test_measure_loss_unresolvable() -> None:
    result = measure_loss("nope.invalid", count=1)
    assert result.error
    assert result.sent == 0


def test_loss_cli(runner: CliRunner, tmp_path: Path) -> None:
    event_log = tmp_path / "cli-events.jsonl"
    result = runner.invoke(
        cli,
        [
            "run",
            "--max-cycles=1",
            "--regular-check-interval=0",
            "--ping-target=localhost",
            "--loss-target=127.0.0.1",
            "--loss-count=3",
            f"--event-log={event_log}",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    events = [json.loads(line) for line in event_log.read_text().splitlines()]
    loss = next(e for e in events if e["type"] == "loss")
    assert loss["target"] == "ping:127.0.0.1"
    assert (loss["sent"], loss["received"], loss["loss_pct"]) == (3, 3, 0.0)


def _run_with_actions(
    monkeypatch: pytest.MonkeyPatch,
    event_log: Path,
    successes: list[bool],
    **config_kwargs,
) -> tuple[list[dict], list[list[str]]]:
    """Run one check per entry in `successes`, return the events logged and the action lists run."""
    results = iter(successes)
    ran: list[list[str]] = []

    def fake_check_url(url_target, timeout=10):
        return CheckResult(target=url_target, timeout=timeout, duration=0.125, success=next(results))

    clock = itertools.count(1_000_000, 10)
    monkeypatch.setattr("nurin.run.check_url", fake_check_url)

    def fake_run_action_list(actions):
        if actions:  # recovery runs the (empty) up actions too
            ran.append(list(actions))

    monkeypatch.setattr("nurin.run.run_action_list", fake_run_action_list)
    monkeypatch.setattr("nurin.run.now_epoch", lambda: float(next(clock)))
    run(
        Config(
            down_actions=["cycle-wan"],
            down_check_interval=0,
            down_count=1,
            event_log=event_log,
            max_cycles=len(successes),
            regular_check_interval=0,
            reset_after_down_action=True,
            targets=[TARGET],
            up_actions=[],
            **config_kwargs,
        ),
    )
    events = [json.loads(line) for line in event_log.read_text().splitlines()]
    return events, ran


def test_escalation_sequence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # escalate-after 2: two WAN cycles, then the modem, then two more, then the modem again.
    events, ran = _run_with_actions(
        monkeypatch,
        tmp_path / "events.jsonl",
        [False] * 6 + [True],
        escalate_actions=["cycle-modem"],
        escalate_after=2,
    )
    assert ran == [["cycle-wan"], ["cycle-wan"], ["cycle-modem"]] * 2
    actions = [e for e in events if e["type"] == "action"]
    assert [a["kind"] for a in actions] == ["down", "down", "escalate"] * 2
    assert actions[2]["commands"] == ["cycle-modem"]
    up = next(e for e in events if e["type"] == "up")
    assert up["down_actions"] == 6  # both kinds


def test_escalation_starts_over_each_outage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _events, ran = _run_with_actions(
        monkeypatch,
        tmp_path / "events.jsonl",
        [False, False, True, False, False, False, True],
        escalate_actions=["cycle-modem"],
        escalate_after=2,
    )
    # The first outage never got as far as escalating; the second counts from zero.
    assert ran == [["cycle-wan"], ["cycle-wan"], ["cycle-wan"], ["cycle-wan"], ["cycle-modem"]]


def test_no_escalation_without_escalate_actions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events, ran = _run_with_actions(monkeypatch, tmp_path / "events.jsonl", [False] * 5 + [True], escalate_after=1)
    assert ran == [["cycle-wan"]] * 5
    assert {e["kind"] for e in events if e["type"] == "action"} == {"down"}


def test_escalation_cli(runner: CliRunner, tmp_path: Path) -> None:
    marker = tmp_path / "escalated"
    event_log = tmp_path / "cli-events.jsonl"
    result = runner.invoke(
        cli,
        [
            "run",
            "--max-cycles=2",
            "--regular-check-interval=0",
            "--down-check-interval=0",
            "--down-count=1",
            "--reset-after-down-action",
            "--url-target=http://nope.invalid/",
            "--down-action=true",
            f"--escalate-action=touch {marker}",
            "--escalate-after=1",
            f"--event-log={event_log}",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert marker.exists()
    events = [json.loads(line) for line in event_log.read_text().splitlines()]
    assert [e["kind"] for e in events if e["type"] == "action"] == ["down", "escalate"]

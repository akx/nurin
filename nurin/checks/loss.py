from __future__ import annotations

import logging
import re
import sys

from nurin.helpers.run_command import run_command
from nurin.models.result import LossResult

log = logging.getLogger(__name__)

# "20 packets transmitted, 17 received, ..." (Linux) or
# "20 packets transmitted, 17 packets received, ..." (macOS)
COUNTS_RE = re.compile(r"(\d+) packets transmitted, (\d+) (?:packets )?received")
# "rtt min/avg/max/mdev = 9.310/21.021/29.586/7.089 ms" (Linux) or
# "round-trip min/avg/max/stddev = ..." (macOS)
RTT_RE = re.compile(r"= ([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+) ms")


def parse_ping_output(host: str, output: str) -> LossResult | None:
    """
    Read the summary `ping` prints at the end of a burst; None if there is none
    (e.g. the host did not resolve, so nothing was ever sent).
    """
    counts = COUNTS_RE.search(output)
    if not counts:
        return None
    sent, received = int(counts.group(1)), int(counts.group(2))
    rtt = RTT_RE.search(output)
    rtt_min, rtt_avg, rtt_max, rtt_mdev = (float(v) for v in rtt.groups()) if rtt else (None, None, None, None)
    return LossResult(
        host=host,
        sent=sent,
        received=received,
        rtt_min_ms=rtt_min,
        rtt_avg_ms=rtt_avg,
        rtt_max_ms=rtt_max,
        rtt_mdev_ms=rtt_mdev,
    )


def measure_loss(
    host: str,
    *,
    count: int = 20,
    interval: float = 0.2,
    packet_timeout: float = 1,
) -> LossResult:
    """
    Send a burst of `count` pings to `host` and report how many came back, and how fast.

    0.2 s is the shortest interval `ping` allows an unprivileged user on Linux.
    """
    if sys.platform == "linux":
        wait = str(packet_timeout)
    elif sys.platform == "darwin":
        wait = str(packet_timeout * 1000)  # milliseconds on macOS
    else:
        return LossResult(host=host, sent=0, received=0, error=f"Unsupported platform: {sys.platform}")
    ping_cmd = ["ping", "-n", "-c", str(count), "-i", str(interval), "-W", wait, host]
    res = run_command(ping_cmd, timeout=count * interval + packet_timeout + 5)
    if res.timed_out:
        return LossResult(host=host, sent=0, received=0, error="Timed out")
    # `ping` exits nonzero when some or all replies are missing; the summary is
    # what tells us how many, so only its absence is an error.
    result = parse_ping_output(host, res.stdout)
    if result is None:
        return LossResult(host=host, sent=0, received=0, error=res.stdout.strip() or "No output from ping")
    log.info(
        "Packet loss to %s: %.1f%% (%d/%d received)%s",
        host,
        result.loss_pct,
        result.received,
        result.sent,
        f", rtt avg {result.rtt_avg_ms:.1f} ms, max {result.rtt_max_ms:.1f} ms"
        if result.rtt_avg_ms is not None
        else "",
    )
    return result

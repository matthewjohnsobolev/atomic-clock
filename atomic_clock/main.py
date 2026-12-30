"""CLI entrypoint for atomic-clock."""
from __future__ import annotations

import argparse
from collections.abc import Sequence
import os
import signal
import sys
import threading
from types import FrameType

from .discipline import INITIAL_PROBES, OPTIONAL_SERVERS, PRIMARY_SERVERS, SyncEngine
from .display import CLEAR_ALL, HIDE_CURSOR, SHOW_CURSOR, render_frame
from .ntp import mono_ns
from .tz import local_timezone, resolve_timezone

DISPLAY_HZ = 20.0
_SEC_NS = 1_000_000_000


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="atomic-clock",
        description="Minimal high-precision atomic clock.",
    )
    parser.add_argument(
        "timezone",
        nargs="?",
        default=None,
        help="IANA timezone (CET, EET, Europe/Amsterdam, UTC) or ISO 8601 offset (UTC+02:00, UTC-08:00).",
    )
    args = parser.parse_args(argv)

    try:
        tz = resolve_timezone(args.timezone)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    is_tty = sys.stdout.isatty()
    use_color = is_tty and "NO_COLOR" not in os.environ
    sys_tz = local_timezone()

    engine = SyncEngine((*OPTIONAL_SERVERS, *PRIMARY_SERVERS), optional_hosts=OPTIONAL_SERVERS)
    stop_event = threading.Event()

    def _stop(_sig: int, _frame: FrameType | None) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _stop)

    if is_tty:
        sys.stderr.write("Syncing atomic time...\n")
        sys.stderr.flush()

    if not engine.sync_once(INITIAL_PROBES):
        print("error: failed to synchronize with any NTP server", file=sys.stderr)
        return 1

    if not is_tty:
        utc_ns, sys_off, unc_ns, drift_ppm = engine.clock.now_ns()
        sys.stdout.write(
            render_frame(
                utc_ns, sys_off, unc_ns, drift_ppm, engine.get_snapshot(), tz, False, False, local_tz=sys_tz
            )
        )
        sys.stdout.flush()
        return 0

    engine.start_background()
    period_ns = int(_SEC_NS / DISPLAY_HZ)
    next_tick = mono_ns()

    sys.stdout.write(HIDE_CURSOR + CLEAR_ALL)
    sys.stdout.flush()
    try:
        while not stop_event.is_set():
            utc_ns, sys_off, unc_ns, drift_ppm = engine.clock.now_ns()
            sys.stdout.write(
                render_frame(
                    utc_ns, sys_off, unc_ns, drift_ppm, engine.get_snapshot(), tz, use_color, True, local_tz=sys_tz
                )
            )
            sys.stdout.flush()
            next_tick += period_ns
            sleep_ns = next_tick - mono_ns()
            if sleep_ns > 0:
                stop_event.wait(sleep_ns * 1e-9)
            else:
                next_tick = mono_ns()
    finally:
        engine.stop()
        sys.stdout.write(SHOW_CURSOR + "\n")
        sys.stdout.flush()

    return 0

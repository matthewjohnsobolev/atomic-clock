"""Unit tests for atomic_clock (stdlib unittest)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
import socket
import struct
import threading
import unittest
from unittest.mock import patch

import atomic_clock
from atomic_clock import discipline, display, new_year, ntp, tz as tzmod


def _dt_to_utc_ns(dt: datetime) -> int:
    delta = dt.astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000


def _unix_ns_to_ntp(unix_ns: int) -> tuple[int, int]:
    sec, rem = divmod(unix_ns, 1_000_000_000)
    return sec + ntp.NTP_EPOCH_DELTA, ((rem << 32) + 500_000_000) // 1_000_000_000


def _make_resp(
    nonce: bytes,
    t2_ns: int,
    t3_ns: int,
    stratum: int = 1,
    li: int = 0,
    mode: int = 4,
    ref_id: bytes = b"PTB\x00",
) -> bytes:
    first = ((li & 3) << 6) | (4 << 3) | (mode & 7)
    r_sec, r_frac = _unix_ns_to_ntp(t2_ns)
    t_sec, t_frac = _unix_ns_to_ntp(t3_ns)
    return struct.pack(
        ntp.NTP_FMT, first, stratum, 4, -20, 66, 131, ref_id, r_sec, r_frac, nonce, r_sec, r_frac, t_sec, t_frac
    )


class TestNTP(unittest.TestCase):
    def test_version_present(self) -> None:
        self.assertTrue(atomic_clock.__version__)

    def test_parse_valid_and_reject_invalid(self) -> None:
        nonce = b"\x01\x02\x03\x04\x05\x06\x07\x08"
        t1_m, rtt_ns, proc_ns = 100_000_000_000, 12_000_000, 500_000
        t4_m = t1_m + rtt_ns + proc_ns
        true_off = 1_700_000_000_000_000_000 - t1_m
        t2_ns = t1_m + rtt_ns // 2 + true_off
        t3_ns = t2_ns + proc_ns
        pkt = _make_resp(nonce, t2_ns, t3_ns)

        sample = ntp.parse_ntp_response(pkt, nonce, t1_m, t4_m, "ptbtime1.ptb.de", kernel_ts=True)
        self.assertTrue(sample.kernel_ts)
        self.assertLessEqual(abs(sample.delay_ns - rtt_ns), 2)
        self.assertLessEqual(abs(sample.offset_ns - true_off), 2)

        for bad_pkt, bad_nonce, expected in [
            (_make_resp(nonce, t2_ns, t3_ns, stratum=0, ref_id=b"RATE"), nonce, "RATE"),
            (pkt, b"\xff" * 8, "nonce"),
            (_make_resp(nonce, t2_ns, t3_ns, li=3), nonce, "LI=3"),
        ]:
            with self.assertRaises(ntp.NTPError) as ctx:
                ntp.parse_ntp_response(bad_pkt, bad_nonce, t1_m, t4_m, "ptbtime1.ptb.de")
            self.assertIn(expected, str(ctx.exception))

    def test_cmsg_timestampns_and_bridge(self) -> None:
        ts64 = struct.pack("=qq", 1_798_590_000, 123_456_789)
        self.assertEqual(
            ntp.parse_cmsg_timestampns([(socket.SOL_SOCKET, ntp.SO_TIMESTAMPNS, ts64)]),
            1_798_590_000_123_456_789,
        )
        ts32 = struct.pack("=ii", 1_700_000_000, 987_654_321)
        self.assertEqual(
            ntp.parse_cmsg_timestampns([(socket.SOL_SOCKET, ntp.SO_TIMESTAMPNS, ts32)]),
            1_700_000_000_987_654_321,
        )
        self.assertEqual(ntp.bridge_realtime_to_mono_ns(1_000_000, 1_000_040, 500_000, 1_000_060), 499_950)
        self.assertIsNone(ntp.bridge_realtime_to_mono_ns(1_000_100, 1_000_040, 500_000, 1_000_060))

    def test_probe_burst_fast_fail(self) -> None:
        calls = 0

        def fail_once(host: str, timeout: float = ntp.TIMEOUT_SEC) -> ntp.Sample:
            nonlocal calls
            calls += 1
            self.assertEqual(timeout, 0.25)
            raise ntp.NTPError("timed out")

        with patch.object(ntp, "query_ntp_once", side_effect=fail_once):
            res = ntp.probe_burst("169.254.169.254", 6, threading.Event(), timeout=0.25, fast_fail=True)
        self.assertEqual(res, [])
        self.assertEqual(calls, 1)


class TestDiscipline(unittest.TestCase):
    def test_aging_projection_and_outliers(self) -> None:
        t0 = 1_000_000_000_000
        t5 = t0 + 300 * 1_000_000_000
        stale = ntp.Sample("a", 1_000_000, 10_000_000, 500_000, t0)
        fresh = ntp.Sample("a", 2_000_000, 13_600_000, 1_000_000, t5)
        self.assertLess(discipline.effective_sample_cost(fresh, t5), discipline.effective_sample_cost(stale, t5))

        proj = discipline.project_sample_to_now(stale, t5, 12.0)
        self.assertEqual(proj.offset_ns, stale.offset_ns + 3_600_000)
        self.assertEqual(proj.sync_dist_ns, stale.sync_dist_ns + 4_500_000)

        cons = discipline.combine_samples([
            ntp.Sample("p1", 1_000_000, 100_000, 500_000, t5),
            ntp.Sample("p2", 1_000_000, 200_000, 500_000, t5),
            ntp.Sample("p3", 1_000_000, 150_000, 500_000, t5),
            ntp.Sample("bad", 1_000_000, 200_000_000, 500_000, t5),
        ])
        self.assertEqual(len(cons.inliers), 3)
        self.assertLessEqual(abs(cons.offset_ns - 150_000), 5)

    def test_drift_fresh_only_slew_and_step(self) -> None:
        clk = discipline.ClockDiscipline()
        m0, off0 = 2_000_000_000_000, 1_700_000_000_000_000_000
        for i in range(4):
            clk.update(off0 + i * 360_000, 800_000, mono_now=m0 + i * 30_000_000_000)
        self.assertLess(abs(clk.get_drift_ppm() - 12.0), 0.01)

        hlen = len(clk._history)
        clk.update(off0 + 1_500_000, 800_000, mono_now=m0 + 120_000_000_000, record_drift=False)
        self.assertEqual(len(clk._history), hlen)

        clk2 = discipline.ClockDiscipline()
        clk2.update(off0, 1_000_000, mono_now=m0)
        u0, *_ = clk2.now_ns(m0 + 1_000_000_000, 0)
        clk2.update(off0 - 10_000_000, 1_000_000, mono_now=m0 + 1_000_000_000)
        self.assertGreaterEqual(clk2.now_ns(m0 + 1_000_000_001, 0)[0], u0)

        clk2.update(off0 + 200_000_000, 1_000_000, mono_now=m0 + 2_000_000_000)
        self.assertEqual(clk2.now_ns(m0 + 2_000_000_000, 0)[0], (m0 + 2_000_000_000) + (off0 + 200_000_000))

    def test_optional_host_fast_fail_and_pruned(self) -> None:
        observed: dict[str, tuple[float, bool]] = {}

        def fake_probe(
            host: str,
            count: int,
            stop_event: threading.Event,
            timeout: float = ntp.TIMEOUT_SEC,
            fast_fail: bool = False,
        ) -> list[ntp.Sample]:
            observed[host] = (timeout, fast_fail)
            if host in discipline.OPTIONAL_SERVERS:
                return []
            return [ntp.Sample(host, 1_000_000, 1_700_000_000_000_000_000, 500_000, ntp.mono_ns())]

        with patch.object(discipline, "probe_burst", side_effect=fake_probe):
            eng = discipline.SyncEngine(
                (*discipline.OPTIONAL_SERVERS, "ntp1.nl.net"),
                optional_hosts=discipline.OPTIONAL_SERVERS,
            )
            self.assertTrue(eng.sync_once(6))
        self.assertEqual(observed["169.254.169.254"], (discipline.OPTIONAL_TIMEOUT_SEC, True))
        self.assertEqual(observed["ntp1.nl.net"], (ntp.TIMEOUT_SEC, False))
        self.assertEqual(eng.hosts, ["ntp1.nl.net"])


class TestTimezone(unittest.TestCase):
    def test_utc_and_iso_offsets(self) -> None:
        winter = datetime(2026, 12, 30, 0, 0, 0, tzinfo=timezone.utc)
        for name in ("UTC", "utc", "GMT", "Z", "UTC+0"):
            self.assertEqual(tzmod.resolve_timezone(name), timezone.utc)
        for name, exp in [("UTC+3", "+0300"), ("UTC-5", "-0500"), ("+02:00", "+0200"), ("+05:30", "+0530")]:
            self.assertEqual(winter.astimezone(tzmod.resolve_timezone(name)).strftime("%z"), exp)
        for bad in ("UTC+25", "UTC+14:30", "NO_SUCH"):
            with self.assertRaises(ValueError):
                tzmod.resolve_timezone(bad)
        self.assertEqual(tzmod.format_tz_label(winter.astimezone(tzmod.resolve_timezone("UTC+3")), False), "UTC+03:00")
        self.assertEqual(tzmod.format_tz_label(winter, True), "UTC (+00:00)")
        self.assertEqual(
            tzmod.format_tz_label(winter.astimezone(timezone(timedelta(hours=1), name="CET")), False),
            "CET (+01:00)",
        )

    def test_strict_iana_normalization(self) -> None:
        winter = datetime(2026, 12, 30, 0, 0, 0, tzinfo=timezone.utc)

        class FakeNotFound(Exception):
            pass

        def fake_zi(key: str) -> timezone:
            if key == "CET":
                return timezone(timedelta(hours=1), name="CET")
            raise FakeNotFound(key)

        with patch.object(tzmod, "ZoneInfo", side_effect=fake_zi), patch.object(
            tzmod, "ZoneInfoNotFoundError", FakeNotFound
        ):
            self.assertEqual(tzmod.resolve_timezone("cet").utcoffset(winter), timedelta(hours=1))
            with self.assertRaises(ValueError) as ctx:
                tzmod.resolve_timezone("PST")
            self.assertIn("IANA", str(ctx.exception))
            self.assertIn("ISO 8601", str(ctx.exception))


class TestDisplay(unittest.TestCase):
    def test_font_uniformity_and_render(self) -> None:
        ansi_re = re.compile(r"\x1b\[[0-9;]*m")
        for ch, rows in display.FONT_STUDIO.items():
            self.assertEqual(len(rows), 5)
            ew = 2 if ch in (":", ".") else 6
            for row in rows:
                self.assertEqual(len(row), ew)

        lines, vw = display.render_digits("12:34:56", "789", True)
        for line in lines:
            self.assertEqual(len(ansi_re.sub("", line)), vw)

        snap = discipline.Snapshot(
            ("169.254.169.254", "ntp1.nl.net", "ptbtime1.ptb.de", "time.cloudflare.com"),
            4,
            4,
            True,
        )
        wide = display.render_frame(
            1_798_590_000_500_000_000,
            0,
            800_000,
            0.0,
            snap,
            tzmod.resolve_timezone("UTC+3"),
            False,
            False,
            term_size=(100, 30),
            local_tz=timezone.utc,
        )
        self.assertIn("UTC+03:00", wide)
        self.assertNotIn("UTC+03:00 (+03:00)", wide)
        self.assertIn("LOCAL+NL+PTB+CF 4/4 kts", wide)

        narrow = display.render_frame(
            1_798_590_000_500_000_000,
            0,
            800_000,
            0.0,
            snap,
            timezone.utc,
            False,
            False,
            term_size=(60, 24),
            local_tz=timezone.utc,
        )
        for r in range(2, 7):
            self.assertEqual(len(narrow.splitlines()[r].lstrip()), 51)


class TestNewYear(unittest.TestCase):
    def test_phase_transitions(self) -> None:
        self.assertEqual(new_year.new_year_phase(datetime(2026, 12, 31, 23, 54, 59)), ("normal", 0))
        self.assertEqual(new_year.new_year_phase(datetime(2026, 12, 31, 23, 55, 0)), ("countdown", 300))
        self.assertEqual(new_year.new_year_phase(datetime(2026, 12, 31, 23, 59, 59)), ("countdown", 1))
        self.assertEqual(new_year.new_year_phase(datetime(2027, 1, 1, 0, 0, 0)), ("celebrate", 2027))
        self.assertEqual(new_year.new_year_phase(datetime(2027, 1, 1, 0, 4, 59)), ("celebrate", 2027))
        self.assertEqual(new_year.new_year_phase(datetime(2027, 1, 1, 0, 5, 0)), ("normal", 0))

    def test_countdown_and_celebrate_frames(self) -> None:
        snap = discipline.Snapshot(("ntp1.nl.net",), 1, 1, False)
        t_cd = _dt_to_utc_ns(datetime(2026, 12, 31, 23, 55, 0, tzinfo=timezone.utc))
        cd_frame = display.render_frame(
            t_cd, 0, 800_000, 0.0, snap, timezone.utc, True, False, term_size=(90, 24), local_tz=timezone.utc
        )
        self.assertNotIn("T-", cd_frame)
        self.assertIn(display.ORANGE, cd_frame)

        # Solid filled square confetti with smooth fade-in and fade-out
        safe = (5, 15, 10, 80)
        bg_start = new_year.render_confetti_background(96, 26, 0.0, safe)
        bg_mid = new_year.render_confetti_background(96, 26, 10.0, safe)
        bg_end = new_year.render_confetti_background(96, 26, 300.0, safe)
        self.assertEqual(sum(ch != " " for row in bg_start for ch, _ in row), 0)
        self.assertEqual(sum(ch != " " for row in bg_end for ch, _ in row), 0)
        mid_chars = {ch for row in bg_mid for ch, _ in row if ch != " "}
        self.assertTrue(mid_chars and mid_chars <= {"▪", "■", "█"})

        t_ny = _dt_to_utc_ns(datetime(2027, 1, 1, 0, 0, 10, 200_000, tzinfo=timezone.utc))
        ny_frame = display.render_frame(
            t_ny,
            0,
            800_000,
            0.0,
            snap,
            timezone.utc,
            False,
            False,
            term_size=(96, 26),
            local_tz=timezone.utc,
        )
        self.assertIn("Happy New Year 2027", ny_frame)
        self.assertLess(ny_frame.index("Happy New Year 2027"), ny_frame.index("2027-01-01"))
        lines = ny_frame.splitlines()
        self.assertGreaterEqual(len(lines), 21)
        self.assertTrue(any(ch in "".join(lines[:3] + lines[-3:]) for ch in ("▪", "■", "█")))


if __name__ == "__main__":
    unittest.main()

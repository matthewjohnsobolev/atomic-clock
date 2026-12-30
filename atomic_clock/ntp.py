"""NTPv4 wire client with Linux CLOCK_MONOTONIC_RAW and SO_TIMESTAMPNS support."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import os
import socket
import struct
import sys
import threading
import time
from typing import Any

NTP_EPOCH_DELTA = 2208988800
NTP_PORT = 123
NTP_FMT = "!BBbbiI4sII8sIIII"
NTP_SIZE = struct.calcsize(NTP_FMT)  # 48 bytes

SO_TIMESTAMPNS = getattr(socket, "SO_TIMESTAMPNS", 35)
KTS_MAX_AGE_NS = 100_000_000  # 100 ms max kernel-to-userspace age
TIMEOUT_SEC = 1.5
BURST_SPACING_SEC = 0.12

if hasattr(time, "clock_gettime_ns") and hasattr(time, "CLOCK_MONOTONIC_RAW"):
    def mono_ns() -> int:
        """Monotonic raw clock in ns (immune to NTP/adjtime slews on Linux)."""
        return time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
else:
    def mono_ns() -> int:
        """High-resolution monotonic clock in ns."""
        return time.perf_counter_ns()


class NTPError(Exception):
    """Raised when an NTP response is invalid, rejected, or unreachable."""


@dataclass(frozen=True)
class Sample:
    host: str
    delay_ns: int
    offset_ns: int
    sync_dist_ns: int
    captured_ns: int
    kernel_ts: bool = False


def ntp_to_unix_ns(sec: int, frac: int) -> int:
    """Convert NTP (seconds since 1900, 2^-32 fraction) to Unix nanoseconds."""
    return (sec - NTP_EPOCH_DELTA) * 1_000_000_000 + ((frac * 1_000_000_000 + (1 << 31)) >> 32)


def parse_cmsg_timestampns(ancdata: Sequence[tuple[int, int, bytes]]) -> int | None:
    """Extract Linux SO_TIMESTAMPNS kernel RX timestamp (realtime ns)."""
    for level, ctype, cdata in ancdata:
        if level == socket.SOL_SOCKET and ctype == SO_TIMESTAMPNS:
            if len(cdata) == 16:
                sec, nsec = struct.unpack("=qq", cdata)
            elif len(cdata) == 8:
                sec, nsec = struct.unpack("=ii", cdata)
            else:
                continue
            if 0 <= nsec < 1_000_000_000:
                return sec * 1_000_000_000 + nsec
    return None


def bridge_realtime_to_mono_ns(rx_real_ns: int, r_a: int, m_after: int, r_b: int) -> int | None:
    """Map kernel realtime RX timestamp onto the monotonic clock via bracketed reads."""
    age_ns = (r_a + r_b) // 2 - rx_real_ns
    if 0 <= age_ns <= KTS_MAX_AGE_NS:
        return m_after - age_ns
    return None


def parse_ntp_response(
    data: bytes,
    tx_nonce: bytes,
    t1_m: int,
    t4_m: int,
    host: str,
    kernel_ts: bool = False,
) -> Sample:
    """Validate and parse a 48-byte NTPv4 server response."""
    if len(data) < NTP_SIZE:
        raise NTPError(f"short packet ({len(data)} bytes)")

    (
        first,
        stratum,
        _poll,
        _prec,
        root_delay,
        root_disp,
        ref_id,
        _ref_sec,
        _ref_frac,
        orig_raw,
        recv_sec,
        recv_frac,
        tx_sec,
        tx_frac,
    ) = struct.unpack(NTP_FMT, data[:NTP_SIZE])

    li = (first >> 6) & 0x3
    mode = first & 0x7
    if orig_raw != tx_nonce:
        raise NTPError("nonce mismatch")
    if mode != 4:
        raise NTPError(f"unexpected mode {mode}")
    if li == 3:
        raise NTPError("server unsynchronized (LI=3)")
    if stratum == 0:
        kod = ref_id.split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()
        raise NTPError(f"Kiss-o'-Death ({kod or 'UNKNOWN'})")
    if stratum >= 16:
        raise NTPError(f"unsynchronized stratum {stratum}")
    if recv_sec == 0 or tx_sec == 0:
        raise NTPError("zero server timestamp")

    t2_ns = ntp_to_unix_ns(recv_sec, recv_frac)
    t3_ns = ntp_to_unix_ns(tx_sec, tx_frac)
    if t3_ns < t2_ns:
        raise NTPError("negative server processing time")

    delay_ns = (t4_m - t1_m) - (t3_ns - t2_ns)
    if delay_ns < 0:
        raise NTPError(f"negative RTT ({delay_ns} ns)")

    offset_ns = (t2_ns + t3_ns) // 2 - (t1_m + t4_m) // 2
    root_delay_ns = int(max(0, root_delay) / 65536.0 * 1_000_000_000)
    root_disp_ns = int(root_disp / 65536.0 * 1_000_000_000)
    sync_dist_ns = delay_ns // 2 + root_delay_ns // 2 + root_disp_ns

    return Sample(
        host=host,
        delay_ns=delay_ns,
        offset_ns=offset_ns,
        sync_dist_ns=sync_dist_ns,
        captured_ns=t4_m,
        kernel_ts=kernel_ts,
    )


def _resolve_addresses(host: str) -> list[tuple[socket.AddressFamily, tuple[Any, ...]]]:
    try:
        infos = socket.getaddrinfo(host, NTP_PORT, socket.AF_UNSPEC, socket.SOCK_DGRAM)
    except socket.gaierror as exc:
        raise NTPError(f"DNS failed: {exc}") from exc
    infos.sort(key=lambda item: 0 if item[0] == socket.AF_INET else 1)
    seen: set[tuple[socket.AddressFamily, tuple[Any, ...]]] = set()
    out: list[tuple[socket.AddressFamily, tuple[Any, ...]]] = []
    for af, _stype, _proto, _canon, addr in infos:
        if (af, addr) not in seen:
            seen.add((af, addr))
            out.append((af, addr))
    if not out:
        raise NTPError("no usable addresses")
    return out


def query_ntp_once(host: str, timeout: float = TIMEOUT_SEC) -> Sample:
    """Send one NTPv4 query, preferring Linux SO_TIMESTAMPNS kernel receive timing."""
    last_err: Exception | None = None
    for af, sockaddr in _resolve_addresses(host):
        tx_nonce = os.urandom(8)
        packet = bytearray(NTP_SIZE)
        packet[0] = 0x23  # LI=0, VN=4, Mode=3 (client)
        packet[40:48] = tx_nonce

        with socket.socket(af, socket.SOCK_DGRAM) as sock:
            try:
                sock.settimeout(timeout)
                use_kts = False
                if sys.platform.startswith("linux") and hasattr(sock, "recvmsg"):
                    try:
                        sock.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
                        use_kts = True
                    except OSError:
                        use_kts = False

                t1_m = mono_ns()
                sock.sendto(packet, sockaddr)
                kernel_ts = False
                if use_kts:
                    data, ancdata, _flags, _addr = sock.recvmsg(1024, 256)
                    r_a = time.time_ns()
                    m_after = mono_ns()
                    r_b = time.time_ns()
                    rx_real = parse_cmsg_timestampns(ancdata)
                    bridged = (
                        bridge_realtime_to_mono_ns(rx_real, r_a, m_after, r_b)
                        if rx_real is not None
                        else None
                    )
                    if bridged is not None and bridged >= t1_m:
                        t4_m = bridged
                        kernel_ts = True
                    else:
                        t4_m = m_after
                else:
                    data, _ = sock.recvfrom(1024)
                    t4_m = mono_ns()
                return parse_ntp_response(data, tx_nonce, t1_m, t4_m, host=host, kernel_ts=kernel_ts)
            except (OSError, NTPError) as exc:
                last_err = exc

    if isinstance(last_err, NTPError):
        raise last_err
    raise NTPError(str(last_err or "unreachable"))


def probe_burst(
    host: str,
    count: int,
    stop_event: threading.Event,
    timeout: float = TIMEOUT_SEC,
    fast_fail: bool = False,
) -> list[Sample]:
    """Collect a small burst of NTP probes, stopping early on rate-limit KoD or fast_fail."""
    valid: list[Sample] = []
    for idx in range(max(1, count)):
        if stop_event.is_set():
            break
        try:
            valid.append(query_ntp_once(host, timeout=timeout))
        except NTPError as exc:
            msg = str(exc)
            if (fast_fail and not valid) or (
                "Kiss-o'-Death" in msg and any(k in msg for k in ("RATE", "DENY", "RSTR"))
            ):
                break
        if idx + 1 < count and stop_event.wait(BURST_SPACING_SEC):
            break
    return valid

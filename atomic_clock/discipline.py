"""RFC 5905 sample aging, outlier-rejecting consensus, and clock discipline."""
from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
import statistics
import threading
import time

from .ntp import NTPError, Sample, TIMEOUT_SEC, mono_ns, probe_burst

OPTIONAL_SERVERS: tuple[str, ...] = ("169.254.169.254",)
PRIMARY_SERVERS: tuple[str, ...] = (
    "ntp0.nl.net",
    "ntp1.nl.net",
    "ntp.time.nl",
    "ptbtime1.ptb.de",
    "ptbtime2.ptb.de",
    "ptbtime3.ptb.de",
    "ptbtime4.ptb.de",
    "time.cloudflare.com",
)

INITIAL_PROBES = 6
RESYNC_PROBES = 2
RESYNC_INTERVAL_SEC = 30.0
OPTIONAL_TIMEOUT_SEC = 0.25

WINDOW_MAX = 16
MAX_SAMPLE_AGE_NS = 600 * 1_000_000_000  # 10 min
DISPERSION_RATE_NS_PER_S = 15_000  # 15 us/s (RFC 5905 PHI)
SLEW_DURATION_NS = 2 * 1_000_000_000  # 2 s
STEP_THRESHOLD_NS = 50 * 1_000_000  # 50 ms
DRIFT_MIN_SPAN_NS = 60 * 1_000_000_000  # 60 s
DRIFT_MAX_PPM = 500.0
MIN_WEIGHT_DIST_NS = 100_000  # 0.1 ms floor
OUTLIER_FLOOR_NS = 5_000_000  # 5 ms floor


@dataclass(frozen=True)
class Consensus:
    offset_ns: int
    uncertainty_ns: int
    inliers: tuple[Sample, ...]


@dataclass(frozen=True)
class Snapshot:
    hosts: tuple[str, ...]
    ok: int
    total: int
    kernel_ts: bool
    syncing: bool = False


def effective_sample_cost(sample: Sample, now_m: int) -> int:
    """RFC 5905 aging cost so stale low-RTT packets yield to fresh ones."""
    age_s = max(0.0, (now_m - sample.captured_ns) * 1e-9)
    return sample.delay_ns + 2 * round(age_s * DISPERSION_RATE_NS_PER_S)


def project_sample_to_now(sample: Sample, now_m: int, drift_ppm: float) -> Sample:
    """Project an older sample forward using drift_ppm and RFC 5905 dispersion growth."""
    dt_ns = max(0, now_m - sample.captured_ns)
    if dt_ns == 0:
        return sample
    age_disp_ns = round(dt_ns * 1e-9 * DISPERSION_RATE_NS_PER_S)
    drift_shift_ns = round(dt_ns * (drift_ppm * 1e-6))
    return replace(
        sample,
        offset_ns=sample.offset_ns + drift_shift_ns,
        sync_dist_ns=sample.sync_dist_ns + age_disp_ns,
    )


def combine_samples(samples: Sequence[Sample]) -> Consensus:
    """Reject outliers via median + 3*MAD and combine with inverse-distance^2 weights."""
    if not samples:
        raise ValueError("combine_samples requires at least one sample")

    if len(samples) >= 3:
        offsets = [s.offset_ns for s in samples]
        med = statistics.median(offsets)
        mad = statistics.median([abs(o - med) for o in offsets])
        inliers = [
            s for s in samples
            if abs(s.offset_ns - med) <= max(3.0 * mad, 2.0 * s.sync_dist_ns, float(OUTLIER_FLOOR_NS))
        ]
        if not inliers:
            inliers = [min(samples, key=lambda s: s.sync_dist_ns)]
    else:
        inliers = list(samples)

    # Anchor at an integer reference offset to keep full nanosecond precision in float64.
    ref_off = inliers[0].offset_ns
    weights = [1.0 / (max(s.sync_dist_ns, MIN_WEIGHT_DIST_NS) ** 2) for s in inliers]
    w_sum = sum(weights)

    offset_ns = ref_off + round(sum(w * (s.offset_ns - ref_off) for w, s in zip(weights, inliers)) / w_sum)
    var = sum(w * ((s.offset_ns - offset_ns) ** 2) for w, s in zip(weights, inliers)) / w_sum
    uncertainty_ns = min(s.sync_dist_ns for s in inliers) + int(max(0.0, var) ** 0.5)
    return Consensus(offset_ns=offset_ns, uncertainty_ns=uncertainty_ns, inliers=tuple(inliers))


class ClockDiscipline:
    """Thread-safe monotonic clock discipline with fresh-only drift estimation and smooth slew."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._initialized = False
        self._base_mono_ns = 0
        self._base_offset_ns = 0
        self._drift_ppm = 0.0
        self._slew_start_ns = 0
        self._slew_duration_ns = 0
        self._slew_residual_ns = 0
        self._last_utc_ns: int | None = None
        self._uncertainty_ns = 0
        self._history: deque[tuple[int, int, float]] = deque(maxlen=32)

    def _offset_at(self, now_m: int) -> int:
        drift_corr = round((now_m - self._base_mono_ns) * (self._drift_ppm * 1e-6))
        slew_rem = 0
        if self._slew_duration_ns > 0 and self._slew_residual_ns != 0:
            elapsed = now_m - self._slew_start_ns
            if elapsed <= 0:
                slew_rem = self._slew_residual_ns
            elif elapsed < self._slew_duration_ns:
                slew_rem = round(self._slew_residual_ns * (1.0 - elapsed / self._slew_duration_ns))
        return self._base_offset_ns + drift_corr + slew_rem

    def _estimate_drift_ppm(self) -> float | None:
        if len(self._history) < 3:
            return None
        t0, y0, _ = self._history[0]
        if self._history[-1][0] - t0 < DRIFT_MIN_SPAN_NS:
            return None
        xs = [(t - t0) * 1e-9 for t, _, _ in self._history]
        ys = [float(y - y0) for _, y, _ in self._history]
        ws = [max(w, 1e-30) for _, _, w in self._history]
        w_sum = sum(ws)
        x_bar = sum(w * x for w, x in zip(ws, xs)) / w_sum
        y_bar = sum(w * y for w, y in zip(ws, ys)) / w_sum
        denom = sum(w * ((x - x_bar) ** 2) for w, x in zip(ws, xs))
        if denom <= 1e-9:
            return None
        numer = sum(w * (x - x_bar) * (y - y_bar) for w, x, y in zip(ws, xs, ys))
        return max(-DRIFT_MAX_PPM, min(DRIFT_MAX_PPM, (numer / denom) / 1000.0))

    def get_drift_ppm(self) -> float:
        with self._lock:
            return self._drift_ppm

    def update(
        self,
        consensus_offset_ns: int,
        uncertainty_ns: int,
        mono_now: int | None = None,
        weight: float = 1.0,
        drift_offset_ns: int | None = None,
        record_drift: bool = True,
    ) -> None:
        now_m = mono_ns() if mono_now is None else mono_now
        with self._lock:
            if record_drift:
                sample_off = consensus_offset_ns if drift_offset_ns is None else drift_offset_ns
                self._history.append((now_m, sample_off, weight))
            if not self._initialized:
                self._base_mono_ns = now_m
                self._base_offset_ns = consensus_offset_ns
                self._uncertainty_ns = uncertainty_ns
                self._initialized = True
                return

            pred_offset = self._offset_at(now_m)
            delta = consensus_offset_ns - pred_offset
            if record_drift:
                ppm = self._estimate_drift_ppm()
                if ppm is not None:
                    self._drift_ppm = ppm

            self._base_mono_ns = now_m
            self._base_offset_ns = consensus_offset_ns
            self._uncertainty_ns = uncertainty_ns

            if abs(delta) > STEP_THRESHOLD_NS:
                self._slew_residual_ns = 0
                self._slew_duration_ns = 0
                self._last_utc_ns = None
            else:
                self._slew_start_ns = now_m
                self._slew_duration_ns = SLEW_DURATION_NS
                self._slew_residual_ns = -delta

    def now_ns(
        self,
        now_m: int | None = None,
        sys_now_ns: int | None = None,
    ) -> tuple[int, int, int, float]:
        """Return (utc_ns, sys_offset_ns, uncertainty_ns, drift_ppm)."""
        cur_m = mono_ns() if now_m is None else now_m
        cur_sys = time.time_ns() if sys_now_ns is None else sys_now_ns
        with self._lock:
            if not self._initialized:
                return cur_sys, 0, 0, 0.0
            utc_ns = cur_m + self._offset_at(cur_m)
            if self._last_utc_ns is not None and utc_ns < self._last_utc_ns:
                utc_ns = self._last_utc_ns
            self._last_utc_ns = utc_ns
            return utc_ns, cur_sys - utc_ns, self._uncertainty_ns, self._drift_ppm


class SyncEngine:
    """Manages parallel NTP polling, RFC 5905 sliding windows, and background resync."""

    def __init__(self, hosts: Sequence[str], optional_hosts: Sequence[str] = ()) -> None:
        self.hosts = list(hosts)
        self._optional = set(optional_hosts)
        self._initial_done = False
        self.clock = ClockDiscipline()
        self._lock = threading.Lock()
        self._windows: dict[str, deque[Sample]] = {h: deque(maxlen=WINDOW_MAX) for h in self.hosts}
        self._snapshot = Snapshot(hosts=tuple(self.hosts), ok=0, total=len(self.hosts), kernel_ts=False, syncing=True)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def get_snapshot(self) -> Snapshot:
        with self._lock:
            return self._snapshot

    def sync_once(self, probes: int) -> bool:
        results: dict[str, list[Sample]] = {}
        with ThreadPoolExecutor(max_workers=max(1, min(len(self.hosts), 8))) as pool:
            fmap = {}
            for host in self.hosts:
                is_opt_init = (not self._initial_done) and (host in self._optional)
                fut = pool.submit(
                    probe_burst,
                    host,
                    probes,
                    self._stop,
                    OPTIONAL_TIMEOUT_SEC if is_opt_init else TIMEOUT_SEC,
                    is_opt_init,
                )
                fmap[fut] = host
            for fut in as_completed(fmap):
                host = fmap[fut]
                try:
                    results[host] = fut.result()
                except (NTPError, OSError):
                    results[host] = []

        now_m = mono_ns()
        drift_ppm = self.clock.get_drift_ppm()
        selected: list[Sample] = []
        fresh_best: list[Sample] = []

        with self._lock:
            present: set[str] = set()
            for host in self.hosts:
                valid = results.get(host, [])
                if valid:
                    fresh_best.append(min(valid, key=lambda s: s.delay_ns))
                win = self._windows[host]
                win.extend(valid)
                kept = [s for s in win if (now_m - s.captured_ns) <= MAX_SAMPLE_AGE_NS]
                win.clear()
                win.extend(kept)
                if win:
                    best = min(win, key=lambda s: effective_sample_cost(s, now_m))
                    selected.append(project_sample_to_now(best, now_m, drift_ppm))
                    present.add(host)

            if not selected:
                self._snapshot = Snapshot(hosts=tuple(self.hosts), ok=0, total=len(self.hosts), kernel_ts=False)
                return False

            if not self._initial_done and self._optional:
                for h in [h for h in self.hosts if h in self._optional and h not in present]:
                    self.hosts.remove(h)
                    self._windows.pop(h, None)
            self._initial_done = True

        consensus = combine_samples(selected)
        weight = 1.0 / (max(consensus.uncertainty_ns, MIN_WEIGHT_DIST_NS) ** 2)
        if fresh_best:
            fresh_off = combine_samples(fresh_best).offset_ns
            self.clock.update(consensus.offset_ns, consensus.uncertainty_ns, now_m, weight, fresh_off, True)
        else:
            self.clock.update(consensus.offset_ns, consensus.uncertainty_ns, now_m, weight, record_drift=False)

        with self._lock:
            self._snapshot = Snapshot(
                hosts=tuple(self.hosts),
                ok=len(consensus.inliers),
                total=len(self.hosts),
                kernel_ts=any(s.kernel_ts for s in consensus.inliers),
                syncing=False,
            )
        return True

    def start_background(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="ntp-sync", daemon=True)
            self._thread.start()

    def _loop(self) -> None:
        while not self._stop.wait(RESYNC_INTERVAL_SEC):
            with self._lock:
                self._snapshot = replace(self._snapshot, syncing=True)
            self.sync_once(RESYNC_PROBES)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)

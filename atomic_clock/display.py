"""Minimal centered studio terminal clock renderer."""
from __future__ import annotations

from datetime import datetime, timezone, tzinfo
import shutil

from .discipline import OPTIONAL_SERVERS, Snapshot
from .new_year import compose_celebration_frame, new_year_phase
from .tz import format_tz_label, local_timezone

# ANSI escape sequences
RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
ORANGE = "\033[38;5;208m"
AMBER = "\033[38;5;214m"
RED = "\033[31m"
CYAN = "\033[36m"
WHITE = "\033[37m"
BRIGHT_WHITE = "\033[97m"
HIDE_CURSOR = "\033[?25l"
SHOW_CURSOR = "\033[?25h"
CLEAR_ALL = "\033[2J\033[H"
HOME = "\033[H"
CLEAR_LINE = "\033[K"
CLEAR_DOWN = "\033[J"

# 5-row rounded half-block font (digits: 6 cols, separators: 2 cols)
FONT_STUDIO: dict[str, tuple[str, ...]] = {
    "0": ("▄████▄", "██  ██", "██  ██", "██  ██", "▀████▀"),
    "1": ("  ▄██ ", " ▄▀██ ", "   ██ ", "   ██ ", " █████"),
    "2": ("▄████▄", "▀   ██", " ▄▄██▀", "██▀   ", "██████"),
    "3": ("▄████▄", "▀   ██", "  ▄██▀", "▄   ██", "▀████▀"),
    "4": ("██  ██", "██  ██", "▀█████", "    ██", "    ██"),
    "5": ("██████", "██    ", "█████▄", "▄   ██", "▀████▀"),
    "6": ("▄████▄", "██    ", "█████▄", "██  ██", "▀████▀"),
    "7": ("██████", "▀  ▄██", "  ▄██▀", "  ██  ", "  ██  "),
    "8": ("▄████▄", "██  ██", " ████ ", "██  ██", "▀████▀"),
    "9": ("▄████▄", "██  ██", "▀█████", "    ██", "▀████▀"),
    ":": ("  ", "██", "  ", "██", "  "),
    ".": ("  ", "  ", "  ", "  ", "██"),
}


def _paint(text: str, code: str, use_color: bool) -> str:
    return f"{code}{text}{RESET}" if (use_color and code) else text


def _source_tag(snap: Snapshot) -> str:
    lower = [h.lower() for h in snap.hosts]
    labels: list[str] = []
    if any(h in OPTIONAL_SERVERS for h in lower):
        labels.append("LOCAL")
    if any("nl.net" in h or "time.nl" in h for h in lower):
        labels.append("NL")
    if any("ptb.de" in h for h in lower):
        labels.append("PTB")
    if any("cloudflare" in h for h in lower):
        labels.append("CF")
    tag = f"{'+'.join(labels) or 'NTP'} {snap.ok}/{snap.total}"
    return f"{tag} kts" if snap.kernel_ts else tag


def render_digits(
    hms: str,
    ms_str: str | None,
    use_color: bool,
    phase: str = "normal",
) -> tuple[list[str], int]:
    """Render HH:MM:SS (and optional .mmm) into 5 rows and return (lines, visible_width)."""
    text = f"{hms}.{ms_str}" if ms_str is not None else hms
    rows: list[list[str]] = [[] for _ in range(5)]
    width = 0
    in_ms = False
    prev: str | None = None

    if phase == "countdown":
        main_color = BOLD + ORANGE
        colon_color = DIM + ORANGE
        ms_color = AMBER
    elif phase == "celebrate":
        main_color = BOLD + BRIGHT_WHITE
        colon_color = DIM + WHITE
        ms_color = AMBER
    else:
        main_color = BOLD + BRIGHT_WHITE
        colon_color = DIM + WHITE
        ms_color = CYAN

    for ch in text:
        if prev is not None:
            gap = "  " if (ch in (":", ".") or prev in (":", ".")) else " "
            width += len(gap)
            for r in range(5):
                rows[r].append(gap)
        glyph = FONT_STUDIO[ch]
        width += len(glyph[0])
        if ch == ".":
            in_ms = True
        color = colon_color if ch == ":" else (ms_color if in_ms else main_color)
        for r in range(5):
            rows[r].append(_paint(glyph[r], color, use_color))
        prev = ch

    return ["".join(parts) for parts in rows], width


def render_frame(
    utc_ns: int,
    sys_offset_ns: int,
    uncertainty_ns: int,
    drift_ppm: float,
    snap: Snapshot,
    tz: tzinfo | None,
    use_color: bool,
    center_vertical: bool,
    term_size: tuple[int, int] | None = None,
    local_tz: tzinfo | None = None,
) -> str:
    """Render the minimal centered studio clock frame with annual New Year phases."""
    cols, rows_term = term_size if term_size is not None else shutil.get_terminal_size((80, 24))

    sec, ns = divmod(utc_ns, 1_000_000_000)
    ms = ns // 1_000_000
    utc_dt = datetime.fromtimestamp(sec, tz=timezone.utc).replace(microsecond=ns // 1000)
    main_dt = utc_dt.astimezone(tz)
    is_utc = tz == timezone.utc
    sec_tz = local_tz if local_tz is not None else local_timezone()
    sec_dt = utc_dt.astimezone(sec_tz) if is_utc else utc_dt
    sec_label = "LOCAL" if is_utc else "UTC"

    phase, value = new_year_phase(main_dt)

    hms = main_dt.strftime("%H:%M:%S")
    big_lines, big_width = render_digits(hms, f"{ms:03d}", use_color, phase=phase)
    if big_width > cols - 2:
        big_lines, big_width = render_digits(hms, None, use_color, phase=phase)

    sep = "  ·  "
    date_header = f"{main_dt.strftime('%Y-%m-%d')}{sep}{main_dt.strftime('%A')}{sep}{format_tz_label(main_dt, is_utc)}"

    header_plain = date_header
    header_line = _paint(date_header, DIM, use_color)
    if phase == "countdown":
        bar_fill_color = ORANGE
    elif phase == "celebrate":
        bar_fill_color = AMBER
    else:
        bar_fill_color = CYAN

    unc_ms = uncertainty_ns / 1_000_000.0
    acc_color = GREEN if unc_ms < 2.0 else (YELLOW if unc_ms < 10.0 else RED)
    acc_plain = f"±{unc_ms:.2f} ms" if unc_ms < 1.0 else f"±{unc_ms:.1f} ms"

    sys_err_ms = abs(sys_offset_ns) / 1_000_000.0
    sys_color = GREEN if sys_err_ms < 5.0 else (YELLOW if sys_err_ms < 50.0 else RED)
    sys_plain = f"sys {sys_offset_ns / 1_000_000.0:+.1f} ms"

    sec_plain = f"{sec_label} {sec_dt.strftime('%H:%M:%S')}.{ms:03d}"
    src_plain = _source_tag(snap)

    foot_plain = [sec_plain, acc_plain, sys_plain, src_plain]
    foot_color = [
        _paint(sec_plain, DIM, use_color),
        _paint(acc_plain, acc_color, use_color),
        _paint(sys_plain, sys_color, use_color),
        _paint(src_plain, DIM, use_color),
    ]
    if abs(drift_ppm) >= 0.01:
        drift_plain = f"drift {drift_ppm:+.1f} ppm"
        foot_plain.append(drift_plain)
        foot_color.append(_paint(drift_plain, DIM, use_color))
    if snap.syncing:
        foot_plain.append("[sync]")
        foot_color.append(_paint("[sync]", YELLOW, use_color))

    footer_plain = sep.join(foot_plain)
    footer_line = _paint(sep, DIM, use_color).join(foot_color)

    bar_w = min(max(20, cols - 2), max(big_width, len(footer_plain), len(header_plain)))
    filled = max(0, min(bar_w, round((ns / 1_000_000_000.0) * bar_w)))
    empty = bar_w - filled
    bar_line = (_paint("━" * filled, bar_fill_color, use_color) if filled else "") + (
        _paint("─" * empty, DIM, use_color) if empty else ""
    )

    content: list[tuple[str, int]] = []
    if phase == "celebrate":
        banner_plain = f"Happy New Year {value}"
        content.append((_paint(banner_plain, BOLD + AMBER, use_color), len(banner_plain)))
        content.append(("", 0))
    content.extend(
        [
            (header_line, len(header_plain)),
            ("", 0),
            *[(line, big_width) for line in big_lines],
            ("", 0),
            (bar_line, bar_w),
            (footer_line, len(footer_plain)),
        ]
    )

    if phase == "celebrate":
        elapsed_s = main_dt.minute * 60 + main_dt.second + ns * 1e-9
        canvas_rows = rows_term if center_vertical else max(21, len(content) + 8)
        lines = compose_celebration_frame(cols, canvas_rows, elapsed_s, content, use_color)
        if center_vertical:
            return HOME + "\n".join(line + CLEAR_LINE for line in lines) + "\n" + CLEAR_DOWN
        return "\n".join(lines) + "\n"

    lines = [(" " * max(0, (cols - vis) // 2)) + txt for txt, vis in content]
    if center_vertical:
        lines = ([""] * max(0, (rows_term - len(lines)) // 2)) + lines
        return HOME + "\n".join(line + CLEAR_LINE for line in lines) + "\n" + CLEAR_DOWN
    return "\n".join(lines) + "\n"

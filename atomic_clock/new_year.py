"""Calm, minimal solid-square New Year confetti matching the studio clock aesthetic."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import math
import random

CELEBRATE_DURATION_SEC = 300.0  # 5 minutes
FADE_IN_SEC = 2.5
FADE_OUT_SEC = 5.0

RESET = "\033[0m"
PALETTE: tuple[str, ...] = (
    "\033[38;5;208m",  # orange
    "\033[38;5;214m",  # warm gold
    "\033[36m",        # cyan
    "\033[2;37m",      # dim white
)
# Solid filled squares only ("██" spans 2 cols for a true 1:1 monospace square).
CONFETTI_SHAPES: tuple[str, ...] = ("▪", "▪", "■", "■", "██")


@dataclass(frozen=True)
class _Particle:
    x0: float
    y0: float
    speed: float
    amp: float
    freq: float
    phase: float
    shape: str
    color: str


def new_year_phase(dt: datetime) -> tuple[str, int]:
    """Return ('countdown', seconds_left), ('celebrate', new_year), or ('normal', 0)."""
    if dt.month == 12 and dt.day == 31 and dt.hour == 23 and dt.minute >= 55:
        return "countdown", (59 - dt.minute) * 60 + (60 - dt.second)
    if dt.month == 1 and dt.day == 1 and dt.hour == 0 and dt.minute < 5:
        return "celebrate", dt.year
    return "normal", 0


def _build_particles(cols: int, rows: int) -> list[_Particle]:
    rng = random.Random(2027)
    count = max(18, min(38, (cols * rows) // 80))
    return [
        _Particle(
            x0=rng.uniform(0.0, max(1.0, float(cols))),
            y0=rng.uniform(0.0, max(1.0, float(rows))),
            speed=rng.uniform(1.2, 2.5),
            amp=rng.uniform(0.4, 1.2),
            freq=rng.uniform(0.35, 0.75),
            phase=rng.uniform(0.0, math.tau),
            shape=rng.choice(CONFETTI_SHAPES),
            color=rng.choice(PALETTE),
        )
        for _ in range(count)
    ]


def _envelope(elapsed_s: float) -> float:
    """Smooth fade-in and fade-out envelope in [0.0, 1.0]."""
    if elapsed_s <= 0.0 or elapsed_s >= CELEBRATE_DURATION_SEC:
        return 0.0
    if elapsed_s < FADE_IN_SEC:
        return elapsed_s / FADE_IN_SEC
    if elapsed_s > CELEBRATE_DURATION_SEC - FADE_OUT_SEC:
        return (CELEBRATE_DURATION_SEC - elapsed_s) / FADE_OUT_SEC
    return 1.0


def render_confetti_background(
    cols: int,
    rows: int,
    elapsed_s: float,
    safe_box: tuple[int, int, int, int],
) -> list[list[tuple[str, str]]]:
    """Build a calm (rows x cols) solid-square confetti grid avoiding safe_box."""
    grid: list[list[tuple[str, str]]] = [[(" ", "") for _ in range(cols)] for _ in range(rows)]
    if cols <= 0 or rows <= 0:
        return grid

    particles = _build_particles(cols, rows)
    active = round(len(particles) * _envelope(elapsed_s))
    top, bottom, left, right = safe_box

    for p in particles[:active]:
        y = int((p.y0 + elapsed_s * p.speed) % rows)
        x = int(p.x0 + math.sin(elapsed_s * p.freq + p.phase) * p.amp) % cols
        width = len(p.shape)
        if x + width > cols:
            continue
        if any(top <= y <= bottom and left <= x + i <= right for i in range(width)):
            continue
        for i, ch in enumerate(p.shape):
            grid[y][x + i] = (ch, p.color)

    return grid


def _render_cells(cells: list[tuple[str, str]], use_color: bool) -> str:
    if not use_color:
        return "".join(ch for ch, _ in cells)
    parts: list[str] = []
    cur_color = ""
    for ch, color in cells:
        eff = color if ch != " " else ""
        if eff != cur_color:
            if cur_color:
                parts.append(RESET)
            if eff:
                parts.append(eff)
            cur_color = eff
        parts.append(ch)
    if cur_color:
        parts.append(RESET)
    return "".join(parts)


def compose_celebration_frame(
    cols: int,
    rows: int,
    elapsed_s: float,
    content: list[tuple[str, int]],
    use_color: bool,
) -> list[str]:
    """Center content inside a (rows x cols) canvas with calm solid-square confetti."""
    block_h = len(content)
    top_pad = max(0, (rows - block_h) // 2)
    max_vis = max((vis for _, vis in content), default=0)
    safe_box = (
        max(0, top_pad - 2),
        min(rows - 1, top_pad + block_h + 1),
        max(0, (cols - max_vis) // 2 - 3),
        min(cols - 1, (cols + max_vis) // 2 + 2),
    )

    grid = render_confetti_background(cols, rows, elapsed_s, safe_box)
    lines: list[str] = []
    for r in range(rows):
        idx = r - top_pad
        if 0 <= idx < block_h:
            text, vis = content[idx]
            left_pad = max(0, (cols - vis) // 2)
            right_start = left_pad + vis
            left_str = _render_cells(grid[r][:left_pad], use_color)
            right_str = _render_cells(grid[r][right_start:], use_color) if right_start < cols else ""
            lines.append(left_str + text + right_str)
        else:
            lines.append(_render_cells(grid[r], use_color))
    return lines

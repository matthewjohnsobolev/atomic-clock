# atomic-clock

Minimal high-precision NTPv4 terminal clock. Zero runtime dependencies, Python 3.9+.

## Install

```bash
pipx install git+https://github.com/matthewjohnsobolev/atomic-clock.git
# or
uv tool install git+https://github.com/matthewjohnsobolev/atomic-clock.git
# or from a local clone
pip install --user .
```

## Usage

```bash
atomic-clock                     # system local timezone
atomic-clock CET                 # IANA tzdb name (RFC 6557, DST-aware)
atomic-clock EET
atomic-clock Europe/Amsterdam
atomic-clock UTC+02:00           # ISO 8601 / RFC 3339 offset
```

## Details

- **Sources:** NLnet Stratum 1 GPS (`ntp0.nl.net`, `ntp1.nl.net`, `ntp.time.nl`), PTB Germany Stratum 1 (`ptbtime1-4.ptb.de`), Cloudflare (`time.cloudflare.com`), and optional cloud link-local `169.254.169.254` (0.25 s fast-fail).
- **Precision:** Linux `CLOCK_MONOTONIC_RAW`, kernel RX timestamps via `SO_TIMESTAMPNS`, RFC 5905 sample aging, median/MAD outlier rejection, fresh-only drift regression, and monotonic slewing (requires outbound UDP `123`).
- **Timezones:** Strictly IANA tzdb (RFC 6557) and ISO 8601 numeric offsets; non-standard ambiguous abbreviations (e.g. `PST`, `IST`) are rejected.
- **New Year:** Every year automatically turns orange 5 minutes before midnight, shows `Happy New Year` with calm solid-square confetti for 5 minutes after midnight, then returns to normal.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](LICENSE).

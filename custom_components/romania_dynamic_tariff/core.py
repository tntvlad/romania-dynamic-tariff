"""Pure Romania dynamic-tariff logic (no Home Assistant imports).

Everything here is free of ``homeassistant`` / ``aiohttp`` dependencies so it
can be unit-tested with the standard library alone.

OPCOM publishes day-ahead prices at 15-minute granularity ("PT15M" rows). A
day has 96 intervals normally, 100 on the autumn DST day (25 real hours) and
92 on the spring DST day (23 real hours). The integration stores prices keyed
by the *1-based interval number* OPCOM itself uses.

IMPORTANT: OPCOM delivery days and interval numbers are in CET/CEST, **not**
Romanian local time. Interval 1 covers 00:00-00:15 CET, i.e. 01:00-01:15
EET/EEST (the offset is +1 h all year because both zones switch on the same
UTC instant). Convert through UTC when mapping an interval to local time;
adding a fixed offset to wall-clock minutes breaks on the 100/92-interval DST
days.
"""
from __future__ import annotations

import csv
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

# Market structure ---------------------------------------------------------
SLOTS_PER_DAY = 96
MINUTES_PER_INTERVAL = 15
INTERVAL_RESOLUTION = "15m"

# OPCOM's trading day is a CET/CEST day ("Europe/Berlin"); Romania is always
# exactly one hour ahead of it (EET = CET+1, EEST = CEST+1).
OPCOM_TZ = ZoneInfo("Europe/Berlin")
LOCAL_OFFSET_FROM_OPCOM_HOURS = 1

# Official OPCOM bands (from the export header/banner itself):
#   ROPEX_DAM_Peak     (33-80)  -> 08:00-20:00 CET = 09:00-21:00 local
#   ROPEX_DAM_Off_Peak (1-32) & (81-96)
PEAK_FROM = 33
PEAK_TO = 80
OFF_PEAK_1_FROM = 1
OFF_PEAK_1_TO = 32
OFF_PEAK_2_FROM = 81

# Hourly products existed until 2025-09-30; largest possible hourly interval
# is 25 (the autumn DST day has 25 hourly blocks).
MAX_HOURLY_INTERVAL = 25


# -------------------------------------------------------------------- parse
def parse_opcom_csv(csv_content: str) -> list[dict]:
    """Parse the OPCOM export into ``{interval, price, volume}`` rows.

    Only the market rows for "Romania" are kept. Rows whose closing price is
    missing (intervals with no transactions) are skipped, so a day may return
    fewer than 96 rows - consumers must tolerate sparse data.
    """
    lines = csv_content.strip().split("\n")

    section_start = -1
    for i, line in enumerate(lines):
        if "Interval" in line and "Pret de Inchidere" in line:
            section_start = i + 1
            break

    if section_start == -1:
        return []

    rows: list[dict] = []
    for i in range(section_start, len(lines)):
        line = lines[i].strip()
        if not line:
            continue
        try:
            row = None
            for delimiter in (",", ";", "\t"):
                parsed = list(csv.reader([line], delimiter=delimiter))[0]
                if len(parsed) >= 3:
                    row = parsed
                    break
            if row is None:
                continue

            row = [cell.strip('"').strip() for cell in row]
            if len(row) < 3 or row[0].lower() != "romania":
                continue

            interval = int(row[1])
            price = float(row[2].replace(",", ".").replace(" ", ""))
            volume = 0.0
            if len(row) > 3 and row[3].strip():
                try:
                    volume = float(row[3].replace(",", ".").replace(" ", ""))
                except ValueError:
                    volume = 0.0

            rows.append({"interval": interval, "price": price, "volume": volume})
        except (ValueError, IndexError):
            continue

    rows.sort(key=lambda r: r["interval"])
    return rows


def opcom_daily_average(csv_content: str) -> float | None:
    """Fallback: the average market price for the delivery day.

    OPCOM only prints this banner line (``ROPEX_DAM_Base (1-24)``) when the
    per-interval rows could not be used.
    """
    for line in csv_content.strip().split("\n"):
        if "ROPEX_DAM_Base" in line and "1-24" in line:
            parts = line.split(",")
            if len(parts) >= 2:
                try:
                    return float(parts[1].strip('"').strip().replace(",", "."))
                except ValueError:
                    return None
    return None


# --------------------------------------------------------------- resolution
def max_interval(rows: list[dict]) -> int:
    """Largest interval number present in a set of rows."""
    return max((int(r["interval"]) for r in rows), default=0)


def is_hourly_resolution(rows: list[dict]) -> bool:
    """True when the rows carry OPCOM's old hourly numbering (1..25)."""
    return 0 < max_interval(rows) <= MAX_HOURLY_INTERVAL


def expand_hourly_to_quarterly(rows: list[dict]) -> list[dict]:
    """Spread hourly rows into 15-minute rows (4 equal quarters).

    Used for the schema migration of pre-2025-10-01 history and for legacy
    JSON imports. Volume is split equally across the 4 quarters; the price is
    copied unchanged.
    """
    out: list[dict] = []
    for r in rows:
        price = float(r["price"])
        volume = float(r.get("volume", 0) or 0) / 4.0
        if r.get("interval"):
            hour_index = int(r["interval"]) - 1
        else:
            hour_index = int(r["hour"])
        for k in range(4):
            out.append(
                {
                    "interval": hour_index * 4 + k + 1,
                    "price": price,
                    "volume": volume,
                }
            )
    out.sort(key=lambda r: r["interval"])
    return out


# ----------------------------------------------------------------- intervals
def interval_from_local_time(
    hour: int, minute: int, max_interval: int = SLOTS_PER_DAY
) -> int:
    """1-based OPCOM interval covering a naive Romanian wall-clock time.

    OPCOM's clock is one hour behind Romania, so subtract that hour first.
    Intervals 93-96 returned for 00:00-00:59 local belong to the *previous*
    OPCOM day. Clamped to ``[1, max_interval]`` so sparse days behave. On DST
    days wall-clock minutes cannot be mapped unambiguously - prefer
    :func:`interval_for_local_now` with a tz-aware clock.
    """
    minutes_local = (hour * 60 + minute) - LOCAL_OFFSET_FROM_OPCOM_HOURS * 60
    idx = (minutes_local % (24 * 60)) // MINUTES_PER_INTERVAL
    return min(max(idx + 1, 1), max(max_interval, 1))


def opcom_day_for_local_now(now, tz) -> date:
    """OPCOM (CET) delivery day whose intervals cover a local instant.

    Between 00:00 and 00:59 local, prices still belong to the previous OPCOM
    day: local 00:15 = CET 23:15 of the day before.
    """
    return now.astimezone(OPCOM_TZ).date()


def interval_for_local_now(now, tz, max_interval: int = SLOTS_PER_DAY) -> int:
    """1-based OPCOM interval covering ``now`` (a tz-aware local datetime).

    Uses *elapsed* time since CET midnight (not wall-clock minutes), which
    keeps the 100/92-interval DST days correct: on the autumn transition the
    repeated CET 02:00 hour maps to intervals 9-16 of a single OPCOM day.

    If ``now`` is naive it falls back to the wall-clock approximation.
    """
    if now.tzinfo is None:
        return interval_from_local_time(now.hour, now.minute, max_interval)
    cet_now = now.astimezone(OPCOM_TZ)
    cet_midnight = datetime.combine(cet_now.date(), datetime.min.time(), tzinfo=OPCOM_TZ)
    cet_midnight_utc = cet_midnight.astimezone(timezone.utc)
    elapsed_minutes = (
        now.astimezone(timezone.utc) - cet_midnight_utc
    ).total_seconds() // 60
    # Intervals are numbered by *elapsed* quarters from CET midnight, which is
    # why this also works on the 100/92-interval DST days: the repeated autumn
    # hour is numbered twice, the skipped spring hour is not numbered at all.
    idx = int(elapsed_minutes // MINUTES_PER_INTERVAL)
    return min(max(idx + 1, 1), max(max_interval, 1))


def interval_start_utc(day: date, interval: int) -> datetime:
    """UTC instant at which an OPCOM interval of ``day`` starts."""
    cet_midnight_utc = datetime.combine(
        day, datetime.min.time(), tzinfo=OPCOM_TZ
    ).astimezone(timezone.utc)
    return cet_midnight_utc + timedelta(
        minutes=(interval - 1) * MINUTES_PER_INTERVAL
    )


def interval_start_local(day: date, interval: int, tz) -> datetime:
    """Tz-aware local datetime at which an OPCOM interval starts.

    E.g. interval 1 of any day starts at 01:00 Romanian time; the last four
    intervals (93-96) spill into the following local calendar day.
    """
    return interval_start_utc(day, interval).astimezone(tz)


def interval_start_naive(day: date, interval: int) -> datetime:
    """Naive local approximation of an interval start (no DST handling).

    Kept for simple display use; prefer :func:`interval_start_local` whenever
    a real timezone is available (DST days and the 00:00-01:00 hour).
    """
    return datetime.combine(day, datetime.min.time()) + timedelta(
        minutes=LOCAL_OFFSET_FROM_OPCOM_HOURS * 60
        + (interval - 1) * MINUTES_PER_INTERVAL
    )


# ------------------------------------------------------------------- stats
def compute_stats(rows: list[dict]) -> dict:
    """Statistics over a day's 15-minute prices, using the official bands.

    ``rows`` are ``{interval, price}`` dicts (may be sparse). Returns an empty
    dict when there are no usable prices. The ``peak`` / ``off_peak_*`` bands
    are evaluated on the OPCOM interval ranges so they are correct regardless
    of which intervals have data.
    """
    if not rows:
        return {}

    prices = {int(r["interval"]): float(r["price"]) for r in rows}
    all_values = list(prices.values())
    count = len(all_values)

    def band(lo: int, hi: int) -> float:
        values = [p for i, p in prices.items() if lo <= i <= hi]
        return sum(values) / len(values) if values else 0.0

    high = max(max(prices), OFF_PEAK_2_FROM)
    peak = band(PEAK_FROM, PEAK_TO)
    off_peak_1 = band(OFF_PEAK_1_FROM, OFF_PEAK_1_TO)
    off_peak_2 = band(OFF_PEAK_2_FROM, high)

    # Combined off-peak: average of every price outside the peak band.
    off_peak_values = [
        p for i, p in prices.items() if not (PEAK_FROM <= i <= PEAK_TO)
    ]
    off_peak = sum(off_peak_values) / len(off_peak_values) if off_peak_values else 0.0

    return {
        "average": sum(all_values) / count,
        "off_peak_1": off_peak_1,
        "off_peak_2": off_peak_2,
        "off_peak": off_peak,
        "peak": peak,
        "min": min(all_values),
        "max": max(all_values),
        "mean": sum(all_values) / count,
        "slots": count,
        "resolution": INTERVAL_RESOLUTION,
    }


# ---------------------------------------------------------------- slices
def row_to_slice(day: date, interval: int, price: float, tz) -> dict:
    """A 15-minute card slice with ISO-localized start/end timestamps.

    ``day`` is the OPCOM (CET) delivery day; timestamps are converted to local
    time through UTC so DST days and the 00:00-01:00 local hour are exact.
    """
    start_utc = interval_start_utc(day, interval)
    end_utc = start_utc + timedelta(minutes=MINUTES_PER_INTERVAL)
    start_local = start_utc.astimezone(tz)
    end_local = end_utc.astimezone(tz)
    return {
        "start": start_local.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "end": end_local.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "value": float(price),
    }


def forecast_entry(day: date, interval: int, price: float, tz) -> dict:
    """A forecast entry for one 15-minute interval of the next OPCOM day."""
    start_local = interval_start_local(day, interval, tz)
    return {
        "timestamp": start_local.strftime("%Y-%m-%d %H:%M:%S"),
        "start": start_local.isoformat(),
        "interval": int(interval),
        "price": float(price),
    }
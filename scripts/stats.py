"""Shared date, streak, formatting, and normalization helpers."""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Warsaw")

_TRACKING_PARAMS = {
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "ref",
    "source",
}

_PL_TRANSLATION = str.maketrans("ąćęłńóśźżĄĆĘŁŃÓŚŹŻ", "acelnoszzACELNOSZZ")


def now_warsaw() -> datetime:
    return datetime.now(TZ)


def today_warsaw(ref: datetime | None = None) -> date:
    return (ref.astimezone(TZ) if ref else now_warsaw()).date()


def plural_days(count: int) -> str:
    return "dzień" if count == 1 else "dni"


_PL_WEEKDAYS = (
    "Poniedziałek",
    "Wtorek",
    "Środa",
    "Czwartek",
    "Piątek",
    "Sobota",
    "Niedziela",
)

_PL_MONTHS_GEN = (
    "",
    "stycznia",
    "lutego",
    "marca",
    "kwietnia",
    "maja",
    "czerwca",
    "lipca",
    "sierpnia",
    "września",
    "października",
    "listopada",
    "grudnia",
)


def format_date_pl(iso_date: str) -> str:
    year, month, day = iso_date.split("-")
    return f"{day}.{month}.{year}"


def format_date_long_pl(iso_date: str) -> str:
    dt = date.fromisoformat(iso_date)
    return f"{_PL_WEEKDAYS[dt.weekday()]}, {dt.day} {_PL_MONTHS_GEN[dt.month]} {dt.year}"


def format_timestamp_pl(iso_ts: str | None) -> str | None:
    if not iso_ts:
        return None
    try:
        raw = iso_ts.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw).astimezone(TZ)
        return dt.strftime("%d.%m.%Y, %H:%M")
    except ValueError:
        return None


def slugify(text: str, max_len: int = 48) -> str:
    translated = text.translate(_PL_TRANSLATION)
    normalized = unicodedata.normalize("NFKD", translated)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")
    return slug[:max_len].strip("-") or "incydent"


def normalize_entity(name: str) -> str:
    """Compact identifier used for deduplicating entity names across sources."""
    slug = slugify(name, max_len=80)
    # Drop common Polish/English legal suffixes.
    suffixes = (
        "-sp-z-o-o",
        "-spolka-z-o-o",
        "-s-a",
        "-sa",
        "-inc",
        "-ltd",
        "-llc",
        "-gmbh",
        "-pl",
        "-com",
    )
    changed = True
    while changed:
        changed = False
        for suffix in suffixes:
            if slug.endswith(suffix) and len(slug) > len(suffix) + 1:
                slug = slug[: -len(suffix)]
                changed = True
    return slug


def normalize_url(url: str) -> str:
    """Normalize a URL for reliable comparison (strip tracking params & fragments)."""
    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = parsed.path.rstrip("/") or "/"
    query_pairs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS
    ]
    query_pairs.sort()
    return urlunparse(("https", host, path, "", urlencode(query_pairs), ""))


def compute_stats(data: dict[str, Any], today: date | None = None) -> dict[str, Any]:
    today_dt = today or today_warsaw()
    today_iso = today_dt.isoformat()
    start_iso = data.get("monitoringStarted") or today_iso
    try:
        start_dt = date.fromisoformat(start_iso)
    except ValueError:
        start_dt = today_dt
        start_iso = today_iso

    raw_leaks = data.get("leaks") if isinstance(data.get("leaks"), list) else []
    leaks = [item for item in raw_leaks if isinstance(item, dict) and item.get("date")]
    sorted_leaks = sorted(
        leaks,
        key=lambda item: (
            str(item.get("date", "")),
            1 if str(item.get("scope", "pl")).lower() == "pl" else 0,
            str(item.get("discoveredAt", "")),
        ),
        reverse=True,
    )

    today_leaks = [item for item in sorted_leaks if item["date"] == today_iso]
    leaked_today = len(today_leaks) > 0
    latest_leak = sorted_leaks[0] if sorted_leaks else None

    unique_dates: list[date] = []
    for iso in sorted({item["date"] for item in sorted_leaks}):
        try:
            unique_dates.append(date.fromisoformat(iso))
        except ValueError:
            continue

    days_since = 0
    best_streak = 0
    if not unique_dates:
        days_since = max(0, (today_dt - start_dt).days)
        best_streak = days_since
    else:
        last_dt = unique_dates[-1]
        days_since = max(0, (today_dt - last_dt).days)

        first_dt = unique_dates[0]
        if (first_dt - start_dt).days > 0:
            best_streak = max(best_streak, (first_dt - start_dt).days)

        for prev_dt, curr_dt in zip(unique_dates, unique_dates[1:]):
            gap = max(0, (curr_dt - prev_dt).days - 1)
            best_streak = max(best_streak, gap)

        best_streak = max(best_streak, days_since)

    return {
        "today_iso": today_iso,
        "start_iso": start_iso,
        "leaked_today": leaked_today,
        "today_leaks": today_leaks,
        "latest_leak": latest_leak,
        "sorted_leaks": sorted_leaks,
        "has_any_leaks": len(sorted_leaks) > 0,
        "days_since": days_since,
        "best_streak": best_streak,
    }

"""Build the static site into dist/ and generate dynamic og.png + Open Graph tags."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import shutil
import urllib.request
from datetime import date, datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from stats import compute_stats, format_date_pl, now_warsaw, plural_days, today_warsaw

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SITE_DIR = ROOT / "site"
DEFAULT_DATA_PATH = ROOT / "data" / "leaks.json"
DEFAULT_FEEDS_PATH = Path(__file__).resolve().parent / "feeds.json"
DEFAULT_OUT_DIR = ROOT / "dist"
DEFAULT_CNAME = ROOT / "CNAME"

OG_WIDTH = 1200
OG_HEIGHT = 630

BOLD_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/liberation/LiberationSansNarrow-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/calibrib.ttf",
]

REGULAR_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/calibri.ttf",
]


def load_font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = BOLD_FONT_CANDIDATES if bold else REGULAR_FONT_CANDIDATES
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def fit_font(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_width: int,
    start_size: int,
    min_size: int = 28,
    bold: bool = True,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    size = start_size
    while size >= min_size:
        font = load_font(size, bold=bold)
        bbox = draw.textbbox((0, 0), text, font=font)
        if (bbox[2] - bbox[0]) <= max_width:
            return font
        size -= 6
    return load_font(min_size, bold=bold)


def draw_centered(
    draw: ImageDraw.ImageDraw,
    text: str,
    y_center: float,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: str,
    x_center: float = OG_WIDTH / 2,
) -> None:
    bbox = draw.textbbox((0, 0), text, font=font)
    w = bbox[2] - bbox[0]
    h = bbox[3] - bbox[1]
    draw.text((x_center - w / 2 - bbox[0], y_center - h / 2 - bbox[1]), text, font=font, fill=fill)


def render_og_image(stats: dict[str, Any], out_path: Path) -> None:
    leaked = bool(stats["leaked_today"])
    days = int(stats["days_since"])
    day_word = plural_days(days)
    verdict = "TAK" if leaked else "JESZCZE NIE"
    counter_text = f"{days} {day_word} bez wycieku"
    if stats["has_any_leaks"]:
        sub_text = f"Rekord bez wycieku: {stats['best_streak']} {plural_days(stats['best_streak'])}"
    else:
        sub_text = f"Monitorujemy od {format_date_pl(stats['start_iso'])}"

    bg = "#b91c1c" if leaked else "#0e3b2c"
    fg = "#fffdf9" if leaked else "#f3f7f4"
    muted = "#fde2e2" if leaked else "#c2dfd1"

    img = Image.new("RGB", (OG_WIDTH, OG_HEIGHT), bg)
    draw = ImageDraw.Draw(img)

    top_font = load_font(30, bold=True)
    draw_centered(draw, "Czy dziś już wyciekło?", 76, top_font, muted)

    v_font = fit_font(draw, verdict, OG_WIDTH - 140, 236 if leaked else 148, bold=True)
    draw_centered(draw, verdict, 284, v_font, fg)

    c_font = load_font(48, bold=True)
    draw_centered(draw, counter_text, 446, c_font, fg)

    s_font = load_font(28, bold=False)
    draw_centered(draw, sub_text, 514, s_font, muted)

    date_font = load_font(22, bold=False)
    draw_centered(draw, format_date_pl(stats["today_iso"]), 574, date_font, muted)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="PNG", optimize=True)


def build_og_copy(stats: dict[str, Any]) -> tuple[str, str]:
    days = int(stats["days_since"])
    day_word = plural_days(days)
    if stats["leaked_today"]:
        title = "TAK. Dziś już wyciekło (0 dni bez wycieku)"
        primary = stats["today_leaks"][0]
        entity = str(primary.get("entity") or "").strip()
        summary = str(primary.get("summary") or "").strip()
        src = str(primary.get("sourceName") or "").strip()
        parts = []
        if entity:
            parts.append(f"{entity}: {summary}" if summary else entity)
        elif summary:
            parts.append(summary)
        if src:
            parts.append(f"(wg {src})")
        desc = " ".join(parts) or "Potwierdzono dziś nowy wyciek danych."
    else:
        title = f"JESZCZE NIE. {days} {day_word} bez wycieku"
        if stats["has_any_leaks"]:
            desc = (
                f"Rekord bez wycieku: {stats['best_streak']} {plural_days(stats['best_streak'])}. "
                f"Czy dziś już wyciekło?"
            )
        else:
            desc = f"Monitorujemy od {format_date_pl(stats['start_iso'])}. Na razie cisza."
    return title, desc


def fetch_remote_status(url: str, timeout: int = 8) -> dict[str, Any] | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "CzyDzisJuzWyciekloBot/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            parsed = json.loads(resp.read(100_000).decode("utf-8"))
            return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def resolve_base_url(cli_site_url: str, cname_path: Path) -> str:
    if cli_site_url.strip():
        return cli_site_url.strip().rstrip("/") + "/"
    if cname_path.exists():
        domain = cname_path.read_text(encoding="utf-8").strip().splitlines()[0].strip()
        if domain:
            return f"https://{domain.rstrip('/')}/"
    return ""


def file_version_hash(path: Path) -> str:
    if not path.exists():
        return "0"
    return hashlib.sha256(path.read_bytes()).hexdigest()[:8]


def build_sources_html(feeds_path: Path) -> tuple[str, int]:
    if not feeds_path.exists():
        return "", 0
    feeds = json.loads(feeds_path.read_text(encoding="utf-8"))
    parts: list[str] = []
    for item in feeds:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        safe_name = html.escape(name)
        home = str(item.get("home") or "").strip()
        if home.startswith(("https://", "http://")):
            safe_home = html.escape(home, quote=True)
            parts.append(f'<a href="{safe_home}" target="_blank" rel="noopener noreferrer">{safe_name}</a>')
        else:
            parts.append(safe_name)
    return ", ".join(parts), len(parts)


def build(
    site_dir: Path,
    data_path: Path,
    out_dir: Path,
    feeds_path: Path = DEFAULT_FEEDS_PATH,
    site_url: str = "",
    status_in: Path | None = None,
    preserve_status_url: str = "",
    cname_path: Path = DEFAULT_CNAME,
    today: date | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    ref_now = now or now_warsaw()
    ref_today = today or today_warsaw(ref_now)

    # Read status_in before wiping out_dir in case it lives inside out_dir.
    status_data: dict[str, Any] = {}
    if status_in and status_in.exists():
        status_data = json.loads(status_in.read_text(encoding="utf-8"))
    elif preserve_status_url:
        preserved = fetch_remote_status(preserve_status_url)
        if preserved:
            status_data = preserved

    data = json.loads(data_path.read_text(encoding="utf-8"))

    if out_dir.exists():
        shutil.rmtree(out_dir)
    shutil.copytree(site_dir, out_dir)

    out_data_dir = out_dir / "data"
    out_data_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(data_path, out_data_dir / "leaks.json")
    (out_data_dir / "status.json").write_text(
        json.dumps(status_data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    if cname_path.exists():
        shutil.copy2(cname_path, out_dir / "CNAME")

    # Disable GitHub Pages Jekyll processing.
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")

    stats = compute_stats(data, today=ref_today)
    render_og_image(stats, out_dir / "og.png")

    base_url = resolve_base_url(site_url, cname_path)
    version = ref_now.strftime("%Y%m%dT%H%M")
    og_image = f"{base_url}og.png?v={version}" if base_url else f"og.png?v={version}"
    og_url = base_url or "./"
    og_title, og_desc = build_og_copy(stats)

    index_path = out_dir / "index.html"
    index_html = index_path.read_text(encoding="utf-8")
    sources_html, sources_count = build_sources_html(feeds_path)
    css_version = file_version_hash(out_dir / "styles.css")
    js_version = file_version_hash(out_dir / "app.js")
    replacements = {
        "__OG_TITLE__": html.escape(og_title, quote=True),
        "__OG_DESCRIPTION__": html.escape(og_desc, quote=True),
        "__OG_IMAGE__": html.escape(og_image, quote=True),
        "__OG_URL__": html.escape(og_url, quote=True),
        "__SOURCES_HTML__": sources_html,
        "__SOURCES_COUNT__": str(sources_count),
        "__CSS_VERSION__": css_version,
        "__JS_VERSION__": js_version,
    }
    for needle, value in replacements.items():
        index_html = index_html.replace(needle, value)
    index_path.write_text(index_html, encoding="utf-8")

    return {"stats": stats, "og_title": og_title, "og_image": og_image}


def main() -> int:
    parser = argparse.ArgumentParser(description="Build static site and dynamic OG image.")
    parser.add_argument("--site-dir", type=Path, default=DEFAULT_SITE_DIR)
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA_PATH)
    parser.add_argument("--feeds", type=Path, default=DEFAULT_FEEDS_PATH)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--site-url", default=os.environ.get("SITE_URL", ""))
    parser.add_argument("--status-in", type=Path, default=None)
    parser.add_argument("--preserve-status-url", default="")
    args = parser.parse_args()

    result = build(
        site_dir=args.site_dir,
        data_path=args.data,
        out_dir=args.out,
        feeds_path=args.feeds,
        site_url=args.site_url,
        status_in=args.status_in,
        preserve_status_url=args.preserve_status_url,
    )
    print(f"[info] Built {args.out} | og:title={result['og_title']} | og:image={result['og_image']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

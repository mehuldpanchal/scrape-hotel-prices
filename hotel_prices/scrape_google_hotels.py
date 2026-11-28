"""Scrape per-OTA nightly prices for one hotel from Google Hotels.

Google Hotels' "Prices" tab aggregates the rates offered by Hilton.com, Booking.com,
Expedia, Hotels.com, Priceline, Agoda, Trip.com and others, so one page per night
covers every OTA.

Usage:
    python hotel_prices/scrape_google_hotels.py \
        --hotel "Hotel Fort Des Moines, Curio Collection by Hilton" \
        --start 2026-11-30 --nights 7 --out out
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import datetime as dt
import json
import re
import urllib.parse
from pathlib import Path

from playwright.async_api import Page, TimeoutError as PWTimeout, async_playwright

PRICE_RE = re.compile(r"^\$\s?([\d,]+)$")
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
SKIP_LINES = {
    "visit site", "view site", "official site", "free cancellation", "deal",
    "great deal", "sponsored", "ad", "all options", "prices", "overview",
    "reviews", "photos", "about", "location", "featured options",
}


def _date_msg(d: dt.date) -> bytes:
    def varint(n: int) -> bytes:
        out = b""
        while True:
            b = n & 0x7F
            n >>= 7
            out += bytes([b | (0x80 if n else 0)])
            if not n:
                return out
    body = b"\x08" + varint(d.year) + b"\x10" + varint(d.month) + b"\x18" + varint(d.day)
    return bytes([len(body)]) + body


def build_ts(checkin: dt.date, checkout: dt.date) -> str:
    """Google Hotels keeps the stay dates in the protobuf `ts` URL param (checkin= is ignored)."""
    inner = b"\x0a" + _date_msg(checkin) + b"\x12" + _date_msg(checkout)
    lvl2 = b"\x12" + bytes([len(inner)]) + inner + b"\x32\x02\x08\x02"
    lvl1 = b"\x12" + bytes([len(lvl2)]) + lvl2
    raw = b"\x08\x00\x1a" + bytes([len(lvl1)]) + lvl1 + b"\x2a\x07\x0a\x05\x3a\x03USD"
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def search_url(hotel: str, checkin: dt.date, adults: int) -> str:
    qs = urllib.parse.urlencode(
        {
            "q": hotel,
            "hl": "en-US",
            "gl": "us",
            "curr": "USD",
            "checkin": checkin.isoformat(),
            "checkout": (checkin + dt.timedelta(days=1)).isoformat(),
            "adults": adults,
            "ts": build_ts(checkin, checkin + dt.timedelta(days=1)),
        }
    )
    return f"https://www.google.com/travel/search?{qs}"


async def click_first(page: Page, selectors: list[str], timeout: int = 4000) -> bool:
    for sel in selectors:
        loc = page.locator(sel).first
        try:
            await loc.wait_for(state="visible", timeout=timeout)
            await loc.click()
            return True
        except PWTimeout:
            continue
        except Exception:
            continue
    return False


def parse_providers(text: str) -> list[dict]:
    """Parse the hotel's "All options" block: provider line followed by a $price."""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    # Use the LAST "All options" block (the hotel detail pane), up to its end marker.
    idx = [i for i, l in enumerate(lines) if l == "All options"]
    if not idx:
        return []
    block = []
    for l in lines[idx[-1] + 1:]:
        if l.startswith("View more options") or l in ("Track this hotel", "Sponsored·Similar hotels", "View fewer options"):
            break
        block.append(l)
    out: list[dict] = []
    seen: set[str] = set()
    name = None
    for l in block:
        m = PRICE_RE.match(l)
        if m and name:
            key = name.lower()
            if key not in seen:
                seen.add(key)
                out.append({"provider": name, "price_usd": int(m.group(1).replace(",", ""))})
            name = None
        elif not m and l.lower() not in SKIP_LINES and l != "Official Site" and "free" not in l.lower():
            if name is None or "official site" not in l.lower():
                name = name if (name and l.lower().startswith("official")) else l
    return out


def official_name(name: str) -> str:
    return "Hilton.com (official site)" if "Fort Des Moines" in name else name


async def scrape_night(page: Page, hotel: str, checkin: dt.date, adults: int, out: Path) -> dict:
    tag = checkin.isoformat()
    url = search_url(hotel, checkin, adults)
    await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    await page.wait_for_timeout(4000)

    # Consent wall (rare from US IPs)
    await click_first(page, ["button:has-text('Accept all')", "button:has-text('I agree')"], 1500)

    # If we landed on a results list, open the matching hotel.
    if "/entity/" not in page.url:
        opened = await click_first(
            page,
            [
                "a[href*='/travel/hotels/entity/']:has-text('Fort Des Moines')",
                "div[role='listitem'] a:has-text('Fort Des Moines')",
                "text=Hotel Fort Des Moines",
            ],
            6000,
        )
        if opened:
            await page.wait_for_timeout(4000)

    # Go to the Prices tab.
    await click_first(
        page,
        ["[role='tab']:has-text('Prices')", "a:has-text('Prices')", "div:has-text('Prices') >> nth=0"],
        5000,
    )
    await page.wait_for_timeout(4000)

    # Expand every provider.
    for _ in range(3):
        if not await click_first(
            page,
            [
                "button:has-text('View more options')",
                "span:has-text('View more options')",
                "button:has-text('More options')",
                "text=/^View more options/",
            ],
            2000,
        ):
            break
        await page.wait_for_timeout(2500)

    dates = []
    for lab in ("Check-in", "Check-out"):
        try:
            dates.append(await page.locator(f"input[aria-label*='{lab}']").last.input_value(timeout=2000))
        except Exception:
            dates.append("?")
    text = await page.inner_text("body")
    (out / f"{tag}.txt").write_text(text)
    (out / f"{tag}.html").write_text(await page.content())
    await page.screenshot(path=str(out / f"{tag}.png"), full_page=True)

    providers = parse_providers(text)
    for p_ in providers:
        p_["provider"] = official_name(p_["provider"])
    return {"checkin": tag, "page_dates": dates, "url": page.url, "providers": providers}


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hotel", required=True)
    ap.add_argument("--start", required=True, help="first check-in date YYYY-MM-DD")
    ap.add_argument("--nights", type=int, default=7)
    ap.add_argument("--adults", type=int, default=2)
    ap.add_argument("--out", default="out")
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    start = dt.date.fromisoformat(args.start)

    results = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True, args=["--disable-blink-features=AutomationControlled"]
        )
        ctx = await browser.new_context(
            user_agent=UA,
            locale="en-US",
            timezone_id="America/Chicago",
            viewport={"width": 1366, "height": 900},
        )
        page = await ctx.new_page()
        for n in range(args.nights):
            d = start + dt.timedelta(days=n)
            try:
                r = await scrape_night(page, args.hotel, d, args.adults, out)
            except Exception as e:  # keep going for the other nights
                r = {"checkin": d.isoformat(), "error": repr(e), "providers": []}
            print(f"== {d} ({d.strftime('%a')}): {json.dumps(r)}", flush=True)
            results.append(r)
        await browser.close()

    (out / "results.json").write_text(json.dumps(results, indent=2))
    # Markdown table: rows = OTA, columns = check-in night
    names: list[str] = []
    for r in results:
        for p_ in r["providers"]:
            if p_["provider"] not in names:
                names.append(p_["provider"])
    hdr = [dt.date.fromisoformat(r["checkin"]).strftime("%a %b %d") for r in results]
    md = ["| OTA | " + " | ".join(hdr) + " |", "|---|" + "---|" * len(hdr)]
    for n in names:
        cells = []
        for r in results:
            v = next((p_["price_usd"] for p_ in r["providers"] if p_["provider"] == n), None)
            cells.append(f"${v}" if v is not None else "–")
        md.append(f"| {n} | " + " | ".join(cells) + " |")
    table = "\n".join(md)
    (out / "results.md").write_text(table + "\n")
    print("RESULTS_TABLE_START\n" + table + "\nRESULTS_TABLE_END", flush=True)


if __name__ == "__main__":
    asyncio.run(main())

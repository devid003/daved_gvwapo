"""Public CLIPPING.NET campaign monitor for Syndicate.

Only reads signed-out public campaign directory and public campaign pages. No login,
session cookies, private dashboard endpoints, or undocumented API credentials.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import time
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import discord

log = logging.getLogger("clipping_monitor")
BASE = "https://clipping.net"
DISCOVER = "https://clipping.net/c/discover"
STATUS = {"running": False, "last_poll": None, "last_success": None,
          "campaign_count": 0, "sent_count": 0, "last_error": "Monitor not started."}
_RATE_LIMIT_UNTIL = 0.0
_RATE_LIMIT_DELAY = 900  # conservative 15-minute cooldown when provider omits Retry-After


class _TextParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text = []
        self.links = []
        self._skip = 0
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ("script", "style", "noscript"):
            self._skip += 1
        if tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])
    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript") and self._skip:
            self._skip -= 1
    def handle_data(self, data):
        if not self._skip:
            s = " ".join(data.split())
            if s:
                self.text.append(s)


def _fetch(url):
    import urllib.request
    import urllib.error
    global _RATE_LIMIT_UNTIL
    now = time.time()
    if now < _RATE_LIMIT_UNTIL:
        raise RuntimeError(f"CLIPPING.NET rate-limit cooldown active for {int(_RATE_LIMIT_UNTIL-now)}s")
    req = urllib.request.Request(url, headers={
        "User-Agent": "SyndicateCampaignMonitor/1.0 (+public listing monitor)",
        "Accept": "text/html,application/xhtml+xml",
    })
    try:
        with urllib.request.urlopen(req, timeout=22) as response:
            return response.read(3_000_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            retry = exc.headers.get("Retry-After", "")
            try:
                delay = max(300, min(3600, int(retry)))
            except (TypeError, ValueError):
                delay = _RATE_LIMIT_DELAY
            _RATE_LIMIT_UNTIL = time.time() + delay
            log.warning("CLIPPING.NET returned HTTP 429; backing off for %d seconds (Retry-After=%r)", delay, retry)
        raise


def _parse_html(source):
    p = _TextParser()
    p.feed(source)
    return p


def _money_rate(text):
    # CLIPPING publicly documents per-100K rate cards. Convert USD /100K to USD /1K.
    vals = re.findall(r"\$\s*([\d,]+(?:\.\d{1,2})?)\s*(?:to\s*\$?\s*([\d,]+(?:\.\d{1,2})?)\s*)?/(?:\s*)100K", text, re.I)
    if not vals:
        pools = re.search(r"\$\s*[\d,]+(?:\.\d{1,2})?\s*(?:in\s+pools?|pool)", text, re.I)
        return "Pool-based / no per-view rate disclosed" if pools else "Not disclosed in the available campaign page."
    def fmt(v):
        return f"{float(v.replace(',', '')) / 100:.2f}".rstrip("0").rstrip(".")
    first, second = vals[0]
    return f"${fmt(first)}" + (f"–${fmt(second)}" if second else "") + " / 1K views"


def _campaign_link(href):
    u = urlparse(urljoin(BASE, href))
    if u.netloc != "clipping.net" or not re.fullmatch(r"/c/[a-zA-Z0-9-]+", u.path):
        return None
    if u.path == "/c/discover":
        return None
    return u.geturl()


def _extract_campaigns(discover_html):
    p = _parse_html(discover_html)
    links = []
    for href in p.links:
        link = _campaign_link(href)
        if link and link not in links:
            links.append(link)
    return links[:100]


def _campaign_record(url, source):
    p = _parse_html(source)
    text = " ".join(p.text)
    title = ""
    m = re.search(r"<title[^>]*>(.*?)</title>", source, re.I | re.S)
    if m:
        title = html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip()
        title = re.sub(r"\s*[|·-]\s*CLIPPING.*$", "", title, flags=re.I).strip()
    if not title or title.lower() in ("campaigns", "discover"):
        # First heading is usually the campaign name, excluding generic labels.
        hm = re.search(r"<h1[^>]*>(.*?)</h1>", source, re.I | re.S)
        if hm:
            title = html.unescape(re.sub(r"<[^>]+>", " ", hm.group(1))).strip()
    title = title or url.rstrip("/").split("/")[-1].replace("-", " ").title()

    # The page often exposes the brand as adjacent visible text; never infer a brand from slug.
    brand = "Not disclosed in the available campaign feed."
    bm = re.search(r"(?:Brand|By)\s*[:·]?\s*([A-Z][\w &.'-]{1,70})", text, re.I)
    if bm:
        brand = bm.group(1).strip()
    elif title and not re.search(r"\b(clipping campaign|campaign)\b", title, re.I):
        # Public campaign pages generally use campaign title as brand identity when distinct brand field is absent.
        brand = "Not separately disclosed"

    reward = _money_rate(text)
    budget = "Not disclosed in the signed-out public page."
    bm2 = re.search(r"(?:\$\s*[\d,]+(?:\.\d{1,2})?\s*(?:left|remaining|up for grabs)|(?:left|remaining)\s*\$\s*[\d,]+)", text, re.I)
    if bm2:
        budget = bm2.group(0).strip()
    platforms = []
    for name in ("FACEBOOK", "INSTAGRAM", "TIKTOK", "X", "YOUTUBE"):
        if re.search(r"\b" + re.escape(name) + r"\b", text, re.I):
            platforms.append(name)
    platform_value = ", ".join(platforms) if platforms else "Not disclosed in the available campaign page."
    audience = "Not disclosed in the available campaign page."
    am = re.search(r"(?:Audience|Countries)\s*[:·]?\s*([A-Za-z ,/+-]{2,140})", text, re.I)
    if am:
        audience = am.group(1).strip()
    status = "Live"
    if re.search(r"\b(paused|no live bounties|all bounties closed|ended)\b", text, re.I):
        status = "Paused/Closed"
    return {"id": url, "title": title[:180], "brand": brand[:100], "reward": reward,
            "budget": budget, "platforms": platform_value, "audience": audience,
            "status": status, "link": url}


async def _get_campaigns():
    discover = await asyncio.to_thread(_fetch, DISCOVER)
    links = _extract_campaigns(discover)
    results = []
    # Crawl public detail pages in bounded batches to avoid overloading the site.
    for i in range(0, len(links), 5):
        batch = links[i:i+5]
        pages = await asyncio.gather(*(asyncio.to_thread(_fetch, u) for u in batch), return_exceptions=True)
        for url, page in zip(batch, pages):
            if isinstance(page, Exception):
                log.warning("Public CLIPPING campaign page failed (%s): %s", url, page)
                continue
            try:
                results.append(_campaign_record(url, page))
            except Exception:
                log.exception("Could not parse public campaign page %s", url)
        await asyncio.sleep(0.8)
    return results


def _discord_embed(c, detected):
    from zoneinfo import ZoneInfo
    try:
        display_tz = ZoneInfo(os.getenv("DISPLAY_TZ", "Asia/Manila"))
    except Exception:
        display_tz = datetime.now().astimezone().tzinfo
    local_dt = datetime.fromtimestamp(detected, tz=display_tz)
    detected_local = local_dt.strftime("%B %d, %Y")
    clock_local = local_dt.strftime("Today at %-I:%M %p")
    desc = (
        f"🎯 **Campaign:** {c['title']}\n\n"
        f"🏢 **Brand:** {c['brand']}\n\n"
        f"💰 **Reward:** {c['reward']}\n\n"
        f"📊 **Budget Remaining:** {c['budget']}\n\n"
        f"🌐 **Platforms:** {c['platforms']}\n\n"
        f"👥 **Audience Requirements**\n{c['audience']}\n\n"
        f"📍 **Located by:** David_5522\n\n"
        f"🕒 **Detected:** {detected_local}"
    )
    embed = discord.Embed(description=desc[:4096], color=0x5865F2, timestamp=local_dt)
    embed.set_footer(text=f"📡 Syndicate Campaign Monitor • Automatic campaign detection enabled. • {clock_local}")
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="VIEW CAMPAIGN", style=discord.ButtonStyle.link, url=c["link"]))
    return embed, view


async def monitor(db, bot):
    STATUS.update(running=True, last_error="")
    raw = await asyncio.to_thread(db.get_setting, "clipping_campaign_history", "[]")
    # db.get_setting can be synchronous in this project (called via app.run wrapper elsewhere).
    try:
        history = json.loads(raw or "[]")
    except Exception:
        history = []
    if not isinstance(history, list):
        history = []
    known = {str(x.get("id")) for x in history if isinstance(x, dict) and x.get("id")}
    saved_ids = await asyncio.to_thread(db.get_setting, "clipping_campaign_ids", "[]")
    try:
        known.update(str(x) for x in json.loads(saved_ids or "[]"))
    except Exception:
        pass
    interval = max(180, int(os.getenv("CLIPPING_POLL_SECONDS", "300")))
    while True:
        try:
            STATUS["last_poll"] = time.time()
            channel_raw = str(await asyncio.to_thread(db.get_setting, "clipping_alert_channel_id", "") or "").strip()
            if not channel_raw:
                channel_raw = os.getenv("CLIPPING_ALERT_CHANNEL_ID", "").strip()
            channel = None
            if channel_raw.isdigit() and bot.is_ready():
                channel = bot.get_channel(int(channel_raw))
                if channel is None:
                    try:
                        channel = await bot.fetch_channel(int(channel_raw))
                    except Exception:
                        channel = None
            campaigns = await _get_campaigns()
            # Current public snapshot, ordered by disclosed budget then reward, descending.
            def _amount(value):
                m = re.search(r"\$\s*([\d,]+(?:\.\d+)?)", str(value or ""))
                return float(m.group(1).replace(",", "")) if m else -1.0
            def _rate(value):
                m = re.search(r"\$\s*([\d,]+(?:\.\d+)?)\s*/\s*1K", str(value or ""), re.I)
                return float(m.group(1).replace(",", "")) if m else -1.0
            campaigns.sort(key=lambda c: (_amount(c.get("budget")), _rate(c.get("reward"))), reverse=True)
            await asyncio.to_thread(db.set_setting, "clipping_campaign_snapshot", json.dumps(campaigns[:100], ensure_ascii=False))
            STATUS.update(last_success=time.time(), campaign_count=len(campaigns), last_error="")
            fresh = [c for c in campaigns if c["id"] not in known]
            # First successful run establishes a baseline, preventing a flood of old listings.
            baseline = await asyncio.to_thread(db.get_setting, "clipping_monitor_initialized", "0")
            if baseline != "1":
                known.update(c["id"] for c in campaigns)
                await asyncio.to_thread(db.set_setting, "clipping_campaign_ids", json.dumps(sorted(known)))
                await asyncio.to_thread(db.set_setting, "clipping_monitor_initialized", "1")
                log.info("CLIPPING monitor initialized baseline with %d public campaign links", len(campaigns))
            elif channel is not None and hasattr(channel, "send"):
                for c in fresh:
                    detected = time.time()
                    embed, view = _discord_embed(c, detected)
                    await channel.send(embed=embed, view=view)
                    c["detected"] = datetime.fromtimestamp(detected).astimezone().isoformat()
                    history.insert(0, c)
                    known.add(c["id"])
                    STATUS["sent_count"] = int(STATUS.get("sent_count", 0)) + 1
                    await asyncio.to_thread(db.set_setting, "clipping_campaign_ids", json.dumps(sorted(known)))
                    await asyncio.to_thread(db.set_setting, "clipping_campaign_history", json.dumps(history[:300], ensure_ascii=False))
            elif fresh:
                STATUS["last_error"] = "New campaigns found, but alert channel is unset/unavailable; not marking them delivered."
            log.info("CLIPPING public campaign poll: %d found, %d fresh", len(campaigns), len(fresh))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            STATUS["last_error"] = f"{type(exc).__name__}: {str(exc)[:350]}"
            log.exception("CLIPPING campaign monitor cycle failed")
            # Don't repeatedly hit a source that has explicitly rate-limited us.
            if time.time() < _RATE_LIMIT_UNTIL:
                interval = max(interval, int(_RATE_LIMIT_UNTIL - time.time()) + 30)
        await asyncio.sleep(interval)

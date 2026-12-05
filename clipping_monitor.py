"""Public CLIPPING.NET campaign hunter for Syndicate.

Reads ONLY the signed-out public discover page: one request per check. Every campaign card on
that page already shows the brand, age, title, paid/budget, submissions and rate per 1K views,
so no campaign detail pages are crawled. No login, cookies, private endpoints or credentials.

If the site rate-limits us (HTTP 429) the monitor waits as long as the site asks (doubling up
to 2 hours on repeated 429s) and returns to the normal interval after the next good check.
"""
from __future__ import annotations

import asyncio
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
DISCOVER = os.getenv("CLIPPING_DISCOVER_URL", "https://clipping.net/c/discover").strip()
POLL_SECONDS = max(600, int(os.getenv("CLIPPING_POLL_SECONDS", "900") or "900"))
MAX_BACKOFF = 7200          # never wait longer than 2 hours between tries
MAX_ALERTS_PER_CHECK = 10   # flood guard for Discord
BASELINE_KEY = "clipping_monitor_baseline_v2"  # v2: earlier versions baselined menu pages, not campaigns

STATUS = {"running": False, "last_poll": None, "last_success": None, "next_poll": None,
          "campaign_count": 0, "sent_count": 0, "last_error": "Monitor not started.",
          "source": DISCOVER, "rate_limited_until": None}

_CAMPAIGN_PATH = re.compile(r"^/c/campaigns/[0-9a-fA-F-]{8,}$")
_MONEY = r"\$\s*([\d,]+(?:\.\d+)?)\s*([KkMm]?)"
_AGE = re.compile(r"·\s*(\d+\s*(?:mo|[smhdwy]))\b", re.I)
_PLATFORMS = (("TikTok", r"tik\s*tok"), ("Instagram", r"instagram|\breels?\b"),
              ("YouTube", r"youtube|\bshorts\b"), ("X", r"\(x\)|\bx\.com\b|\btwitter\b"),
              ("Facebook", r"facebook"), ("Twitch", r"twitch"))


class RateLimited(Exception):
    def __init__(self, retry_after: int, site_asked: bool = False):
        why = "the site asked us to wait" if site_asked else "the site is blocking this server; no wait time given"
        super().__init__(f"CLIPPING.NET answered 429 Too Many Requests ({why})")
        self.retry_after = retry_after


class _CardParser(HTMLParser):
    """Collects the visible text inside every <a> that links to a campaign (/c/campaigns/<id>)."""

    def __init__(self, base: str):
        super().__init__(convert_charrefs=True)
        self.base = base
        self.cards: list[tuple[str, list[str]]] = []
        self._cur: tuple[str, list[str]] | None = None
        self._nested = 0
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "svg"):
            self._skip += 1
        if tag != "a":
            return
        if self._cur is not None:
            self._nested += 1
            return
        url = urljoin(self.base, dict(attrs).get("href") or "")
        u = urlparse(url)
        if _CAMPAIGN_PATH.match(u.path):
            self._cur = (f"{u.scheme}://{u.netloc}{u.path}", [])

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg") and self._skip:
            self._skip -= 1
        if tag == "a" and self._cur is not None:
            if self._nested:
                self._nested -= 1
                return
            self.cards.append(self._cur)
            self._cur = None

    def handle_data(self, data):
        if self._cur is not None and not self._skip:
            s = " ".join(data.split())
            if s:
                self._cur[1].append(s)


def _money(num: str, suffix: str) -> float:
    return float(num.replace(",", "")) * {"k": 1e3, "m": 1e6}.get(suffix.lower(), 1)


def _fmt_money(v: float) -> str:
    if v >= 1e6:
        return f"${v / 1e6:.1f}M".replace(".0M", "M")
    if v >= 1e3:
        return f"${v / 1e3:.1f}K".replace(".0K", "K")
    return f"${v:,.0f}" if float(v).is_integer() else f"${v:,.2f}"


def _parse_card(url: str, parts: list[str]) -> dict | None:
    text = " ".join(parts)
    if not text:
        return None
    amounts = re.search(_MONEY + r"\s*/\s*" + _MONEY, text)
    pool = re.search(r"\$\s*[\d,.]+\s*[KkMm]?\s*pool", text, re.I)
    rate = re.search(r"((?:up to\s*)?\$\s*[\d.]+(?:\s*[–-]\s*\$?\s*[\d.]+)?)\s*(?:/|per)\s*1K", text, re.I)

    # Brand and age come before the title: "Brand Verified ·2w Title $paid/$budget N $rate/1K"
    first_money = min([m.start() for m in (amounts, pool, rate) if m] or [len(text)])
    head = text[:first_money].strip()
    age_m = _AGE.search(head)
    if age_m:
        brand = head[:age_m.start()].replace("Verified", "").strip(" ·|")
        title = head[age_m.end():].strip(" ·|")
        age = age_m.group(1).replace(" ", "")
    else:
        brand, title, age = "", head.strip(" ·|"), ""
    title = title or "Untitled campaign"

    paid = total = remaining = None
    submissions = ""
    if amounts:
        paid = _money(amounts.group(1), amounts.group(2))
        total = _money(amounts.group(3), amounts.group(4))
        remaining = max(0.0, total - paid)
        tail = re.match(r"\s*([\d.,]+\s*[Kk]?)(?=\s*(?:\$|up to|$))", text[amounts.end():], re.I)
        if tail:
            submissions = tail.group(1).replace(" ", "")
    if rate:
        reward = re.sub(r"\s+", " ", rate.group(1)).strip()
        reward = re.sub(r"^up to", "Up to", reward, flags=re.I) + " / 1K views"
    elif pool:
        reward = "Pool: " + re.sub(r"\s+", "", pool.group(0)).replace("pool", "").replace("Pool", "")
    else:
        reward = "Not shown on the listing"
    if remaining is not None:
        budget = f"{_fmt_money(remaining)} left of {_fmt_money(total)}"
    elif pool:
        budget = "Pool campaign"
    else:
        budget = "Not shown on the listing"
    platforms = [name for name, pat in _PLATFORMS if re.search(pat, title, re.I)]
    rate_value = -1.0
    if rate:
        nums = re.findall(r"[\d.]+", rate.group(1))
        rate_value = max(float(n) for n in nums) if nums else -1.0
    return {
        "id": url, "link": url, "title": title[:180], "brand": (brand or "Not shown")[:100],
        "reward": reward, "budget": budget, "age": age, "submissions": submissions,
        "platforms": ", ".join(platforms) or "Not shown on the listing",
        "remaining_value": remaining if remaining is not None else -1.0,
        "budget_total": total if total is not None else -1.0,
        "rate_value": rate_value,
        "status": "Budget used up" if remaining == 0 else "Live",
    }


def parse_discover(source: str, base: str) -> list[dict]:
    p = _CardParser(base)
    p.feed(source)
    seen, campaigns = set(), []
    for url, parts in p.cards:
        if url in seen:
            continue  # the same campaign can appear in several page sections
        rec = _parse_card(url, parts)
        if rec:
            seen.add(url)
            campaigns.append(rec)
    return campaigns


def _fetch(url: str) -> tuple[str, str]:
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, headers={
        "User-Agent": "SyndicateCampaignMonitor/2.0 (+public listing monitor; one request per 15 min)",
        "Accept": "text/html,application/xhtml+xml",
    })
    try:
        with urllib.request.urlopen(req, timeout=25) as response:
            return response.read(4_000_000).decode("utf-8", "replace"), response.geturl()
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            # Honor explicit provider guidance. If none is supplied, use a
            # conservative cooldown; do not retry rapidly or attempt to evade it.
            retry_header = (exc.headers.get("Retry-After", "") or "").strip()
            retry = 0
            if retry_header:
                try:
                    retry = int(retry_header)
                except (TypeError, ValueError):
                    try:
                        from email.utils import parsedate_to_datetime
                        retry = max(0, int(parsedate_to_datetime(retry_header).timestamp() - time.time()))
                    except Exception:
                        retry = 0
            cooldown = max(POLL_SECONDS, min(MAX_BACKOFF, retry or 1800))
            raise RateLimited(cooldown, site_asked=bool(retry_header)) from exc
        raise


def rank(campaigns: list[dict]) -> list[dict]:
    """Best opportunities first: most budget left, then the highest rate per 1K."""
    return sorted(campaigns, key=lambda c: (float(c.get("remaining_value", -1) or -1),
                                            float(c.get("rate_value", -1) or -1)), reverse=True)


def _discord_embed(c: dict, detected: float):
    from zoneinfo import ZoneInfo
    try:
        tz = ZoneInfo(os.getenv("DISPLAY_TZ", "Asia/Manila"))
    except Exception:
        tz = datetime.now().astimezone().tzinfo
    local_dt = datetime.fromtimestamp(detected, tz=tz)
    lines = [f"🎯 **Campaign:** {c['title']}", f"🏢 **Brand:** {c['brand']}",
             f"💰 **Reward:** {c['reward']}", f"📊 **Budget:** {c['budget']}"]
    if c.get("submissions"):
        lines.append(f"🎬 **Submissions so far:** {c['submissions']}")
    if c.get("platforms") and "Not shown" not in c["platforms"]:
        lines.append(f"🌐 **Platforms:** {c['platforms']}")
    lines += ["📍 **Located by:** David_5522", f"🕒 **Detected:** {local_dt.strftime('%B %d, %Y · %I:%M %p').replace(' 0', ' ')}"]
    embed = discord.Embed(title="🆕 New CLIPPING campaign", description="\n\n".join(lines)[:4096],
                          color=0x5865F2, timestamp=local_dt)
    embed.set_footer(text="📡 Syndicate Campaign Hunter • CLIPPING.NET")
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="VIEW CAMPAIGN", style=discord.ButtonStyle.link, url=c["link"]))
    return embed, view


async def _resolve_channel(db, bot):
    raw = str(await asyncio.to_thread(db.get_setting, "clipping_alert_channel_id", "") or "").strip()
    raw = raw or os.getenv("CLIPPING_ALERT_CHANNEL_ID", "").strip()
    if not (raw.isdigit() and bot.is_ready()):
        return None
    channel = bot.get_channel(int(raw))
    if channel is None:
        try:
            channel = await bot.fetch_channel(int(raw))
        except Exception:
            return None
    return channel if hasattr(channel, "send") else None


async def _load_json(db, key, default):
    try:
        value = json.loads(await asyncio.to_thread(db.get_setting, key, json.dumps(default)) or json.dumps(default))
        return value if isinstance(value, type(default)) else default
    except Exception:
        return default


async def check_once(db, bot) -> int:
    """One check: fetch the discover page, store the ranked snapshot, alert new campaigns. Returns alerts sent."""
    html_src, final_url = await asyncio.to_thread(_fetch, DISCOVER)
    campaigns = parse_discover(html_src, final_url)
    if not campaigns:
        raise RuntimeError("The discover page loaded, but no campaign cards were found on it. "
                           "The site layout may have changed or it may be serving a bot-check page.")
    ranked = rank(campaigns)
    # Preserve admin-imported opportunities beside the public discover feed.
    try:
        manual_raw = await asyncio.to_thread(db.get_setting, "clipping_manual_campaigns", "[]")
        manual = json.loads(manual_raw or "[]")
        if not isinstance(manual, list):
            manual = []
    except Exception:
        manual = []
    by_id = {str(item.get("id")): item for item in manual if isinstance(item, dict) and item.get("id")}
    by_id.update({str(item.get("id")): item for item in ranked if item.get("id")})
    combined = rank(list(by_id.values()))
    await asyncio.to_thread(db.set_setting, "clipping_campaign_snapshot", json.dumps(combined[:100], ensure_ascii=False))
    STATUS.update(last_success=time.time(), campaign_count=len(campaigns), last_error="", rate_limited_until=None)

    known = set(await _load_json(db, "clipping_campaign_ids_v2", []))
    if await asyncio.to_thread(db.get_setting, BASELINE_KEY, "0") != "1":
        # First good check: remember what's already listed so old campaigns don't flood Discord.
        await asyncio.to_thread(db.set_setting, "clipping_campaign_ids_v2", json.dumps(sorted(c["id"] for c in campaigns)))
        await asyncio.to_thread(db.set_setting, BASELINE_KEY, "1")
        log.info("CLIPPING hunter baseline saved with %d campaigns", len(campaigns))
        return 0
    fresh = [c for c in ranked if c["id"] not in known and c["status"] == "Live"]
    if not fresh:
        return 0
    channel = await _resolve_channel(db, bot)
    if channel is None:
        STATUS["last_error"] = f"{len(fresh)} new campaign(s) found, but the alert channel isn't set or the bot can't see it."
        return 0
    history = await _load_json(db, "clipping_campaign_history", [])
    sent = 0
    for c in fresh[:MAX_ALERTS_PER_CHECK]:
        detected = time.time()
        embed, view = _discord_embed(c, detected)
        await channel.send(embed=embed, view=view)
        c["detected"] = datetime.fromtimestamp(detected).astimezone().strftime("%Y-%m-%d %H:%M")
        history.insert(0, c)
        known.add(c["id"])
        sent += 1
        await asyncio.sleep(1)
    STATUS["sent_count"] = int(STATUS.get("sent_count", 0)) + sent
    await asyncio.to_thread(db.set_setting, "clipping_campaign_ids_v2", json.dumps(sorted(known)))
    await asyncio.to_thread(db.set_setting, "clipping_campaign_history", json.dumps(history[:300], ensure_ascii=False))
    return sent


async def monitor(db, bot):
    STATUS.update(running=True, last_error="")
    backoff = 0
    while True:
        wait = POLL_SECONDS
        STATUS["last_poll"] = time.time()
        try:
            sent = await check_once(db, bot)
            backoff = 0
            log.info("CLIPPING hunter check ok: %d campaigns, %d alerts sent", STATUS["campaign_count"], sent)
        except asyncio.CancelledError:
            raise
        except RateLimited as exc:
            # Escalating cooldown across consecutive 429 responses, capped at 2h.
            backoff = min(MAX_BACKOFF, max(exc.retry_after, backoff * 2 if backoff else exc.retry_after))
            wait = backoff
            retry_at = time.time() + wait
            STATUS.update(last_error=f"{exc}. Automatic discovery is paused until the cooldown expires; manual imports remain available.",
                          rate_limited_until=retry_at, next_poll=retry_at)
            log.warning("CLIPPING hunter received 429; paused for %ss (no access-bypass attempts)", wait)
        except Exception as exc:
            STATUS["last_error"] = f"{type(exc).__name__}: {str(exc)[:350]}"
            log.exception("CLIPPING hunter check failed")
        STATUS["next_poll"] = time.time() + wait
        await asyncio.sleep(wait)

"""Vyro campaign relay.

Vyro announces new campaigns in its own Discord. With Discord's "Follow" feature those announcements
are copied into a channel in our server (they arrive as webhook messages). This module reads each
one that lands in the configured source channel and re-posts it, in the $yndicate campaign style with
a timestamp, to the configured destination channel. Nothing is scraped from Vyro's website.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time

import discord

import db

log = logging.getLogger("vyro_relay")
DEST_KEY = "vyro_dest_channel_id"
SEEN_KEY = "vyro_relay_seen"
HISTORY_KEY = "vyro_relay_history"
STATUS = {"relayed": 0, "last_error": "", "last_relay": None}

_PLATFORMS = (("TikTok", r"tik\s*tok"), ("YouTube", r"you\s*tube|\byt\b|shorts"),
              ("Instagram", r"insta(?:gram)?|\big\b|reels"), ("X", r"twitter|\bx\s*logo|\bxlogo|(?<![a-z])x(?![a-z])"),
              ("Facebook", r"facebook|\bfb\b"), ("Snapchat", r"snap(?:chat)?"), ("Twitch", r"twitch"))
_MONEY = r"\$\s*[\d,]+(?:\.\d+)?"


def _clean(line: str) -> str:
    line = re.sub(r"<a?:[A-Za-z0-9_~]+:\d+>", " ", line)           # custom emoji
    line = re.sub(r"<@[!&]?\d+>|@everyone|@here", " ", line)        # pings
    line = re.sub(r"[*_`~|>#]+", "", line)                          # markdown
    return " ".join(line.split()).strip(" -:·")


def message_text(msg) -> tuple[str, str | None]:
    """All readable text of a message (content + embeds), plus the best campaign link found."""
    parts, links = [msg.content or ""], []
    for e in msg.embeds:
        if e.author and e.author.name:
            parts.append(e.author.name)
        if e.title:
            parts.append(e.title)
        if e.description:
            parts.append(e.description)
        for f in e.fields:
            parts.append(f"{f.name}\n{f.value}")
        if e.footer and e.footer.text:
            parts.append(e.footer.text)
        if e.url:
            links.append(e.url)
    for row in getattr(msg, "components", None) or []:
        for child in getattr(row, "children", []) or []:
            if getattr(child, "url", None):
                links.append(child.url)
    text = "\n".join(p for p in parts if p)
    links += re.findall(r"https?://[^\s<>()]+", text)
    vyro = [u for u in links if "vyro.com" in u.lower()]
    link = (next((u for u in vyro if "/campaigns/" in u), None) or (vyro[0] if vyro else None)
            or (links[0] if links else None))
    return text, link


def parse(text: str, link: str | None = None) -> dict | None:
    """Pull the campaign fields out of a Vyro announcement. None if it isn't a campaign post."""
    t = (text or "").replace("\r", "")

    def grab(pattern):
        m = re.search(pattern, t, re.I)
        return _clean(m.group(1)) if m else ""

    status = grab(r"Status\s*:?\s*([^\n]+)")
    ends = grab(r"Ends?\s*on\s*:?\s*([^\n]+)")
    rate_m = re.search(_MONEY + r"\s*(?:per|/)\s*[\d,.]+\s*[KkMm]?\s*views?", t, re.I)
    rate = " ".join(rate_m.group(0).split()) if rate_m else ""
    budget = grab(r"Budget\s*:?\s*(" + _MONEY + r")")
    paid = grab(r"([\d.]+\s*%)\s*paid\s*out")
    remaining = grab(r"(" + _MONEY + r")\s*remaining")
    if not (rate or budget or status):
        return None  # a general announcement, not a campaign
    plat_line = ""
    pm = re.search(r"Platforms?\s*:?\s*([^\n]+)", t, re.I)
    if pm:
        plat_line = pm.group(1)
    names = [n for n, pat in _PLATFORMS if plat_line and re.search(pat, plat_line, re.I)]

    # Creator and campaign title are the text lines before the first field line.
    head = re.split(r"\n\s*\**\s*(?:Status|Platforms?|Ends?\s*on|Pay\s*Rate|Budget)\b", "\n" + t, maxsplit=1, flags=re.I)[0]
    lines = [c for c in (_clean(x) for x in head.split("\n")) if c and not c.lower().startswith("http")]
    lines = [x for x in lines if not re.fullmatch(r"(new\s+)?campaign(\s+alert)?!?", x, re.I)]
    if len(lines) >= 2:
        creator, campaign = lines[0], lines[1]
    elif lines:
        creator, campaign = "", lines[0]
    else:
        creator, campaign = "", "New Vyro campaign"
    key = (link or "").split("?")[0].rstrip("/").lower() or "title:" + re.sub(r"\W+", "-", campaign.lower())
    return {"id": key, "creator": creator[:120], "campaign": campaign[:200], "status": status[:80],
            "platforms": ", ".join(names) or _clean(plat_line)[:80], "ends": ends[:60], "rate": rate[:80],
            "budget": budget, "paid": paid, "remaining": remaining, "link": link or ""}


def build_embed(c: dict, detected: float, test: bool = False):
    ts = int(detected)
    lines = []
    if c["creator"]:
        lines.append(f"🏢 **Creator:** {c['creator']}")
    lines.append(f"🎯 **Campaign:** {c['campaign']}")
    if c["status"]:
        lines.append(f"✅ **Status:** {c['status']}")
    if c["platforms"]:
        lines.append(f"🌐 **Platforms:** {c['platforms']}")
    if c["ends"]:
        lines.append(f"📅 **Ends on:** {c['ends']}")
    if c["rate"]:
        lines.append(f"💰 **Pay Rate:** {c['rate']}")
    if c["budget"]:
        budget = f"📊 **Budget:** {c['budget']}"
        if c["paid"] or c["remaining"]:
            extra = " · ".join(x for x in (f"{c['paid']} paid out" if c["paid"] else "",
                                            f"{c['remaining']} remaining" if c["remaining"] else "") if x)
            budget += f"\n{extra}"
        lines.append(budget)
    lines.append("📍 **Located by:** David_5522")
    lines.append(f"🕒 **Detected:** <t:{ts}:f> (<t:{ts}:R>)")   # shows in each member's own time zone
    embed = discord.Embed(title=("🧪 Test: " if test else "🆕 ") + "New Vyro campaign",
                          description="\n\n".join(lines)[:4096], color=0x5865F2,
                          timestamp=discord.utils.utcnow())
    embed.set_footer(text="📡 Syndicate Campaign Hunter • Vyro")
    view = None
    if c.get("link", "").startswith("http"):
        view = discord.ui.View(timeout=None)
        view.add_item(discord.ui.Button(label="VIEW CAMPAIGN", style=discord.ButtonStyle.link, url=c["link"]))
    return embed, view


async def _channel(bot, key):
    raw = str(await asyncio.to_thread(db.get_setting, key, "") or "").strip()
    if not raw.isdigit():
        return None
    ch = bot.get_channel(int(raw))
    if ch is None:
        try:
            ch = await bot.fetch_channel(int(raw))
        except Exception:
            return None
    if isinstance(ch, discord.CategoryChannel):  # a category ID was saved: use its first writable text channel
        me = ch.guild.me
        ch = next((t for t in ch.text_channels if t.permissions_for(me).send_messages), None)
    return ch if hasattr(ch, "send") else None


def _load(key, default):
    try:
        v = json.loads(db.get_setting(key, json.dumps(default)) or json.dumps(default))
        return v if isinstance(v, type(default)) else default
    except Exception:
        return default


async def send(bot, c: dict, test: bool = False) -> bool:
    dest = await _channel(bot, DEST_KEY)
    if dest is None:
        STATUS["last_error"] = "The announce channel isn't set, or the bot can't see it."
        return False
    embed, view = build_embed(c, time.time(), test=test)
    try:
        if view is not None:
            await dest.send(embed=embed, view=view)
        else:
            await dest.send(embed=embed)
    except discord.Forbidden:
        STATUS["last_error"] = ("The bot isn't allowed to post in the alert channel. Give it View Channel, "
                                "Send Messages and Embed Links there.")
        return False
    except discord.HTTPException as ex:
        STATUS["last_error"] = f"Discord refused the post ({ex.status}). Try again in a minute."
        return False
    return True


async def handle(message, bot) -> None:
    """Called for webhook messages. Relays it if it's a Vyro campaign in the configured source channel."""
    text, link = message_text(message)
    c = parse(text, link)
    if c is None:
        log.info("Vyro relay: message %s isn't a campaign post; skipped", message.id)
        return
    seen = await asyncio.to_thread(_load, SEEN_KEY, [])
    if c["id"] in seen:
        return
    if not await send(bot, c):
        return
    seen = ([c["id"]] + seen)[:500]
    history = await asyncio.to_thread(_load, HISTORY_KEY, [])
    history.insert(0, dict(c, relayed_at=time.time()))
    await asyncio.to_thread(db.set_setting, SEEN_KEY, json.dumps(seen))
    await asyncio.to_thread(db.set_setting, HISTORY_KEY, json.dumps(history[:100], ensure_ascii=False))
    STATUS.update(relayed=STATUS["relayed"] + 1, last_error="", last_relay=time.time())
    log.info("Vyro relay: posted %s", c["campaign"])


SAMPLE = """Beast Games Season 3
Beast Games Season 3 Trailer

Status: Accepting Submissions
Platforms: :tiktoklogo: :youtubelogo: :instagramlogo:
Ends on: Dec 11, 2026

Pay Rate
$0.70 per 1,000 views

Budget: $3,000
23.12% paid out ($2,306.38 remaining)"""

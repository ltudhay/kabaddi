import asyncio
import html
import io
import json
import logging
import os
import random
import re

from dotenv import load_dotenv
from PIL import Image, ImageDraw, ImageFont, ImageOps
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, Update
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
MAX_ACTIVE_PLAYERS = 7
# Seconds left when a warning is sent. Override in .env, e.g. WARNINGS=30,10
WARNING_POINTS = tuple(sorted({int(x) for x in os.getenv("WARNINGS", "30,10").split(",") if x.strip().isdigit()},
                              reverse=True))
OUT_STATUSES = ("out", "timeout_out")
STATUS_LABELS = {"out": "OUT", "timeout_out": "OUT (timeout)"}
ALL_OUT_BONUS = 2
# Organiser shown on scoreboards. Override with HOSTED_BY in Railway variables.
HOSTED_BY = os.getenv("HOSTED_BY", "BFR TEAM").strip() or "BFR TEAM"


def giphy(*ids):
    return [f"https://media.giphy.com/media/{i}/giphy.mp4" for i in ids]


# Built-in GIFs — every clip is Pro Kabaddi League footage from official PKL team / broadcaster
# GIPHY channels (U Mumba, Bengaluru Bulls, Gujarat Giants, Star Sports/Hotstar). One is picked at random.
DEFAULT_GIFS = {
    "TOSS": giphy("qQ7aO36Z3diofAm3F1", "dxb1JXlKl9KGafVHz2", "YqcSt4LjVNwzQjIdoX"),
    "MATCH_START": giphy("srcR7Xeb9Jp2xTlMn3", "PH4U1SUjviBqDTxWqC", "5RmFCholblh0JJP9KZ",
                         "Bx5EvwIG8W07Sreb9z", "ZSOxrMKRxjbNpk26zK"),
    "RAID_START": giphy("jmpBIaGL65eGUji3jM", "QWSlcrB7S79VQtbPSG", "jsNSIRgwPEQXDgLCr4", "xT9Igj9T5lJvNpsJmE"),
    "DEFENDER_OUT": giphy("mD9mCX1OvpMHpc74ly", "hpAJwawfRgqI4YGLEe", "iCX1bmvpWKz3CUyeiz",
                          "oeXdrzCbp1YQfZvgJM", "WLjAjz0C7vGu9IAEAP"),
    "RAIDER_OUT": giphy("AuV74M9KTrqvl5LjIg", "ciwzao9W7gvgnWTOPJ", "Xbb31pEn2hmKIrz9Lb", "LkrrcqLMJwEtTHE5v7",
                        "3ohhwkO381P5F5O6mQ", "3o7aDbVt0d3iy4qGxG", "3o7aCVQEF3gVPeE1Py"),
    "ALL_OUT": giphy("kGhhPQtBZtFRssfd5O", "hSLYrGNp46O7821TS2", "YSHcqf8A0wAfuKxjLj"),
    "WARNING": giphy("h3WZWLu6htcc89jaBc", "f9psGd3eVe8HBilwYs", "7wLnDZ8J4C2AAyl0wi"),
    "TIMEOUT": giphy("zK0un0mEhYXbuWpqUv", "Tg6sLvWMeMFpQNjK0B"),
    "WIN": giphy("ErrJMt19JuzMF9AOaR", "TGKktYHemtCebUXiik", "sbHJjKuCFZFdLR2vW7", "yNST8ykFzwgWNuYgg7"),
    "DRAW": giphy("ha3vgsZJXTwOX7XpyU", "Sx4DXj5uwrjVpRBQal", "EYhCVo68ENIw6j6Z0n"),
}


def gif_list(event):
    """GIFs for an event. In .env set e.g. RAIDER_OUT_GIF=id1,id2 to replace the built-in ones,
    or RAIDER_OUT_GIF=off to turn that GIF off. GIFS=off turns all GIFs off."""
    if os.getenv("GIFS", "on").strip().lower() in ("off", "0", "false", "no"):
        return []
    raw = os.getenv(f"{event}_GIF", "").strip()
    if raw.lower() in ("off", "none", "0", "false", "no"):
        return []
    custom = [x.strip() for x in raw.split(",") if x.strip()]
    return custom or DEFAULT_GIFS.get(event, [])


GIFS = {event: gif_list(event) for event in DEFAULT_GIFS}
DEFENDER_OUT_GIFS = GIFS["DEFENDER_OUT"]  # successful raid: defender(s) caught
RAIDER_OUT_GIFS = GIFS["RAIDER_OUT"]      # tackle: raider caught
GIF_CACHE = {}  # link -> Telegram file_id after the first upload, so repeats send instantly

# Headline shown on top of the raid result ({raider} / {defenders} are filled in).
DEFENDER_OUT_CAPTIONS = [
    "🔥 <b>DO OR DIE MASTERCLASS!</b> {raider} gets {defenders}!",
    "⚡ <b>TOUCH POINT!</b> {raider} tags {defenders} and gets home!",
    "🐯 <b>WHAT A RAID!</b> {defenders} couldn't escape {raider}!",
    "🚀 <b>RAIDER ON FIRE!</b> {raider} sends {defenders} to the bench!",
    "👑 <b>LIGHTNING RAID!</b> {raider} strikes {defenders}!",
]
RAIDER_OUT_CAPTIONS = [
    "🛡️ <b>SUPER TACKLE!</b> {raider} is trapped!",
    "🧱 <b>WALL OF DEFENCE!</b> {raider} can't break through!",
    "🤼 <b>CAUGHT!</b> The defenders pin down {raider}!",
    "🕸️ <b>NO ESCAPE!</b> {raider} walked into the trap!",
    "🦁 <b>DEFENCE WINS!</b> What a hold on {raider}!",
]
TEAMS = ("A", "B")

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger("kabaddi_arena")

GAMES = {}
PM_READY = set()  # users who have opened the bot privately since it started


# ───────────────────────── helpers ─────────────────────────

def esc(text):
    return html.escape(str(text))


def is_group(update):
    return bool(update.effective_chat) and update.effective_chat.type in ("group", "supergroup")


def player_name(user):
    return user.full_name or user.first_name or str(user.id)


def mention(uid, name):
    return f'<a href="tg://user?id={uid}">{esc(name)}</a>'


def other(team):
    return "B" if team == "A" else "A"


def get_game(update):
    return GAMES.get(update.effective_chat.id)


def captain_team(g, uid):
    for team in TEAMS:
        if g["captains"].get(team) == uid:
            return team
    return None


def is_host(g, uid):
    return g.get("host_id") == uid


def is_creator(g, uid):
    return g.get("creator_id") == uid


def can_manage(g, uid):
    return is_host(g, uid) or is_creator(g, uid)


def team_label(g, team):
    return g["team_names"][team]


def team_icon(team):
    return "🔵" if team == "A" else "🔴"


def active_players(g, team):
    return [uid for uid in g["teams"][team] if g["players"][uid]["status"] == "active"]


def counted_players(g, team):
    return [uid for uid in g["teams"][team] if g["players"][uid]["status"] not in OUT_STATUSES]


def pname(g, uid):
    return g["players"][uid]["name"]


def captain_mention(g, team):
    uid = g["captains"][team]
    return mention(uid, pname(g, uid)) if uid else "<i>no captain</i>"


def target_user(message):
    """Person the command points at: the replied-to message's author, or a tapped mention."""
    reply = message.reply_to_message
    if reply and reply.from_user and not reply.forum_topic_created:
        return reply.from_user
    for ent in message.entities or []:
        if ent.type == MessageEntity.TEXT_MENTION and ent.user:
            return ent.user
    return None


def cancel_timer(g):
    task = g.get("timer_task")
    # Never cancel the task we are running inside (the timer itself resolving a raid).
    if task and not task.done() and task is not asyncio.current_task():
        task.cancel()
    g["timer_task"] = None


# ───────────────────────── keyboards ─────────────────────────

def pm_button(context, text="▶️ Start bot in private"):
    return InlineKeyboardButton(text, url=f"https://t.me/{context.bot.username}?start=kabaddi")


def pm_keyboard(context, text="▶️ Start bot in private"):
    return InlineKeyboardMarkup([[pm_button(context, text)]])


def raid_keyboard(context, g):
    url = f"https://t.me/{context.bot.username}?start=raid{g['chat_id']}"
    return InlineKeyboardMarkup([[InlineKeyboardButton("▶️ Start Bot in Private & Send Number", url=url)]])


def group_message_link(g, message_id):
    if not message_id:
        return None
    if g.get("chat_username"):
        return f"https://t.me/{g['chat_username']}/{message_id}"
    cid = str(g["chat_id"])
    if cid.startswith("-100"):  # supergroup
        return f"https://t.me/c/{cid[4:]}/{message_id}"
    return None  # basic groups can't be linked to


def back_keyboard(g):
    r = g.get("raid") or {}
    link = group_message_link(g, r.get("message_id") or g.get("last_message_id"))
    if not link:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Back to Match Group", url=link)]])


LOCKED_TEXT = "🔒 Number locked! Defenders are picking in the group now."


def next_step(g):
    """What should happen next, shown under setup and match messages."""
    if g["finished"]:
        return None
    if not g["host_id"]:
        return "Tap <b>Become host</b> (or creator: /sethost)."
    for team in TEAMS:
        if not active_players(g, team) and not g["started"]:
            return f"{esc(team_label(g, team))} needs players: /join_{team.lower()}"
    for team in TEAMS:
        if not g["captains"][team]:
            return f"Host: /setcaptain {team} POS for {esc(team_label(g, team))}"
    t = g["toss"]
    if not g["started"]:
        if not t["started"]:
            return "Host: /toss"
        if not t["winner"]:
            return f"{captain_mention(g, t['caller'])}: Heads or Tails?"
        if not t["decision"]:
            return f"{captain_mention(g, t['winner'])}: raid or defend first?"
        return "Host: /startgame"
    if g["paused"]:
        return "Host: /resume"
    if g["raid"]:
        return None
    return f"{captain_mention(g, g['attacking'])}: /raider POS"


def with_next(g, text):
    step = next_step(g)
    return f"{text}\n\n👉 {step}" if step else text


def setup_keyboard(context, g):
    rows = []
    if not g["host_id"]:
        rows.append([InlineKeyboardButton("🎙️ Become host", callback_data="host")])
    rows.append([
        InlineKeyboardButton(f"🔵 Join {team_label(g, 'A')}", callback_data="join:A"),
        InlineKeyboardButton(f"🔴 Join {team_label(g, 'B')}", callback_data="join:B"),
    ])
    rows.append([InlineKeyboardButton(f"{n} rounds", callback_data=f"rounds:{n}") for n in (5, 10, 15, 20)])
    rows.append([pm_button(context, "▶️ Start bot in private (for secret numbers)")])
    return InlineKeyboardMarkup(rows)


def toss_keyboard():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🪙 Heads", callback_data="toss:Heads"),
        InlineKeyboardButton("🪙 Tails", callback_data="toss:Tails"),
    ]])


def first_keyboard():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("⚔️ Raid first", callback_data="first:raid"),
        InlineKeyboardButton("🛡️ Defend first", callback_data="first:defend"),
    ]])


# ───────────────────────── text builders ─────────────────────────

def format_team(g, team):
    lines = [f"{team_icon(team)} <b>{esc(team_label(g, team))}</b>"]
    cap = g["captains"][team]
    lines.append(f"   🎖️ Captain: {mention(cap, pname(g, cap))}" if cap else "   🎖️ Captain: <i>not chosen</i>")
    if not g["teams"][team]:
        lines.append("   No players yet.")
        return "\n".join(lines)
    for pos, uid in enumerate(g["teams"][team], 1):
        p = g["players"][uid]
        crown = " — <b>Captain</b>" if g["captains"][team] == uid else ""
        if p["status"] in OUT_STATUSES:
            lines.append(f"   {pos}. <s>{esc(p['name'])}</s>{crown} — {STATUS_LABELS[p['status']]}")
        else:
            warn = " ⚠️ (1 strike)" if p.get("misses") else ""
            lines.append(f"   {pos}. {esc(p['name'])}{crown}{warn}")
    return "\n".join(lines)


def out_sections(g):
    lines = []
    for status, title in (("out", "❌ Out (can be revived)"), ("timeout_out", "⏰ Out on timeout")):
        names = [
            f"• <s>{esc(pname(g, uid))}</s> ({esc(team_label(g, team))})"
            for team in TEAMS for uid in g["teams"][team]
            if g["players"][uid]["status"] == status
        ]
        if names:
            lines.append(f"\n<b>{title}</b>")
            lines.extend(names)
    return "\n".join(lines)


def announcement(g):
    return (
        f"🎙️ Host: {esc(g['host_name'])}\n"
        f"⚔️ Raiding first: {esc(team_label(g, g['attacking']))}\n"
        f"🏁 {g['rounds_total']} rounds · ⏱️ {g['raid_seconds']}s per turn\n\n"
        f"{format_team(g, 'A')}\n\n{format_team(g, 'B')}"
    )


def scoreboard(g):
    state = "FINISHED" if g["finished"] else "PAUSED" if g["paused"] else "LIVE" if g["started"] else "SETUP"
    text = (
        f"🏆 <b>KABADDI ARENA SCOREBOARD</b> 🏆\nStatus: {state}\n"
        f"Round: {min(g['round'], g['rounds_total'])}/{g['rounds_total']}\n"
        f"🎙️ Host: {esc(g['host_name'])}\n\n"
        f"🔵 {esc(team_label(g, 'A'))}: <b>{g['scores']['A']}</b> points "
        f"(active {len(active_players(g, 'A'))})\n"
        f"🔴 {esc(team_label(g, 'B'))}: <b>{g['scores']['B']}</b> points "
        f"(active {len(active_players(g, 'B'))})"
    )
    if g["started"] and not g["finished"]:
        text += f"\n\n⚔️ Raiding now: {esc(team_label(g, g['attacking']))}"
    r = g["raid"]
    if r and not g["finished"]:
        text += (f"\n🏃 Raider: {esc(pname(g, r['raider_id']))}"
                 f"\nDefenders picked: {len(r['defender_numbers'])}/{len(r['defenders'])}")
    return text + f"\n\n🎪 <i>Hosted by {esc(HOSTED_BY)}</i>"


async def say(context, chat_id, text, markup=None):
    try:
        return await context.bot.send_message(
            chat_id=chat_id, text=text, parse_mode="HTML",
            reply_markup=markup, disable_web_page_preview=True,
        )
    except TelegramError:
        logger.exception("Unable to send message")


async def say_gif(context, chat_id, gifs, text, markup=None):
    """Send a GIF with the text as its caption; fall back to plain text if no GIF or it fails.
    Text longer than Telegram's 1024-character caption limit goes in a message under the GIF."""
    if isinstance(gifs, str):
        gifs = GIFS.get(gifs, [])
    if not gifs:
        return await say(context, chat_id, text, markup)
    gif = random.choice(gifs)
    fits = len(re.sub(r"<[^>]+>", "", text)) <= 1024
    try:
        msg = await context.bot.send_animation(
            chat_id=chat_id, animation=GIF_CACHE.get(gif, gif),
            caption=text if fits else None, parse_mode="HTML",
            reply_markup=markup if fits else None)
        if msg.animation:
            GIF_CACHE[gif] = msg.animation.file_id
        elif msg.document:
            GIF_CACHE[gif] = msg.document.file_id
        if fits:
            return msg
    except TelegramError:
        logger.exception("Unable to send GIF %s, sending text instead", gif)
        GIF_CACHE.pop(gif, None)
    return await say(context, chat_id, text, markup)


async def need_game(update):
    """Reply with a helpful message when there is no usable game; returns the game or None."""
    if not is_group(update):
        await update.message.reply_text("Use this command in the match group.")
        return None
    g = get_game(update)
    if not g:
        await update.message.reply_text("There is no match in this group. Start one with /newgame.")
        return None
    return g


# ───────────────────────── match end ─────────────────────────

async def finish(g, context, reason="All scheduled rounds completed."):
    if g["finished"]:
        return
    g["finished"] = True
    g["raid"] = None
    cancel_timer(g)
    a, b = g["scores"]["A"], g["scores"]["B"]
    result = (f"🏆 {esc(team_label(g, 'A'))} WINS!" if a > b
              else f"🏆 {esc(team_label(g, 'B'))} WINS!" if b > a else "🤝 MATCH DRAW!")
    await say_gif(context, g["chat_id"], "WIN" if a != b else "DRAW",
              f"🏁 <b>FULL TIME</b>\n\n{result}\n"
              f"🔵 {esc(team_label(g, 'A'))} {a} – {b} {esc(team_label(g, 'B'))} 🔴")
    record_match(g)
    await send_final_card(g, context, reason)


# ───────────────────────── match-end image card ─────────────────────────

FONT_CANDIDATES = [
    os.getenv("FONT_PATH", ""),
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "/Library/Fonts/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
]


def font(size):
    for path in FONT_CANDIDATES:
        if path and os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def stat_rows(g, team):
    """(key, stats) for a team: current players in position order, then players who left."""
    rows = [(uid, g["stats"].get(uid, {"name": pname(g, uid), "uid": uid, "raid": 0, "tackle": 0}))
            for uid in g["teams"][team]]
    rows += [(k, st) for k, st in g["stats"].items()
             if st["team"] == team and k not in g["teams"][team]]
    return rows


def archive_stats(g, uid):
    """Player leaves a team: keep their points for that team under a separate key."""
    st = g["stats"].pop(uid, None)
    if st and (st["raid"] or st["tackle"]):
        g["stats"][f"left:{uid}:{st['team']}:{len(g['stats'])}"] = st


def top_player(g, team, kind):
    """Player of `team` with the most raid or tackle points (ties: earlier position)."""
    best, best_pts = None, 0
    for key, st in stat_rows(g, team):
        if st.get(kind, 0) > best_pts:
            best, best_pts = st, st[kind]
    if best is None:
        return None
    return {"uid": best["uid"], "name": best["name"], "points": best_pts}


async def fetch_avatar(context, uid):
    try:
        photos = await context.bot.get_user_profile_photos(uid, limit=1)
        if not photos.total_count:
            return None
        f = await context.bot.get_file(photos.photos[0][-1].file_id)
        return bytes(await f.download_as_bytearray())
    except Exception:
        logger.info("No profile photo for %s", uid)
        return None


def fit_text(draw, text, size, max_w):
    f = font(size)
    while size > 14 and draw.textlength(text, font=f) > max_w:
        size -= 2
        f = font(size)
    if draw.textlength(text, font=f) > max_w:
        while text and draw.textlength(text + "…", font=f) > max_w:
            text = text[:-1]
        text += "…"
    return text, f


def circle_avatar(raw, name, size, ring):
    img = None
    if raw:
        try:
            img = ImageOps.fit(Image.open(io.BytesIO(raw)).convert("RGB"), (size, size))
        except Exception:
            img = None
    if img is None:  # initials fallback
        img = Image.new("RGB", (size, size), (52, 62, 92))
        d = ImageDraw.Draw(img)
        initials = "".join(w[0] for w in name.split()[:2]).upper() or "?"
        f = font(size // 3)
        d.text((size / 2, size / 2), initials, font=f, fill=(235, 240, 255), anchor="mm")
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    out = Image.new("RGBA", (size + 12, size + 12), (0, 0, 0, 0))
    ImageDraw.Draw(out).ellipse((0, 0, size + 11, size + 11), fill=ring)
    out.paste(img, (6, 6), mask)
    return out


def render_card(g, picks, avatars, reason):
    """Broadcast-style full-time scoreboard: score band, team stats, player tables, top players."""
    W = 1080
    shown_rows = min(max(len(stat_rows(g, t)) for t in TEAMS), 8)
    H = 1500 - (8 - max(shown_rows, 3)) * 40 + 40
    BLUE, RED = (40, 110, 230), (220, 50, 60)
    GOLD, ORANGE = (255, 198, 41), (255, 122, 26)
    INK, PANEL, LINE = (12, 10, 24), (26, 22, 44), (60, 52, 90)
    WHITE, MUTED = (255, 255, 255), (170, 165, 195)
    img = Image.new("RGB", (W, H), INK)
    d = ImageDraw.Draw(img)
    for y in range(H):  # deep purple gradient
        t = y / H
        d.line([(0, y), (W, y)], fill=(int(14 + 22 * t), int(10 + 6 * t), int(28 + 30 * t)))
    for x in range(-H, W, 46):  # faint diagonal mat stripes
        d.line([(x, 0), (x + H, H)], fill=(30, 24, 50), width=2)

    # header
    d.rectangle((0, 0, W, 120), fill=ORANGE)
    d.polygon([(0, 120), (W, 120), (W, 132), (0, 132)], fill=GOLD)
    d.text((48, 60), "KABADDI ARENA", font=font(58), fill=INK, anchor="lm")
    d.rounded_rectangle((W - 260, 34, W - 48, 86), radius=26, fill=INK)
    d.text((W - 154, 60), "FULL TIME", font=font(28), fill=GOLD, anchor="mm")

    # score band: slanted team blocks with the score in the middle
    a, b = g["scores"]["A"], g["scores"]["B"]
    top, bh = 180, 190
    d.polygon([(0, top), (W / 2 - 60, top), (W / 2 - 120, top + bh), (0, top + bh)], fill=BLUE)
    d.polygon([(W / 2 + 60, top), (W, top), (W, top + bh), (W / 2 + 120, top + bh)], fill=RED)
    d.rounded_rectangle((W / 2 - 190, top - 14, W / 2 + 190, top + bh + 14), radius=22, fill=WHITE)
    sc, f = fit_text(d, f"{a} : {b}", 88, 340)
    d.text((W / 2, top + bh / 2), sc, font=f, fill=INK, anchor="mm")
    for team, cx in (("A", W * 0.165), ("B", W * 0.835)):
        nm, f = fit_text(d, team_label(g, team).upper(), 32, 270)
        d.text((cx, top + bh / 2 - 18), nm, font=f, fill=WHITE, anchor="mm")
        won = (team == "A" and a > b) or (team == "B" and b > a)
        tag = "WINNER" if won else "DRAW" if a == b else ""
        if tag:
            d.text((cx, top + bh / 2 + 30), tag, font=font(24), fill=GOLD, anchor="mm")
    rounds_played = min(g["round"], g["rounds_total"])
    d.text((W / 2, top + bh + 50), f"ROUNDS {rounds_played}/{g['rounds_total']}", font=font(26),
           fill=MUTED, anchor="mm")

    # team stat comparison
    def totals(team):
        rows = stat_rows(g, team)
        return {"RAID POINTS": sum(st["raid"] for _, st in rows),
                "TACKLE POINTS": sum(st["tackle"] for _, st in rows),
                "BONUS / EXTRAS": g["extras"][team]}
    ta, tb = totals("A"), totals("B")
    y = top + bh + 100
    d.rounded_rectangle((48, y, W - 48, y + 190), radius=20, fill=PANEL, outline=LINE, width=2)
    for i, key in enumerate(ta):
        ry = y + 38 + i * 57
        va, vb = ta[key], tb[key]
        d.text((W / 2, ry), key, font=font(24), fill=MUTED, anchor="mm")
        d.text((110, ry), str(va), font=font(36), fill=WHITE, anchor="mm")
        d.text((W - 110, ry), str(vb), font=font(36), fill=WHITE, anchor="mm")
        tot = max(va + vb, 1)
        bar_w = 230
        d.rounded_rectangle((W / 2 - 160 - bar_w, ry - 6, W / 2 - 160, ry + 6), radius=6, fill=LINE)
        d.rounded_rectangle((W / 2 - 160 - bar_w * va / tot, ry - 6, W / 2 - 160, ry + 6), radius=6, fill=BLUE)
        d.rounded_rectangle((W / 2 + 160, ry - 6, W / 2 + 160 + bar_w, ry + 6), radius=6, fill=LINE)
        d.rounded_rectangle((W / 2 + 160, ry - 6, W / 2 + 160 + bar_w * vb / tot, ry + 6), radius=6, fill=RED)

    # player tables
    y += 220
    cw = (W - 48 * 2 - 24) / 2
    max_rows = 8
    shown = min(max(len(stat_rows(g, t)) for t in TEAMS), max_rows)
    table_h = 76 + max(shown, 3) * 40
    for i, team in enumerate(TEAMS):
        col = BLUE if team == "A" else RED
        x = 48 + i * (cw + 24)
        d.rounded_rectangle((x, y, x + cw, y + table_h), radius=20, fill=PANEL, outline=col, width=3)
        d.rounded_rectangle((x, y, x + cw, y + 52), radius=20, fill=col)
        d.rectangle((x, y + 30, x + cw, y + 52), fill=col)
        tl, f = fit_text(d, team_label(g, team).upper(), 26, cw - 160)
        d.text((x + 20, y + 26), tl, font=f, fill=WHITE, anchor="lm")
        for cx, lab in ((cw - 120, "R"), (cw - 75, "T"), (cw - 30, "PTS")):
            d.text((x + cx, y + 26), lab, font=font(20), fill=WHITE, anchor="mm")
        rows = sorted(stat_rows(g, team), key=lambda r: -(r[1]["raid"] + r[1]["tackle"]))
        if not rows:
            d.text((x + cw / 2, y + 100), "No players", font=font(24), fill=MUTED, anchor="mm")
        for j, (uid, st) in enumerate(rows[:max_rows]):
            ry = y + 82 + j * 40
            if j % 2:
                d.rectangle((x + 4, ry - 20, x + cw - 4, ry + 20), fill=(34, 29, 56))
            name = st.get("name", "?")
            current = uid in g["teams"][team]
            if current and g["captains"][team] == uid:
                name += " (C)"
            nm, f = fit_text(d, name, 22, cw - 175)
            d.text((x + 20, ry), nm, font=f, fill=WHITE if current else MUTED, anchor="lm")
            for cx, val in ((cw - 120, st["raid"]), (cw - 75, st["tackle"])):
                d.text((x + cx, ry), str(val), font=font(22), fill=MUTED, anchor="mm")
            d.text((x + cw - 30, ry), str(st["raid"] + st["tackle"]), font=font(24), fill=GOLD, anchor="mm")
        if len(rows) > max_rows:
            d.text((x + cw / 2, y + table_h - 14), f"+{len(rows) - max_rows} more", font=font(18),
                   fill=MUTED, anchor="mm")

    # top performers strip
    y += table_h + 34
    d.text((W / 2, y), "TOP PERFORMERS", font=font(34), fill=GOLD, anchor="mm")
    y += 34
    slots = [("A", "raid", "RAIDER"), ("A", "tackle", "DEFENDER"),
             ("B", "raid", "RAIDER"), ("B", "tackle", "DEFENDER")]
    sw, sh, gap = 228, 250, 16
    x0 = (W - (4 * sw + 3 * gap)) / 2
    for i, (team, kind, title) in enumerate(slots):
        col = BLUE if team == "A" else RED
        x = x0 + i * (sw + gap)
        d.rounded_rectangle((x, y, x + sw, y + sh), radius=18, fill=PANEL, outline=col, width=3)
        d.rounded_rectangle((x + 14, y - 2, x + sw - 14, y + 32), radius=12, fill=col)
        d.text((x + sw / 2, y + 15), f"BEST {title}", font=font(18), fill=WHITE, anchor="mm")
        p = picks[(team, kind)]
        if not p:
            d.text((x + sw / 2, y + sh / 2 + 10), "No points", font=font(22), fill=MUTED, anchor="mm")
            continue
        av = circle_avatar(avatars.get(p["uid"]), p["name"], 104, col)
        img.paste(av, (int(x + sw / 2 - av.width / 2), int(y + 44)), av)
        nm, f = fit_text(d, p["name"], 22, sw - 24)
        d.text((x + sw / 2, y + 190), nm, font=f, fill=WHITE, anchor="mm")
        d.text((x + sw / 2, y + 224), f"{p['points']} PTS", font=font(24), fill=GOLD, anchor="mm")

    # footer: hosted by ribbon + reason
    fy = H - 110
    d.rectangle((0, fy, W, H), fill=ORANGE)
    d.rectangle((0, fy - 8, W, fy), fill=GOLD)
    d.text((W / 2, fy + 38), f"HOSTED BY {HOSTED_BY.upper()}", font=font(40), fill=INK, anchor="mm")
    foot, f = fit_text(d, reason, 22, W - 120)
    d.text((W / 2, fy + 82), foot, font=f, fill=(60, 30, 10), anchor="mm")
    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    return buf


async def send_final_card(g, context, reason):
    try:
        picks = {(t, k): top_player(g, t, k) for t in TEAMS for k in ("raid", "tackle")}
        avatars = {}
        for p in picks.values():
            if p and p["uid"] not in avatars:
                avatars[p["uid"]] = await fetch_avatar(context, p["uid"])
        buf = await asyncio.to_thread(render_card, g, picks, avatars, reason)
        caption = ["🏆 <b>TOP PLAYERS</b>"]
        for (team, kind), p in picks.items():
            role = "⚔️ Best raider" if kind == "raid" else "🛡️ Best defender"
            who = f"{esc(p['name'])} — {p['points']} pts" if p else "no points"
            caption.append(f"{team_icon(team)} {role}: {who}")
        caption.append(f"\n🎪 Hosted by {esc(HOSTED_BY)}")
        await context.bot.send_photo(chat_id=g["chat_id"], photo=buf, caption="\n".join(caption),
                                     parse_mode="HTML")
    except Exception:
        logger.exception("Unable to send the match-end card")
    await say(context, g["chat_id"], score_text(g))


async def check_all_out(g, context):
    if not g["started"] or g["finished"]:
        return False
    for team in TEAMS:
        if not active_players(g, team):
            await finish(g, context, f"{team_label(g, team)} has no players left. "
                                     f"{team_label(g, other(team))} wins by elimination.")
            return True
    return False


# ───────────────────────── career stats (/user_stats) ─────────────────────────

# Saved between matches. On Railway, attach a Volume (e.g. at /data) and set STATS_FILE=/data/stats.json,
# otherwise the file is wiped on every redeploy.
STATS_FILE = os.getenv("STATS_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "stats.json"))
BG_FILE = os.getenv("STATS_BG", os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "kabaddi_bg.jpg"))
CAREER_FIELDS = ("matches", "wins", "losses", "draws", "raid_points", "tackle_points", "raids",
                 "successful_raids", "times_out", "best_match", "captain", "mvp")


def load_career():
    try:
        with open(STATS_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logger.exception("Could not read %s, starting fresh", STATS_FILE)
        return {}


def save_career(data):
    try:
        os.makedirs(os.path.dirname(STATS_FILE) or ".", exist_ok=True)
        tmp = STATS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, STATS_FILE)
    except OSError:
        logger.exception("Could not save %s", STATS_FILE)


CAREER = load_career()


def bump(g, uid, key, n=1):
    """Per-match counters (raids made, successful raids, times caught) used for career stats."""
    if uid is None:
        return
    g.setdefault("match_counts", {}).setdefault(uid, {}).setdefault(key, 0)
    g["match_counts"][uid][key] += n


def record_match(g):
    """Add a finished match to every participant's career record (once per match)."""
    if g.get("recorded") or not g.get("started"):
        return
    g["recorded"] = True
    a, b = g["scores"]["A"], g["scores"]["B"]
    winner = "A" if a > b else "B" if b > a else None
    people = {}  # uid -> {"name", "team", "raid", "tackle"}
    for team in TEAMS:  # players who left: their points still count
        for key, st in stat_rows(g, team):
            uid = st.get("uid", key)
            if isinstance(uid, str):
                continue
            p = people.setdefault(uid, {"name": st.get("name", "?"), "team": team, "raid": 0, "tackle": 0})
            p["raid"] += st.get("raid", 0)
            p["tackle"] += st.get("tackle", 0)
    for team in TEAMS:  # final team decides win or loss
        for uid in g["teams"][team]:
            p = people.setdefault(uid, {"name": pname(g, uid), "team": team, "raid": 0, "tackle": 0})
            p["team"], p["name"] = team, pname(g, uid)
    if not people:
        return
    mvp = max(people, key=lambda u: people[u]["raid"] + people[u]["tackle"])
    if people[mvp]["raid"] + people[mvp]["tackle"] == 0:
        mvp = None
    for uid, p in people.items():
        c = CAREER.setdefault(str(uid), {f: 0 for f in CAREER_FIELDS})
        for f in CAREER_FIELDS:
            c.setdefault(f, 0)
        c["name"] = p["name"]
        c["matches"] += 1
        if winner is None:
            c["draws"] += 1
        elif p["team"] == winner:
            c["wins"] += 1
        else:
            c["losses"] += 1
        c["raid_points"] += p["raid"]
        c["tackle_points"] += p["tackle"]
        counts = g.get("match_counts", {}).get(uid, {})
        c["raids"] += counts.get("raids", 0)
        c["successful_raids"] += counts.get("successful_raids", 0)
        c["times_out"] += counts.get("times_out", 0)
        c["best_match"] = max(c["best_match"], p["raid"] + p["tackle"])
        if g["captains"].get(p["team"]) == uid:
            c["captain"] += 1
        if uid == mvp:
            c["mvp"] += 1
    save_career(CAREER)


def career_rank(uid):
    def pts(c):
        return c.get("raid_points", 0) + c.get("tackle_points", 0)
    ranked = sorted(CAREER.items(), key=lambda kv: (-pts(kv[1]), -kv[1].get("wins", 0)))
    for i, (k, _) in enumerate(ranked, 1):
        if k == str(uid):
            return i, len(ranked)
    return None, len(ranked)


def player_title(c):
    if not c.get("matches"):
        return "ROOKIE"
    raid, tackle = c.get("raid_points", 0), c.get("tackle_points", 0)
    if raid + tackle == 0:
        return "ROOKIE"
    if raid >= 2 * max(tackle, 1):
        return "RAID MACHINE"
    if tackle >= 2 * max(raid, 1):
        return "DEFENCE WALL"
    return "ALL-ROUNDER"


def pct(part, whole):
    return f"{round(100 * part / whole)}%" if whole else "–"


def smooth_avatar(raw, name, size, ring, ring_w=10):
    """High-quality round avatar with anti-aliased edges and a gradient ring."""
    S = 4  # supersample for smooth edges
    img = None
    if raw:
        try:
            img = ImageOps.fit(Image.open(io.BytesIO(raw)).convert("RGB"), (size, size), Image.LANCZOS)
        except Exception:
            img = None
    if img is None:
        img = Image.new("RGB", (size, size), (40, 30, 70))
        dd = ImageDraw.Draw(img)
        for yy in range(size):
            t = yy / size
            dd.line([(0, yy), (size, yy)], fill=(int(90 + 120 * t), int(40 + 30 * t), int(110 - 60 * t)))
        initials = "".join(w[0] for w in name.split()[:2]).upper() or "?"
        dd.text((size / 2, size / 2), initials, font=font(size // 3), fill=(255, 255, 255), anchor="mm")
    total = size + 2 * ring_w
    big = Image.new("L", (total * S, total * S), 0)
    ImageDraw.Draw(big).ellipse((0, 0, total * S - 1, total * S - 1), fill=255)
    ring_mask = big.resize((total, total), Image.LANCZOS)
    inner = Image.new("L", (size * S, size * S), 0)
    ImageDraw.Draw(inner).ellipse((0, 0, size * S - 1, size * S - 1), fill=255)
    inner = inner.resize((size, size), Image.LANCZOS)
    ring_img = Image.new("RGB", (total, total), ring[0])
    rd = ImageDraw.Draw(ring_img)
    for yy in range(total):
        t = yy / total
        rd.line([(0, yy), (total, yy)], fill=tuple(int(ring[0][i] * (1 - t) + ring[1][i] * t) for i in range(3)))
    out = Image.new("RGBA", (total, total), (0, 0, 0, 0))
    out.paste(ring_img, (0, 0), ring_mask)
    out.paste(img, (ring_w, ring_w), inner)
    return out


def draw_background(W, H):
    try:
        bg = ImageOps.fit(Image.open(BG_FILE).convert("RGB"), (W, H), Image.LANCZOS)
    except Exception:  # no image file: draw a kabaddi mat instead
        bg = Image.new("RGB", (W, H), (120, 40, 20))
        d = ImageDraw.Draw(bg)
        for y in range(H):
            t = y / H
            d.line([(0, y), (W, y)], fill=(int(170 - 120 * t), int(60 - 40 * t), int(30 + 20 * t)))
        for x in (W * 0.2, W * 0.5, W * 0.8):
            d.line([(x, 0), (x, H)], fill=(235, 220, 200), width=4)
        d.line([(0, H * 0.45), (W, H * 0.45)], fill=(235, 220, 200), width=6)
    # dark overlay: light at the top, darker where the stats sit
    shade = Image.new("L", (1, H))
    for y in range(H):
        t = y / H
        shade.putpixel((0, y), int(110 + 125 * min(1, max(0, (t - 0.25) / 0.45))))
    shade = shade.resize((W, H))
    return Image.composite(Image.new("RGB", (W, H), (10, 6, 20)), bg, shade)


def render_user_card(name, c, raw_avatar, rank):
    W, H = 1080, 1350
    GOLD, ORANGE, WHITE = (255, 198, 41), (255, 122, 26), (255, 255, 255)
    MUTED = (205, 195, 225)
    img = draw_background(W, H).convert("RGBA")
    over = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(over)

    # header
    d.rectangle((0, 0, W, 100), fill=(255, 122, 26, 235))
    d.rectangle((0, 100, W, 108), fill=GOLD + (255,))
    d.text((44, 52), "KABADDI ARENA", font=font(50), fill=(14, 10, 24), anchor="lm")
    d.text((W - 44, 52), "PLAYER PROFILE", font=font(26), fill=(14, 10, 24), anchor="rm")
    img = Image.alpha_composite(img, over)

    av = smooth_avatar(raw_avatar, name, 300, (GOLD, ORANGE), 12)
    img.alpha_composite(av, (int(W / 2 - av.width / 2), 150))
    over = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(over)
    nm, f = fit_text(d, name.upper(), 60, W - 120)
    d.text((W / 2 + 3, 538), nm, font=f, fill=(0, 0, 0, 180), anchor="mm")
    d.text((W / 2, 535), nm, font=f, fill=WHITE, anchor="mm")
    title = player_title(c)
    tw = d.textlength(title, font=font(28)) + 60
    d.rounded_rectangle((W / 2 - tw / 2, 585, W / 2 + tw / 2, 633), radius=24, fill=GOLD + (255,))
    d.text((W / 2, 609), title, font=font(28), fill=(14, 10, 24), anchor="mm")
    pos, total = rank
    if pos:
        d.text((W / 2, 664), f"ARENA RANK #{pos} OF {total}", font=font(24), fill=MUTED, anchor="mm")

    m = c.get("matches", 0)
    raid, tackle = c.get("raid_points", 0), c.get("tackle_points", 0)
    tiles = [
        ("MATCHES", m), ("WON", c.get("wins", 0)), ("WIN RATE", pct(c.get("wins", 0), m)),
        ("TOTAL POINTS", raid + tackle), ("RAID POINTS", raid), ("TACKLE POINTS", tackle),
        ("RAID SUCCESS", pct(c.get("successful_raids", 0), c.get("raids", 0))),
        ("BEST MATCH", f"{c.get('best_match', 0)} pts"), ("MVP", c.get("mvp", 0)),
    ]
    tw_, th_, gap = 300, 136, 20
    x0, y0 = (W - (3 * tw_ + 2 * gap)) / 2, 705
    for i, (label, value) in enumerate(tiles):
        x = x0 + (i % 3) * (tw_ + gap)
        y = y0 + (i // 3) * (th_ + gap)
        accent = GOLD if i in (0, 3) else ORANGE
        d.rounded_rectangle((x, y, x + tw_, y + th_), radius=22, fill=(22, 16, 40, 215),
                            outline=accent + (255,), width=3)
        d.text((x + tw_ / 2, y + 58), str(value), font=font(54), fill=WHITE, anchor="mm")
        d.text((x + tw_ / 2, y + 110), label, font=font(22), fill=accent, anchor="mm")
    extra = (f"Lost {c.get('losses', 0)}  ·  Drawn {c.get('draws', 0)}  ·  "
             f"Captain {c.get('captain', 0)}x  ·  Caught {c.get('times_out', 0)}x")
    ex, f = fit_text(d, extra, 26, W - 100)
    d.text((W / 2, y0 + 3 * (th_ + gap) + 18), ex, font=f, fill=MUTED, anchor="mm")

    d.rectangle((0, H - 92, W, H), fill=ORANGE + (255,))
    d.rectangle((0, H - 100, W, H - 92), fill=GOLD + (255,))
    d.text((W / 2, H - 46), f"HOSTED BY {HOSTED_BY.upper()}", font=font(40), fill=(14, 10, 24), anchor="mm")
    img = Image.alpha_composite(img, over).convert("RGB")
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    buf.seek(0)
    return buf


def user_stats_text(name, c, rank):
    m = c.get("matches", 0)
    raid, tackle = c.get("raid_points", 0), c.get("tackle_points", 0)
    pos, total = rank
    lines = [f"📇 <b>{esc(name)}</b> — {player_title(c)}"]
    if pos:
        lines.append(f"🏅 Arena rank #{pos} of {total}")
    lines += [
        f"\n🎮 Matches: <b>{m}</b>",
        f"✅ Won {c.get('wins', 0)} · ❌ Lost {c.get('losses', 0)} · 🤝 Drawn {c.get('draws', 0)}"
        f" · Win rate {pct(c.get('wins', 0), m)}",
        f"\n⭐ Total points: <b>{raid + tackle}</b>",
        f"⚔️ Raid points: {raid} · 🛡️ Tackle points: {tackle}",
        f"🏃 Raids: {c.get('raids', 0)} (success {pct(c.get('successful_raids', 0), c.get('raids', 0))})",
        f"🔥 Best match: {c.get('best_match', 0)} pts · 🏆 MVP: {c.get('mvp', 0)}",
        f"🧢 Captain: {c.get('captain', 0)} · 🚫 Caught: {c.get('times_out', 0)}",
        f"\n🎪 <i>Hosted by {esc(HOSTED_BY)}</i>",
    ]
    return "\n".join(lines)


async def user_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/user_stats — your career stats. Reply to someone's message to see theirs."""
    msg = update.message
    target = target_user(msg)
    user = target or update.effective_user
    if user.is_bot:
        return await msg.reply_text("Bots don't play kabaddi 🤖")
    c = CAREER.get(str(user.id)) or {f: 0 for f in CAREER_FIELDS}
    name = player_name(user)
    rank = career_rank(user.id) if str(user.id) in CAREER else (None, len(CAREER))
    text = user_stats_text(name, c, rank)
    if not c.get("matches"):
        text += "\n\nNo matches yet. Join a team with /join_a or /join_b!"
    try:
        await context.bot.send_chat_action(update.effective_chat.id, "upload_photo")
        raw = await fetch_avatar(context, user.id)
        buf = await asyncio.to_thread(render_user_card, name, c, raw, rank)
        await msg.reply_photo(photo=buf, caption=text, parse_mode="HTML")
    except Exception:
        logger.exception("Unable to send the player card")
        await msg.reply_text(text, parse_mode="HTML")


# ───────────────────────── basic commands ─────────────────────────

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if update.effective_chat.type != "private":
        return await update.message.reply_text("🏆 Welcome to Kabaddi Arena!\nUse /help to see the match commands.")
    PM_READY.add(user.id)
    for g in GAMES.values():
        r = g.get("raid")
        if not g["finished"] and r and r["raider_id"] == user.id:
            if r["raider_number"] is not None:
                return await update.message.reply_text(LOCKED_TEXT, reply_markup=back_keyboard(g))
            return await update.message.reply_text("🏃 You're the raider! Send a number from 1 to 6.")
    if context.args and context.args[0].startswith("raid"):
        return await update.message.reply_text("You're not the raider right now.")
    await update.message.reply_text("✅ You're all set! I'll message you here when you raid.")


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🏆 KABADDI ARENA\n\n"
        "SETUP\n"
        "/newgame [ROUNDS] [SECONDS] — new match\n"
        "/sethost — reply to someone to make them host\n"
        "/setrounds N — set rounds\n"
        "/join_a, /join_b — join a team\n"
        "/teamname A NAME — rename a team\n"
        "/setcaptain A POS — choose or change captain\n"
        "/toss — start the toss\n"
        "/startgame — start the match\n\n"
        "TEAMS (host or captain, any time)\n"
        "/addplayer A — reply to the person\n"
        "/removeplayer A POS\n"
        "/replaceplayer A POS — reply to the new person\n\n"
        "PLAY\n"
        "/raider POS — captain picks the raider\n"
        "Raider sends 1–6 to the bot in private. Defenders send 1–6 in the group.\n"
        "Caught = OUT. Each point revives a teammate. ALL OUT = +2 to the other team and everyone returns.\n\n"
        "/members · /score · /status · /pause · /resume · /endgame\n\n"
        "STATS\n"
        "/user_stats — your career card (reply to someone to see theirs)"
    )


# ───────────────────────── game creation & host ─────────────────────────

async def newgame(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_group(update):
        return await update.message.reply_text("Create the match in a group.")
    cid = update.effective_chat.id
    old = GAMES.get(cid)
    if old and not old["finished"]:
        return await update.message.reply_text("A match already exists here. The host or creator can use /endgame first.")
    rounds, seconds = 10, 60
    try:
        if len(context.args) > 0:
            rounds = int(context.args[0])
        if len(context.args) > 1:
            seconds = int(context.args[1])
    except ValueError:
        return await update.message.reply_text("Usage: /newgame ROUNDS [SECONDS]\nExample: /newgame 10 60")
    if not 1 <= rounds <= 100 or not 15 <= seconds <= 180:
        return await update.message.reply_text("Rounds: 1-100. Timer: 15-180 seconds.")
    u = update.effective_user
    g = GAMES[cid] = {
        "chat_id": cid, "chat_username": update.effective_chat.username, "last_message_id": None,
        "creator_id": u.id, "creator_name": player_name(u),
        "host_id": None, "host_name": "Not selected",
        "players": {}, "teams": {"A": [], "B": []},
        "team_names": {"A": "Team A", "B": "Team B"},
        "captains": {"A": None, "B": None}, "scores": {"A": 0, "B": 0},
        "out_order": {"A": [], "B": []},
        "stats": {},  # uid -> {"name", "team", "raid", "tackle"}
        "extras": {"A": 0, "B": 0},  # team points not earned by one player (ALL OUT bonus, opponent timeouts)
        "round": 1, "rounds_total": rounds, "raid_seconds": seconds,
        "attacking": None, "first_attacker": None, "raid": None, "timer_task": None,
        "started": False, "paused": False, "finished": False,
        "toss": {"started": False, "caller": None, "call": None, "coin": None, "winner": None, "decision": None},
    }
    await say(context, cid,
              "🏆 <b>NEW KABADDI MATCH</b>\n\n"
              f"🏁 {rounds} rounds · ⏱️ {seconds}s per turn\n\n"
              "1️⃣ Pick a host\n2️⃣ Join a team\n3️⃣ Host picks captains\n4️⃣ /toss, then /startgame\n\n"
              "▶️ Players: start the bot in private once.",
              setup_keyboard(context, g))


async def assign_host(context, g, target, changed_by=None):
    if g["finished"]:
        return "This match has finished."
    if target.is_bot:
        return "A bot can't be the host."
    p = g["players"].get(target.id)
    if p:
        return f"{p['name']} is a player. Remove them from their team first."
    if target.id == g["host_id"]:
        return f"{player_name(target)} is already the host."
    previous = g["host_name"] if g["host_id"] else None
    g["host_id"], g["host_name"] = target.id, player_name(target)
    if previous:
        head = f"🎙️ <b>New host:</b> {mention(target.id, g['host_name'])} (was {esc(previous)})"
    else:
        head = f"🎙️ <b>Host:</b> {mention(target.id, g['host_name'])}"
    await say(context, g["chat_id"], with_next(g, head))
    return None


async def sethost(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = await need_game(update)
    if not g:
        return
    actor = update.effective_user
    if g["host_id"]:
        if not can_manage(g, actor.id):
            return await update.message.reply_text("Only the match creator or the current host can change the host.")
    elif not is_creator(g, actor.id):
        return await update.message.reply_text(
            "Only the match creator can pick the host — or tap “Become host” on the match message.")
    target = target_user(update.message) or actor
    err = await assign_host(context, g, target, changed_by=actor)
    if err:
        await update.message.reply_text(err)


async def apply_rounds(context, g, actor, rounds):
    if not can_manage(g, actor.id):
        return "Only the host can set the rounds." if g["host_id"] else "Pick a host first — only the host or creator can set rounds."
    if g["finished"]:
        return "This match has finished."
    if not 1 <= rounds <= 100:
        return "Choose between 1 and 100 rounds."
    if g["started"] and rounds < g["round"]:
        return f"Round {g['round']} is already being played. Choose {g['round']} or more."
    if rounds == g["rounds_total"]:
        return f"The match is already set to {rounds} rounds."
    g["rounds_total"] = rounds
    await say(context, g["chat_id"],
              with_next(g, f"🏁 Match set to <b>{rounds}</b> rounds."))
    return None


async def setrounds(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = await need_game(update)
    if not g:
        return
    if len(context.args) != 1 or not context.args[0].isdigit():
        return await update.message.reply_text("Usage: /setrounds NUMBER (example /setrounds 12)")
    err = await apply_rounds(context, g, update.effective_user, int(context.args[0]))
    if err:
        await update.message.reply_text(err)


# ───────────────────────── players ─────────────────────────

async def register_player(context, g, user, team, added_by=None):
    if g["finished"]:
        return "This match has finished. Start a new one with /newgame."
    if user.is_bot:
        return "Bots can't play."
    if user.id == g["host_id"]:
        return "The host can't join as a player."
    existing = g["players"].get(user.id)
    if existing:
        return f"{existing['name']} is already in {team_label(g, existing['team'])}."
    if len(counted_players(g, team)) >= MAX_ACTIVE_PLAYERS:
        return f"{team_label(g, team)} is full ({MAX_ACTIVE_PLAYERS}). Remove or replace someone first."

    g["players"][user.id] = {"name": player_name(user), "team": team, "status": "active", "misses": 0}
    g["teams"][team].append(user.id)
    pos = len(g["teams"][team])
    verb = "added to" if added_by else "joined"
    text = (f"{team_icon(team)} {mention(user.id, player_name(user))} {verb} "
            f"<b>{esc(team_label(g, team))}</b> · #{pos}")
    if g["raid"]:
        text += "\n⏳ Plays from the next raid."
    markup = None
    if user.id not in PM_READY:
        text += "\n▶️ Start the bot in private so you can raid."
        markup = pm_keyboard(context)
    await say(context, g["chat_id"], with_next(g, text), markup)
    return None


async def join_team(update, context, team):
    g = await need_game(update)
    if not g:
        return
    err = await register_player(context, g, update.effective_user, team)
    if err:
        await update.message.reply_text(err)


async def join_a(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await join_team(update, context, "A")


async def join_b(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await join_team(update, context, "B")


async def join(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or context.args[0].upper() not in TEAMS:
        return await update.message.reply_text("Use /join_a or /join_b.")
    await join_team(update, context, context.args[0].upper())


def can_edit_team(g, uid, team):
    return can_manage(g, uid) or g["captains"].get(team) == uid


def parse_team_position(g, args):
    if len(args) != 2 or args[0].upper() not in TEAMS:
        return None, None, "usage"
    team = args[0].upper()
    try:
        pos = int(args[1])
    except ValueError:
        return None, None, "Position must be a number."
    if not 1 <= pos <= len(g["teams"][team]):
        return None, None, f"{team_label(g, team)} has no position {pos}. Check /members."
    return team, pos, None


def drop_from_raid(g, uid):
    r = g["raid"]
    if r and uid in r["defenders"]:
        r["defenders"].remove(uid)
        r["defender_numbers"].pop(uid, None)


async def addplayer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = await need_game(update)
    if not g:
        return
    team = context.args[0].upper() if context.args and context.args[0].upper() in TEAMS else None
    if not team:
        return await update.message.reply_text("Usage: reply to the person's message with /addplayer A (or /addplayer B).")
    actor = update.effective_user
    if not can_edit_team(g, actor.id, team):
        return await update.message.reply_text("Only the host or that team's captain can add players.")
    target = target_user(update.message)
    if not target:
        return await update.message.reply_text("Reply to the person's message with /addplayer A or /addplayer B.")
    err = await register_player(context, g, target, team, added_by=actor)
    if err:
        await update.message.reply_text(err)


def detach_player(g, uid):
    """Take a player off their team completely; later players move up one position."""
    p = g["players"].pop(uid)
    team = p["team"]
    g["teams"][team].remove(uid)
    if uid in g["out_order"][team]:
        g["out_order"][team].remove(uid)
    drop_from_raid(g, uid)
    archive_stats(g, uid)
    was_captain = g["captains"][team] == uid
    if was_captain:
        g["captains"][team] = None
    return p, was_captain


async def removeplayer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = await need_game(update)
    if not g:
        return
    team, pos, err = parse_team_position(g, context.args)
    if err:
        return await update.message.reply_text("Usage: /removeplayer A POSITION" if err == "usage" else err)
    actor = update.effective_user
    if not can_edit_team(g, actor.id, team):
        return await update.message.reply_text("Only the host or that team's captain can remove players.")
    if g["finished"]:
        return await update.message.reply_text("This match has finished.")
    uid = g["teams"][team][pos - 1]
    r = g["raid"]
    if r and r["raider_id"] == uid:
        return await update.message.reply_text(f"{pname(g, uid)} is raiding now. Remove them after this raid.")
    p, was_captain = detach_player(g, uid)
    text = f"➖ {esc(p['name'])} removed from <b>{esc(team_label(g, team))}</b>."
    if g["teams"][team]:
        text += "\n" + format_team(g, team)
    if was_captain:
        text += f"\n⚠️ Needs a new captain: /setcaptain {team} POS"
    await say(context, g["chat_id"], text)
    if g["started"]:
        extra = []
        apply_all_out(g, extra, bonus=False)
        if extra:
            await say(context, g["chat_id"], "\n".join(extra).strip())
    if await check_all_out(g, context):
        return
    if r:
        await maybe_resolve(g, context)


async def replaceplayer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = await need_game(update)
    if not g:
        return
    team, pos, err = parse_team_position(g, context.args)
    if err:
        return await update.message.reply_text(
            "Usage: reply to the incoming person's message with /replaceplayer A POSITION" if err == "usage" else err)
    actor = update.effective_user
    if not can_edit_team(g, actor.id, team):
        return await update.message.reply_text("Only the host or that team's captain can replace players.")
    if g["finished"]:
        return await update.message.reply_text("This match has finished.")
    incoming = target_user(update.message)
    if not incoming:
        return await update.message.reply_text("Reply to the incoming person's message with /replaceplayer A POSITION.")
    if incoming.is_bot or incoming.id == g["host_id"]:
        return await update.message.reply_text("The host or a bot can't be brought in as a player.")
    if incoming.id in g["players"]:
        p = g["players"][incoming.id]
        return await update.message.reply_text(
            f"{p['name']} is already in {team_label(g, p['team'])}. Remove them there first.")
    old_uid = g["teams"][team][pos - 1]
    old = g["players"][old_uid]
    r = g["raid"]
    if r and r["raider_id"] == old_uid:
        return await update.message.reply_text(f"{old['name']} is raiding right now. Replace them after this raid.")
    if old["status"] in OUT_STATUSES and len(counted_players(g, team)) >= MAX_ACTIVE_PLAYERS:
        return await update.message.reply_text(f"{team_label(g, team)} already has {MAX_ACTIVE_PLAYERS} players.")

    drop_from_raid(g, old_uid)
    if old_uid in g["out_order"][team]:
        g["out_order"][team].remove(old_uid)
    archive_stats(g, old_uid)
    del g["players"][old_uid]
    g["players"][incoming.id] = {"name": player_name(incoming), "team": team, "status": "active", "misses": 0}
    g["teams"][team][pos - 1] = incoming.id
    note = ""
    if g["captains"][team] == old_uid:
        g["captains"][team] = incoming.id
        note = " · now Captain"
    markup = None
    if incoming.id not in PM_READY:
        note += "\n▶️ Start the bot in private so you can raid."
        markup = pm_keyboard(context)
    await say(context, g["chat_id"],
              f"🔄 {team_icon(team)} #{pos}: {esc(old['name'])} ➡️ "
              f"{mention(incoming.id, player_name(incoming))}{note}", markup)
    if r:
        await maybe_resolve(g, context)


async def teamname(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = await need_game(update)
    if not g:
        return
    if not can_manage(g, update.effective_user.id):
        return await update.message.reply_text("Only the host can rename teams.")
    if len(context.args) < 2 or context.args[0].upper() not in TEAMS:
        return await update.message.reply_text("Usage: /teamname A Display Name")
    team = context.args[0].upper()
    g["team_names"][team] = " ".join(context.args[1:])[:40]
    await say(context, g["chat_id"], with_next(g, f"{team_icon(team)} Team {team} is now called <b>{esc(team_label(g, team))}</b>."))


async def setcaptain(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Choose or change a captain: /setcaptain A POSITION, or reply to the player with /setcaptain."""
    g = await need_game(update)
    if not g:
        return
    if not can_manage(g, update.effective_user.id):
        return await update.message.reply_text("Only the host can choose or change captains.")
    if g["finished"]:
        return await update.message.reply_text("This match has finished.")
    if context.args:
        team, pos, err = parse_team_position(g, context.args)
        if err:
            return await update.message.reply_text(
                "Usage: /setcaptain A POSITION (or reply to the player's message with /setcaptain)" if err == "usage" else err)
        uid = g["teams"][team][pos - 1]
    else:
        target = target_user(update.message)
        if not target or target.id not in g["players"]:
            return await update.message.reply_text(
                "Usage: /setcaptain A POSITION, or reply to a player's message with /setcaptain.")
        uid = target.id
        team = g["players"][uid]["team"]
    old = g["captains"][team]
    if old == uid:
        return await update.message.reply_text(f"{pname(g, uid)} is already captain of {team_label(g, team)}.")
    g["captains"][team] = uid
    text = f"🎖️ {esc(team_label(g, team))} captain: {mention(uid, pname(g, uid))}"
    if old and old in g["players"]:
        text += f" (was {esc(pname(g, old))})"
    await say(context, g["chat_id"], with_next(g, text))


# ───────────────────────── toss ─────────────────────────

async def toss(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = await need_game(update)
    if not g:
        return
    if not g["host_id"]:
        return await update.message.reply_text("Pick a host first (/sethost or the “Become host” button).")
    if not is_host(g, update.effective_user.id):
        return await update.message.reply_text("Only the host can start the toss.")
    if g["started"] or g["finished"]:
        return await update.message.reply_text("The match has already started.")
    for team in TEAMS:
        if not active_players(g, team):
            return await update.message.reply_text(f"{team_label(g, team)} needs at least one player.")
        if not g["captains"][team]:
            return await update.message.reply_text(f"Appoint the {team_label(g, team)} captain first: /setcaptain {team} POSITION")
    if g["toss"]["started"] and not g["toss"]["decision"] and g["toss"]["coin"]:
        return await update.message.reply_text(
            f"The toss is done — {team_label(g, g['toss']['winner'])} captain must choose Raid first or Defend first.")
    caller = random.choice(TEAMS)
    g["toss"] = {"started": True, "caller": caller, "call": None, "coin": None, "winner": None, "decision": None}
    g["attacking"] = None
    await say_gif(context, g["chat_id"], "TOSS",
              "🪙 <b>TOSS TIME!</b>\n\n"
              f"{captain_mention(g, caller)} ({esc(team_label(g, caller))}), call it: Heads or Tails?",
              toss_keyboard())


async def toss_call(context, g, user, call):
    t = g["toss"]
    if g["started"] or g["finished"]:
        return "The match has already started."
    if not t["started"]:
        return "The host hasn't started the toss yet."
    if t["coin"]:
        return "The toss is already done."
    team = t.get("caller")
    if team is None or user.id != g["captains"].get(team):
        if team and g["captains"].get(team):
            return f"Only the {team_label(g, team)} captain ({pname(g, g['captains'][team])}) calls this toss."
        return "Only the calling captain can pick Heads or Tails."
    coin = random.choice(["Heads", "Tails"])
    winner = team if call == coin else other(team)
    t.update(call=call, coin=coin, winner=winner)
    await say(context, g["chat_id"],
              f"🪙 Called <b>{call}</b> · landed <b>{coin}</b>\n\n"
              f"🏆 <b>{esc(team_label(g, winner))}</b> wins the toss!\n"
              f"{captain_mention(g, winner)}, raid or defend first?",
              first_keyboard())
    return None


async def choose_first(context, g, user, choice):
    t = g["toss"]
    if g["started"] or g["finished"]:
        return "The match has already started."
    winner = t["winner"]
    if not winner:
        return "The toss result isn't ready yet."
    if t["decision"]:
        return "The toss winner has already chosen."
    if user.id != g["captains"][winner]:
        return f"Only the {team_label(g, winner)} captain can choose."
    t["decision"] = choice
    g["attacking"] = winner if choice == "raid" else other(winner)
    g["first_attacker"] = g["attacking"]
    await say(context, g["chat_id"],
              f"✅ {esc(team_label(g, winner))} will <b>{choice}</b> first.\n\n"
              "👉 Host: /startgame")
    return None


async def toss_cmd(update, context, call):
    g = await need_game(update)
    if not g:
        return
    err = await toss_call(context, g, update.effective_user, call)
    if err:
        await update.message.reply_text(err)


async def heads(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await toss_cmd(update, context, "Heads")


async def tails(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await toss_cmd(update, context, "Tails")


async def first_cmd(update, context, choice):
    g = await need_game(update)
    if not g:
        return
    err = await choose_first(context, g, update.effective_user, choice)
    if err:
        await update.message.reply_text(err)


async def raidfirst(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await first_cmd(update, context, "raid")


async def defendfirst(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await first_cmd(update, context, "defend")


# ───────────────────────── match flow ─────────────────────────

async def startgame(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = await need_game(update)
    if not g:
        return
    if not g["host_id"]:
        return await update.message.reply_text("Pick a host first (/sethost or the “Become host” button).")
    if not is_host(g, update.effective_user.id):
        return await update.message.reply_text("Only the host can start the match.")
    if g["started"] or g["finished"]:
        return await update.message.reply_text("The match has already started or finished.")
    if not g["toss"]["decision"]:
        return await update.message.reply_text("Finish the toss first: /toss")
    for team in TEAMS:
        if not active_players(g, team):
            return await update.message.reply_text(f"{team_label(g, team)} needs at least one player.")
        if not g["captains"][team]:
            return await update.message.reply_text(f"{team_label(g, team)} needs a captain: /setcaptain {team} POSITION")
    g["started"] = True
    await say_gif(context, g["chat_id"], "MATCH_START",
              "🔥 <b>MATCH STARTED!</b>\n\n" + announcement(g) +
              f"\n\n👉 {captain_mention(g, g['attacking'])}: /raider POS",
              pm_keyboard(context))


async def raid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🏃 The attacking captain picks a raider with:\n/raider POSITION\n\nExample: /raider 5")


async def select_raider(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = await need_game(update)
    if not g:
        return
    if not g["started"] or g["finished"]:
        return await update.message.reply_text("There is no live match.")
    if g["paused"]:
        return await update.message.reply_text("The match is paused. Host: /resume")
    if g["raid"]:
        return await update.message.reply_text("A raid is already in progress.")
    team = captain_team(g, update.effective_user.id)
    if team is None:
        return await update.message.reply_text("Only a team captain can pick a raider.")
    if team != g["attacking"]:
        return await update.message.reply_text(f"It's {team_label(g, g['attacking'])}'s turn to raid.")
    if len(context.args) != 1:
        return await update.message.reply_text("Usage: /raider POSITION (example /raider 5)")
    try:
        pos = int(context.args[0])
    except ValueError:
        return await update.message.reply_text("Position must be a number.")
    if not 1 <= pos <= len(g["teams"][team]):
        return await update.message.reply_text(f"{team_label(g, team)} has no position {pos}. Check /members.")
    raider = g["teams"][team][pos - 1]
    if g["players"][raider]["status"] != "active":
        return await update.message.reply_text(f"{pname(g, raider)} is out and can't raid.")
    defending = other(team)
    defenders = active_players(g, defending)
    if not defenders:
        return await update.message.reply_text("There are no active defenders.")
    if update.effective_chat.username:
        g["chat_username"] = update.effective_chat.username
    g["raid"] = {
        "raider_id": raider, "raiding_team": team, "defending_team": defending,
        "raider_number": None, "raider_locked": False,
        "defender_numbers": {}, "defenders": defenders[:], "message_id": None,
    }
    msg = await say_gif(context, g["chat_id"], "RAID_START",
                    "🏃 <b>RAID STARTED!</b>\n\n"
                    f"Raider: {mention(raider, pname(g, raider))} ({esc(team_label(g, team))})\n"
                    f"⏱️ {g['raid_seconds']}s to send a number in private.",
                    raid_keyboard(context, g))
    if msg:
        g["raid"]["message_id"] = msg.message_id
    # Also nudge the raider privately if they've opened the bot before (ignored otherwise).
    try:
        await context.bot.send_message(
            raider,
            f"🏃 You're the raider! Send a number from 1 to 6 ({g['raid_seconds']}s).",
        )
        PM_READY.add(raider)
    except TelegramError:
        pass
    g["timer_task"] = context.application.create_task(raid_timer(context, g["chat_id"], raider))


def same_phase(g, raider_id, locked):
    return (g and not g["finished"] and not g["paused"] and g["raid"]
            and g["raid"]["raider_id"] == raider_id and g["raid"]["raider_locked"] == locked)


async def delete_warning(context, g):
    """Remove the previous countdown message so the chat stays clean."""
    mid = g.pop("warning_msg", None)
    if mid:
        try:
            await context.bot.delete_message(g["chat_id"], mid)
        except TelegramError:
            pass


async def send_warning(context, g, left):
    r = g["raid"]
    raider = r["raider_id"]
    if not r["raider_locked"]:
        waiting = [raider]
        where, markup = "in private", raid_keyboard(context, g)
        try:
            await context.bot.send_message(raider, f"⏰ {left}s left! Send your number (1–6).")
        except TelegramError:
            pass
    else:
        waiting = [uid for uid in r["defenders"] if uid not in r["defender_numbers"]]
        where, markup = "here", None
    if not waiting:
        return
    names = ", ".join(mention(uid, pname(g, uid)) for uid in waiting)
    await delete_warning(context, g)
    msg = await say_gif(context, g["chat_id"], "WARNING",
                        f"⏰ <b>{left}s LEFT!</b>\n{names} — send your number {where}.", markup)
    if msg:
        g["warning_msg"] = msg.message_id


async def raid_timer(context, chat_id, raider_id):
    """One countdown per phase (raider, then defenders), on a fixed deadline so warnings don't drift."""
    try:
        g = GAMES.get(chat_id)
        if not g or not g["raid"]:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + g["raid_seconds"]
        locked = g["raid"]["raider_locked"]
        for left in (p for p in WARNING_POINTS if p < g["raid_seconds"]):
            await asyncio.sleep(max(0, deadline - left - loop.time()))
            g = GAMES.get(chat_id)
            if not same_phase(g, raider_id, locked):
                return
            await send_warning(context, g, left)
        await asyncio.sleep(max(0, deadline - loop.time()))
        g = GAMES.get(chat_id)
        if same_phase(g, raider_id, locked):
            await resolve_raid(g, context, timed_out=True)
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.exception("Raid timer error")


async def lock_raider_number(context, g, uid, number):
    r = g["raid"]
    if g["paused"]:
        return "The match is paused."
    if r["raider_number"] is not None:
        return "Your number is already locked."
    r["raider_number"] = number
    r["raider_locked"] = True
    cancel_timer(g)
    await delete_warning(context, g)
    defenders = ", ".join(mention(d, pname(g, d)) for d in r["defenders"])
    msg = await say(context, g["chat_id"],
              f"🔒 {esc(pname(g, uid))} locked a number!\n"
              f"🛡️ {defenders} — send 1–6 here ({g['raid_seconds']}s).")
    if msg:
        r["message_id"] = msg.message_id  # "Back to Match Group" opens this message
    g["timer_task"] = context.application.create_task(raid_timer(context, g["chat_id"], uid))
    await maybe_resolve(g, context)
    return None


async def submit_defender(context, g, user, number):
    r = g["raid"]
    if not r or g["finished"]:
        return "There is no raid in progress."
    if g["paused"]:
        return "The match is paused."
    uid = user.id
    if uid not in r["defenders"] or g["players"][uid]["status"] != "active":
        return "Only this raid's defenders can pick a number."
    if not r["raider_locked"]:
        return "Wait until the raider locks a number."
    if uid in r["defender_numbers"]:
        return "You've already picked a number."
    r["defender_numbers"][uid] = number
    await say(context, g["chat_id"],
              f"✅ {esc(pname(g, uid))} ({len(r['defender_numbers'])}/{len(r['defenders'])})")
    await maybe_resolve(g, context)
    return None


async def number_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    raw = (update.message.text or "").strip()
    if not re.fullmatch(r"[1-6]", raw):
        return
    number, uid = int(raw), update.effective_user.id

    if update.effective_chat.type == "private":
        PM_READY.add(uid)
        for g in list(GAMES.values()):
            r = g.get("raid")
            if not g["finished"] and r and r["raider_id"] == uid:
                back = back_keyboard(g)  # capture before the raid can resolve
                err = await lock_raider_number(context, g, uid, number)
                if err:
                    return await update.message.reply_text(err, reply_markup=back_keyboard(g) or back)
                return await update.message.reply_text(LOCKED_TEXT, reply_markup=back_keyboard(g) or back)
        return await update.message.reply_text("You're not the raider right now.")

    if not is_group(update):
        return
    g = get_game(update)
    if not g or not g["raid"] or uid not in g["raid"]["defenders"]:
        return
    err = await submit_defender(context, g, update.effective_user, number)
    if err:
        await update.message.reply_text(err)


async def maybe_resolve(g, context):
    r = g.get("raid")
    if r and not g["finished"] and r["raider_number"] is not None and len(r["defender_numbers"]) >= len(r["defenders"]):
        await resolve_raid(g, context)


def add_strike(g, uid, lines, who=""):
    p = g["players"][uid]
    p["misses"] = p.get("misses", 0) + 1
    if p["misses"] >= 2:
        p["status"] = "timeout_out"
        lines.append(f"🚪 {who}{esc(p['name'])}: 2nd miss — OUT")
    else:
        lines.append(f"⚠️ {who}{esc(p['name'])}: missed (1 strike)")


def put_out(g, uid):
    bump(g, uid, "times_out")
    g["players"][uid]["status"] = "out"
    team = g["players"][uid]["team"]
    if uid not in g["out_order"][team]:
        g["out_order"][team].append(uid)


def revive_players(g, team, count):
    """Kabaddi revival: each point revives one out player, first out, first back."""
    revived = []
    queue = g["out_order"][team]
    while count > 0 and queue:
        uid = queue.pop(0)
        p = g["players"].get(uid)
        if p and p["status"] == "out" and p["team"] == team:
            if len(counted_players(g, team)) >= MAX_ACTIVE_PLAYERS:
                queue.insert(0, uid)
                break
            p["status"] = "active"
            revived.append(uid)
            count -= 1
    return revived


def credit(g, uid, kind, points):
    p = g["players"][uid]
    st = g["stats"].setdefault(uid, {"name": p["name"], "uid": uid, "team": p["team"], "raid": 0, "tackle": 0})
    st["name"] = p["name"]
    st[kind] += points


def score(g, team, points, lines, reason, player=None, kind=None):
    g["scores"][team] += points
    if player is not None:
        credit(g, player, kind, points)
    else:
        g["extras"][team] += points
    lines.append(f"🏆 {esc(team_label(g, team))} +{points}")
    revived = revive_players(g, team, points)
    if revived:
        lines.append("♻️ Revived: " + ", ".join(esc(pname(g, uid)) for uid in revived))


def apply_all_out(g, lines, bonus=True):
    """ALL OUT: opponents get +2 and the whole team comes back while rounds remain."""
    for team in TEAMS:
        if active_players(g, team):
            continue
        back = [uid for uid in g["teams"][team] if g["players"][uid]["status"] in ("out", "timeout_out")]
        if not back:
            continue  # nobody left at all; handled by check_all_out
        lines.append(f"\n💥 <b>ALL OUT!</b> {esc(team_label(g, team))}")
        if bonus:
            g["scores"][other(team)] += ALL_OUT_BONUS
            g["extras"][other(team)] += ALL_OUT_BONUS
            lines.append(f"🎁 {esc(team_label(g, other(team)))} +{ALL_OUT_BONUS} bonus")
        for uid in back:
            g["players"][uid]["status"] = "active"
            g["players"][uid]["misses"] = 0
        g["out_order"][team] = []
        lines.append("♻️ Whole team is back")


async def resolve_raid(g, context, timed_out=False):
    r = g.get("raid")
    if not r:
        return
    cancel_timer(g)
    await delete_warning(context, g)
    raider, attack, defend = r["raider_id"], r["raiding_team"], r["defending_team"]
    secret = r["raider_number"]
    lines = []
    bump(g, raider, "raids")
    gifs = None

    if secret is None:
        lines.append(f"⏰ <b>TIME UP!</b> {esc(pname(g, raider))} didn't send a number.")
        add_strike(g, raider, lines, "Raider ")
        score(g, defend, 1, lines, "raider missed the deadline")
    else:
        lines.append(f"🔢 Raider's number: <b>{secret}</b>")
        matches = [uid for uid, n in r["defender_numbers"].items() if n == secret]
        missing = [uid for uid in r["defenders"] if uid not in r["defender_numbers"]]
        if timed_out and missing:
            for uid in missing:
                add_strike(g, uid, lines)
        if matches:
            gifs = DEFENDER_OUT_GIFS
            lines.insert(0, random.choice(DEFENDER_OUT_CAPTIONS).format(
                raider=esc(pname(g, raider)),
                defenders=", ".join(esc(pname(g, u)) for u in matches)) + "\n")
            bump(g, raider, "successful_raids")
            for uid in matches:
                put_out(g, uid)
            lines.extend(f"❌ <s>{esc(pname(g, uid))}</s> OUT" for uid in matches)
            score(g, attack, len(matches), lines, "raid", player=raider, kind="raid")
        else:
            gifs = RAIDER_OUT_GIFS
            lines.insert(0, random.choice(RAIDER_OUT_CAPTIONS).format(raider=esc(pname(g, raider))) + "\n")
            put_out(g, raider)
            lines.append(f"❌ <s>{esc(pname(g, raider))}</s> OUT")
            picks = list(r["defender_numbers"].items())  # in submission order
            tackler = min(picks, key=lambda kv: abs(kv[1] - secret))[0] if picks else None
            if tackler is not None:
                lines.append(f"💪 Tackle: {esc(pname(g, tackler))}")
            score(g, defend, 1, lines, "tackle", player=tackler, kind="tackle")

    n_before = len(lines)
    apply_all_out(g, lines)
    if any("ALL OUT!" in l for l in lines[n_before:]):
        gifs = GIFS["ALL_OUT"] or gifs  # ALL OUT is the bigger moment
    elif secret is None:
        gifs = GIFS["TIMEOUT"]

    g["raid"] = None
    await say_gif(context, g["chat_id"], gifs,
              "\n".join(lines) +
              f"\n\n🔵 {esc(team_label(g, 'A'))} {g['scores']['A']} – {g['scores']['B']} "
              f"{esc(team_label(g, 'B'))} 🔴")

    if await check_all_out(g, context):
        return
    # A round ends once both teams have raided (whichever team raided first).
    g["attacking"] = other(attack)
    if attack != g["first_attacker"]:
        g["round"] += 1
    if g["round"] > g["rounds_total"]:
        return await finish(g, context)
    if g["paused"]:
        return
    await say(context, g["chat_id"], with_next(g,
              f"➡️ Round {g['round']}/{g['rounds_total']} · {esc(team_label(g, g['attacking']))} to raid"))


async def members(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = await need_game(update)
    if not g:
        return
    text = ("🏆 <b>KABADDI ARENA — MEMBERS</b>\n"
            f"🎙️ Host: {esc(g['host_name'])}\n\n"
            f"{format_team(g, 'A')}\n\n{format_team(g, 'B')}\n"
            f"{out_sections(g)}")
    if g["started"]:
        text += (f"\n\n🔵 {esc(team_label(g, 'A'))}: {g['scores']['A']} | "
                 f"🔴 {esc(team_label(g, 'B'))}: {g['scores']['B']}")
    await say(context, g["chat_id"], text)


def score_text(g):
    state = "FINISHED" if g["finished"] else "PAUSED" if g["paused"] else "LIVE" if g["started"] else "SETUP"
    out = [f"📊 <b>KABADDI ARENA — SCORES</b>",
           f"Status: {state} | Round {min(g['round'], g['rounds_total'])}/{g['rounds_total']}"]
    for team in TEAMS:
        out.append(f"\n{team_icon(team)} <b>{esc(team_label(g, team))}</b> — <b>{g['scores'][team]}</b> points")
        rows = stat_rows(g, team)
        if not rows:
            out.append("   No players yet.")
        for i, (uid, st) in enumerate(rows, 1):
            current = uid in g["teams"][team]
            p = g["players"].get(uid) if current else None
            name = esc(p["name"] if p else st.get("name", "?"))
            cap = " (Captain)" if current and g["captains"][team] == uid else ""
            if not p:
                name, cap = f"{name} (left)", ""
            elif p["status"] in OUT_STATUSES:
                name = f"<s>{name}</s>"
            total = st["raid"] + st["tackle"]
            out.append(f"   {i}. {name}{cap} — <b>{total}</b> (raid {st['raid']}, tackle {st['tackle']})")
        if g["extras"][team]:
            out.append(f"   ➕ Bonus / opponent timeouts: <b>{g['extras'][team]}</b>")
        out.append(f"   <b>Total: {g['scores'][team]}</b>")
    a, b = g["scores"]["A"], g["scores"]["B"]
    lead = (f"{esc(team_label(g, 'A'))} leads by {a - b}" if a > b
            else f"{esc(team_label(g, 'B'))} leads by {b - a}" if b > a else "Scores level")
    out.append(f"\n🏆 {lead}")
    out.append(f"\n🎪 <i>Hosted by {esc(HOSTED_BY)}</i>")
    return "\n".join(out)


async def score_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = await need_game(update)
    if g:
        await say(context, g["chat_id"], score_text(g))


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = await need_game(update)
    if g:
        await say(context, g["chat_id"], scoreboard(g))


async def pause(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = await need_game(update)
    if not g:
        return
    if not is_host(g, update.effective_user.id):
        return await update.message.reply_text("Only the host can pause.")
    if not g["started"] or g["finished"]:
        return await update.message.reply_text("No live match to pause.")
    if g["paused"]:
        return await update.message.reply_text("Already paused.")
    g["paused"] = True
    if g["raid"]:
        await resolve_raid(g, context, timed_out=True)
        if g["finished"]:
            return
    await update.message.reply_text("⏸️ Match paused. Host: /resume")


async def resume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = await need_game(update)
    if not g:
        return
    if not is_host(g, update.effective_user.id):
        return await update.message.reply_text("Only the host can resume.")
    if not g["paused"]:
        return await update.message.reply_text("The match is not paused.")
    g["paused"] = False
    await say(context, g["chat_id"],
              f"▶️ Match resumed. {captain_mention(g, g['attacking'])}, pick your raider with /raider POSITION.")


async def endgame(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = await need_game(update)
    if not g:
        return
    if not can_manage(g, update.effective_user.id):
        return await update.message.reply_text("Only the host or match creator can end the match.")
    if g["finished"]:
        return await update.message.reply_text("Match already finished.")
    g["finished"] = True
    g["raid"] = None
    cancel_timer(g)
    await delete_warning(context, g)
    await say(context, g["chat_id"],
              f"🛑 <b>MATCH ENDED BY {esc(player_name(update.effective_user)).upper()}</b>\n\n"
              f"🔵 {esc(team_label(g, 'A'))}: {g['scores']['A']}\n"
              f"🔴 {esc(team_label(g, 'B'))}: {g['scores']['B']}")
    record_match(g)
    await send_final_card(g, context, f"Match ended by {player_name(update.effective_user)}")


# ───────────────────────── buttons ─────────────────────────

async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    data = q.data or ""
    user = q.from_user

    g = GAMES.get(q.message.chat.id) if q.message else None
    if not g or g["finished"]:
        return await q.answer("This match is no longer active.", show_alert=True)

    ok, remove_keyboard = "Done!", False
    if data == "host":
        if g["host_id"]:
            err = "A host is already selected. The creator or host can change it with /sethost."
        else:
            err = await assign_host(context, g, user)
            if not err:
                try:
                    await q.edit_message_reply_markup(setup_keyboard(context, g))
                except TelegramError:
                    pass
            ok = "You're the host!"
    elif data.startswith("join:") and data[5:] in TEAMS:
        err = await register_player(context, g, user, data[5:])
        ok = "You're in!"
    elif data.startswith("rounds:"):
        err = await apply_rounds(context, g, user, int(data[7:]))
        ok = "Rounds updated."
    elif data.startswith("toss:"):
        err = await toss_call(context, g, user, data[5:])
        remove_keyboard = err is None
        ok = "Coin flipped!"
    elif data.startswith("first:"):
        err = await choose_first(context, g, user, data[6:])
        remove_keyboard = err is None
        ok = "Choice recorded."
    else:
        err = None
    if err:
        return await q.answer(err[:190], show_alert=True)
    await q.answer(ok)
    if remove_keyboard:
        try:
            await q.edit_message_reply_markup(None)
        except TelegramError:
            pass


async def gif_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    anim = update.message.animation
    if not anim:
        return
    await update.message.reply_text(
        "🎞️ GIF ID (paste it into .env):\n\n"
        f"<code>{esc(anim.file_id)}</code>\n\n"
        "Example:\nDEFENDER_OUT_GIF=that_id\nRAIDER_OUT_GIF=another_id\n\n"
        "Other moments: TOSS_GIF, MATCH_START_GIF, RAID_START_GIF, ALL_OUT_GIF, "
        "WARNING_GIF, TIMEOUT_GIF, WIN_GIF, DRAW_GIF.\n"
        "Several GIFs? Separate them with commas — one is picked at random. "
        "Leave a setting out to keep the built-in Pro Kabaddi GIFs, or set it to off.",
        parse_mode="HTML")


async def on_error(update, context):
    logger.error("Unhandled error", exc_info=context.error)


def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN missing. Check .env beside main.py.")
    app = Application.builder().token(BOT_TOKEN).build()
    handlers = [
        ("start", start), ("help", help_cmd), ("newgame", newgame),
        ("join", join), ("join_a", join_a), ("join_b", join_b),
        ("addplayer", addplayer), ("removeplayer", removeplayer),
        ("replaceplayer", replaceplayer), ("sethost", sethost), ("changehost", sethost),
        ("setrounds", setrounds), ("members", members), ("roster", members), ("list", members),
        ("changecaptain", setcaptain), ("teamname", teamname), ("setcaptain", setcaptain),
        ("toss", toss), ("heads", heads), ("tails", tails),
        ("raidfirst", raidfirst), ("defendfirst", defendfirst),
        ("startgame", startgame), ("raider", select_raider), ("raid", raid),
        ("status", status), ("score", score_cmd), ("scores", score_cmd), ("pause", pause), ("resume", resume), ("endgame", endgame),
        ("user_stats", user_stats), ("userstats", user_stats), ("mystats", user_stats),
    ]
    for command, callback in handlers:
        app.add_handler(CommandHandler(command, callback))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.ANIMATION, gif_id))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, number_input))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.TEXT & ~filters.COMMAND, number_input))
    app.add_error_handler(on_error)
    print("🏆 Kabaddi Arena Bot is running...")
    app.run_polling()


if __name__ == "__main__":
    main()

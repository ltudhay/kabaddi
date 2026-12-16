import asyncio
import html
import io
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
WARNING_POINTS = (30, 10, 5)  # seconds remaining when a warning is sent
OUT_STATUSES = ("out", "timeout_out", "removed")
STATUS_LABELS = {"out": "OUT", "timeout_out": "OUT (TIMEOUT)", "removed": "REMOVED"}
ALL_OUT_BONUS = 2


def giphy(*ids):
    return [f"https://media.giphy.com/media/{i}/giphy.mp4" for i in ids]


# Built-in GIFs for every match moment (kabaddi clips from GIPHY). One is picked at random.
DEFAULT_GIFS = {
    "TOSS": giphy("C4omPTb1RZBuMtKx4N", "OFJDgq8pOySjuJjDjF", "hbjtf7eZUJlb14g8sK"),
    "MATCH_START": giphy("srcR7Xeb9Jp2xTlMn3", "PH4U1SUjviBqDTxWqC", "5RmFCholblh0JJP9KZ", "Bx5EvwIG8W07Sreb9z"),
    "RAID_START": giphy("jmpBIaGL65eGUji3jM", "QWSlcrB7S79VQtbPSG", "xUNemNYiRZt515BxzW"),
    "DEFENDER_OUT": giphy("mD9mCX1OvpMHpc74ly", "hpAJwawfRgqI4YGLEe", "iCX1bmvpWKz3CUyeiz",
                          "oeXdrzCbp1YQfZvgJM", "WLjAjz0C7vGu9IAEAP"),
    "RAIDER_OUT": giphy("AuV74M9KTrqvl5LjIg", "ciwzao9W7gvgnWTOPJ", "Xbb31pEn2hmKIrz9Lb",
                        "3o7aCVQEF3gVPeE1Py", "LkrrcqLMJwEtTHE5v7"),
    "ALL_OUT": giphy("W2W9vMnVvRq3rZhzkc", "kGhhPQtBZtFRssfd5O"),
    "TIMEOUT": giphy("L8btfDSVJIyDjiaDh3", "gLjD6hjRaLcFslzpvR", "G4pFuFdDewNyZlUYJV"),
    "WIN": giphy("ErrJMt19JuzMF9AOaR", "TGKktYHemtCebUXiik", "sbHJjKuCFZFdLR2vW7"),
    "DRAW": giphy("ha3vgsZJXTwOX7XpyU", "Sx4DXj5uwrjVpRBQal"),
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
    "🔥💥 <b>DO OR DIE MASTERCLASS!</b> {raider} strikes and {defenders} is OUT! 🏃‍♂️⚡",
    "⚡🎯 <b>TOUCH POINT!</b> {raider} got {defenders} and made it back home! 🏠✅",
    "🐯🔥 <b>WHAT A RAID!</b> {defenders} couldn't escape {raider}! 💨❌",
    "💪🚀 <b>RAIDER ON FIRE!</b> {defenders} sent to the bench by {raider}! 🪑😵",
    "👑⚔️ <b>LIGHTNING RAID!</b> {raider} tags {defenders} — OUT! ⚡🎉",
]
RAIDER_OUT_CAPTIONS = [
    "🛡️💥 <b>SUPER TACKLE!</b> {raider} is trapped — RAIDER OUT! 🔒😤",
    "🧱🚫 <b>WALL OF DEFENCE!</b> {raider} couldn't break through! ❌🛡️",
    "🤼‍♂️🔥 <b>CAUGHT!</b> The defenders pin down {raider}! 💪✅",
    "🕸️😵 <b>NO ESCAPE!</b> {raider} walked right into the trap! 🛡️🎯",
    "🦁⚔️ <b>DEFENCE WINS!</b> {raider} is OUT — what a hold! 🔒👏",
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


LOCKED_TEXT = "🔒 Number locked!\nThe defenders can now submit their numbers in the match group."


def next_step(g):
    """What should happen next, shown under setup and match messages."""
    if g["finished"]:
        return None
    if not g["host_id"]:
        return "Pick a host — tap <b>Become host</b>, or the creator replies to someone with /sethost."
    for team in TEAMS:
        if not active_players(g, team) and not g["started"]:
            return f"{esc(team_label(g, team))} needs players — /join_{team.lower()}."
    for team in TEAMS:
        if not g["captains"][team]:
            return (f"Host: choose the {esc(team_label(g, team))} captain — /setcaptain {team} POSITION "
                    "(or reply to the player with /setcaptain).")
    t = g["toss"]
    if not g["started"]:
        if not t["started"]:
            return "Host: start the toss with /toss."
        if not t["winner"]:
            return f"{captain_mention(g, t['caller'])}: call the toss — tap Heads or Tails."
        if not t["decision"]:
            return f"{captain_mention(g, t['winner'])}: choose <b>Raid first</b> or <b>Defend first</b>."
        return "Host: start the match with /startgame."
    if g["paused"]:
        return "Host: resume the match with /resume."
    if g["raid"]:
        return None
    return f"{captain_mention(g, g['attacking'])}: pick your raider with /raider POSITION."


def with_next(g, text):
    step = next_step(g)
    return f"{text}\n\n👉 <b>Next:</b> {step}" if step else text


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
    for status, title in (("out", "❌ OUT (waiting to be revived)"),
                          ("timeout_out", "⏰ OUT ON TIMEOUT"),
                          ("removed", "🚫 REMOVED PLAYERS")):
        names = [
            f"• <s>{esc(pname(g, uid))}</s> ({esc(team_label(g, team))})"
            for team in TEAMS for uid in g["teams"][team]
            if g["players"][uid]["status"] == status
        ]
        lines.append(f"\n<b>{title}</b>")
        lines.extend(names or ["None"])
    return "\n".join(lines)


def announcement(g):
    a = g["attacking"]
    return (
        "🏆 <b>KABADDI ARENA</b> 🏆\n\n"
        f"🎙️ Host: {esc(g['host_name'])}\n"
        f"⚔️ Raiding first: {esc(team_label(g, a))}\n"
        f"🛡️ Defending first: {esc(team_label(g, other(a)))}\n\n"
        f"{format_team(g, 'A')}\n\n{format_team(g, 'B')}\n\n"
        f"⏱️ Timer: {g['raid_seconds']} seconds per turn\n"
        f"🏁 Rounds: {g['rounds_total']}"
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
    return text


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
              f"🏁 <b>MATCH FINISHED</b> 🏁\n\n{result}\n\n"
              f"🔵 {esc(team_label(g, 'A'))}: {a}\n🔴 {esc(team_label(g, 'B'))}: {b}\n\n{esc(reason)}")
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


def top_player(g, team, kind):
    """Player of `team` with the most raid or tackle points (ties: earlier position)."""
    best, best_pts = None, 0
    order = list(g["teams"][team]) + [u for u, st in g["stats"].items()
                                      if st["team"] == team and u not in g["teams"][team]]
    for uid in order:
        pts = g["stats"].get(uid, {}).get(kind, 0)
        if pts > best_pts:
            best, best_pts = uid, pts
    if best is None:
        return None
    p = g["players"].get(best)
    return {"uid": best, "name": p["name"] if p else g["stats"][best]["name"], "points": best_pts}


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
    W, H = 1080, 1350
    BLUE, RED, GOLD = (64, 140, 255), (255, 80, 80), (255, 196, 60)
    img = Image.new("RGB", (W, H), (12, 16, 30))
    d = ImageDraw.Draw(img)
    for y in range(H):  # vertical gradient
        t = y / H
        d.line([(0, y), (W, y)], fill=(int(12 + 18 * t), int(16 + 10 * t), int(30 + 30 * t)))
    d.text((W / 2, 70), "KABADDI ARENA", font=font(64), fill=GOLD, anchor="mm")
    d.text((W / 2, 130), "MATCH SCORECARD", font=font(30), fill=(200, 205, 225), anchor="mm")

    a, b = g["scores"]["A"], g["scores"]["B"]
    result = (f"{team_label(g, 'A')} WINS" if a > b else f"{team_label(g, 'B')} WINS" if b > a else "MATCH DRAW")
    # score panel
    d.rounded_rectangle((60, 180, W - 60, 420), radius=28, fill=(24, 30, 52), outline=(70, 80, 120), width=2)
    for team, cx, col in (("A", W * 0.27, BLUE), ("B", W * 0.73, RED)):
        name, f = fit_text(d, team_label(g, team), 38, 380)
        d.text((cx, 230), name, font=f, fill=col, anchor="mm")
        d.text((cx, 320), str(g["scores"][team]), font=font(120), fill=(255, 255, 255), anchor="mm")
    d.text((W / 2, 320), "VS", font=font(44), fill=(150, 155, 180), anchor="mm")
    res, f = fit_text(d, result, 40, W - 160)
    d.text((W / 2, 390), res, font=f, fill=GOLD, anchor="mm")
    rounds_played = min(g["round"], g["rounds_total"])
    d.text((W / 2, 455), f"Rounds: {rounds_played}/{g['rounds_total']}", font=font(28),
           fill=(180, 185, 205), anchor="mm")

    d.text((W / 2, 520), "TOP PLAYERS", font=font(44), fill=(255, 255, 255), anchor="mm")
    slots = [("A", "raid", "BEST RAIDER"), ("B", "raid", "BEST RAIDER"),
             ("A", "tackle", "BEST DEFENDER"), ("B", "tackle", "BEST DEFENDER")]
    cw, ch, gap, top = 450, 340, 60, 570
    for i, (team, kind, title) in enumerate(slots):
        col = BLUE if team == "A" else RED
        x = 60 + (i % 2) * (cw + gap)
        y = top + (i // 2) * (ch + 30)
        d.rounded_rectangle((x, y, x + cw, y + ch), radius=24, fill=(24, 30, 52), outline=col, width=3)
        d.text((x + cw / 2, y + 32), title, font=font(28), fill=col, anchor="mm")
        tl, f = fit_text(d, team_label(g, team), 22, cw - 40)
        d.text((x + cw / 2, y + 64), tl, font=f, fill=(170, 175, 200), anchor="mm")
        p = picks[(team, kind)]
        if not p:
            d.text((x + cw / 2, y + ch / 2 + 30), "No points scored", font=font(28),
                   fill=(140, 145, 170), anchor="mm")
            continue
        av = circle_avatar(avatars.get(p["uid"]), p["name"], 130, col)
        img.paste(av, (int(x + cw / 2 - av.width / 2), y + 88), av)
        nm, f = fit_text(d, p["name"], 32, cw - 40)
        d.text((x + cw / 2, y + 262), nm, font=f, fill=(255, 255, 255), anchor="mm")
        label = "raid points" if kind == "raid" else "tackle points"
        d.text((x + cw / 2, y + 306), f"{p['points']} {label}", font=font(28), fill=GOLD, anchor="mm")
    foot, f = fit_text(d, reason, 24, W - 120)
    d.text((W / 2, H - 40), foot, font=f, fill=(150, 155, 180), anchor="mm")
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
            return await update.message.reply_text(
                "🏃 YOU ARE THE RAIDER!\n\n"
                "Send only your secret number from 1 to 6 (for example: 4)."
            )
    if context.args and context.args[0].startswith("raid"):
        return await update.message.reply_text(
            "You're not the raider right now. When your captain picks you, tap the button in the group again.")
    await update.message.reply_text(
        "🏆 Welcome to Kabaddi Arena!\n\n"
        "✅ You're all set. When your captain picks you as the raider, I'll message you here "
        "and you can tap your secret number (1–6).\n\n"
        "Team commands are used in the match group."
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🏆 KABADDI ARENA COMMANDS 🏆\n\n"
        "SETUP\n"
        "/newgame [ROUNDS] [SECONDS] — create a match (e.g. /newgame 10 60)\n"
        "/sethost — creator/host: reply to someone to make them host (no reply = yourself)\n"
        "/setrounds NUMBER — host sets the number of rounds (any time)\n"
        "/join_a, /join_b — join a team (open the whole match)\n"
        "/teamname A NAME — host renames a team\n"
        "/setcaptain A POSITION — host chooses a captain (or reply to the player)\n"
        "/changecaptain A POSITION — host changes a captain\n"
        "/toss — host starts the toss; the named captain taps Heads/Tails, the winner picks raid/defend\n"
        "/startgame — host starts the match\n\n"
        "TEAM MANAGEMENT (host, or that team's captain — any time)\n"
        "/addplayer A — reply to a person's message\n"
        "/removeplayer A POSITION\n"
        "/replaceplayer A POSITION — reply to the incoming person's message\n\n"
        "PLAY\n"
        "/raider POSITION — attacking captain picks the raider\n"
        "The raider sends a secret number (1–6) in the bot's private chat. Defenders then send a number in the group.\n"
        "Warnings at 30, 10 and 5 seconds left. A missed turn is a strike; 2 strikes = out.\n"
        "Kabaddi rules: a player who is caught is OUT, not eliminated. Every point your team scores revives "
        "one of your out players (first out, first back). If a whole team is out (ALL OUT), the other team gets "
        "+2 bonus and the whole team comes back.\n"
        "/members — teams with captains, out players struck through\n"
        "/score — each player's points (raid + tackle) and team totals\n"
        "/status — scoreboard\n"
        "/pause, /resume, /endgame — host controls\n\n"
        "Max 7 players per team. No reserves — everyone who joins plays."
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
              "🏆 <b>NEW KABADDI MATCH</b> 🏆\n\n"
              f"🛠️ Created by: {esc(player_name(u))}\n"
              "🎙️ Host: <i>not selected yet</i>\n"
              f"🏁 Rounds: {rounds}\n"
              f"⏱️ Timer: {seconds} seconds per turn\n\n"
              "<b>How to set up</b>\n"
              "1️⃣ Pick a host — tap <b>Become host</b>, or the creator replies to someone with /sethost\n"
              "2️⃣ Players tap <b>Join</b> below (or /join_a, /join_b)\n"
              "3️⃣ Host picks rounds (buttons below or /setrounds N) and captains (/setcaptain A 1)\n"
              "4️⃣ Host runs /toss, then /startgame\n\n"
              "▶️ Every player: tap <b>Start bot in private</b> and press Start once, so you can send secret numbers.\n"
              "Joining stays open during the match.",
              setup_keyboard(context, g))


async def assign_host(context, g, target, changed_by=None):
    if g["finished"]:
        return "This match has finished."
    if target.is_bot:
        return "A bot can't be the host."
    p = g["players"].get(target.id)
    if p and p["status"] != "removed":
        return f"{p['name']} is a player. Remove them from their team before making them host."
    if target.id == g["host_id"]:
        return f"{player_name(target)} is already the host."
    previous = g["host_name"] if g["host_id"] else None
    g["host_id"], g["host_name"] = target.id, player_name(target)
    if previous:
        head = f"🎙️ <b>HOST CHANGED</b>\n\nPrevious host: {esc(previous)}\nNew host: {mention(target.id, g['host_name'])}"
    else:
        head = f"🎙️ <b>HOST SELECTED</b>\n\nHost: {mention(target.id, g['host_name'])}"
    if changed_by and changed_by.id != target.id:
        head += f"\nChosen by: {esc(player_name(changed_by))}"
    await say(context, g["chat_id"],
              with_next(g, head + "\n\nHost tools: /setrounds, /setcaptain, /addplayer, /removeplayer, "
                                  "/replaceplayer, /toss, /startgame, /pause, /endgame"))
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
              with_next(g, f"🏁 <b>ROUNDS SET</b>\nThe match is now <b>{rounds}</b> rounds (set by {esc(player_name(actor))})."))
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
    if existing and existing["status"] != "removed":
        return f"{existing['name']} is already in {team_label(g, existing['team'])}."
    if existing and existing["team"] != team:
        return (f"{existing['name']} was removed from {team_label(g, existing['team'])} "
                f"and can only be re-added to that team.")
    if len(counted_players(g, team)) >= MAX_ACTIVE_PLAYERS:
        return f"{team_label(g, team)} already has {MAX_ACTIVE_PLAYERS} players. Remove or replace someone first."

    if existing:
        existing.update(status="active", misses=0, name=player_name(user))
        pos = g["teams"][team].index(user.id) + 1
        heading = "♻️ PLAYER RE-ADDED"
    else:
        g["players"][user.id] = {"name": player_name(user), "team": team, "status": "active", "misses": 0}
        g["teams"][team].append(user.id)
        pos = len(g["teams"][team])
        heading = "➕ PLAYER ADDED" if added_by else "🎉 NEW PLAYER JOINED"

    lines = [
        f"<b>{heading}</b>", "",
        f"👤 Player: {mention(user.id, player_name(user))}",
        f"{team_icon(team)} Team: <b>{esc(team_label(g, team))}</b>",
        f"📍 Position: {pos}",
    ]
    if added_by:
        lines.append(f"🛠️ Added by: {esc(player_name(added_by))}")
    if g["raid"]:
        lines.append("\n⏳ A raid is in progress — they play from the next raid.")
    markup = None
    if user.id not in PM_READY:
        lines.append("\n▶️ Tap <b>Start bot in private</b> below and press <b>Start</b> so the bot can message you when you raid.")
        markup = pm_keyboard(context)
    await say(context, g["chat_id"], with_next(g, "\n".join(lines)), markup)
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
    p = g["players"][uid]
    if p["status"] == "removed":
        return await update.message.reply_text(f"{p['name']} has already been removed.")
    r = g["raid"]
    if r and r["raider_id"] == uid:
        return await update.message.reply_text(f"{p['name']} is raiding right now. Remove them after this raid.")
    p["status"] = "removed"
    drop_from_raid(g, uid)
    note = ""
    if g["captains"][team] == uid:
        g["captains"][team] = None
        note = f"\n\n⚠️ They were captain. Host: appoint a new one with /setcaptain {team} POSITION."
    await say(context, g["chat_id"],
              f"➖ <b>PLAYER REMOVED</b>\n\n<s>{esc(p['name'])}</s> removed from "
              f"{esc(team_label(g, team))} (position {pos}) by {esc(player_name(actor))}.\n"
              f"Re-add them any time with /addplayer {team}.{note}")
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
        if p["status"] == "removed":
            return await update.message.reply_text(f"{p['name']} was removed earlier — re-add them with /addplayer {p['team']}.")
        return await update.message.reply_text(f"{p['name']} is already in {team_label(g, p['team'])}.")
    old_uid = g["teams"][team][pos - 1]
    old = g["players"][old_uid]
    r = g["raid"]
    if r and r["raider_id"] == old_uid:
        return await update.message.reply_text(f"{old['name']} is raiding right now. Replace them after this raid.")
    if old["status"] in OUT_STATUSES and len(counted_players(g, team)) >= MAX_ACTIVE_PLAYERS:
        return await update.message.reply_text(f"{team_label(g, team)} already has {MAX_ACTIVE_PLAYERS} players.")

    drop_from_raid(g, old_uid)
    del g["players"][old_uid]
    g["players"][incoming.id] = {"name": player_name(incoming), "team": team, "status": "active", "misses": 0}
    g["teams"][team][pos - 1] = incoming.id
    note = ""
    if g["captains"][team] == old_uid:
        g["captains"][team] = incoming.id
        note = "\n🎖️ The new player is now Captain."
    markup = None
    if incoming.id not in PM_READY:
        note += "\n\n▶️ New player: tap <b>Start bot in private</b> below and press Start so you can raid."
        markup = pm_keyboard(context)
    await say(context, g["chat_id"],
              f"🔄 <b>PLAYER REPLACED</b>\n\n"
              f"⬅️ Out: <s>{esc(old['name'])}</s>\n"
              f"➡️ In: {mention(incoming.id, player_name(incoming))}\n"
              f"{team_icon(team)} {esc(team_label(g, team))}, position {pos}\n"
              f"🛠️ By: {esc(player_name(actor))}{note}", markup)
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
    if g["players"][uid]["status"] == "removed":
        return await update.message.reply_text("A removed player can't be captain.")
    old = g["captains"][team]
    if old == uid:
        return await update.message.reply_text(f"{pname(g, uid)} is already captain of {team_label(g, team)}.")
    g["captains"][team] = uid
    if old and old in g["players"]:
        text = (f"🎖️ <b>CAPTAIN CHANGED</b> — {esc(team_label(g, team))}\n\n"
                f"Previous captain: {esc(pname(g, old))}\nNew captain: {mention(uid, pname(g, uid))}")
    else:
        text = (f"🎖️ <b>CAPTAIN SELECTED</b> — {esc(team_label(g, team))}\n\n"
                f"Captain: {mention(uid, pname(g, uid))}")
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
              "🪙 <b>TOSS TIME!</b> 🪙\n\n"
              f"🔵 {esc(team_label(g, 'A'))} captain: {captain_mention(g, 'A')}\n"
              f"🔴 {esc(team_label(g, 'B'))} captain: {captain_mention(g, 'B')}\n\n"
              f"🎯 Calling the toss: {captain_mention(g, caller)} ({esc(team_label(g, caller))})\n"
              f"Tap <b>Heads</b> or <b>Tails</b> — {esc(team_label(g, other(caller)))} gets the other side.\n\n"
              "The toss winner then chooses <b>Raid first</b> or <b>Defend first</b>.",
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
    other_call = "Tails" if call == "Heads" else "Heads"
    coin = random.choice(["Heads", "Tails"])
    winner = team if call == coin else other(team)
    t.update(call=call, coin=coin, winner=winner)
    await say(context, g["chat_id"],
              "🪙 <b>TOSS RESULT</b>\n\n"
              f"{team_icon(team)} {esc(team_label(g, team))}: <b>{call}</b> (called by {mention(user.id, player_name(user))})\n"
              f"{team_icon(other(team))} {esc(team_label(g, other(team)))}: <b>{other_call}</b>\n\n"
              f"🪙 The coin landed on <b>{coin}</b>!\n\n"
              f"🏆 <b>{esc(team_label(g, winner))}</b> won the toss.\n"
              f"{captain_mention(g, winner)}, choose to raid or defend first.",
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
              f"✅ {esc(team_label(g, winner))} chose to <b>{choice}</b> first.\n\n"
              f"⚔️ Raiding first: {esc(team_label(g, g['attacking']))}\n"
              f"🛡️ Defending first: {esc(team_label(g, other(g['attacking'])))}\n\n"
              "👉 <b>Next:</b> Host: start the match with /startgame.")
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
              "🔥 <b>MATCH STARTED!</b> 🔥\n\n" + announcement(g) +
              f"\n\n{captain_mention(g, g['attacking'])}, pick your raider with /raider POSITION.\n"
              "▶️ Players who haven't yet: tap <b>Start bot in private</b> so it can DM you when you raid.",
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
                    f"Raider: {mention(raider, pname(g, raider))}\n"
                    f"⚔️ Raiding: {esc(team_label(g, team))}\n"
                    f"🛡️ Defending: {esc(team_label(g, defending))}\n"
                    f"⏱️ {g['raid_seconds']} seconds\n\n"
                    "▶️ Raider: tap <b>Start Bot in Private</b>, press Start, and send your number (1–6).\n"
                    "🛡️ Defenders: wait for the lock confirmation.",
                    raid_keyboard(context, g))
    if msg:
        g["raid"]["message_id"] = msg.message_id
    # Also nudge the raider privately if they've opened the bot before (ignored otherwise).
    try:
        await context.bot.send_message(
            raider,
            f"🏃 YOU ARE THE RAIDER!\n\nSend only your secret number from 1 to 6 (for example: 4).\n"
            f"You have {g['raid_seconds']} seconds.",
        )
        PM_READY.add(raider)
    except TelegramError:
        pass
    g["timer_task"] = context.application.create_task(raid_timer(context, g["chat_id"], raider))


def same_phase(g, raider_id, locked):
    return (g and not g["finished"] and not g["paused"] and g["raid"]
            and g["raid"]["raider_id"] == raider_id and g["raid"]["raider_locked"] == locked)


async def send_warning(context, g, left):
    r = g["raid"]
    raider = r["raider_id"]
    if not r["raider_locked"]:
        await say(context, g["chat_id"],
                  f"⏰ <b>{left} SECONDS LEFT!</b>\n"
                  f"{mention(raider, pname(g, raider))} hasn't locked a secret number yet.\n"
                  "Missing the deadline is a strike — 2 strikes and you're out.",
                  raid_keyboard(context, g))
        try:
            await context.bot.send_message(
                raider, f"⏰ {left} seconds left! Send your secret number (1–6) now.")
        except TelegramError:
            pass
    else:
        pending = [uid for uid in r["defenders"] if uid not in r["defender_numbers"]]
        if not pending:
            return
        names = ", ".join(mention(uid, pname(g, uid)) for uid in pending)
        await say(context, g["chat_id"],
                  f"⏰ <b>{left} SECONDS LEFT!</b>\n"
                  f"Still waiting for: {names}\n"
                  "Send your number (1–6) in this group. Missing the deadline is a strike — 2 strikes and you're out.")


async def raid_timer(context, chat_id, raider_id):
    try:
        g = GAMES.get(chat_id)
        if not g or not g["raid"]:
            return
        total = g["raid_seconds"]
        locked = g["raid"]["raider_locked"]
        elapsed = 0
        for left in sorted((p for p in WARNING_POINTS if p < total), reverse=True):
            await asyncio.sleep(total - left - elapsed)
            elapsed = total - left
            g = GAMES.get(chat_id)
            if not same_phase(g, raider_id, locked):
                return
            await send_warning(context, g, left)
        await asyncio.sleep(total - elapsed)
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
    defenders = ", ".join(mention(d, pname(g, d)) for d in r["defenders"])
    msg = await say(context, g["chat_id"],
              f"🔒 {mention(uid, pname(g, uid))} has locked a secret number!\n\n"
              f"🛡️ Defenders: {defenders}\n"
              f"You have <b>{g['raid_seconds']} seconds</b> to send your number (1–6) in this group.")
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
              f"✅ {esc(pname(g, uid))} has picked ({len(r['defender_numbers'])}/{len(r['defenders'])}).")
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
        lines.append(f"🚪 {who}{esc(p['name'])}: second miss — OUT.")
    else:
        lines.append(f"⚠️ {who}{esc(p['name'])}: first miss — warning (one more and they're out).")


def put_out(g, uid):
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
    st = g["stats"].setdefault(uid, {"name": p["name"], "team": p["team"], "raid": 0, "tackle": 0})
    st["name"] = p["name"]
    st[kind] += points


def score(g, team, points, lines, reason, player=None, kind=None):
    g["scores"][team] += points
    if player is not None:
        credit(g, player, kind, points)
    else:
        g["extras"][team] += points
    lines.append(f"🏆 {esc(team_label(g, team))} +{points} ({reason}).")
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
        lines.append(f"\n💥 <b>ALL OUT!</b> {esc(team_label(g, team))} has no players left on the mat.")
        if bonus:
            g["scores"][other(team)] += ALL_OUT_BONUS
            g["extras"][other(team)] += ALL_OUT_BONUS
            lines.append(f"🎁 {esc(team_label(g, other(team)))} gets +{ALL_OUT_BONUS} bonus points.")
        for uid in back:
            g["players"][uid]["status"] = "active"
            g["players"][uid]["misses"] = 0
        g["out_order"][team] = []
        lines.append(f"♻️ All {esc(team_label(g, team))} players are back in the game.")


async def resolve_raid(g, context, timed_out=False):
    r = g.get("raid")
    if not r:
        return
    cancel_timer(g)
    raider, attack, defend = r["raider_id"], r["raiding_team"], r["defending_team"]
    secret = r["raider_number"]
    lines = []
    gifs = None

    if secret is None:
        lines.append(f"⏰ TIME UP! {esc(pname(g, raider))} didn't send a number.")
        add_strike(g, raider, lines, "Raider ")
        score(g, defend, 1, lines, "raider missed the deadline")
    else:
        lines.append(f"🔢 Raider's secret number: <b>{secret}</b>")
        matches = [uid for uid, n in r["defender_numbers"].items() if n == secret]
        missing = [uid for uid in r["defenders"] if uid not in r["defender_numbers"]]
        if timed_out and missing:
            lines.append("⏰ MISSED PICKS")
            for uid in missing:
                add_strike(g, uid, lines)
            lines.append("")
        if matches:
            gifs = DEFENDER_OUT_GIFS
            lines.insert(0, random.choice(DEFENDER_OUT_CAPTIONS).format(
                raider=esc(pname(g, raider)),
                defenders=", ".join(esc(pname(g, u)) for u in matches)) + "\n")
            for uid in matches:
                put_out(g, uid)
            lines.append(f"🎯 NUMBER MATCHED {len(matches)} TIME(S)! Successful raid.")
            lines.extend(f"❌ <s>{esc(pname(g, uid))}</s> is OUT." for uid in matches)
            score(g, attack, len(matches), lines, f"{len(matches)} defender(s) touched",
                  player=raider, kind="raid")
        else:
            gifs = RAIDER_OUT_GIFS
            lines.insert(0, random.choice(RAIDER_OUT_CAPTIONS).format(raider=esc(pname(g, raider))) + "\n")
            put_out(g, raider)
            lines.append("🛡️ NO MATCH! Raider tackled.")
            lines.append(f"❌ Raider <s>{esc(pname(g, raider))}</s> is OUT.")
            picks = list(r["defender_numbers"].items())  # in submission order
            tackler = min(picks, key=lambda kv: abs(kv[1] - secret))[0] if picks else None
            if tackler is not None:
                lines.append(f"💪 Tackle credited to {esc(pname(g, tackler))} (closest number).")
            score(g, defend, 1, lines, "tackle", player=tackler, kind="tackle")

    n_before = len(lines)
    apply_all_out(g, lines)
    if any("ALL OUT!" in l for l in lines[n_before:]):
        gifs = GIFS["ALL_OUT"] or gifs  # ALL OUT is the bigger moment
    elif secret is None:
        gifs = GIFS["TIMEOUT"]

    g["raid"] = None
    await say_gif(context, g["chat_id"], gifs,
              "🏁 <b>RAID RESULT</b> 🏁\n\n" + "\n".join(lines) +
              f"\n\n🔵 {esc(team_label(g, 'A'))}: {g['scores']['A']}"
              f"\n🔴 {esc(team_label(g, 'B'))}: {g['scores']['B']}")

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
              f"➡️ <b>NEXT RAID</b>\nRound: {g['round']}/{g['rounds_total']}\n"
              f"⚔️ Raiding: {esc(team_label(g, g['attacking']))}"))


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
        shown = set()
        rows = list(g["teams"][team]) + [u for u, st in g["stats"].items()
                                        if st["team"] == team and u not in g["teams"][team]]
        if not rows:
            out.append("   No players yet.")
        for i, uid in enumerate(rows, 1):
            st = g["stats"].get(uid, {"raid": 0, "tackle": 0})
            p = g["players"].get(uid)
            name = esc(p["name"] if p else st.get("name", "?"))
            cap = " (Captain)" if g["captains"][team] == uid else ""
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
    await say(context, g["chat_id"],
              f"🛑 <b>MATCH ENDED BY {esc(player_name(update.effective_user)).upper()}</b>\n\n"
              f"🔵 {esc(team_label(g, 'A'))}: {g['scores']['A']}\n"
              f"🔴 {esc(team_label(g, 'B'))}: {g['scores']['B']}")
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
        "TIMEOUT_GIF, WIN_GIF, DRAW_GIF.\n"
        "Several GIFs? Separate them with commas — one is picked at random. "
        "Leave a setting out to keep the built-in kabaddi GIFs, or set it to off.",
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

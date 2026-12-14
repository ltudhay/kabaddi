import asyncio
import html
import logging
import os
import random
import re
from dotenv import load_dotenv
from telegram import Update
from telegram.error import TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
MAX_ACTIVE_PLAYERS = 7
VALID_NUMBERS = set(range(1, 7))
logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger("kabaddi_arena")
GAMES = {}


def is_group(update):
    return update.effective_chat.type in ("group", "supergroup")


def player_name(user):
    return user.full_name or user.first_name or str(user.id)


def get_game(update):
    return GAMES.get(update.effective_chat.id)


def captain_team(game, uid):
    for team in ("A", "B"):
        if game["captains"].get(team) == uid:
            return team
    return None


def is_host(game, uid):
    return game["host_id"] == uid


def team_label(game, team):
    return game["team_names"][team]


def active_players(game, team):
    return [uid for uid in game["teams"][team] if game["players"][uid]["status"] == "active"]


def reserves(game, team):
    return [uid for uid in game["teams"][team] if game["players"][uid]["status"] == "reserve"]


def remaining(game, team):
    return active_players(game, team) + reserves(game, team)


def format_team(game, team):
    lines = [f"{'🔵' if team == 'A' else '🔴'} {team_label(game, team)}:"]
    if not game["teams"][team]:
        return lines[0] + "\n  No players yet."
    for pos, uid in enumerate(game["teams"][team], 1):
        p = game["players"][uid]
        status = {
            "active": "", "waiting": " [WAITING]", "reserve": " [RESERVE]",
            "eliminated": " [ELIMINATED]", "timeout_out": " [TIMEOUT - OUT]",
            "removed": " [REMOVED]"
        }.get(p["status"], "")
        crown = " 👑" if game["captains"][team] == uid else ""
        lines.append(f" 🔸 {pos}. {p['name']}{crown}{status}")
    return "\n".join(lines)


def announcement(game):
    a, d = game["attacking"], ("B" if game["attacking"] == "A" else "A")
    ca = game["players"].get(game["captains"]["A"], {}).get("name", "Not selected")
    cb = game["players"].get(game["captains"]["B"], {}).get("name", "Not selected")
    return (
        "🏆 KABADDI ARENA 🏆\n\n"
        f"👑 Game Host: {game['host_name']}\n\n"
        f"⚔️ Team Raiding: {team_label(game, a)}\n"
        f"🛡️ Team Defending: {team_label(game, d)}\n\n"
        "🏆 Players on Teams 🏆\n\n"
        f"{format_team(game, 'A')}\n\n{format_team(game, 'B')}\n\n"
        f"👑 Team A Captain: {ca}\n👑 Team B Captain: {cb}\n\n"
        f"⏱️ Raid Timer: {game['raid_seconds']} seconds\n"
        f"🏁 Rounds: {game['rounds_total']}"
    )


def scoreboard(game):
    state = "FINISHED" if game["finished"] else "LIVE" if game["started"] else "SETUP"
    text = (
        f"🏆 KABADDI ARENA SCOREBOARD 🏆\nStatus: {state}\n"
        f"Round: {min(game['round'], game['rounds_total'])}/{game['rounds_total']}\n\n"
        f"🔵 {team_label(game, 'A')}: {game['scores']['A']} points\n"
        f"   Active: {len(active_players(game, 'A'))} | Reserves: {len(reserves(game, 'A'))}\n"
        f"🔴 {team_label(game, 'B')}: {game['scores']['B']} points\n"
        f"   Active: {len(active_players(game, 'B'))} | Reserves: {len(reserves(game, 'B'))}"
    )
    if game["started"] and not game["finished"]:
        text += f"\n\n⚔️ Raiding: {team_label(game, game['attacking'])}"
    if game["raid"]:
        r = game["raid"]
        text += f"\n🏃 Raid: {game['players'][r['raider_id']]['name']}\nDefenders submitted: {len(r['defender_numbers'])}/{len(r['defenders'])}"
    return text


async def group_say(context, game, text):
    try:
        await context.bot.send_message(chat_id=game["chat_id"], text=text)
    except TelegramError:
        logger.exception("Unable to send group message")


def cancel_timer(game):
    task = game.get("timer_task")
    if task and not task.done():
        task.cancel()
    game["timer_task"] = None


async def finish(game, context, reason="All scheduled rounds completed."):
    if game["finished"]:
        return
    game["finished"] = True
    cancel_timer(game)
    a, b = game["scores"]["A"], game["scores"]["B"]
    result = f"🏆 {team_label(game, 'A')} WINS!" if a > b else f"🏆 {team_label(game, 'B')} WINS!" if b > a else "🤝 MATCH DRAW!"
    await group_say(context, game, f"🏁 MATCH FINISHED 🏁\n\n{result}\n\n🔵 {team_label(game, 'A')}: {a}\n🔴 {team_label(game, 'B')}: {b}\n\n{reason}")


async def check_all_out(game, context):
    for team in ("A", "B"):
        if not remaining(game, team):
            other = "B" if team == "A" else "A"
            await finish(game, context, f"{team_label(game, team)} has no active players or reserves. {team_label(game, other)} wins by elimination.")
            return True
    return False


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type == "private":
        msg = (
            "🏆 Welcome to Kabaddi Arena!\n\n"
            "Your private chat is ready for secret raider-number submissions. "
            "When you are selected as a raider, send one number from 1 to 6 here.\n\n"
            "For match commands and team registration, use the match group."
        )
    else:
        msg = "🏆 Welcome to Kabaddi Arena!\nUse /help to see the match commands."
    await update.message.reply_text(msg)


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🏆 KABADDI ARENA COMMANDS 🏆\n\n"
        "SETUP\n/newgame ROUNDS [SECONDS] (example /newgame 10 60)\n"
        "/join_a — join Team A\n/join_b — join Team B\n"
        "/teamname A NAME — rename Team A\n"
        "/setcaptain A POSITION — appoint Team A captain\n"
        "/setcaptain B POSITION — appoint Team B captain\n"
        "/toss — host starts the group toss\n"
        "/heads or /tails — captains choose in the group\n"
        "/raidfirst or /defendfirst — toss winner chooses\n"
        "/startgame — host starts the match\n"
        "/addplayer A or /addplayer B — host replies to a user's message\n"
        "/removeplayer A POSITION — host removes a roster player\n\n"
        "PLAY\n/raider POSITION — attacking captain selects by roster position\n"
        "Raider sends one number (1–6) privately. After the bot confirms it in the group, defenders send one number (1–6) in the group.\n"
        "Each player has 60 seconds by default. First missed submission is a warning; a second miss eliminates that player.\n"
        "/status — scoreboard\n/roster — team list\n"
        "/substitute OUT_POSITION IN_POSITION — captain brings in a reserve\n"
        "/pause — host pauses\n/resume — host resumes\n/endgame — host ends the match\n\n"
        "Each team raids once per round. Roster positions never change."
    )


async def newgame(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_group(update):
        return await update.message.reply_text("Create the match in a group.")
    cid = update.effective_chat.id
    old = GAMES.get(cid)
    if old and not old["finished"]:
        return await update.message.reply_text("A match already exists. Use /endgame first.")
    rounds, seconds = 10, 60
    try:
        if len(context.args) > 0: rounds = int(context.args[0])
        if len(context.args) > 1: seconds = int(context.args[1])
    except ValueError:
        return await update.message.reply_text("Usage: /newgame ROUNDS [SECONDS]\nExample: /newgame 10 60")
    if not 1 <= rounds <= 100 or not 5 <= seconds <= 180:
        return await update.message.reply_text("Rounds: 1-100. Timer: 5-180 seconds.")
    u = update.effective_user
    GAMES[cid] = {
        "chat_id": cid, "host_id": u.id, "host_name": player_name(u),
        "players": {}, "teams": {"A": [], "B": []},
        "team_names": {"A": "Team A", "B": "Team B"},
        "captains": {"A": None, "B": None}, "scores": {"A": 0, "B": 0},
        "revive_tokens": {"A": 0, "B": 0},
        "round": 1, "rounds_total": rounds, "raid_seconds": seconds,
        "attacking": None, "raid": None, "timer_task": None,
        "started": False, "paused": False, "finished": False,
        "toss": {"started": False, "choices": {}, "coin": None, "winner": None, "decision": None},
    }
    await update.message.reply_text(
        f"🏆 NEW MATCH CREATED!\n👑 Game Host: {player_name(u)}\n"
        f"🏁 Rounds: {rounds}\n⏱️ Submission window: {seconds} seconds per raid\n\n"
        "Players: /join_a or /join_b\n"
        "Host: appoint captains with /setcaptain A POSITION and /setcaptain B POSITION.\n"
        "Then start the toss using /toss."
    )


async def sethost(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = get_game(update)
    if not is_group(update) or not g:
        return
    if not is_host(g, update.effective_user.id):
        return await update.message.reply_text("Only the current host can transfer host control.")
    if g["started"] or g["toss"]["started"]:
        return await update.message.reply_text("Host can only be changed before the toss and match start.")
    if not update.message.reply_to_message:
        return await update.message.reply_text("Reply to the chosen person's message with /sethost.")
    target = update.message.reply_to_message.from_user
    if target.is_bot or target.id in g["players"]:
        return await update.message.reply_text("The new host must not be a registered player or bot.")
    old_name = g["host_name"]
    g["host_id"], g["host_name"] = target.id, player_name(target)
    await group_say(context, g, f"👑 HOST TRANSFERRED\\n{old_name} handed hosting to {g['host_name']}. The new host cannot play.")


async def register_player(update: Update, team: str):
    g = get_game(update)
    if not is_group(update) or not g or g["finished"] or g["started"]:
        return await update.message.reply_text("Registration is closed. The host must create a new match.")
    u = update.effective_user
    if u.id == g["host_id"]:
        return await update.message.reply_text("The host manages the match and cannot join either team.")
    if u.id in g["players"]:
        return await update.message.reply_text("You have already joined a team.")
    g["players"][u.id] = {"name": player_name(u), "team": team, "status": "waiting", "misses": 0}
    g["teams"][team].append(u.id)
    position = len(g["teams"][team])
    await group_say(
        context, g,
        f"✅ PLAYER JOINED\\n\\n"
        f"👤 {player_name(u)} joined {team_label(g, team)}.\\n"
        f"📍 Roster position: {position}\\n"
        f"👥 Team members registered: {len(g['teams'][team])}"
    )


async def join_a(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await register_player(update, "A")


async def join_b(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await register_player(update, "B")


async def join(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or context.args[0].upper() not in ("A", "B"):
        return await update.message.reply_text("Use /join_a or /join_b.")
    await register_player(update, context.args[0].upper())


async def addplayer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = get_game(update)
    if not is_group(update) or not g:
        return
    if not is_host(g, update.effective_user.id):
        return await update.message.reply_text("Only the host can add players.")
    if g["finished"] or g["raid"]:
        return await update.message.reply_text("Players can only be added between raids, before the match ends.")
    if not update.message.reply_to_message or not context.args or context.args[0].upper() not in ("A", "B"):
        return await update.message.reply_text("Reply to the player's message with /addplayer A or /addplayer B.")
    target = update.message.reply_to_message.from_user
    if target.is_bot or target.id == g["host_id"] or target.id in g["players"]:
        return await update.message.reply_text("That user cannot be added (already registered, host, or bot).")
    team = context.args[0].upper()
    status = "waiting" if not g["started"] else "reserve"
    g["players"][target.id] = {
        "name": player_name(target), "team": team, "status": status, "misses": 0
    }
    g["teams"][team].append(target.id)
    pos = len(g["teams"][team])
    await update.message.reply_text(
        f"➕ {player_name(target)} added to {team_label(g, team)} at roster position {pos}."
    )


async def removeplayer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = get_game(update)
    if not is_group(update) or not g:
        return
    if not is_host(g, update.effective_user.id):
        return await update.message.reply_text("Only the host can remove players.")
    if g["finished"] or g["raid"]:
        return await update.message.reply_text("Players can only be removed between raids, before the match ends.")
    if len(context.args) != 2 or context.args[0].upper() not in ("A", "B"):
        return await update.message.reply_text("Usage: /removeplayer A POSITION")
    team = context.args[0].upper()
    try:
        pos = int(context.args[1])
    except ValueError:
        return await update.message.reply_text("Position must be a number.")
    if not 1 <= pos <= len(g["teams"][team]):
        return await update.message.reply_text("That roster position does not exist.")
    uid = g["teams"][team][pos - 1]
    if g["players"][uid]["status"] == "removed":
        return await update.message.reply_text("That player has already been removed.")
    if g["captains"][team] == uid:
        g["captains"][team] = None
    g["players"][uid]["status"] = "removed"
    await update.message.reply_text(
        f"➖ {g['players'][uid]['name']} removed from {team_label(g, team)}. "
        "Roster positions remain unchanged."
    )


async def replaceplayer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = get_game(update)
    if not is_group(update) or not g:
        return
    if not is_host(g, update.effective_user.id):
        return await update.message.reply_text("Only the host can replace players.")
    if g["finished"] or g["raid"]:
        return await update.message.reply_text("Replace players between raids only.")
    if not update.message.reply_to_message or len(context.args) != 2 or context.args[0].upper() not in ("A", "B"):
        return await update.message.reply_text("Reply to the incoming player's message: /replaceplayer A POSITION")
    team = context.args[0].upper()
    try:
        pos = int(context.args[1])
    except ValueError:
        return await update.message.reply_text("Position must be a number.")
    if not 1 <= pos <= len(g["teams"][team]):
        return await update.message.reply_text("That roster position does not exist.")
    incoming = update.message.reply_to_message.from_user
    if incoming.is_bot or incoming.id == g["host_id"] or incoming.id in g["players"]:
        return await update.message.reply_text("That person is already registered, is the host, or is a bot.")
    old_uid = g["teams"][team][pos - 1]
    if g["players"][old_uid]["status"] not in ("timeout_out", "removed", "eliminated"):
        return await update.message.reply_text("Only an out, removed, or eliminated player can be replaced.")
    if g["captains"][team] == old_uid:
        g["captains"][team] = None
    g["players"][old_uid]["status"] = "removed"
    g["players"][incoming.id] = {"name": player_name(incoming), "team": team,
                                 "status": "reserve" if g["started"] else "waiting", "misses": 0}
    g["teams"][team][pos - 1] = incoming.id
    await group_say(context, g, f"🔄 PLAYER REPLACED\\n{g['players'][old_uid]['name']} replaced by {player_name(incoming)} at {team_label(g, team)} position {pos}.")


async def teamname(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = get_game(update)
    if not is_group(update) or not g: return
    if not is_host(g, update.effective_user.id):
        return await update.message.reply_text("Only the host can rename teams.")
    if len(context.args) < 2 or context.args[0].upper() not in ("A", "B"):
        return await update.message.reply_text("Usage: /teamname A Display Name")
    team, name = context.args[0].upper(), " ".join(context.args[1:])
    g["team_names"][team] = name[:40]
    await update.message.reply_text(f"{team_label(g, team)} set.")


async def setcaptain(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = get_game(update)
    if not is_group(update) or not g: return
    if not is_host(g, update.effective_user.id):
        return await update.message.reply_text("Only the host can appoint captains.")
    if g["started"]:
        return await update.message.reply_text("Captains cannot be changed after the match starts.")
    if len(context.args) != 2 or context.args[0].upper() not in ("A", "B"):
        return await update.message.reply_text("Usage: /setcaptain A POSITION")
    team = context.args[0].upper()
    try: pos = int(context.args[1])
    except ValueError: return await update.message.reply_text("Position must be a number.")
    if not 1 <= pos <= len(g["teams"][team]):
        return await update.message.reply_text("That player position does not exist.")
    uid = g["teams"][team][pos - 1]
    g["captains"][team] = uid
    await update.message.reply_text(f"👑 {g['players'][uid]['name']} is now captain of {team_label(g, team)}.")


async def toss(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = get_game(update)
    if not is_group(update) or not g:
        return
    if not is_host(g, update.effective_user.id):
        return await update.message.reply_text("Only the host can start the toss.")
    if g["started"] or g["toss"]["started"]:
        return await update.message.reply_text("The toss has already started or the match is live.")
    for team in ("A", "B"):
        if not g["teams"][team]:
            return await update.message.reply_text(f"{team_label(g, team)} needs players.")
        if not g["captains"][team]:
            return await update.message.reply_text(f"Appoint the {team_label(g, team)} captain first.")
    g["toss"]["started"] = True
    g["toss"]["choices"] = {}
    g["toss"]["coin"] = random.choice(["Heads", "Tails"])
    await update.message.reply_text(
        "🪙 TOSS TIME! 🪙\n\n"
        "Both captains must choose in this group:\n"
        " /heads — call Heads\n"
        " /tails — call Tails\n\n"
        "The toss result will be announced after both captains choose."
    )


async def toss_choice(update: Update, context: ContextTypes.DEFAULT_TYPE, choice: str):
    if not is_group(update):
        return await update.message.reply_text("The toss must be completed in the match group.")
    g = get_game(update)
    if not g or not g["toss"]["started"] or g["started"]:
        return await update.message.reply_text("There is no toss waiting for choices.")
    uid = update.effective_user.id
    team = captain_team(g, uid)
    if team is None:
        return await update.message.reply_text("Only the two team captains can call the toss.")
    if team in g["toss"]["choices"]:
        return await update.message.reply_text("Your toss choice has already been recorded.")
    g["toss"]["choices"][team] = choice
    await update.message.reply_text(f"🪙 {team_label(g, team)} called {choice}.")
    if set(g["toss"]["choices"]) != {"A", "B"}:
        return

    choice_a = g["toss"]["choices"]["A"]
    choice_b = g["toss"]["choices"]["B"]

    # Identical calls always mean a tie. Both captains must choose again.
    if choice_a == choice_b:
        g["toss"]["choices"] = {}
        g["toss"]["coin"] = random.choice(["Heads", "Tails"])
        await group_say(
            context, g,
            "🤝 TOSS TIE! BOTH CAPTAINS CHOSE THE SAME SIDE.\\n\\n"
            f"Team A called: {choice_a}\\n"
            f"Team B called: {choice_b}\\n\\n"
            "🔄 Toss again! Both captains, choose /heads or /tails."
        )
        return

    # Opposite calls: the randomly tossed side determines the winner.
    winners = [t for t in ("A", "B") if g["toss"]["choices"][t] == g["toss"]["coin"]]
    if len(winners) != 1:
        g["toss"]["choices"] = {}
        g["toss"]["coin"] = random.choice(["Heads", "Tails"])
        await group_say(
            context, g,
            "🔄 No winner. The toss is being repeated. Both captains, choose /heads or /tails again."
        )
        return

    winner = winners[0]
    g["toss"]["winner"] = winner
    await group_say(
        context, g,
        f"🪙 TOSS RESULT\n\n"
        f"Coin: {g['toss']['coin']}\n"
        f"🏆 Toss winner: {team_label(g, winner)}\n\n"
        "Winning captain: choose /raidfirst or /defendfirst in this group."
    )


async def heads(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await toss_choice(update, context, "Heads")


async def tails(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await toss_choice(update, context, "Tails")


async def choose_first(update: Update, context: ContextTypes.DEFAULT_TYPE, choice: str):
    g = get_game(update)
    if not is_group(update) or not g: return
    winner = g["toss"]["winner"]
    if winner is None:
        return await update.message.reply_text("Toss result is not ready.")
    if update.effective_user.id != g["captains"][winner]:
        return await update.message.reply_text("Only the toss-winning captain can choose.")
    if g["toss"]["decision"]:
        return await update.message.reply_text("The toss winner has already chosen.")
    g["toss"]["decision"] = choice
    g["attacking"] = winner if choice == "raid" else ("B" if winner == "A" else "A")
    defending = "B" if g["attacking"] == "A" else "A"
    await update.message.reply_text(
        f"Choice recorded: {team_label(g, winner)} chose to {choice} first.\n"
        f"⚔️ Raiding: {team_label(g, g['attacking'])}\n"
        f"🛡️ Defending: {team_label(g, defending)}\nHost can now use /startgame."
    )


async def raidfirst(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await choose_first(update, context, "raid")


async def defendfirst(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await choose_first(update, context, "defend")


async def startgame(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = get_game(update)
    if not is_group(update) or not g: return
    if not is_host(g, update.effective_user.id):
        return await update.message.reply_text("Only the host can start the match.")
    if g["started"] or g["finished"]:
        return await update.message.reply_text("Match already started or finished.")
    if not g["toss"]["decision"]:
        return await update.message.reply_text("Complete the toss first.")
    for team in ("A", "B"):
        if not g["teams"][team]:
            return await update.message.reply_text(f"{team_label(g, team)} needs players.")
        eligible = [uid for uid in g["teams"][team] if g["players"][uid]["status"] != "removed"]
        for i, uid in enumerate(eligible):
            g["players"][uid]["status"] = "active" if i < MAX_ACTIVE_PLAYERS else "reserve"
    g["started"] = True
    await update.message.reply_text("🔥 MATCH STARTED! 🔥\n\n" + announcement(g) + "\n\nCaptains select raiders using /raider POSITION.")


async def raid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🏃 To select a raider, the attacking team's captain must use:\n\n"
        "/raider POSITION\n\n"
        "Example: /raider 5"
    )


async def select_raider(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = get_game(update)
    if not is_group(update) or not g: return
    if not g["started"] or g["finished"] or g["paused"]:
        return await update.message.reply_text("There is no active match ready for a raid.")
    if g["raid"]:
        return await update.message.reply_text("A raid is already in progress.")
    team = captain_team(g, update.effective_user.id)
    if team is None:
        return await update.message.reply_text("Only a team captain can select a raider.")
    if team != g["attacking"]:
        return await update.message.reply_text(f"It is {team_label(g, g['attacking'])}'s turn to raid.")
    if not context.args:
        return await update.message.reply_text("Usage: /raider POSITION (example /raider 5)")
    try: pos = int(context.args[0])
    except ValueError: return await update.message.reply_text("Position must be a number.")
    if not 1 <= pos <= len(g["teams"][team]):
        return await update.message.reply_text("That player position does not exist.")
    raider = g["teams"][team][pos - 1]
    if g["players"][raider]["status"] != "active":
        return await update.message.reply_text("That player is not active.")
    defending = "B" if team == "A" else "A"
    defenders = active_players(g, defending)
    if not defenders:
        return await update.message.reply_text("There are no active defenders.")
    g["raid"] = {
        "raider_id": raider, "raiding_team": team, "defending_team": defending,
        "raider_number": None, "raider_locked": False,
        "defender_numbers": {}, "defenders": defenders[:]
    }
    try:
        await context.bot.send_message(
            raider,
            f"🏃 YOU ARE THE RAIDER!\nChoose a secret number from 1 to 6.\nSend only the number (for example: 5).\nYou have {g['raid_seconds']} seconds."
        )
    except TelegramError:
        g["raid"] = None
        return await update.message.reply_text(
            f"Could not privately message {g['players'][raider]['name']}. They must open the bot and send /start first."
        )
    await group_say(context, g,
        f"🏃 RAID STARTED!\n\n⚔️ Raiding: {team_label(g, team)}\n"
        f"🛡️ Defending: {team_label(g, defending)}\n"
        f"Raider: {g['players'][raider]['name']}\n⏱️ {g['raid_seconds']} seconds.\n\n"
        "🔒 Waiting for the raider to lock a secret number privately. "
        "Defenders: wait for the bot's group confirmation before sending your number."
    )
    g["timer_task"] = context.application.create_task(raid_timer(context, g["chat_id"], raider))


async def raid_timer(context, chat_id, raider_id):
    try:
        g = GAMES.get(chat_id)
        if not g:
            return
        total = g["raid_seconds"]
        warning_points = sorted(set([max(1, total // 2), max(1, total - 10)]))
        elapsed = 0
        for point in warning_points:
            await asyncio.sleep(max(0, point - elapsed))
            current = GAMES.get(chat_id)
            if not current or current["finished"] or not current["raid"]:
                return
            r = current["raid"]
            if r["raider_id"] != raider_id:
                return
            elapsed = point
            left = max(0, total - elapsed)
            pending = len(r["defenders"]) - len(r["defender_numbers"])
            await group_say(context, current,
                f"⏰ TIME WARNING: {elapsed}s elapsed, {left}s remaining. "
                f"Pending defender submissions: {pending}."
            )
        await asyncio.sleep(max(0, total - elapsed))
        g = GAMES.get(chat_id)
        if g and not g["finished"] and g["raid"] and g["raid"]["raider_id"] == raider_id:
            await resolve_raid(g, context, timed_out=True)
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.exception("Raid timer error")


async def number_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    raw = (update.message.text or "").strip()
    if not re.fullmatch(r"[1-6]", raw):
        return
    number, uid = int(raw), update.effective_user.id

    # Private chat: only the currently selected raider may submit here.
    if update.effective_chat.type == "private":
        for g in list(GAMES.values()):
            r = g.get("raid")
            if not g["finished"] and r and r["raider_id"] == uid:
                if r["raider_number"] is not None:
                    return await update.message.reply_text("Your number has already been locked.")
                r["raider_number"] = number
                r["raider_locked"] = True
                await update.message.reply_text("🔒 Number locked! The defenders can now submit in the match group.")
                await group_say(
                    context, g,
                    f"🔒 {g['players'][uid]['name']} has locked a secret number. "
                    f"Defenders now have {g['raid_seconds']} seconds to send their number (1–6) in this group."
                )
                # Start a fresh full submission window for the defending players.
                cancel_timer(g)
                g["timer_task"] = context.application.create_task(
                    raid_timer(context, g["chat_id"], uid)
                )
                await maybe_resolve(g, context)
                return
        return await update.message.reply_text("You are not currently selected as a raider.")

    # Group chat: only active defenders from the current raid are accepted.
    if not is_group(update):
        return
    g = get_game(update)
    if not g or not g["raid"] or g["finished"] or g["paused"]:
        return
    r = g["raid"]
    if uid not in r["defenders"] or g["players"][uid]["status"] != "active":
        return
    if not r["raider_locked"]:
        return await update.message.reply_text("⏳ Wait until the bot confirms that the raider has locked a number.")
    if uid in r["defender_numbers"]:
        return await update.message.reply_text("Your number has already been submitted.")
    r["defender_numbers"][uid] = number
    await update.message.reply_text(
        f"✅ {g['players'][uid]['name']} — number received "
        f"({len(r['defender_numbers'])}/{len(r['defenders'])})."
    )
    await maybe_resolve(g, context)


async def maybe_resolve(g, context):
    r = g.get("raid")
    if r and r["raider_number"] is not None and len(r["defender_numbers"]) == len(r["defenders"]):
        await resolve_raid(g, context)


async def resolve_raid(g, context, timed_out=False):
    r = g.get("raid")
    if not r:
        return

    cancel_timer(g)
    raider = r["raider_id"]
    attack = r["raiding_team"]
    defend = r["defending_team"]
    secret = r["raider_number"]
    result_lines = []

    # A raider who misses the deadline receives a strike. The second miss
    # removes the player from the match.
    if secret is None:
        player = g["players"][raider]
        player["misses"] = player.get("misses", 0) + 1
        if player["misses"] >= 2:
            player["status"] = "timeout_out"
            miss_result = "🚪 Second missed submission: the raider is OUT and can be replaced by the host."
        else:
            miss_result = "⚠️ First missed submission: warning issued. One more missed submission means elimination."
        g["scores"][defend] += 1
        g["revive_tokens"][defend] += 1
        result_lines.extend([
            f"⏰ TIME EXPIRED! {player['name']} did not lock a number.",
            miss_result,
            f"🏆 {team_label(g, defend)} gets 1 point."
        ])
    else:
        matches = [
            uid for uid, number in r["defender_numbers"].items()
            if number == secret
        ]
        if matches:
            g["scores"][attack] += len(matches)
            g["revive_tokens"][attack] += len(matches)
            for uid in matches:
                g["players"][uid]["status"] = "eliminated"
            result_lines.extend([
                f"🎯 NUMBER MATCHED {len(matches)} TIME(S)!",
                *[f"❌ {g['players'][uid]['name']} eliminated." for uid in matches],
                f"🏆 {team_label(g, attack)} gets {len(matches)} point(s).",
                "Raider survives."
            ])
        else:
            g["players"][raider]["status"] = "eliminated"
            g["scores"][defend] += 1
            g["revive_tokens"][defend] += 1
            result_lines.extend([
                "🛡️ NO NUMBER MATCH!",
                f"❌ Raider {g['players'][raider]['name']} eliminated.",
                f"🏆 {team_label(g, defend)} gets 1 point.",
                "Defenders who submitted survive."
            ])

        # Every defender who did not submit receives a strike.
        missing_uids = [
            uid for uid in r["defenders"]
            if uid not in r["defender_numbers"]
        ]
        if timed_out and missing_uids:
            result_lines.append("⏰ MISSED SUBMISSIONS")
            for uid in missing_uids:
                player = g["players"][uid]
                player["misses"] = player.get("misses", 0) + 1
                if player["misses"] >= 2:
                    player["status"] = "timeout_out"
                    result_lines.append(
                        f"🚪 {player['name']}: second miss, OUT and replaceable by host."
                    )
                else:
                    result_lines.append(
                        f"⚠️ {player['name']}: first miss, warning issued."
                    )

    g["raid"] = None
    await group_say(
        context, g,
        "🏁 RAID RESULT 🏁\n\n"
        + "\n".join(result_lines)
        + f"\n\n🔵 {team_label(g, 'A')}: {g['scores']['A']}"
        + f"\n🔴 {team_label(g, 'B')}: {g['scores']['B']}"
    )

    if await check_all_out(g, context):
        return

    if attack == "A":
        g["attacking"] = "B"
    else:
        g["attacking"] = "A"
        g["round"] += 1

    if g["round"] > g["rounds_total"]:
        return await finish(g, context)

    await group_say(
        context, g,
        f"➡️ NEXT RAID\nRound: {g['round']}/{g['rounds_total']}\n"
        f"⚔️ Raiding: {team_label(g, g['attacking'])}\n"
        "Captain: select a raider using /raider POSITION."
    )


async def substitute(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = get_game(update)
    if not is_group(update) or not g: return
    if not g["started"] or g["finished"] or g["paused"]:
        return await update.message.reply_text("Substitutions require a live, unpaused match.")
    if g["raid"]:
        return await update.message.reply_text("Wait until the current raid finishes.")
    team = captain_team(g, update.effective_user.id)
    if team is None:
        return await update.message.reply_text("Only a captain can substitute.")
    if len(context.args) != 2:
        return await update.message.reply_text("Usage: /substitute OUT_POSITION IN_POSITION")
    try: out_pos, in_pos = map(int, context.args)
    except ValueError: return await update.message.reply_text("Positions must be numbers.")
    roster = g["teams"][team]
    if not (1 <= out_pos <= len(roster) and 1 <= in_pos <= len(roster)):
        return await update.message.reply_text("Invalid player position.")
    out_uid, in_uid = roster[out_pos - 1], roster[in_pos - 1]
    if g["players"][out_uid]["status"] not in ("eliminated", "timeout_out"):
        return await update.message.reply_text("Outgoing player must be eliminated or out due to timeout.")
    if g["players"][in_uid]["status"] != "reserve":
        return await update.message.reply_text("Incoming player must be a reserve.")
    g["players"][in_uid]["status"] = "active"
    await update.message.reply_text(f"🔄 {g['players'][in_uid]['name']} is now active. {g['players'][out_uid]['name']} remains eliminated.")


async def members(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = get_game(update)
    if not is_group(update) or not g:
        return
    lines = ["<b>🏆 KABADDI ARENA — MEMBERS</b>"]
    eliminated = []
    for team in ("A", "B"):
        lines.append(f"\\n<b>{html.escape(team_label(g, team))}</b>")
        for pos, uid in enumerate(g["teams"][team], 1):
            player = g["players"][uid]
            name = html.escape(player["name"])
            status = player["status"]
            if status in ("eliminated", "timeout_out", "removed"):
                lines.append(f"{pos}. <s>{name}</s> — {html.escape(status.replace('_', ' ').upper())}")
            else:
                lines.append(f"{pos}. {name} — {html.escape(status.upper())}")
            if status == "eliminated":
                eliminated.append(f"• {name} ({html.escape(team_label(g, team))})")
    lines.append("\\n<b>❌ ELIMINATED PLAYERS</b>")
    lines.extend(eliminated or ["None"])
    await update.message.reply_text("\\n".join(lines), parse_mode="HTML")


async def revive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = get_game(update)
    if not is_group(update) or not g:
        return
    if not g["started"] or g["finished"] or g["raid"]:
        return await update.message.reply_text("Revival is available between raids in a live match.")
    team = captain_team(g, update.effective_user.id)
    if team is None:
        return await update.message.reply_text("Only a team captain can revive a teammate.")
    if not context.args:
        return await update.message.reply_text("Usage: /revive POSITION")
    try:
        pos = int(context.args[0])
    except ValueError:
        return await update.message.reply_text("Position must be a number.")
    if not 1 <= pos <= len(g["teams"][team]):
        return await update.message.reply_text("That player position does not exist.")
    uid = g["teams"][team][pos - 1]
    if g["players"][uid]["status"] != "eliminated":
        return await update.message.reply_text("Only a kabaddi-eliminated teammate can be revived. Timeout-out players must be replaced.")
    if g["revive_tokens"][team] < 1:
        return await update.message.reply_text("No revival token. Your team must score a point first.")
    if len(active_players(g, team)) >= MAX_ACTIVE_PLAYERS:
        return await update.message.reply_text("Your team already has 7 active players.")
    g["players"][uid]["status"] = "active"
    g["revive_tokens"][team] -= 1
    await group_say(context, g, f"♻️ KABADDI REVIVAL!\\n{g['players'][uid]['name']} returns to {team_label(g, team)}. Tokens left: {g['revive_tokens'][team]}.")


async def roster(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = get_game(update)
    if is_group(update) and g:
        await update.message.reply_text("🏆 PLAYERS ON TEAMS 🏆\n\n" + format_team(g, "A") + "\n\n" + format_team(g, "B"))


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = get_game(update)
    if is_group(update) and g:
        await update.message.reply_text(scoreboard(g))


async def pause(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = get_game(update)
    if not is_group(update) or not g: return
    if not is_host(g, update.effective_user.id):
        return await update.message.reply_text("Only the host can pause.")
    if not g["started"] or g["finished"]:
        return await update.message.reply_text("No live match to pause.")
    if g["paused"]:
        return await update.message.reply_text("Already paused.")
    g["paused"] = True
    if g["raid"]:
        await resolve_raid(g, context, timed_out=True)
        if g["finished"]: return
        g["paused"] = True
    await update.message.reply_text("⏸️ Match paused. Host: /resume")


async def resume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = get_game(update)
    if not is_group(update) or not g: return
    if not is_host(g, update.effective_user.id):
        return await update.message.reply_text("Only the host can resume.")
    if not g["paused"]:
        return await update.message.reply_text("The match is not paused.")
    g["paused"] = False
    await update.message.reply_text("▶️ Match resumed. The current attacking captain can select a raider.")


async def endgame(update: Update, context: ContextTypes.DEFAULT_TYPE):
    g = get_game(update)
    if not is_group(update) or not g: return
    if not is_host(g, update.effective_user.id):
        return await update.message.reply_text("Only the host can end the match.")
    if g["finished"]:
        return await update.message.reply_text("Match already finished.")
    g["finished"] = True
    g["raid"] = None
    cancel_timer(g)
    await update.message.reply_text(
        f"🛑 MATCH ENDED BY HOST\n\n🔵 {team_label(g, 'A')}: {g['scores']['A']}\n"
        f"🔴 {team_label(g, 'B')}: {g['scores']['B']}"
    )


def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN missing. Check .env beside main.py.")
    app = Application.builder().token(BOT_TOKEN).build()
    handlers = [
        ("start", start), ("help", help_cmd), ("newgame", newgame),
        ("join", join), ("join_a", join_a), ("join_b", join_b),
        ("addplayer", addplayer), ("removeplayer", removeplayer),
        ("replaceplayer", replaceplayer), ("sethost", sethost),
        ("members", members), ("revive", revive),
        ("teamname", teamname), ("setcaptain", setcaptain),
        ("toss", toss), ("heads", heads), ("tails", tails),
        ("raidfirst", raidfirst), ("defendfirst", defendfirst),
        ("startgame", startgame), ("raider", select_raider),
        ("raid", raid), ("substitute", substitute), ("roster", roster),
        ("status", status), ("pause", pause), ("resume", resume),
        ("endgame", endgame),
    ]
    for command, callback in handlers:
        app.add_handler(CommandHandler(command, callback))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, number_input))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.TEXT & ~filters.COMMAND, number_input))
    print("🏆 Kabaddi Arena Bot is running...")
    app.run_polling()


if __name__ == "__main__":
    main()

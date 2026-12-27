"""
LJTA (Learn Japanese Through Anime) - Kotoba quiz duels for 金 (anime bot only)

/challenge user quiz bet (user2 ... user9), up to twice a day per member:
1. The challenged members have 60 seconds to press Accept. The duel starts once all of them have
   answered, or after 60 seconds, with whoever accepted.
2. Everyone's bet is set aside, so nobody can spend 金 they've bet.
3. The bot posts the quiz command and one of the players sends it. (Kotoba ignores messages from
   bots, so this bot can't start the quiz itself.)
4. The bot follows Kotoba's own messages. When the quiz ends, the player with the most points
   gets the others' bets. If someone who isn't in the duel has even more points, they steal half.

- Equal points at the top: those players share the others' bets. All equal: everyone keeps theirs.
- Stopping the quiz counts as giving up once a player has a point: the others share that
  player's bet. Otherwise someone could answer first and stop at 1-0.
- If someone else stops it, no player scores, or the quiz never starts, everyone gets their bet
  back. The same happens to duels that were interrupted by a bot restart.
"""

import asyncio
import logging
import random
import re
import secrets
from dataclasses import dataclass
from typing import Dict, List, Optional

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands

from .economy import CannotPay, cents, now_utc, show_yen

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# SETTINGS - edit times and messages here. One line of each list is picked at random.
# {yen} is what the winner gets, {ws} and {ls} are the winner's and loser's points. Names in the
# plural ({players}, {losers}, {winners}, {thieves}) can be one name or several.
# ---------------------------------------------------------------------------
KOTOBA_ID = 251239170058616833
CHALLENGES_PER_DAY = 2   # per member, accepted or not
ACCEPT_SECONDS = 60
START_MINUTES = 3        # to send the quiz command after accepting
MAX_HOURS = 3            # a quiz that hasn't ended by then is called off

CHALLENGE_MESSAGE = (
    "{opponents}, {challenger} challenges you to a duel!\n"
    "Quiz: `{command}`\nBet: {bet} each, winner takes all\n"
    "You have {seconds} seconds to accept."
)
GROUP_CHALLENGE_MESSAGE = (
    "{opponents}, {challenger} challenges you all to a battle!\n"
    "Quiz: `{command}`\nBet: {bet} each, winner takes all\n"
    "You have {seconds} seconds to accept. The battle starts with everyone who does."
)

START_LINES = [
    "Blades are drawn. {challenger} and {opponent} face each other for {yen}, and only one will leave undefeated.",
    "The wind falls silent. {challenger} and {opponent} bow, and {yen} lies between them.",
    "Under a pale moon, {challenger} and {opponent} cross swords. The prize is {yen}, and there is no turning back.",
    "Kanji against kanji, nerve against nerve. {challenger} and {opponent} fight for {yen}!",
    "The crowd holds its breath as {challenger} and {opponent} step into the ring. {yen} is on the line!",
]
GROUP_START_LINES = [
    "{count} warriors enter, one champion leaves. {players} fight for {yen}!",
    "The gates of the arena slam shut behind {players}. {yen} awaits the strongest.",
    "No allies, no mercy. {players} draw their blades for {yen}.",
    "A storm gathers over {players}. When it clears, one of them will be {yen} richer.",
    "The war drums sound! {players} charge into battle for {yen}.",
]
START_RULES = (
    "One of you, copy this and send it here to start the quiz (Kotoba only listens to people):\n"
    "```\n{command}\n```\n"
    "Most points when the quiz ends wins. Stopping the quiz counts as giving up. "
    "Anyone outside the duel who scores more than all of you steals half the prize."
)

WIN_LINES = [
    "The dust settles. {winner} has defeated {loser}, {ws} to {ls}, and walks away with {yen}!",
    "One flawless stroke, and {loser} is defeated! {winner} wins {ws} to {ls} and claims {yen} beneath the falling petals.",
    "{loser} fought with honor but was defeated by {winner}, {ws} to {ls}. To the victor go the spoils: {yen}!",
    "{winner} drew their blade first. {loser} has been utterly defeated, {ws} to {ls}, and pays {yen} in tribute.",
    "All hail {winner}! {loser} was defeated {ws} to {ls}, and their {yen} now belongs to the champion.",
]
GROUP_WIN_LINES = [
    "The battlefield falls silent. {winner} has defeated {losers} with {ws} points and walks away with {yen}!",
    "One blade against many, and the many were defeated. {winner} outlasted {losers} with {ws} points and claims {yen}!",
    "{winner} stands alone among the fallen. {losers} were defeated, and {yen} changes hands.",
    "Legends will speak of this day. With {ws} points, {winner} defeated {losers} and seized {yen}!",
    "Kneel, {losers}: you have been defeated. {winner} rules this arena with {ws} points and a purse of {yen}.",
]
STEAL_LINES = [   # {ts}: the thief's points, {stolen}: what they get, {left}: what's left for the winner
    "A shadow slips through the arena. {winners} defeated {losers}, but {thieves} outscored everyone with {ts} points "
    "and vanished with {stolen}! Only {left} of the prize is left.",
    "Nobody invited {thieves}. {winners} defeated {losers} and reached for the prize, only to find {stolen} of it gone. "
    "{ts} points, no bet, no mercy. {left} remains.",
    "Plot twist! While {winners} defeated {losers}, a ronin was watching from the trees. {thieves} struck with {ts} points "
    "and rode off with {stolen}, leaving {left} behind.",
    "Steel rang, {losers} fell defeated, and {winners} reached for the gold. Then {thieves} strolled past with {ts} points "
    "and half the prize. {stolen} stolen, {left} left.",
    "The greatest warrior today was never in the duel. {winners} defeated {losers}, but {thieves} humbled them all with "
    "{ts} points and took {stolen} as tribute. That leaves {left} for {winners}.",
]
SHARED_WIN_MESSAGE = "{winners} finished level with {ws} points each. Together they defeated {losers} and share {yen}."
DRAW_MESSAGE = "{players} are evenly matched with {ws} points each. Nobody was defeated, and everyone keeps their bet."
FORFEIT_MESSAGE = "{loser} stopped the quiz and fled the battlefield, defeated by their own hand. {winners} takes {yen}!"
GROUP_FORFEIT_MESSAGE = "{loser} stopped the quiz and fled the battlefield, defeated by their own hand. {winners} share their {yen}!"
CALLED_OFF_MESSAGE = "The duel between {players} is off: {reason} Everyone gets their {bet} back."

NOT_QUIZZES = {"stop", "save", "load", "search", "leaderboard", "lb", "stats", "review", "reviewme", "help", "delete"}


def normalize(command: str) -> str:
    return " ".join(command.lower().split())


def quiz_command(text: str) -> str:
    """The Kotoba command to send, from what was typed ('k!q n3 20' or just 'n3 20').
    Raises ValueError with a message for the member."""
    text = " ".join(text.split())
    words = text.split(" ")
    if words[0].lower() in ("k!q", "k!quiz"):
        words = words[1:]
    if not words or not words[0] or words[0].lower() in NOT_QUIZZES or words[0].lower().startswith("k!"):
        raise ValueError("That isn't a quiz. Try something like `k!q n3 20`, with the decks and the points to play to.")
    command = " ".join(["k!q", *words])
    if len(command) > 200 or "`" in command or "@" in command or "<" in command:
        raise ValueError("That quiz command has characters I can't use, or is too long.")
    return command


def names(ids) -> str:
    """<@1>, <@2> and <@3>"""
    mentions = [f"<@{i}>" for i in ids]
    return mentions[0] if len(mentions) == 1 else ", ".join(mentions[:-1]) + " and " + mentions[-1]


def share(total: int, ids) -> Dict[int, int]:
    """Split hundredths of ¥ evenly; what can't be split goes to the first ones."""
    each, rest = divmod(total, len(ids)) if ids else (0, 0)
    return {i: each + (n < rest) for n, i in enumerate(ids)}


def pings(ids) -> discord.AllowedMentions:
    return discord.AllowedMentions(everyone=False, roles=False, users=[discord.Object(i) for i in ids])


@dataclass
class Duel:
    id: str
    channel_id: int
    players: List[int]       # member IDs, the challenger first
    command: str
    bet: int                 # each player's, in ¥
    sent: bool = False       # one of them sent the command
    running: bool = False    # Kotoba started the quiz
    timer: Optional[asyncio.Task] = None

    @property
    def key(self) -> str:
        return f"duel:{self.id}"


class ChallengeView(discord.ui.View):
    """Accept / Decline, for the challenged members only."""

    def __init__(self, cog: "DuelCog", channel, challenger: int, opponents: List[int], command: str, bet: int):
        super().__init__(timeout=None)   # discord.py's own timeout starts over with every click
        self.cog, self.channel, self.challenger, self.command, self.bet = cog, channel, challenger, command, bet
        self.waiting, self.accepted, self.declined = list(opponents), [], []
        self.text = (CHALLENGE_MESSAGE if len(opponents) == 1 else GROUP_CHALLENGE_MESSAGE).format(
            opponents=names(opponents), challenger=names([challenger]), command=command, bet=show_yen(cents(bet)),
            seconds=ACCEPT_SECONDS)
        self.note = ""
        self.message: Optional[discord.Message] = None
        self.timer: Optional[asyncio.Task] = None
        self.editing = asyncio.Lock()

    @property
    def members(self) -> List[int]:
        """Everyone who's still part of it."""
        return [self.challenger, *self.waiting, *self.accepted]

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id in self.waiting:
            return True
        answered = interaction.user.id in self.accepted + self.declined
        await interaction.response.send_message("You've already answered." if answered else "This challenge isn't for you.", ephemeral=True)
        return False

    @discord.ui.button(label="Accept", style=discord.ButtonStyle.success)
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        balance = await self.cog.economy.balance_of(str(interaction.user.id))
        if balance < cents(self.bet):
            await interaction.followup.send(f"You don't have enough 金 for this bet: you have {show_yen(balance)}.", ephemeral=True)
            return
        await self.answer(interaction.user.id, self.accepted)

    @discord.ui.button(label="Decline", style=discord.ButtonStyle.secondary)
    async def decline(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        await self.answer(interaction.user.id, self.declined)

    async def answer(self, member_id: int, group: List[int]):
        if self.is_finished() or member_id not in self.waiting:   # e.g. a double click
            return
        self.waiting.remove(member_id)
        group.append(member_id)
        if self.waiting:
            await self.show()
        else:
            await self.finish()

    async def run_out(self):
        await asyncio.sleep(ACCEPT_SECONDS)
        self.timer = None   # (so finishing doesn't cancel this task)
        await self.finish()

    async def finish(self):
        """Everyone answered or time is up: start with whoever accepted."""
        if self.is_finished():
            return
        self.stop()
        if self.timer:
            self.timer.cancel()
        try:
            if self.accepted:
                self.note = await self.cog.start(self.channel, [self.challenger, *self.accepted], self.command, self.bet)
            else:
                self.note = "Nobody accepted in time." if self.waiting else "There's no duel."
        except CannotPay as e:
            self.note = str(e)
        except Exception:
            logger.exception(f"[Duels] Couldn't start the duel of {self.challenger}")
            self.note = "Something went wrong, so there's no duel."
        finally:
            self.cog.asking.pop(self.channel.id, None)
        await self.show()

    async def show(self):
        """Bring the message up to date: who answered, and the buttons while it's open."""
        async with self.editing:
            lines = [f"{label}: {names(ids)}" for label, ids in (("Accepted", self.accepted), ("Declined", self.declined)) if ids]
            if self.note:
                lines.append(self.note)
            if self.message is not None:
                try:
                    await self.message.edit(content="\n".join([self.text, "", *lines]), view=None if self.is_finished() else self)
                except discord.HTTPException:
                    pass


class DuelCog(commands.Cog):
    """/challenge"""

    def __init__(self, bot):
        self.bot = bot
        self.duels: Dict[int, Duel] = {}             # channel ID -> its duel (Kotoba runs one quiz per channel)
        self.asking: Dict[int, ChallengeView] = {}   # channel ID -> the challenge waiting for answers there

    @property
    def economy(self):
        return self.bot.get_cog("EconomyCog")

    async def cog_load(self):
        self.recovery = asyncio.create_task(self.return_old_bets())

    async def cog_unload(self):
        self.recovery.cancel()
        for waiting in [*self.duels.values(), *self.asking.values()]:
            if waiting.timer:
                waiting.timer.cancel()

    # ---------------- bets ----------------
    # A duel's bets are ledger entries with the same key: minus the bet for each player. Winning
    # turns a player's entry into what they gained (a thief gets a new one), and calling the duel
    # off deletes them all. While a duel is open, yen_settings has an "open_duel:<id>" entry.

    async def return_old_bets(self):
        """After a restart: duels that were still open are called off."""
        await self.bot.wait_until_ready()
        if self.economy is None:
            return
        async with aiosqlite.connect(self.economy.db_path) as db:
            async with db.execute("SELECT key, value FROM yen_settings WHERE key LIKE 'open_duel:%'") as cur:
                rows = await cur.fetchall()
        for key, value in rows:
            channel_id, bet, *players = (int(part) for part in value.split(","))
            await self.call_off(Duel(key.split(":", 1)[1], channel_id, players, "", bet), "I was restarted.")

    async def place_bets(self, duel: Duel) -> List[int]:
        """Set everyone's bet aside. Players who can't pay any more are left out, and returned.
        Raises CannotPay if that leaves no duel."""
        economy = self.economy
        await economy.set_setting(f"open_duel:{duel.id}", ",".join(map(str, (duel.channel_id, duel.bet, *duel.players))))
        missing = []
        async with economy.lock:
            for player in duel.players:
                try:
                    await economy._spend(str(player), duel.key, duel.bet)
                except CannotPay:
                    missing.append(player)
        if duel.players[0] in missing or len(duel.players) - len(missing) < 2:
            await self.finish_bets(duel, None)
            raise CannotPay(f"{show_yen(cents(duel.bet))} is more than {names(missing)} can pay now, so the duel is off.")
        duel.players = [player for player in duel.players if player not in missing]
        return missing

    async def finish_bets(self, duel: Duel, gains: Optional[Dict[int, int]]):
        """gains: what each winner (or thief) gets on top of their own bet, in hundredths of ¥.
        None gives everyone their bet back."""
        async with aiosqlite.connect(self.economy.db_path) as db:
            if gains is None:
                await db.execute("DELETE FROM yen_ledger WHERE key = ?", (duel.key,))
            else:
                await db.executemany(
                    """INSERT INTO yen_ledger (user_id, key, amount, created_at) VALUES (?, ?, ?, ?)
                       ON CONFLICT (user_id, key) DO UPDATE SET amount = excluded.amount, created_at = excluded.created_at""",
                    [(str(member), duel.key, amount, now_utc().isoformat()) for member, amount in gains.items()])
            await db.execute("DELETE FROM yen_settings WHERE key = ?", (f"open_duel:{duel.id}",))
            await db.commit()

    # ---------------- a duel from start to end ----------------

    async def start(self, channel, players: List[int], command: str, bet: int) -> str:
        """Set the bets aside and post the quiz command. Returns a note for the challenge message;
        raises CannotPay."""
        duel = Duel(secrets.token_hex(8), channel.id, players, command, bet)
        self.duels[channel.id] = duel
        try:
            missing = await self.place_bets(duel)
        except Exception:
            self.close(duel)
            raise
        prize = show_yen(cents(bet) * (len(duel.players) - 1))
        if len(duel.players) == 2:
            line = random.choice(START_LINES).format(challenger=names(duel.players[:1]), opponent=names(duel.players[1:]), yen=prize)
        else:
            line = random.choice(GROUP_START_LINES).format(players=names(duel.players), count=len(duel.players), yen=prize)
        try:
            await channel.send(f"{line}\n\n{START_RULES.format(command=command)}", allowed_mentions=pings(duel.players))
        except discord.HTTPException:
            self.close(duel)
            await self.finish_bets(duel, None)
            raise CannotPay("I can't write in this channel, so the duel is off.")
        self.set_timer(duel, START_MINUTES * 60, f"nobody started the quiz within {START_MINUTES} minutes.")
        return "The duel is on!" + (f" The bet is more than {names(missing)} can pay now, so they're left out." if missing else "")

    def set_timer(self, duel: Duel, seconds: float, reason: str):
        """Call the duel off after this long, unless it moves on first."""
        async def expire():
            await asyncio.sleep(seconds)
            duel.timer = None   # (so ending the duel doesn't cancel this task)
            await self.call_off(duel, reason)
        if duel.timer:
            duel.timer.cancel()
        duel.timer = asyncio.create_task(expire())

    def close(self, duel: Duel) -> bool:
        """Take the duel off the list. False if it had already ended."""
        if duel.timer:
            duel.timer.cancel()
        if self.duels.get(duel.channel_id) is duel:
            del self.duels[duel.channel_id]
            return True
        return False

    async def say(self, duel: Duel, text: str, ping=()):
        channel = self.bot.get_channel(duel.channel_id)
        if channel is not None:
            try:
                await channel.send(text, allowed_mentions=pings(ping))
            except discord.HTTPException as e:
                logger.warning(f"[Duels] Can't post in {duel.channel_id}: {e}")

    async def call_off(self, duel: Duel, reason: str):
        self.close(duel)
        await self.finish_bets(duel, None)
        await self.say(duel, CALLED_OFF_MESSAGE.format(players=names(duel.players), reason=reason, bet=show_yen(cents(duel.bet))))

    async def quiz_ended(self, duel: Duel, embed: discord.Embed):
        """Kotoba's final message for this duel's quiz: decide who won."""
        if not self.close(duel):
            return
        description = embed.description or ""
        final = next((field.value for field in embed.fields if field.name == "Final Scores"), "") or ""
        points = {int(user): int(score) for user, score in re.findall(r"<@!?(\d+)> has (-?\d+) points?", final)}
        score = {player: points.get(player, 0) for player in duel.players}
        stopped = re.match(r"<@!?(\d+)> asked me to stop", description)
        stopper = int(stopped.group(1)) if stopped else None
        if not any(score.values()):
            return await self.call_off(duel, "none of them scored a point.")
        if stopped and stopper not in score:
            return await self.call_off(duel, "someone else stopped the quiz.")
        if "had an error" in description:
            return await self.call_off(duel, "Kotoba had an error.")

        best, thieves = max(score.values()), []
        if stopped:
            losers = [stopper]
            winners = [player for player in duel.players if player != stopper]
        else:
            winners = [player for player in duel.players if score[player] == best]
            losers = [player for player in duel.players if player not in winners]
            top = max(points.values())
            if losers and top > best:
                thieves = [member for member, their_points in points.items() if their_points == top]
        prize = cents(duel.bet) * len(losers)
        stolen = prize // 2 if thieves else 0
        await self.finish_bets(duel, {**share(prize - stolen, winners), **share(stolen, thieves)} if losers else None)

        if not losers:
            text = DRAW_MESSAGE
        elif stopped:
            text = FORFEIT_MESSAGE if len(winners) == 1 else GROUP_FORFEIT_MESSAGE
        elif thieves:
            text = random.choice(STEAL_LINES)
        elif len(winners) > 1:
            text = SHARED_WIN_MESSAGE
        else:
            text = random.choice(WIN_LINES if len(duel.players) == 2 else GROUP_WIN_LINES)
        text = text.format(
            players=names(duel.players), winner=names(winners[:1]), winners=names(winners), loser=names(losers[:1] or winners[:1]),
            losers=names(losers or winners), thieves=names(thieves or winners), ws=best, ls=score[losers[0]] if losers else best,
            ts=max(points.values()), yen=show_yen(prize), stolen=show_yen(stolen), left=show_yen(prize - stolen))
        ranking = sorted(set(duel.players) | set(thieves), key=lambda member: -points.get(member, 0))
        if len(ranking) > 2:
            text += "\n\nPoints: " + ", ".join(f"<@{member}> {points.get(member, 0)}" for member in ranking)
        await self.say(duel, text, ping=[*duel.players, *thieves])
        logger.info(f"[Duels] {duel.id}: bet {duel.bet}, points {points}, winners {winners}, thieves {thieves}")

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        duel = self.duels.get(message.channel.id)
        if duel is None:
            return
        if message.author.id in duel.players and not duel.running:
            # "k!quiz n3 20" and "k!q n3 20" are the same command
            if normalize(re.sub(r"^k!quiz\b", "k!q", message.content.strip(), flags=re.IGNORECASE)) == normalize(duel.command):
                duel.sent = True
        elif message.author.id == KOTOBA_ID and message.embeds:
            embed = message.embeds[0]
            title = embed.title or ""
            if not duel.running and duel.sent and title.startswith("Quiz Starting"):
                duel.running = True
                self.set_timer(duel, MAX_HOURS * 3600, f"the quiz didn't end within {MAX_HOURS} hours.")
            elif duel.running and title.endswith(" Ended"):
                await self.quiz_ended(duel, embed)

    # ---------------- command ----------------

    def why_not(self, interaction: discord.Interaction, opponents: List[discord.Member]) -> Optional[str]:
        """What stops this challenge, before looking at anyone's 金."""
        me = interaction.user
        if self.economy is None or not self.economy.runs_in(interaction.guild):
            return "金 isn't available in this server."
        if any(member.bot for member in opponents):
            return "You can't duel a bot."
        if me in opponents:
            return "You can't duel yourself."
        if interaction.channel_id in self.duels or interaction.channel_id in self.asking:
            return "There's already a duel or challenge going on in this channel."
        busy = {i for duel in self.duels.values() for i in duel.players} | {i for view in self.asking.values() for i in view.members}
        if me.id in busy:
            return "You're already in a duel or challenge."
        taken = [member.id for member in opponents if member.id in busy]
        return f"Already in another duel or challenge: {names(taken)}." if taken else None

    async def cannot_afford(self, me: int, opponents: List[int], bet: int) -> Optional[str]:
        balance = await self.economy.balance_of(str(me))
        if balance < cents(bet):
            return f"You don't have enough 金 for that bet: you have {show_yen(balance)}."
        poor = [i for i in opponents if await self.economy.balance_of(str(i)) < cents(bet)]
        return f"Not enough 金 for that bet: {names(poor)}." if poor else None

    async def use_turn(self, member: discord.Member) -> Optional[str]:
        """Count this challenge towards today's limit: a 0¥ ledger entry. None if they've used them all."""
        today = await self.economy.local_today(str(member.id), str(member.guild.id))
        for n in range(1, CHALLENGES_PER_DAY + 1):
            key = f"challenge:{today}:{n}"
            if await self.economy.award(str(member.id), key, 0):
                return key
        return None

    @app_commands.command(name="challenge", description="Duel members in a Kotoba quiz for 金: the winner takes the others' bets")
    @app_commands.guild_only()
    @app_commands.describe(
        user="Who to challenge",
        quiz="The Kotoba quiz, e.g. k!q 3k+j2k+2k+hard 50 font=1 atl=10 nd",
        bet="How many ¥ each of you bets",
        **{f"user{n}": "Another member to challenge" for n in range(2, 10)},
    )
    async def challenge(self, interaction: discord.Interaction, user: discord.Member, quiz: str, bet: app_commands.Range[int, 1],
                        user2: Optional[discord.Member] = None, user3: Optional[discord.Member] = None,
                        user4: Optional[discord.Member] = None, user5: Optional[discord.Member] = None,
                        user6: Optional[discord.Member] = None, user7: Optional[discord.Member] = None,
                        user8: Optional[discord.Member] = None, user9: Optional[discord.Member] = None):
        me, channel = interaction.user, interaction.channel
        everyone = [member for member in (user, user2, user3, user4, user5, user6, user7, user8, user9) if member is not None]
        opponents = list(dict.fromkeys(member.id for member in everyone))   # (each one once)
        problem = self.why_not(interaction, everyone)
        if problem is None:
            try:
                command = quiz_command(quiz)
            except ValueError as e:
                problem = str(e)
        if problem is None:
            view = self.asking[channel.id] = ChallengeView(self, channel, me.id, opponents, command, bet)
            turn = None
            try:
                problem = await self.cannot_afford(me.id, opponents, bet)
                if problem is None:
                    turn = await self.use_turn(me)
                    if turn is None:
                        problem = f"You've already used `/challenge` {CHALLENGES_PER_DAY} times today."
                if problem is None:
                    await interaction.response.send_message(view.text, view=view, allowed_mentions=pings(opponents))
                    view.message = await interaction.original_response()
                    if view.accepted or view.declined:   # someone was quicker than that
                        await view.show()
                    if not view.is_finished():
                        view.timer = asyncio.create_task(view.run_out())
                    return
            except Exception:
                view.stop()
                if turn:
                    await self.economy.take_back(str(me.id), turn)
                self.asking.pop(channel.id, None)
                raise
            self.asking.pop(channel.id, None)
        await interaction.response.send_message(problem, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot):
    await bot.add_cog(DuelCog(bot))

"""
LJTA (Learn Japanese Through Anime) - Kotoba quiz duels for 金 (anime bot only)

/challenge user quiz bet:
1. The challenged member has 60 seconds to press Accept.
2. Both bets are set aside, so nobody can spend 金 they've bet.
3. The bot posts the quiz command and one of the two sends it. (Kotoba ignores messages from
   bots, so this bot can't start the quiz itself.)
4. The bot follows Kotoba's own messages. When the quiz ends, whoever of the two has more
   points gets the other's bet.

Stopping the quiz counts as giving up once one of them has a point; otherwise someone could
answer first and stop at 1-0. If someone else stops it, neither scores, it's a tie, or the quiz
never starts, both get their bet back. The same happens to duels that were interrupted by a bot restart.
Other people can answer too, but only the two duelists' points count.
"""

import asyncio
import logging
import random
import re
import secrets
from dataclasses import dataclass
from typing import Dict, Optional

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands

from .economy import CannotPay, cents, now_utc, show_yen

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# SETTINGS - edit times and messages here.
# {winner} and {loser} are the members, {ws} and {ls} their points, {yen} the bet.
# ---------------------------------------------------------------------------
KOTOBA_ID = 251239170058616833
ACCEPT_SECONDS = 60
START_MINUTES = 3        # to send the quiz command after accepting
MAX_HOURS = 3            # a quiz that hasn't ended by then is called off

CHALLENGE_MESSAGE = (
    "⚔️ {opponent}, {challenger} challenges you to a duel!\n"
    "Quiz: `{command}`\nBet: {yen} each, winner takes all\n"
    "You have {seconds} seconds to accept."
)
START_MESSAGE = (
    "⚔️ The duel is on: {challenger} vs {opponent} for {yen}!\n"
    "One of you, copy this and send it here to start the quiz (Kotoba only listens to people):\n"
    "```\n{command}\n```\n"
    "Most points when the quiz ends wins. Stopping the quiz counts as giving up."
)
WIN_MESSAGES = [
    "⚔️ The dust settles. {winner} has defeated {loser}, {ws} to {ls}, and walks away with {yen}!",
    "🌸 One flawless stroke, and {loser} is defeated! {winner} wins {ws} to {ls} and claims {yen} beneath the falling petals.",
    "🐉 {loser} fought with honor but was defeated by {winner}, {ws} to {ls}. To the victor go the spoils: {yen}!",
    "🔥 {winner} drew their blade first. {loser} has been utterly defeated, {ws} to {ls}, and pays {yen} in tribute.",
    "👑 All hail {winner}! {loser} was defeated {ws} to {ls}, and their {yen} now belongs to the champion.",
]
FORFEIT_MESSAGE = "🏳️ {loser} laid down their sword and stopped the quiz. {winner} has defeated them without a final blow and takes {yen}!"
DRAW_MESSAGE = "🤝 {ws} to {ls}: {winner} and {loser} are evenly matched, and neither was defeated. Both keep their {yen}."
CALLED_OFF_MESSAGE = "The duel between {challenger} and {opponent} is off: {reason} Both get their {yen} back."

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


@dataclass
class Duel:
    id: str
    channel_id: int
    challenger: int
    opponent: int
    command: str
    bet: int
    sent: bool = False       # one of them sent the command
    running: bool = False    # Kotoba started the quiz
    timer: Optional[asyncio.Task] = None

    @property
    def key(self) -> str:
        return f"duel:{self.id}"

    @property
    def players(self):
        return (self.challenger, self.opponent)


class ChallengeView(discord.ui.View):
    """Accept / Decline, for the challenged member only."""

    def __init__(self, cog: "DuelCog", challenger: discord.Member, opponent: discord.Member, command: str, bet: int):
        super().__init__(timeout=ACCEPT_SECONDS)
        self.cog, self.challenger, self.opponent, self.command, self.bet = cog, challenger, opponent, command, bet
        self.message: Optional[discord.Message] = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.opponent.id:
            return True
        await interaction.response.send_message(f"Only {self.opponent.mention} can answer this challenge.", ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())
        return False

    async def on_error(self, interaction: discord.Interaction, error: Exception, item):
        logger.error(f"[Duels] Challenge of {self.challenger.id} to {self.opponent.id} failed", exc_info=error)
        await self.close("❌ Something went wrong, so there's no duel.")

    async def close(self, note: str):
        """Take the buttons off and say how it ended."""
        self.stop()
        self.cog.asking.discard(self.challenger.id)
        self.cog.asking.discard(self.opponent.id)
        if self.message is not None:
            try:
                await self.message.edit(content=f"{self.message.content}\n\n{note}", view=None)
            except discord.HTTPException:
                pass

    @discord.ui.button(label="Accept", emoji="⚔️", style=discord.ButtonStyle.success)
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        if self.is_finished():   # e.g. a double click
            return
        self.stop()
        try:
            await self.cog.start(interaction.channel, self.challenger, self.opponent, self.command, self.bet)
        except CannotPay as e:
            await self.close(f"❌ {e}")
        else:
            await self.close("✅ Accepted!")

    @discord.ui.button(label="Decline", style=discord.ButtonStyle.secondary)
    async def decline(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        if not self.is_finished():
            await self.close(f"{self.opponent.mention} declined.")

    async def on_timeout(self):
        await self.close(f"⌛ {self.opponent.mention} didn't answer in time.")


class DuelCog(commands.Cog):
    """/challenge"""

    def __init__(self, bot):
        self.bot = bot
        self.duels: Dict[int, Duel] = {}   # channel ID -> its duel (Kotoba runs one quiz per channel)
        self.asking: set = set()           # members in a challenge that hasn't been answered yet

    @property
    def economy(self):
        return self.bot.get_cog("EconomyCog")

    async def cog_load(self):
        self.recovery = asyncio.create_task(self.return_old_bets())

    async def cog_unload(self):
        self.recovery.cancel()
        for duel in self.duels.values():
            if duel.timer:
                duel.timer.cancel()

    # ---------------- bets ----------------
    # A duel's bets are two ledger entries with the same key, minus the bet for each player.
    # Winning turns the winner's into plus the bet; calling the duel off deletes both. While a
    # duel is open, yen_settings has an "open_duel:<id>" entry with where it is.

    async def return_old_bets(self):
        """After a restart: duels that were still open are called off."""
        await self.bot.wait_until_ready()
        if self.economy is None:
            return
        async with aiosqlite.connect(self.economy.db_path) as db:
            async with db.execute("SELECT key, value FROM yen_settings WHERE key LIKE 'open_duel:%'") as cur:
                rows = await cur.fetchall()
        for key, value in rows:
            channel_id, challenger, opponent, bet = (int(part) for part in value.split(","))
            await self.call_off(Duel(key.split(":", 1)[1], channel_id, challenger, opponent, "", bet), "I was restarted.")

    async def place_bets(self, duel: Duel):
        """Both or neither. Raises CannotPay, naming who can't afford it."""
        economy = self.economy
        async with economy.lock:
            paid = []
            try:
                for player in duel.players:
                    await economy._spend(str(player), duel.key, duel.bet)
                    paid.append(player)
            except CannotPay:
                for other in paid:
                    await economy.take_back(str(other), duel.key)
                raise CannotPay(f"<@{player}> doesn't have {show_yen(cents(duel.bet))} any more, so the duel is off.")
        await economy.set_setting(f"open_duel:{duel.id}", f"{duel.channel_id},{duel.challenger},{duel.opponent},{duel.bet}")

    async def finish_bets(self, duel: Duel, winner: Optional[int]):
        """Pay the winner, or give both their bet back."""
        async with aiosqlite.connect(self.economy.db_path) as db:
            if winner is None:
                await db.execute("DELETE FROM yen_ledger WHERE key = ?", (duel.key,))
            else:
                await db.execute("UPDATE yen_ledger SET amount = ?, created_at = ? WHERE key = ? AND user_id = ?",
                                 (cents(duel.bet), now_utc().isoformat(), duel.key, str(winner)))
            await db.execute("DELETE FROM yen_settings WHERE key = ?", (f"open_duel:{duel.id}",))
            await db.commit()

    # ---------------- a duel from start to end ----------------

    async def start(self, channel, challenger: discord.Member, opponent: discord.Member, command: str, bet: int):
        """After Accept: set both bets aside and post the quiz command. Raises CannotPay."""
        if channel.id in self.duels:
            raise CannotPay("Another duel is already going on in this channel.")
        duel = Duel(secrets.token_hex(8), channel.id, challenger.id, opponent.id, command, bet)
        self.duels[channel.id] = duel
        try:
            await self.place_bets(duel)
        except CannotPay:
            del self.duels[channel.id]
            raise
        try:
            await channel.send(START_MESSAGE.format(
                challenger=challenger.mention, opponent=opponent.mention, yen=show_yen(cents(bet)), command=command),
                allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[challenger, opponent]))
        except discord.HTTPException:
            self.close(duel)
            await self.finish_bets(duel, None)
            raise CannotPay("I can't write in this channel, so the duel is off.")
        self.set_timer(duel, START_MINUTES * 60, f"nobody started the quiz within {START_MINUTES} minutes.")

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

    async def say(self, duel: Duel, text: str, ping: bool = False):
        channel = self.bot.get_channel(duel.channel_id)
        if channel is not None:
            users = [discord.Object(player) for player in duel.players] if ping else []
            try:
                await channel.send(text, allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=users))
            except discord.HTTPException as e:
                logger.warning(f"[Duels] Can't post in {duel.channel_id}: {e}")

    async def call_off(self, duel: Duel, reason: str):
        self.close(duel)
        await self.finish_bets(duel, None)
        await self.say(duel, CALLED_OFF_MESSAGE.format(
            challenger=f"<@{duel.challenger}>", opponent=f"<@{duel.opponent}>", reason=reason, yen=show_yen(cents(duel.bet))))

    async def quiz_ended(self, duel: Duel, embed: discord.Embed):
        """Kotoba's final message for this duel's quiz: decide who won."""
        if not self.close(duel):
            return
        description = embed.description or ""
        final = next((field.value for field in embed.fields if field.name == "Final Scores"), "") or ""
        points = {int(user): int(score) for user, score in re.findall(r"<@!?(\d+)> has (-?\d+) points?", final)}
        a, b = duel.players
        score = {player: points.get(player, 0) for player in duel.players}
        stopped = re.match(r"<@!?(\d+)> asked me to stop", description)
        stopper = int(stopped.group(1)) if stopped else None
        yen = show_yen(cents(duel.bet))

        if not any(score.values()):
            await self.call_off(duel, "neither of them scored a point.")
            return
        elif stopper in duel.players:
            winner = b if stopper == a else a
            text = FORFEIT_MESSAGE
        elif stopped:
            await self.call_off(duel, "someone else stopped the quiz.")
            return
        elif "had an error" in description:
            await self.call_off(duel, "Kotoba had an error.")
            return
        elif score[a] == score[b]:
            winner, text = None, DRAW_MESSAGE
        else:
            winner, text = max(duel.players, key=score.get), random.choice(WIN_MESSAGES)
        await self.finish_bets(duel, winner)
        first = winner if winner is not None else a
        second = b if first == a else a
        await self.say(duel, text.format(winner=f"<@{first}>", loser=f"<@{second}>", ws=score[first], ls=score[second], yen=yen), ping=True)
        logger.info(f"[Duels] {duel.id}: {score}, winner {winner}, bet {duel.bet}")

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

    @app_commands.command(name="challenge", description="Duel another member in a Kotoba quiz for 金: the winner takes the loser's bet")
    @app_commands.guild_only()
    @app_commands.describe(
        user="Who to challenge",
        quiz="The Kotoba quiz, e.g. k!q 3k+j2k+2k+hard 50 font=1 atl=10 nd",
        bet="How many ¥ each of you bets",
    )
    async def challenge(self, interaction: discord.Interaction, user: discord.Member, quiz: str, bet: app_commands.Range[int, 1]):
        economy, me = self.economy, interaction.user
        problem = None
        if economy is None or not economy.runs_in(interaction.guild):
            problem = "金 isn't available in this server."
        elif user.bot or user.id == me.id:
            problem = "You can't duel a bot." if user.bot else "You can't duel yourself."
        elif interaction.channel_id in self.duels:
            problem = "There's already a duel going on in this channel."
        else:
            busy = self.asking | {player for duel in self.duels.values() for player in duel.players}
            if me.id in busy or user.id in busy:
                problem = "You're already in a duel or challenge." if me.id in busy else f"{user.mention} is already in a duel or challenge."
        if problem is None:
            try:
                command = quiz_command(quiz)
            except ValueError as e:
                problem = str(e)
        if problem is None:
            for member in (me, user):
                balance = await economy.balance_of(str(member.id))
                if balance < cents(bet):
                    who = "You don't" if member.id == me.id else f"{member.mention} doesn't"
                    problem = f"{who} have enough 金 for that bet" + (f": you have {show_yen(balance)}." if member.id == me.id else ".")
                    break
        if problem:
            await interaction.response.send_message(problem, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            return
        view = ChallengeView(self, me, user, command, bet)
        self.asking |= {me.id, user.id}
        try:
            await interaction.response.send_message(
                CHALLENGE_MESSAGE.format(opponent=user.mention, challenger=me.mention, command=command,
                                         yen=show_yen(cents(bet)), seconds=ACCEPT_SECONDS),
                view=view, allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[user]))
            view.message = await interaction.original_response()
        except discord.HTTPException:
            self.asking -= {me.id, user.id}
            raise


async def setup(bot):
    await bot.add_cog(DuelCog(bot))

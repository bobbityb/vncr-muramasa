"""
LJTA (Learn Japanese Through Anime) - more things to pay for with 金 (anime bot only)

- /emoji: add an emoji of your choice to the server. The picture is resized if needed.
- /japanese_only: for 24 hours, the bot deletes someone's messages unless they're in Japanese.
- /cure: ends that early. It's not mentioned in the shop.

The other prices are in shop.py. The bot needs Create Expressions (/emoji) and Manage Messages
(/japanese_only).
"""

import asyncio
import io
import logging
import random
import re
import secrets
from datetime import datetime, timedelta
from typing import Dict, Optional, Tuple

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands

from .economy import CannotPay, cents, now_utc, show_yen
from .shop import EMOJI_YEN, JAPANESE_ONLY_HOURS, JAPANESE_ONLY_YEN, ShopCog, pings

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# SETTINGS
# ---------------------------------------------------------------------------
CURE_YEN = 5
FEW_LETTERS = 4                         # this many letters that aren't Japanese are always fine ("ok", "lol")

EMOJI_MESSAGE = "{user} paid {yen} for a new server emoji: {emoji} `:{name}:`"
CURSE_MESSAGE = "{user} cursed {target}, who can only write in Japanese until {time}. 頑張って！"
CURSE_SELF_MESSAGE = "{user} cursed themselves and can only write in Japanese until {time}. 頑張って！"
CURE_MESSAGE = "{user} cured {target}, who can write in any language again!"
CURE_SELF_MESSAGE = "{user} found a cure and can write in any language again!"
# When a message is deleted, like a kindergarten teacher. One is picked at random, never the same twice in a row.
SCOLDINGS = [
    "こらっ！{target}ちゃん、英語はダメでしょ！日本語で書きなさい！",
    "{target}ちゃん、ダメダメ！先生とお約束したよね？ちゃんと日本語で言いなさい。",
    "あらあら、{target}ちゃん、また英語？メッ！日本語でお話ししなさい。",
    "ブッブー！その英語は没収です。{target}ちゃん、もう一回、日本語で言ってみなさい。",
    "{target}ちゃん、もう赤ちゃんじゃないんだから、わがまま言っちゃダメ！日本語で書きなさい！",
    "{target}ちゃん、いい子だから日本語で書きなさい。できない子は、おやつ抜きですよ！",
    "はい、やり直し！{target}ちゃん、ひらがなだけでもいいから、日本語で書きなさいね〜。",
    "もう、{target}ちゃんったら！英語はダメって、先生、何回言ったらわかるのかな？",
]
SCOLDING_NOTE = "-# Only Japanese until {time}"
SCOLD_EVERY = timedelta(minutes=5)      # per member, so it doesn't flood the channel
SCOLD_SECONDS = 10                      # then the scolding is deleted

EMOJI_BYTES = 256 * 1024                # Discord's limit
UPLOAD_BYTES = 10 * 1024 * 1024
MAX_FRAMES = 200

JAPANESE = re.compile(r"[\u3041-\u3096\u309D-\u309F\u30A1-\u30FA\u30FC-\u30FF\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF\uFF66-\uFF9F々〆〇]")
NOT_TEXT = re.compile(r"https?://\S+|<a?:\w+:\d+>|<[@#][!&]?\d+>|<t:\d+(?::\w)?>|<id:\w+>|:\w+:|(?<![A-Za-z])[wWｗＷ]+(?![A-Za-z])")   # (www is laughing)


def is_japanese(text: str) -> bool:
    """At least half of the letters are Japanese, or only a few aren't. Links, mentions and emojis
    don't count, so pictures, "123" or "!?" are fine."""
    text = NOT_TEXT.sub("", text)
    japanese = len(JAPANESE.findall(text))
    others = sum(letter.isalpha() and not JAPANESE.match(letter) for letter in text)
    return others <= max(FEW_LETTERS, japanese)


def make_emoji(data: bytes) -> Tuple[bytes, bool]:
    """(picture small enough for Discord, whether it's animated). ValueError with a text for the
    member if it can't be done."""
    from PIL import Image, ImageOps, ImageSequence
    try:
        image = Image.open(io.BytesIO(data))
        if image.width * image.height > 40_000_000:
            raise ValueError("That picture is too large.")
        frames = getattr(image, "n_frames", 1)
        if frames == 1:
            still = ImageOps.exif_transpose(image).convert("RGBA")
            still.thumbnail((128, 128))
            out = io.BytesIO()
            still.save(out, "PNG", optimize=True)
            return out.getvalue(), False
        if image.format == "GIF" and len(data) <= EMOJI_BYTES:
            return data, True
        if frames > MAX_FRAMES or frames * image.width * image.height > 400_000_000:
            raise ValueError("That animation is too long or too large.")
        for size in (128, 96, 64, 48):
            small, times = [], []
            for frame in ImageSequence.Iterator(image):
                copy = frame.convert("RGBA")
                copy.thumbnail((size, size))
                small.append(copy)
                times.append(max(20, int(frame.info.get("duration") or 100)))
            out = io.BytesIO()
            small[0].save(out, "GIF", save_all=True, append_images=small[1:], duration=times, loop=0, disposal=2)
            if out.tell() <= EMOJI_BYTES:
                return out.getvalue(), True
    except ValueError:
        raise
    except Exception as e:
        logger.info(f"[Perks] Not a usable picture: {e!r}")
        raise ValueError("I can't read that picture. Please use a PNG, JPG, GIF or WebP.")
    raise ValueError("I couldn't make that animation small enough. Please try a shorter one.")


class PerksCog(commands.Cog):
    """/emoji, /japanese_only and /cure"""

    def __init__(self, bot):
        self.bot = bot
        self.cursed: Optional[Dict[int, datetime]] = None   # member ID -> until when (read from the database once)
        self.scolded: Dict[int, datetime] = {}
        self.last_scolding = ""
        self.emoji_lock = asyncio.Lock()

    @property
    def economy(self):
        return self.bot.get_cog("EconomyCog")

    async def ready(self, interaction: discord.Interaction) -> bool:
        shop = self.bot.get_cog("ShopCog")
        if shop is not None:
            return await shop.ready(interaction)
        await interaction.response.send_message("This isn't available right now.", ephemeral=True)
        return False

    # ---------------- /emoji ----------------

    @app_commands.command(name="emoji", description=f"Add an emoji of your choice to the server, for {EMOJI_YEN}¥")
    @app_commands.guild_only()
    @app_commands.describe(name="What to call it (letters, numbers and _)", picture="PNG, JPG, GIF or WebP. It's resized if needed")
    async def emoji(self, interaction: discord.Interaction, name: app_commands.Range[str, 2, 32], picture: discord.Attachment):
        if not await self.ready(interaction):
            return
        guild, name = interaction.guild, name.strip().strip(":")
        problem = None
        if not re.fullmatch(r"[A-Za-z0-9_]{2,32}", name):
            problem = "An emoji's name can only have letters from A to Z, numbers and _ (at least 2)."
        elif any(emoji.name.lower() == name.lower() for emoji in guild.emojis):
            problem = f"There's already an emoji called `:{name}:`."
        elif picture.size > UPLOAD_BYTES:
            problem = f"That file is too large (up to {UPLOAD_BYTES // 1024 // 1024} MB)."
        if problem:
            await interaction.response.send_message(problem, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        payer, key = str(interaction.user.id), f"emoji:{secrets.token_hex(8)}"
        try:
            image, animated = await asyncio.to_thread(make_emoji, await picture.read())
            async with self.emoji_lock:
                if sum(emoji.animated == animated for emoji in guild.emojis) >= guild.emoji_limit:
                    raise ValueError(f"The server has no room for more {'animated ' if animated else ''}emojis.")
                await self.economy.spend(payer, key, EMOJI_YEN)
                try:
                    emoji = await guild.create_custom_emoji(name=name, image=image, reason=f"/emoji by {interaction.user} ({interaction.user.id})")
                except discord.HTTPException as e:
                    logger.error(f"[Perks] /emoji by {interaction.user} ({interaction.user.id}) failed: {e}")
                    await self.economy.take_back(payer, key)
                    raise ValueError("I couldn't add the emoji. Either Discord doesn't accept that picture, or I'm missing the Create "
                                     "Expressions permission. You weren't charged.")
        except (ValueError, CannotPay) as e:
            await interaction.followup.send(str(e), ephemeral=True)
            return
        except discord.HTTPException as e:
            logger.warning(f"[Perks] Couldn't download a picture for /emoji: {e}")
            await interaction.followup.send("I couldn't download that picture. Please try again.", ephemeral=True)
            return
        await ShopCog.announce(interaction, EMOJI_MESSAGE.format(
            user=interaction.user.mention, yen=show_yen(cents(EMOJI_YEN)), emoji=emoji, name=emoji.name))

    # ---------------- /japanese_only ----------------

    async def curses(self) -> Dict[int, datetime]:
        if self.cursed is None:
            async with aiosqlite.connect(self.economy.db_path) as db:
                async with db.execute("SELECT user_id, until FROM yen_japanese_only") as cur:
                    self.cursed = {int(user_id): datetime.fromisoformat(until) for user_id, until in await cur.fetchall()}
        return self.cursed

    async def cursed_until(self, user_id: int) -> Optional[datetime]:
        until = (await self.curses()).get(user_id)
        return until if until and until > now_utc() else None

    async def curse(self, user_id: int, until: Optional[datetime]):
        """until None cures them."""
        async with aiosqlite.connect(self.economy.db_path) as db:
            await db.execute("DELETE FROM yen_japanese_only WHERE until <= ? OR user_id = ?", (now_utc().isoformat(), str(user_id)))
            if until is not None:
                await db.execute("INSERT INTO yen_japanese_only (user_id, until) VALUES (?, ?)", (str(user_id), until.isoformat()))
            await db.commit()
        self.cursed = None   # read again the next time
        self.scolded.pop(user_id, None)

    @app_commands.command(name="japanese_only",
                          description=f"For {JAPANESE_ONLY_HOURS} hours, someone can only write in Japanese. Costs {JAPANESE_ONLY_YEN}¥")
    @app_commands.guild_only()
    @app_commands.describe(user="Who to curse (you can pick yourself)")
    async def japanese_only(self, interaction: discord.Interaction, user: discord.Member):
        if not await self.ready(interaction):
            return
        until = await self.cursed_until(user.id)
        problem = None
        if user.bot:
            problem = "You can't do that to bots."
        elif until:
            problem = f"{user.mention} can already only write in Japanese until {discord.utils.format_dt(until, 'f')}."
        elif not interaction.guild.me.guild_permissions.manage_messages:
            problem = "I'm missing the Manage Messages permission for this. Please tell an admin."
        if problem:
            await interaction.response.send_message(problem, ephemeral=True, allowed_mentions=pings())
            return
        await interaction.response.defer(ephemeral=True)
        payer, until = str(interaction.user.id), now_utc() + timedelta(hours=JAPANESE_ONLY_HOURS)
        try:
            async with self.economy.lock:
                if await self.cursed_until(user.id):
                    raise CannotPay("Someone else was faster.")
                await self.economy._spend(payer, f"japanese_only:{secrets.token_hex(8)}", JAPANESE_ONLY_YEN)
                await self.curse(user.id, until)
        except CannotPay as e:
            await interaction.followup.send(str(e), ephemeral=True)
            return
        own = user.id == interaction.user.id
        await ShopCog.announce(interaction, (CURSE_SELF_MESSAGE if own else CURSE_MESSAGE).format(
            user=interaction.user.mention, target=user.mention, time=discord.utils.format_dt(until, "f")), user)

    @app_commands.command(name="cure", description=f"Let someone cursed with /japanese_only write in any language again, for {CURE_YEN}¥")
    @app_commands.guild_only()
    @app_commands.describe(user="Who to cure (leave empty to cure yourself)")
    async def cure(self, interaction: discord.Interaction, user: Optional[discord.Member] = None):
        if not await self.ready(interaction):
            return
        target = user or interaction.user
        own = target.id == interaction.user.id
        await interaction.response.defer(ephemeral=True)
        try:
            async with self.economy.lock:
                if not await self.cursed_until(target.id):
                    raise CannotPay("You're not cursed." if own else f"{target.mention} isn't cursed.")
                await self.economy._spend(str(interaction.user.id), f"cure:{secrets.token_hex(8)}", CURE_YEN)
                await self.curse(target.id, None)
        except CannotPay as e:
            await interaction.followup.send(str(e), ephemeral=True)
            return
        await ShopCog.announce(interaction, (CURE_SELF_MESSAGE if own else CURE_MESSAGE).format(
            user=interaction.user.mention, target=target.mention), target)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None or message.author.bot or self.economy is None or not self.economy.runs_in(message.guild):
            return
        until = await self.cursed_until(message.author.id)
        # (Kotoba's commands have no Japanese in them, and duels need them)
        if until is None or message.content.lower().startswith("k!") or is_japanese(message.content):
            return
        try:
            await message.delete()
            last = self.scolded.get(message.author.id)
            if last is None or now_utc() - last >= SCOLD_EVERY:
                self.scolded[message.author.id] = now_utc()
                self.last_scolding = random.choice([line for line in SCOLDINGS if line != self.last_scolding])
                await message.channel.send(
                    self.last_scolding.format(target=message.author.mention) + "\n" + SCOLDING_NOTE.format(time=discord.utils.format_dt(until, "f")),
                    delete_after=SCOLD_SECONDS, allowed_mentions=pings(message.author))
        except discord.NotFound:
            pass   # already deleted
        except discord.HTTPException as e:
            logger.warning(f"[Perks] Can't delete a message in {message.channel.id}: {e}")

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        if before.content != after.content:   # no writing Japanese first and changing it afterwards
            await self.on_message(after)


async def setup(bot):
    await bot.add_cog(PerksCog(bot))

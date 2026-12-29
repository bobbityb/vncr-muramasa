"""
LJTA (Learn Japanese Through Anime) - what 金 can be spent on (anime bot only)

- /shop: colors for names and profiles, access to channels, and streak protection. Only the
  member sees it.
  /manage_shop (admins) posts a message with buttons that open it, e.g. in a read-only channel.
- Wardrobe (button in /profile): switch between the colors they own.
- /pay, /yen_leaderboard, /bail, /mute, /rename, and /manage_yen for admins.

Every purchase is an entry in the 金 ledger (economy.py), which is also how the bot knows what
a member owns. If something can't be carried out (say, a missing permission), it isn't charged.
The bot makes the color roles itself the first time someone buys that color.

The bot needs Manage Roles (colors, channel access), access to both channels it sells, and
Timeout Members (/mute), and Manage Nicknames and View Audit Log (/rename). Its own role has to be above the rank roles so that bought colors show.
"""

import asyncio
import io
import logging
import math
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands

from .economy import CannotPay, cents, show_yen

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# SETTINGS - edit prices, colors, channels and messages here.
# (A color's first word is its ID in the database: change everything else freely, but keep the
# ID, or members lose that color. The Japanese name is also the role's name.)
# ---------------------------------------------------------------------------
SIMPLE_COLOR_YEN = 5
RARE_COLOR_YEN = 100
CUSTOM_ROLE_YEN = 300
PROFILE_COLOR_YEN = 10   # any of the colors below, for the member's /profile
# Kept away from plain red, orange, yellow, green, blue, purple, pink...: those roles are free.
SIMPLE_COLORS = [
    ("haizakura", "灰桜", "はいざくら", "Ash cherry blossom", 0xD1B0BF),
    ("matcha", "抹茶色", "まっちゃいろ", "Matcha", 0xB6CA62),
    ("fujinezumi", "藤鼠", "ふじねずみ", "Wisteria gray", 0xA894CA),
    ("wasurenagusa", "勿忘草色", "わすれなぐさいろ", "Forget-me-not", 0x8AB0F3),
    ("azuki", "小豆色", "あずきいろ", "Red bean", 0xC07278),
    ("ame", "飴色", "あめいろ", "Candy glaze", 0xCFA161),
    ("ama", "亜麻色", "あまいろ", "Flax", 0xD1CFB6),
    ("wasabi", "山葵色", "わさびいろ", "Wasabi", 0x93B67E),
    ("sango", "珊瑚色", "さんごいろ", "Coral", 0xF79A8A),
    ("hakka", "薄荷色", "はっかいろ", "Mint", 0xA8EEC1),
]
RARE_COLORS = [
    ("hotarubi", "蛍火", "ほたるび", "Firefly glow", 0xB9FF5F),
    ("kyokko", "極光", "きょっこう", "Aurora", 0x46FFB7),
    ("yozakura", "夜桜", "よざくら", "Cherry blossoms at night", 0xD765CF),
    ("higanbana", "彼岸花", "ひがんばな", "Red spider lily", 0xFF5377),
    ("shiden", "紫電", "しでん", "Violet lightning", 0x977DFF),
    ("hyoga", "氷河", "ひょうが", "Glacier", 0xA3EEFF),
    ("gekko", "月虹", "げっこう", "Moonbow", 0xC9CCFF),
    ("shiranui", "不知火", "しらぬい", "Phantom sea fire", 0xFFBB83),
    ("byakuya", "白夜", "びゃくや", "Midnight sun", 0xFFF2B0),
    ("kocho", "胡蝶", "こちょう", "Butterfly", 0xEBA4FF),
]
CAGE_CHANNEL_ID, CAGE_YEN = 1566282395752071230, 10
STAFF_CHANNEL_ID, STAFF_YEN = 1416811078658162869, 500
PROTECTION = [(1, 3), (7, 10), (14, 20)]   # (days, ¥)
BAIL_YEN = 5
MUTE_SECONDS_PER_YEN = 5
MUTES_PER_DAY = 2
MUTE_MAX = timedelta(days=28)              # Discord's limit for timeouts
RENAME_YEN = 5
EMOJI_YEN = 100                            # this and the next line: perks.py
JAPANESE_ONLY_YEN, JAPANESE_ONLY_HOURS = 10, 24

PAY_MESSAGE = "{sender} paid {receiver} {yen}!"
BAIL_MESSAGE = "{user} posted bail for {target} ({yen}). Welcome back to society!"
BAIL_SELF_MESSAGE = "{user} paid their own bail ({yen}) and walks free!"
MUTE_MESSAGE = "{user} paid {yen} to silence {target} for {time}!"
# (A mention shows the new name.)
RENAME_MESSAGE = "{user} paid {yen}, and {old} is now called {target}, until someone pays to fix it!"
RENAME_SELF_MESSAGE = "{user} paid {yen}, and {old} is now called {target}!"
FIX_NAME_MESSAGE = "{user} paid {yen} to give {target} their old name back!"
FIX_OWN_NAME_MESSAGE = "{user} paid {yen} to get their old name back!"


@dataclass(frozen=True)
class Item:
    kind: str           # "color", "profile", "access" or "protect"
    key: str
    name: str
    yen: int
    about: str
    color: Optional[int] = None


COLORS: Dict[str, Item] = {
    key: Item("color", key, name, yen, f"{reading} · {english}", value)
    for group, yen in ((SIMPLE_COLORS, SIMPLE_COLOR_YEN), (RARE_COLORS, RARE_COLOR_YEN))
    for key, name, reading, english, value in group
}
PROFILE_COLORS: Dict[str, Item] = {
    key: Item("profile", key, item.name, PROFILE_COLOR_YEN, item.about, item.color) for key, item in COLORS.items()
}
ACCESS: Dict[str, Tuple[int, Item]] = {
    "cage": (CAGE_CHANNEL_ID, Item("access", "cage", "Access to the cage", CAGE_YEN, "Read and write there, for good")),
    "staff": (STAFF_CHANNEL_ID, Item("access", "staff", "Access to the staff chat", STAFF_YEN, "Read and write there, for good")),
}
PROTECT: List[Item] = [
    Item("protect", str(days), f"Streak protection: {days} day{'s' if days > 1 else ''}", yen,
         "Days without a log don't count") for days, yen in PROTECTION
]
CATEGORIES = {
    "colors": ("🎨", "Colors", "A new color for your name", list(COLORS.values())),
    "profile": ("🖼️", "Profile", "A new color for your profile", list(PROFILE_COLORS.values())),
    "permissions": ("🔑", "Permissions", "Channel access, an emoji, and pranks", [item for _, item in ACCESS.values()]),
    "streak": ("🧊", "Streak", "Protect your streak on days off", PROTECT),
}


def color_chart(left: str, right: str) -> bytes:
    """A picture of every color as it looks in Discord, for the shop. left, right: titles of the columns."""
    from PIL import Image, ImageDraw, ImageFont
    fonts = Path(__file__).resolve().parents[3] / "assets" / "fonts"
    title = ImageFont.truetype(str(fonts / "NotoSansJP-Bold.ttf"), 26)
    text = ImageFont.truetype(str(fonts / "NotoSansJP-Bold.ttf"), 30)
    small = ImageFont.truetype(str(fonts / "NotoSansJP-Regular.ttf"), 18)
    image = Image.new("RGB", (900, 790), (0x31, 0x33, 0x38))   # Discord's dark background
    draw = ImageDraw.Draw(image)
    for column, (group, heading) in enumerate(((SIMPLE_COLORS, left), (RARE_COLORS, right))):
        x = 40 + column * 440
        draw.text((x, 18), heading, font=title, fill=(0xB5, 0xBA, 0xC1))
        for row, (_, name, reading, english, value) in enumerate(group):
            y, rgb = 66 + row * 71, ((value >> 16) & 255, (value >> 8) & 255, value & 255)
            draw.ellipse((x, y + 12, x + 40, y + 52), fill=rgb)
            draw.text((x + 58, y), name, font=text, fill=rgb)
            draw.text((x + 58, y + 39), f"{reading}  {english}", font=small, fill=(0xB5, 0xBA, 0xC1))
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def parse_time(text: str) -> int:
    """'30' (seconds), '30s', '5m', '1h30m', '2d' -> seconds, or 0 if it can't be read."""
    text = text.strip().lower().replace(" ", "")
    if text.isdecimal():
        return int(text)
    parts = re.findall(r"(\d+)(d|h|m|s)", text)
    if not parts or "".join(number + unit for number, unit in parts) != text:
        return 0
    return sum(int(number) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[unit] for number, unit in parts)


def say_time(seconds: int) -> str:
    parts = []
    for size, name in ((86400, "day"), (3600, "hour"), (60, "minute"), (1, "second")):
        count, seconds = divmod(seconds, size)
        if count:
            parts.append(f"{count} {name}{'s' if count > 1 else ''}")
    return " ".join(parts)


def pings(*members) -> discord.AllowedMentions:
    return discord.AllowedMentions(everyone=False, roles=False, users=list(members))


# ---------------------------------------------------------------------------
# /shop
# ---------------------------------------------------------------------------
class ShopView(discord.ui.View):
    """Category menu, then the category's items, then Buy."""

    def __init__(self, cog: "ShopCog", member: discord.Member, category: Optional[str] = None):
        super().__init__(timeout=600)
        self.cog, self.member = cog, member
        self.category = category
        self.item: Optional[Item] = None
        self.result = ""
        self.pick_category.options = [
            discord.SelectOption(label=name, value=key, emoji=emoji, description=about)
            for key, (emoji, name, about, _) in CATEGORIES.items()
        ]

    async def render(self) -> dict:
        """The shop as it is now: {"embed", "view", "attachments"} for sending or editing."""
        economy = self.cog.economy
        user_id = str(self.member.id)
        balance = await economy.balance_of(user_id)
        embed = discord.Embed(title="🏮 Shop", color=self.item.color if self.item and self.item.color is not None else 0xE8B923)
        files = []
        for option in self.pick_category.options:
            option.default = option.value == self.category
        for child in (self.pick_item, self.buy):
            if child in self.children:
                self.remove_item(child)

        if self.category is None:
            embed.description = "Pick a category below.\n\n" + "\n".join(
                f"{emoji} {name}: {about}" for emoji, name, about, _ in CATEGORIES.values())
        else:
            items = CATEGORIES[self.category][3]
            owned = await self.cog.owned_items(user_id)
            if self.category == "colors":
                embed.description = (
                    f"A color for your name: {SIMPLE_COLOR_YEN}¥ for the ones on the left, {RARE_COLOR_YEN}¥ for the rarer ones "
                    "on the right. You wear it straight away, and can change or take off your colors with the Wardrobe "
                    "button in `/profile`.\n\n"
                    f"✨ Want something nobody else has? Ask an admin for a custom role: {CUSTOM_ROLE_YEN}¥."
                )
                files = [discord.File(io.BytesIO(await self.cog.chart()), filename="colors.png")]
                embed.set_image(url="attachment://colors.png")
            elif self.category == "profile":
                embed.description = (
                    f"A color for your `/profile`, {PROFILE_COLOR_YEN}¥ each. It's the stripe on the left: pick one below and this "
                    "message shows you how it looks. You can switch between your colors with the Wardrobe button in `/profile`."
                )
                files = [discord.File(io.BytesIO(await self.cog.chart("profile")), filename="colors.png")]
                embed.set_image(url="attachment://colors.png")
            elif self.category == "permissions":
                embed.description = "\n".join(
                    [f"• {item.name} (<#{channel_id}>): {item.yen}¥" for channel_id, item in ACCESS.values()]
                    + ["", "These commands also cost 金:",
                       f"• `/bail`: free someone (or yourself) from <#{CAGE_CHANNEL_ID}> for {BAIL_YEN}¥",
                       f"• `/mute`: time someone out. You choose how long: 1¥ for every {MUTE_SECONDS_PER_YEN} seconds, "
                       f"up to {MUTES_PER_DAY} times a day",
                       f"• `/rename`: give someone a new nickname for {RENAME_YEN}¥. It stays until someone pays {RENAME_YEN}¥ to change it "
                       "or to give them their old name back",
                       f"• `/japanese_only`: for {JAPANESE_ONLY_HOURS} hours, someone's messages are deleted unless they're in Japanese, "
                       f"for {JAPANESE_ONLY_YEN}¥",
                       f"• `/emoji`: add an emoji of your choice to the server for {EMOJI_YEN}¥"])
            else:
                facts, streak = await economy.read(user_id, str(self.member.guild.id))
                today = await economy.local_today(user_id, str(self.member.guild.id))
                until = max((day for day in facts.protected if day >= today), default=None)
                embed.description = (
                    "While your streak is protected it's frozen: days without a log don't count, so you can't lose it. "
                    "Days you do log still make it longer. Buying more adds days after the ones you have.\n\n"
                    + "\n".join(f"• {item.name}: {item.yen}¥" for item in items)
                    + f"\n\nYour streak: {streak.days} day{'s' if streak.days != 1 else ''}"
                    + (f", protected until {until:%d %B}" if until and streak.days else "")
                )
            self.pick_item.options = [
                discord.SelectOption(
                    label=item.name, value=item.key, default=item == self.item,
                    description=f"{item.about} · yours" if item.key in owned.get(item.kind, ()) else f"{item.yen}¥ · {item.about}")
                for item in items
            ]
            self.add_item(self.pick_item)
            if self.item is not None:
                have = self.item.key in owned.get(self.item.kind, ())
                self.buy.label = "You own this" if have else f"Buy {self.item.name} for {self.item.yen}¥"
                self.buy.disabled = have
                self.add_item(self.buy)
        if self.result:
            embed.add_field(name="\u200b", value=self.result, inline=False)
        embed.set_footer(text=f"You have {show_yen(balance)}")
        return {"embed": embed, "view": self, "attachments": files}

    async def show(self, interaction: discord.Interaction):
        await interaction.edit_original_response(**await self.render())

    @discord.ui.select(placeholder="Pick a category", row=0, options=[discord.SelectOption(label="-")])
    async def pick_category(self, interaction: discord.Interaction, select: discord.ui.Select):
        await interaction.response.defer()
        self.category, self.item, self.result = select.values[0], None, ""
        await self.show(interaction)

    @discord.ui.select(placeholder="What would you like?", row=1, options=[discord.SelectOption(label="-")])
    async def pick_item(self, interaction: discord.Interaction, select: discord.ui.Select):
        await interaction.response.defer()
        self.item = next(item for item in CATEGORIES[self.category][3] if item.key == select.values[0])
        self.result = ""
        await self.show(interaction)

    @discord.ui.button(label="Buy", style=discord.ButtonStyle.success, row=2)
    async def buy(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        if self.item is None:
            return
        item, self.item = self.item, None   # so a double click can't buy it twice
        try:
            self.result = "✅ " + await self.cog.buy(self.member, item)
        except CannotPay as e:
            self.result = f"❌ {e}"
        await self.show(interaction)


class ShopButton(discord.ui.DynamicItem[discord.ui.Button], template=r"shop:(?P<category>colors|profile|permissions|streak)"):
    """On the posted shop message: opens the shop for whoever presses it, so only they see it.
    Keeps working after the bot restarts, and for people who can't write in the channel."""

    def __init__(self, category: str):
        emoji, name, *_ = CATEGORIES[category]
        super().__init__(discord.ui.Button(label=name, emoji=emoji, style=discord.ButtonStyle.primary, custom_id=f"shop:{category}"))
        self.category = category

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["category"])

    async def callback(self, interaction: discord.Interaction):
        shop = interaction.client.get_cog("ShopCog")
        if shop is None:
            await interaction.response.send_message("The shop isn't available right now.", ephemeral=True)
        else:
            await shop.open(interaction, self.category)


# ---------------------------------------------------------------------------
# Wardrobe (from the button in /profile)
# ---------------------------------------------------------------------------
class WardrobeView(discord.ui.View):
    """Only the member sees it: switch between their colors, for their name and for their profile."""

    def __init__(self, cog: "ShopCog", member: discord.Member, owned: Dict[str, set], wearing: Optional[str], profile: Optional[str]):
        super().__init__(timeout=600)
        self.cog, self.member, self.wearing, self.profile = cog, member, wearing, profile
        self.fill(self.pick, "No color", owned["color"], wearing)
        self.fill(self.pick_profile, "Gold, like everyone's", owned["profile"], profile)

    def fill(self, select: discord.ui.Select, nothing: str, owned: set, current: Optional[str]):
        if not owned:
            self.remove_item(select)
            return
        select.options = [discord.SelectOption(label=nothing, value="none", emoji="❌", default=current is None)] + [
            discord.SelectOption(label=item.name, value=key, description=item.about, default=key == current)
            for key, item in COLORS.items() if key in owned]

    def embed(self) -> discord.Embed:
        name, profile = COLORS.get(self.wearing or ""), COLORS.get(self.profile or "")
        return discord.Embed(
            title="👘 Wardrobe",
            description=f"Your name: {name.name if name else 'no color'}\nYour profile: {profile.name if profile else 'gold'}",
            color=(profile or name).color if profile or name else 0x99AAB5,
        )

    async def changed(self, interaction: discord.Interaction, select: discord.ui.Select):
        for option in select.options:
            option.default = option.value == select.values[0]
        await interaction.edit_original_response(embed=self.embed(), view=self)

    @discord.ui.select(placeholder="A color for your name", row=0, options=[discord.SelectOption(label="-")])
    async def pick(self, interaction: discord.Interaction, select: discord.ui.Select):
        await interaction.response.defer()
        wanted = None if select.values[0] == "none" else select.values[0]
        try:
            await self.cog.wear(self.member, wanted)
        except CannotPay as e:
            await interaction.followup.send(f"❌ {e}", ephemeral=True)
            return
        self.wearing = wanted
        await self.changed(interaction, select)

    @discord.ui.select(placeholder="A color for your profile", row=1, options=[discord.SelectOption(label="-")])
    async def pick_profile(self, interaction: discord.Interaction, select: discord.ui.Select):
        await interaction.response.defer()
        self.profile = None if select.values[0] == "none" else select.values[0]
        await self.cog.set_profile_color(self.member, self.profile)
        await self.changed(interaction, select)


class WardrobeButton(discord.ui.DynamicItem[discord.ui.Button], template=r"wardrobe:(?P<user_id>[0-9]+)"):
    """In /profile. Keeps working after the bot restarts (registered in ShopCog.cog_load)."""

    def __init__(self, user_id: int):
        super().__init__(discord.ui.Button(label="Wardrobe", emoji="👘", style=discord.ButtonStyle.primary,
                                           custom_id=f"wardrobe:{user_id}"))
        self.user_id = user_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(int(match["user_id"]))

    async def callback(self, interaction: discord.Interaction):
        shop = interaction.client.get_cog("ShopCog")
        if interaction.user.id != self.user_id:
            text = "This is someone else's wardrobe. Use `/profile` to open yours."
        elif shop is None:
            text = "The wardrobe isn't available right now."
        else:
            await interaction.response.defer(ephemeral=True)
            owned = await shop.owned_items(str(self.user_id))
            if not owned["color"] and not owned["profile"]:
                await interaction.followup.send("Your wardrobe is empty. You can buy colors in `/shop`.", ephemeral=True)
                return
            view = WardrobeView(shop, interaction.user, owned, await shop.wearing(interaction.user),
                                await shop.economy.get_setting(f"profile_color:{self.user_id}") or None)
            await interaction.followup.send(embed=view.embed(), view=view, ephemeral=True)
            return
        await interaction.response.send_message(text, ephemeral=True)


class ShopCog(commands.Cog):
    """Everything 金 can be spent on"""

    def __init__(self, bot):
        self.bot = bot
        self.role_lock = asyncio.Lock()   # so two buyers can't create the same color role twice
        self.rename_lock = asyncio.Lock()
        self._charts: Dict[str, bytes] = {}

    async def cog_load(self):
        self.bot.add_dynamic_items(WardrobeButton, ShopButton)

    @property
    def economy(self):
        return self.bot.get_cog("EconomyCog")

    async def chart(self, category: str = "colors") -> bytes:
        if category not in self._charts:
            titles = ((f"{SIMPLE_COLOR_YEN}¥ each", f"{RARE_COLOR_YEN}¥ each") if category == "colors"
                      else (f"{PROFILE_COLOR_YEN}¥ each", ""))
            self._charts[category] = await asyncio.to_thread(color_chart, *titles)
        return self._charts[category]

    @staticmethod
    async def announce(interaction: discord.Interaction, text: str, *ping):
        """The public result of a command that was deferred privately (so its errors stay private)."""
        try:
            await interaction.delete_original_response()
        except discord.HTTPException:
            pass
        await interaction.followup.send(text, allowed_mentions=pings(*ping))

    async def ready(self, interaction: discord.Interaction) -> bool:
        """金 commands only work in the server that has 金. Tells the member if this isn't it."""
        if self.economy is not None and self.economy.runs_in(interaction.guild):
            return True
        await interaction.response.send_message("金 isn't available in this server.", ephemeral=True)
        return False

    # ---------------- buying ----------------

    async def owned_items(self, user_id: str) -> Dict[str, set]:
        return {kind: await self.economy.owned(user_id, f"{kind}:") for kind in ("color", "profile", "access")}

    async def buy(self, member: discord.Member, item: Item) -> str:
        """Pay for an item and hand it over. Returns what to tell them; raises CannotPay."""
        user_id = str(member.id)
        if item.kind == "protect":
            until = await self.economy.protect_streak(member, int(item.key), item.yen)
            return f"Your streak is protected until {until:%d %B} (that day included)."
        if item.kind == "access" and self.has_access(member, item.key):
            raise CannotPay("You already have access to that channel.")
        key = f"{item.kind}:{item.key}"
        await self.economy.spend(user_id, key, item.yen, already="You already own this.")
        try:
            if item.kind == "color":
                await self.wear(member, item.key)
                return f"You bought {item.name} and you're wearing it now."
            if item.kind == "profile":
                await self.set_profile_color(member, item.key)
                return f"You bought {item.name}, and your `/profile` has that color now."
            await self.give_access(member, item.key)
            return f"You can now read and write in <#{ACCESS[item.key][0]}>."
        except CannotPay as e:
            await self.economy.take_back(user_id, key)
            raise CannotPay(f"{e} You weren't charged.")

    # ---------------- colors ----------------

    async def color_roles(self) -> Dict[str, int]:
        """color ID -> role ID, for the colors that have a role."""
        roles = {key: await self.economy.get_setting(f"color_role:{key}") for key in COLORS}
        return {key: int(role_id) for key, role_id in roles.items() if role_id}

    async def color_role(self, guild: discord.Guild, key: str) -> discord.Role:
        """This color's role, made the first time it's needed (or again if it was deleted)."""
        async with self.role_lock:
            role = guild.get_role((await self.color_roles()).get(key, 0))
            if role is None:
                item = COLORS[key]
                role = await guild.create_role(name=item.name, color=discord.Color(item.color), reason="金 shop color")
                await self.economy.set_setting(f"color_role:{key}", str(role.id))
            return role

    @staticmethod
    async def raise_color(member: discord.Member, role: discord.Role):
        """A name shows its owner's highest colored role, so move this one just above their others.
        Never above a staff role: whoever wears the color would then outrank that staff."""
        def is_staff(other: discord.Role) -> bool:
            p = other.permissions
            return (p.administrator or p.manage_guild or p.manage_roles or p.manage_channels or p.manage_messages
                    or p.kick_members or p.ban_members or p.moderate_members)
        guild = member.guild
        above = [other for other in member.roles if other.color.value and other > role and not is_staff(other)]
        if not above:
            return
        highest = max(above)
        if any(is_staff(other) and role < other < highest for other in guild.roles if not other.is_bot_managed()):
            logger.warning(f"[Shop] {role.name} can't go above {highest.name}: there are staff roles below that one")
            return
        try:
            await role.move(above=highest, reason="金 shop color")
        except (discord.HTTPException, ValueError) as e:
            logger.warning(f"[Shop] Can't move the color role {role.name} up, so it may not show: {e}")

    async def wearing(self, member: discord.Member) -> Optional[str]:
        have = {role.id for role in member.roles}
        return next((key for key, role_id in (await self.color_roles()).items() if role_id in have), None)

    async def wear(self, member: discord.Member, key: Optional[str]):
        """Put on one color (or none); any other shop color comes off. Raises CannotPay."""
        try:
            role = await self.color_role(member.guild, key) if key else None
            others = set((await self.color_roles()).values()) - {role.id if role else 0}
            if role is not None and role not in member.roles:
                await member.add_roles(role, reason="金 shop color")
            extra = [r for r in member.roles if r.id in others]
            if extra:
                await member.remove_roles(*extra, reason="金 shop color")
            if role is not None:
                await self.raise_color(member, role)
        except discord.HTTPException as e:
            logger.error(f"[Shop] Can't change the color of {member} ({member.id}): {e}")
            raise CannotPay("I couldn't change your color because I'm missing a permission. Please tell an admin.")
        await self.economy.set_setting(f"wearing:{member.id}", key or "")

    async def set_profile_color(self, member: discord.Member, key: Optional[str]):
        """(/profile reads this setting; nothing means gold.)"""
        await self.economy.set_setting(f"profile_color:{member.id}", key or "")

    # ---------------- channel access ----------------

    def has_access(self, member: discord.Member, key: str) -> bool:
        """They can already use the channel for another reason (staff, say). Being locked in the
        cage by the penalty role doesn't count: that access goes away with the role."""
        from .consequences import PENALTY_ROLE_ID
        channel = member.guild.get_channel(ACCESS[key][0])
        if channel is None or (key == "cage" and any(role.id == PENALTY_ROLE_ID for role in member.roles)):
            return False
        permissions = channel.permissions_for(member)
        return permissions.view_channel and permissions.send_messages

    async def give_access(self, member: discord.Member, key: str):
        channel = member.guild.get_channel(ACCESS[key][0])
        if channel is None:
            raise CannotPay("That channel doesn't exist any more.")
        overwrite = channel.overwrites_for(member)
        overwrite.update(view_channel=True, send_messages=True)
        try:
            await channel.set_permissions(member, overwrite=overwrite, reason="Bought in the 金 shop")
        except discord.HTTPException as e:
            logger.error(f"[Shop] Can't give {member} ({member.id}) access to {channel.id}: {e}")
            raise CannotPay("I couldn't change that channel's permissions. Please tell an admin.")

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        """Someone who comes back gets what they bought again."""
        if member.bot or self.economy is None or not self.economy.runs_in(member.guild):
            return
        try:
            for key in await self.economy.owned(str(member.id), "access:"):
                if key in ACCESS and not self.has_access(member, key):
                    await self.give_access(member, key)
            color = await self.economy.get_setting(f"wearing:{member.id}")
            if color in COLORS:
                await self.wear(member, color)
        except CannotPay as e:
            logger.warning(f"[Shop] Couldn't restore purchases of {member} ({member.id}): {e}")
        await self.keep_name(member)   # leaving and rejoining doesn't get rid of a /rename

    # ---------------- bought names ----------------

    async def bought_name(self, user_id: int) -> Optional[Tuple[Optional[str], str]]:
        """(the nickname they had before, the one someone paid for), if they have one."""
        async with aiosqlite.connect(self.economy.db_path) as db:
            async with db.execute("SELECT original, nickname FROM yen_nicknames WHERE user_id = ?", (str(user_id),)) as cur:
                return await cur.fetchone()

    async def save_name(self, user_id: int, original: Optional[str] = None, nickname: Optional[str] = None):
        """Without a nickname: forget about it, so they're free to change it again."""
        async with aiosqlite.connect(self.economy.db_path) as db:
            await db.execute("DELETE FROM yen_nicknames WHERE user_id = ?", (str(user_id),))
            if nickname is not None:
                await db.execute("INSERT INTO yen_nicknames (user_id, original, nickname) VALUES (?, ?, ?)", (str(user_id), original, nickname))
            await db.commit()

    async def keep_name(self, member: discord.Member):
        """Put a bought nickname back if it's gone."""
        async with self.rename_lock:
            name = await self.bought_name(member.id)
            if name is None or member.nick == name[1]:
                return
            try:
                await member.edit(nick=name[1], reason="Someone paid for this name with /rename")
            except discord.HTTPException as e:
                logger.warning(f"[Shop] Couldn't put the bought name of {member} ({member.id}) back: {e}")

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry):
        """Someone's nickname was changed in Discord itself. (Needs View Audit Log; without it, people
        can simply change a bought name back.)"""
        if (entry.action is not discord.AuditLogAction.member_update or not hasattr(entry.after, "nick")
                or entry.user_id == self.bot.user.id or self.economy is None or not self.economy.runs_in(entry.guild)):
            return
        if entry.user_id != entry.target.id:
            await self.save_name(entry.target.id)   # staff changed it: that counts
            return
        member = entry.guild.get_member(entry.target.id)
        if member is not None:
            await asyncio.sleep(1)   # (the member's new nickname can arrive after this event)
            await self.keep_name(member)

    # ---------------- commands ----------------

    @app_commands.command(name="shop", description="Spend your 金 on colors, channel access and streak protection")
    @app_commands.guild_only()
    async def shop(self, interaction: discord.Interaction):
        await self.open(interaction)

    async def open(self, interaction: discord.Interaction, category: Optional[str] = None):
        if not await self.ready(interaction):
            return
        # thinking=True: after a button, this answers with a new private message instead of
        # editing the message the button is on
        await interaction.response.defer(ephemeral=True, thinking=True)
        await ShopView(self, interaction.user, category).show(interaction)

    @app_commands.command(name="manage_shop", description="[ADMIN] Post the shop in a channel, with buttons everyone can use")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    @app_commands.describe(channel="Where to post it (empty: this channel). The shop message posted before is removed")
    async def manage_shop(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("You need administrator permission for this.", ephemeral=True)
            return
        if not await self.ready(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        channel = channel or interaction.channel
        about = {
            "colors": f"a new color for your name, {SIMPLE_COLOR_YEN}¥ or {RARE_COLOR_YEN}¥",
            "profile": f"a color for your `/profile`, {PROFILE_COLOR_YEN}¥",
            "permissions": f"access to the cage for {CAGE_YEN}¥ or the staff chat for {STAFF_YEN}¥",
            "streak": f"protection for days off, from {min(yen for _, yen in PROTECTION)}¥",
        }
        embed = discord.Embed(
            title="🏮 Shop", color=0xE8B923,
            description="Spend the 金 you earn by logging anime and other media. Press a button to open that part of the shop; only you will see it.\n\n"
            + "\n".join(f"{emoji} {name}: {about[key]}" for key, (emoji, name, *_) in CATEGORIES.items())
            + "\n\n`/profile` shows how much 金 you have.")
        embed.set_image(url="attachment://colors.png")
        view = discord.ui.View(timeout=None)
        for category in CATEGORIES:
            view.add_item(ShopButton(category))
        try:
            message = await channel.send(embed=embed, view=view, file=discord.File(io.BytesIO(await self.chart()), filename="colors.png"))
        except discord.HTTPException as e:
            logger.warning(f"[Shop] Can't post the shop in {channel.id}: {e}")
            await interaction.followup.send(f"I couldn't post in {channel.mention}. I need to be able to see it, send messages, "
                                            "embed links and attach files there.", ephemeral=True)
            return
        old = await self.economy.get_setting("shop_message")
        await self.economy.set_setting("shop_message", f"{channel.id},{message.id}")
        if old:
            old_channel, old_message = (int(part) for part in old.split(","))
            place = interaction.guild.get_channel(old_channel)
            if place is not None:
                try:
                    await place.get_partial_message(old_message).delete()
                except discord.HTTPException:
                    pass   # already deleted
        await interaction.followup.send(f"✅ The shop is now in {channel.mention}. People can use its buttons even if they can't "
                                        "write there.", ephemeral=True)

    @app_commands.command(name="pay", description="Give some of your 金 to another member")
    @app_commands.guild_only()
    @app_commands.describe(user="Who to pay", amount="How many ¥")
    async def pay(self, interaction: discord.Interaction, user: discord.Member, amount: app_commands.Range[int, 1]):
        if not await self.ready(interaction):
            return
        if user.bot or user.id == interaction.user.id:
            await interaction.response.send_message("You can't pay bots." if user.bot else "You can't pay yourself.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            await self.economy.transfer(str(interaction.user.id), str(user.id), amount)
        except CannotPay:
            balance = show_yen(await self.economy.balance_of(str(interaction.user.id)))
            await interaction.followup.send(f"You don't have enough 金: you have {balance}.", ephemeral=True)
            return
        await self.announce(interaction, PAY_MESSAGE.format(
            sender=interaction.user.mention, receiver=user.mention, yen=show_yen(cents(amount))), user)

    @app_commands.command(name="yen_leaderboard", description="See who has the most 金")
    @app_commands.guild_only()
    @app_commands.describe(page="Page number (10 members per page)")
    async def yen_leaderboard(self, interaction: discord.Interaction, page: app_commands.Range[int, 1] = 1):
        if not await self.ready(interaction):
            return
        await interaction.response.defer()
        guild = interaction.guild
        balances = await self.economy.all_balances()
        ranked = sorted(((amount, member) for user_id, amount in balances.items()
                         if amount > 0 and (member := guild.get_member(int(user_id))) and not member.bot),
                        key=lambda pair: (-pair[0], pair[1].id))
        pages = max(1, math.ceil(len(ranked) / 10))
        page = min(page, pages)
        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        lines = [f"{medals.get(place, f'{place}.')} {member.mention}: {show_yen(amount)}"
                 for place, (amount, member) in enumerate(ranked, 1)][(page - 1) * 10:page * 10]
        embed = discord.Embed(title="🏮 金 Leaderboard", description="\n".join(lines) or "Nobody has any 金 yet.", color=0xE8B923)
        own = next((place for place, (_, member) in enumerate(ranked, 1) if member.id == interaction.user.id), None)
        embed.set_footer(text=f"Page {page} of {pages}" + (
            f" • You're #{own} with {show_yen(balances[str(interaction.user.id)])}" if own else ""))
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="bail", description=f"Free someone (or yourself) from the cage for {BAIL_YEN}¥")
    @app_commands.guild_only()
    @app_commands.describe(user="Who to free (leave empty to free yourself)")
    async def bail(self, interaction: discord.Interaction, user: Optional[discord.Member] = None):
        from .consequences import PENALTY_ROLE_ID
        if not await self.ready(interaction):
            return
        target = user or interaction.user
        own = target.id == interaction.user.id
        consequences = self.bot.get_cog("ConsequencesCog")
        if consequences is None or not any(role.id == PENALTY_ROLE_ID for role in target.roles):
            await interaction.response.send_message(
                "You're not in the cage." if own else f"{target.mention} isn't in the cage.", ephemeral=True, allowed_mentions=pings())
            return
        await interaction.response.defer(ephemeral=True)
        payer, key = str(interaction.user.id), f"bail:{secrets.token_hex(8)}"
        try:
            await self.economy.spend(payer, key, BAIL_YEN)
        except CannotPay as e:
            await interaction.followup.send(str(e), ephemeral=True)
            return
        async with consequences.lock:
            error = await consequences.release(consequences.guild_state(interaction.guild), target,
                                               reason=f"Bail paid by {interaction.user} ({interaction.user.id})")
        if error:
            await self.economy.take_back(payer, key)
            await interaction.followup.send(f"{error} You weren't charged.", ephemeral=True)
            return
        await self.announce(interaction, (BAIL_SELF_MESSAGE if own else BAIL_MESSAGE).format(
            user=interaction.user.mention, target=target.mention, yen=show_yen(cents(BAIL_YEN))), target)

    @app_commands.command(name="mute", description=f"Time someone out: 1¥ for every {MUTE_SECONDS_PER_YEN} seconds, {MUTES_PER_DAY} times a day")
    @app_commands.guild_only()
    @app_commands.describe(user="Who to time out", time="How long, e.g. 30s, 5m or 1h30m (a plain number is seconds)")
    async def mute(self, interaction: discord.Interaction, user: discord.Member, time: str):
        if not await self.ready(interaction):
            return
        guild, seconds = interaction.guild, parse_time(time)
        problem = None
        if seconds < 1:
            problem = "I couldn't read that time. Try something like `30s`, `5m` or `1h30m`."
        elif seconds > MUTE_MAX.total_seconds():
            problem = f"The longest possible timeout is {MUTE_MAX.days} days."
        elif user.bot:
            problem = "You can't mute bots."
        elif user.is_timed_out():
            # A new timeout replaces the old one, so this would let people out of a longer one early
            problem = f"{user.mention} is already timed out."
        elif user.id == guild.owner_id or user.guild_permissions.administrator or user.top_role >= guild.me.top_role:
            problem = f"Discord doesn't let me time out {user.mention} (an admin, or a role above mine)."
        if problem:
            await interaction.response.send_message(problem, ephemeral=True, allowed_mentions=pings())
            return
        await interaction.response.defer(ephemeral=True)
        payer, yen = str(interaction.user.id), math.ceil(seconds / MUTE_SECONDS_PER_YEN)
        today = await self.economy.local_today(payer, str(guild.id))
        used = await self.economy.owned(payer, f"mute:{today}:")
        if len(used) >= MUTES_PER_DAY:
            await interaction.followup.send(f"You've already used `/mute` {MUTES_PER_DAY} times today.", ephemeral=True)
            return
        # Numbered per day, so two commands at the same moment can't both use the last one
        key = f"mute:{today}:{next(n for n in range(1, MUTES_PER_DAY + 1) if str(n) not in used)}"
        try:
            await self.economy.spend(payer, key, yen, already="One /mute at a time, please.")
        except CannotPay as e:
            await interaction.followup.send(str(e), ephemeral=True)
            return
        try:
            await user.timeout(timedelta(seconds=seconds), reason=f"/mute by {interaction.user} ({interaction.user.id}) for {yen}¥")
        except discord.HTTPException as e:
            logger.error(f"[Shop] /mute on {user} ({user.id}) failed: {e}")
            await self.economy.take_back(payer, key)
            await interaction.followup.send("I couldn't time them out: I'm missing the Timeout Members permission. "
                                            "You weren't charged. Please tell an admin.", ephemeral=True)
            return
        await self.announce(interaction, MUTE_MESSAGE.format(
            user=interaction.user.mention, target=user.mention, yen=show_yen(cents(yen)), time=say_time(seconds)), user)

    @app_commands.command(name="rename", description=f"Give someone a new nickname, or their old name back, for {RENAME_YEN}¥")
    @app_commands.guild_only()
    @app_commands.describe(user="Who to rename (you can pick yourself)", nickname="Their new nickname. Leave it empty to give them their old name back")
    async def rename(self, interaction: discord.Interaction, user: discord.Member, nickname: Optional[app_commands.Range[str, 1, 32]] = None):
        if not await self.ready(interaction):
            return
        guild, old, own = interaction.guild, user.display_name, user.id == interaction.user.id
        bought = await self.bought_name(user.id)
        if bought and bought[1] != user.nick:
            bought = None   # it was changed some other way since
        fixing = nickname is None
        new = (bought[0] if bought else None) if fixing else " ".join(nickname.split())
        problem = None
        if user.bot:
            problem = "You can't rename bots."
        elif fixing and not bought:
            problem = f"Nobody renamed {'you' if own else user.mention}. To give {'yourself' if own else 'them'} a new name, fill in `nickname`."
        elif new == "":
            problem = "That nickname is empty."
        elif not fixing and new == old:
            problem = f"{user.mention} is already called that."
        elif user.id == guild.owner_id or user.top_role >= guild.me.top_role:
            problem = f"Discord doesn't let me rename {user.mention} (the server's owner, or a role above mine)."
        if problem:
            await interaction.response.send_message(problem, ephemeral=True, allowed_mentions=pings())
            return
        await interaction.response.defer(ephemeral=True)
        payer, key = str(interaction.user.id), f"rename:{secrets.token_hex(8)}"
        async with self.rename_lock:
            try:
                await self.economy.spend(payer, key, RENAME_YEN)
            except CannotPay as e:
                await interaction.followup.send(str(e), ephemeral=True)
                return
            before = user.nick
            try:
                await user.edit(nick=new, reason=f"/rename by {interaction.user} ({interaction.user.id})")
            except discord.HTTPException as e:
                logger.error(f"[Shop] /rename on {user} ({user.id}) failed: {e}")
                await self.economy.take_back(payer, key)
                await interaction.followup.send("I couldn't rename them. Either Discord doesn't accept that nickname, or I'm missing the "
                                                "Manage Nicknames permission. You weren't charged.", ephemeral=True)
                return
            if fixing or own:
                await self.save_name(user.id)
            else:   # (renamed again: keep the name from before the first time)
                last = await self.bought_name(user.id)
                await self.save_name(user.id, last[0] if last and last[1] == before else before, new)
        message = ((FIX_OWN_NAME_MESSAGE if own else FIX_NAME_MESSAGE) if fixing else (RENAME_SELF_MESSAGE if own else RENAME_MESSAGE))
        await self.announce(interaction, message.format(
            user=interaction.user.mention, yen=show_yen(cents(RENAME_YEN)), target=user.mention,
            old=discord.utils.escape_markdown(discord.utils.escape_mentions(old))), user)

    @app_commands.command(name="manage_yen", description="[ADMIN] Give 金 to a member or take some away (e.g. for a custom role)")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    @app_commands.describe(action="Give or take", user="Whose 金", amount="How many ¥", reason="Optional note, shown in the reply")
    @app_commands.choices(action=[app_commands.Choice(name="Give", value="give"), app_commands.Choice(name="Take", value="take")])
    async def manage_yen(self, interaction: discord.Interaction, action: app_commands.Choice[str], user: discord.Member,
                         amount: app_commands.Range[int, 1], reason: Optional[str] = None):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("You need administrator permission for this.", ephemeral=True)
            return
        if not await self.ready(interaction):
            return
        user_id, key = str(user.id), f"admin:{secrets.token_hex(8)}"
        try:
            if action.value == "give":
                await self.economy.award(user_id, key, amount)
            else:
                await self.economy.spend(user_id, key, amount)
        except CannotPay:
            text = f"{user.mention} doesn't have that much: they have {show_yen(await self.economy.balance_of(user_id))}."
        else:
            logger.info(f"[Shop] {interaction.user} ({interaction.user.id}) {action.value} {amount}¥: {user} ({user.id}), {reason!r}")
            text = (f"✅ {'Gave' if action.value == 'give' else 'Took'} {show_yen(cents(amount))} "
                    f"{'to' if action.value == 'give' else 'from'} {user.mention}. They now have "
                    f"{show_yen(await self.economy.balance_of(user_id))}." + (f" ({reason})" if reason else ""))
        await interaction.response.send_message(text, ephemeral=True, allowed_mentions=pings())


async def setup(bot):
    await bot.add_cog(ShopCog(bot))

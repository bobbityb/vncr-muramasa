"""
LJTA (Learn Japanese Through Anime) - 金, ranks in between, monthly roles and streaks (anime bot only)

金 (shown as ¥)
- 1¥ per hour of anime logged, and half of that for other media, times the member's streak boost
  at the time of the log. Only whole ¥ are paid; the rest carries over (0.5h, then 1.5h more = +2¥).
- Other media also count 10% towards ranks: 10 hours are worth 1 hour of anime. Monthly roles,
  the 15h reward and the top 3 only count anime.
- Other media count if they were logged with this bot since it started counting them (meta
  "yen_rate" and "rank_rate"), so nobody suddenly got 金 and ranks for years of old logs.
- Bonuses: reaching a rank or a rank in between, streak roles, the 15h reward role, the
  monthly top 3, and the monthly paycheck.
- Worked out from the logs themselves (each log remembers its boost and its streak day), so
  undoing, shortening or removing a log always takes back exactly what it gave, and logging
  it again never pays a bonus twice. Bonuses are kept in data/anime_yen.db.

Logs dated over OLD_LOG_DAYS days ago are kept in the member's history, but don't count
towards ranks, 金, streaks, monthly roles, the 15h reward or the top 3 (meta "no_level").

Streaks
- A streak counts the days from its first logged day to the latest one. It grows whenever
  the member logs something, anime or not.
- It's split into stretches that end at each streak role: days 1-7, 8-14, 15-21, 22-30,
  31-60, and so on every 30 days. In each stretch at least half the days need a log.
  When a day passes that makes it more than half missed, the streak ends and the next log starts
  a new one. The member is warned 24 hours before, when that last day starts.
- A day counts if it's logged the same day or the day after (in the member's timezone), so
  logging "yesterday" works and brings back a streak that ended last night, but older days
  can't be filled in to build a streak.
- Protected days (bought in /shop) are skipped when nothing is logged on them: they're not
  missed, and they don't make the streak longer.
- On the first start, members get the 金 for the logs and roles they already have.

Month boundaries are UTC, like the penalty/reward/top 3 in consequences.py.
"""

import asyncio
import logging
import math
import secrets
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

import aiosqlite
import discord
from discord.ext import commands, tasks

from cogs.immersion import ANIME_CLASS_ROLE_DEFINITIONS, _format_duration_value

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# SETTINGS - edit role IDs, amounts and messages here.
# A role ID left as None is simply not given; everything else still works.
# ---------------------------------------------------------------------------

# Ranks in between: at 25%, 50% and 75% of the way to the next rank, from the 100h rank on.
# hours -> role ID
INTERMEDIATE_ROLE_IDS: Dict[int, Optional[int]] = {
    125: 1586615954304147576, 150: 1586615919239757845, 175: 1586615855888990281,        # 偉人 (100h) -> 傑人 (200h)
    250: 1586615734161645659, 300: 1586615704663236618, 350: 1586615667459760188,        # 傑人 (200h) -> 達人 (400h)
    475: 1586615526988193895, 550: 1586615490262999130, 625: 1586615438974918726,        # 達人 (400h) -> 聖人 (700h)
    775: 1586615301796270210, 850: 1586615251984720053, 925: 1586615219826983035,        # 聖人 (700h) -> 超人 (1000h)
    1125: 1586615022421807218, 1250: 1586614989240930416, 1375: 1586614932756242533,     # 超人 (1000h) -> 天人 (1500h)
    1625: 1586614828099702835, 1750: 1586614792603566190, 1875: 1586614747300757605,     # 天人 (1500h) -> 神人 (2000h)
}
# Monthly roles, removed at the start of each month: (hours, role ID, ¥ in the paycheck)
MONTHLY_ROLES: List[Tuple[int, Optional[int], float]] = [
    (5, 1586614713024778412, 2),
    (10, 1586679963560710184, 4),
    (20, 1586680018937839686, 8),
    (50, 1586680077754835104, 20),
    (100, 1586680119576104970, 40),
]
# Streak roles: days -> role ID. Each pays 1¥ per day since the previous one.
STREAK_ROLE_IDS: Dict[int, Optional[int]] = {
    7: 1586680873913286807,
    14: 1586680858339704832,
    21: 1586680835082289323,
    30: 1586680796427587644,
    60: 1586680773350531072,
    90: 1586680743835213824,
    120: 1586680720846356651,
    150: 1586680691733827736,
    180: 1586680610821378098,
    210: 1586680578797731881,
    240: 1586680502839025685,
    270: 1586680472132649000,
    300: 1586680454688280617,
    330: 1586680409024897024,
    360: 1586680276161925212,
}

YEN_PER_HOUR = 1
OTHER_MEDIA_PERCENT = 50                # manga, VNs, books, games, videos and manual logs earn this share of it
OTHER_MEDIA_RANK_PERCENT = 10           # and this share of their time counts towards ranks
# ¥ for reaching each rank: hours -> ¥
RANK_BONUSES: Dict[int, float] = {
    1: 1, 10: 5, 25: 10, 50: 20, 100: 50, 200: 100, 400: 200, 700: 300, 1000: 400, 1500: 500, 2000: 1000,
}
INTERMEDIATE_BONUS_SHARE = 0.5          # ranks in between pay this share of the hours they took
STREAK_BOOSTS = [(90, 100), (30, 50), (7, 25)]   # (streak days, % more ¥ per hour), highest first
REWARD_ROLE_BONUS = 5                   # the 15h reward role (consequences.py)
TOP_BONUSES = [50, 25, 10]              # monthly top 3: 1st, 2nd, 3rd (consequences.py)
OLD_LOG_DAYS = 14                       # logs dated longer ago than this don't count

PAYCHECK_CHANNEL_ID = 1416801076887289906
STREAK_CHANNEL_ID = 1415741464545329272          # streak warnings

PAYCHECK_MESSAGE = "💴 The paycheck for {month} has arrived!\n{lines}\nYour monthly roles start over from today. Good luck!"
PAYCHECK_LINE = "{role}: +{yen} each ({count})"
MONTHLY_ROLE_MESSAGE = "📅 {user} you've logged {hours}h of anime this month and got {role}! It's worth +{yen} in this month's paycheck."
STREAK_ROLE_MESSAGE = "🔥 {user} your streak has increased to {days} days! You got {role}+{yen}. Your current earning boost: +{boost}%."
# Said instead when a late log (for yesterday) brings back a streak that had just ended
STREAK_BACK_MESSAGE = "🔥 {user} your {days}-day streak is back! Your current earning boost: +{boost}%."
# Posted when a member's last day off starts, so 24 hours before the streak ends.
# {when} is a live countdown, like "in 24 hours".
STREAK_WARNING_MESSAGE = (
    "⏰ Log some immersion to keep these streaks:\n{lines}\n"
    "(You can turn these reminders off with the button in `/profile`.)"
)
STREAK_WARNING_LINE = "• {user} your {days}-day streak (+{boost}% 金) ends {when}"
STREAK_ENDED_LINE = "💔 {user}'s {days}-day streak has ended. Log some immersion to start a new one!"
OLD_LOG_NOTE = (
    f"This log is dated over {OLD_LOG_DAYS} days ago, so it's saved in your history but doesn't count "
    "towards your rank, 金 or streak."
)
NO_DURATION_NOTE = "Add a duration to your logs to earn 金 for them."
RANK_LINE = "Rank: +{time} ({rate}% rate)"   # for media other than anime


# ---------------------------------------------------------------------------
# Rules, worked out from the settings (no Discord or database here)
# ---------------------------------------------------------------------------
STREAK_DAYS = sorted(STREAK_ROLE_IDS)
MAJOR_HOURS = [int(d["min_hours"]) for d in ANIME_CLASS_ROLE_DEFINITIONS]


def intermediate_bonuses() -> Dict[int, float]:
    """hours -> ¥ for each rank in between: half the hours since the rank before it."""
    result = {}
    for low, high in zip(MAJOR_HOURS, MAJOR_HOURS[1:]):
        if low < 100:
            continue
        step = (high - low) / 4
        for quarter in (1, 2, 3):
            result[int(low + step * quarter)] = step * INTERMEDIATE_BONUS_SHARE
    return result


ALL_RANK_BONUSES: Dict[int, float] = dict(sorted({**RANK_BONUSES, **intermediate_bonuses()}.items()))


def cents(yen: float) -> int:
    return round(yen * 100)


def show_yen(amount: int) -> str:
    """Hundredths of ¥ -> '12.5¥'"""
    whole, rest = divmod(abs(amount), 100)
    text = f"{whole:,}" + (f".{rest:02d}".rstrip("0") if rest else "")
    return f"{'-' if amount < 0 else ''}{text}¥"


POINTS_PER_YEN = 3600 * 100 * 100   # an hour at 100% with no boost


def earned_whole_yen(points: int) -> int:
    """points = seconds x (100 + boost %) x rate % summed over logs -> whole ¥ earned."""
    return points * YEN_PER_HOUR // POINTS_PER_YEN


def boost_for(days: int) -> int:
    """Streak length -> % more ¥ per hour."""
    return next((percent for needed, percent in STREAK_BOOSTS if days >= needed), 0)


def stretch_of(day_number: int) -> Tuple[int, int]:
    """The stretch (first day, last day) that this day of a streak falls in."""
    previous = 0
    for end in STREAK_DAYS:
        if day_number <= end:
            return previous + 1, end
        previous = end
    extra = (day_number - previous - 1) // 30
    return previous + 30 * extra + 1, previous + 30 * (extra + 1)


@dataclass
class Run:
    """One streak: from its first logged day to its last."""
    start: date
    length: int
    alive: bool


def streak_runs(days: Set[date], last_closed: date, protected: Set[date] = frozenset()) -> List[Run]:
    """Every streak in these logged days, oldest first; only the last can still be alive.
    Days after last_closed that aren't logged don't count as missed yet."""
    ordered, runs, i = sorted(days), [], 0
    while i < len(ordered):
        start = day = ordered[i]
        final_day = max(ordered[-1], last_closed)
        length = number = missed = 0
        ended = None
        while day <= final_day:
            logged = day in days
            if logged or day not in protected:   # (a protected day without a log is skipped)
                number += 1
                first, end = stretch_of(number)
                if number == first:
                    missed = 0
                if logged:
                    length = number
                elif day <= last_closed:
                    missed += 1
                    if missed > (end - first + 1) // 2:
                        ended = day
                        break
            day += timedelta(days=1)
        runs.append(Run(start, length, ended is None))
        if ended is None:
            break
        i = bisect_right(ordered, ended)
    return runs


@dataclass
class Streak:
    days: int = 0                 # current streak (0 = none)
    best: int = 0
    runs: List[Run] = field(default_factory=list)
    at_risk: bool = False         # ends when today is over, unless they log today

    @property
    def start(self) -> str:
        return self.runs[-1].start.isoformat() if self.days else ""

    @property
    def role_days(self) -> int:
        """The streak role they should have (its days), or 0."""
        return max((d for d in STREAK_DAYS if d <= self.days), default=0)

    @property
    def boost(self) -> int:
        return boost_for(self.days)


def streak_of(days: Set[date], today: date, protected: Set[date] = frozenset()) -> Streak:
    """today is the member's local date. A day counts as missed once it's over."""
    if not days:
        return Streak()
    runs = streak_runs(days, today - timedelta(days=1), protected)
    current = runs[-1] if runs[-1].alive else None
    streak = Streak(days=current.length if current else 0, best=max(r.length for r in runs), runs=runs)
    if current and today not in days:
        streak.at_risk = not streak_runs(days, today, protected)[-1].alive
    return streak


def monthly_tier(seconds: int) -> Optional[Tuple[int, Optional[int], float]]:
    """The highest monthly role for this much anime in a month, or None."""
    return next((tier for tier in reversed(MONTHLY_ROLES) if seconds >= tier[0] * 3600), None)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def month_key(when: datetime) -> str:
    return f"{when.year:04d}-{when.month:02d}"


def shift_month(month: str, n: int) -> str:
    year, number = (int(part) for part in month.split("-"))
    index = year * 12 + number - 1 + n
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def month_name(month: str) -> str:
    return datetime.strptime(month, "%Y-%m").strftime("%B %Y")


# SQL: logs that count. This runs over every log after each /log_anime, so it only looks
# inside logs added well after their date (the only ones that can be marked "no_level"), with a
# plain text search instead of reading JSON. (json_set writes it without the space.)
COUNTED = ("NOT (julianday(created_at) - julianday(date) > 13 "
           "AND (instr(COALESCE(meta, ''), '\"no_level\": true') > 0 OR instr(COALESCE(meta, ''), '\"no_level\":true') > 0))")
# SQL: the log's meta, or {} if it's broken, so one bad log can't fail a whole query
_META = "CASE WHEN json_valid(meta) THEN meta ELSE '{}' END"
# SQL: anime, or another medium that earns 金 (and counts towards ranks)
_EARNS = "(media_type = 'anime' OR instr(COALESCE(meta, ''), '\"yen_rate\"') > 0)"


def _rate(name: str) -> str:
    """SQL: the log's rate in %: 100 for anime, else what its meta says."""
    return f"CASE WHEN media_type = 'anime' THEN 100 ELSE COALESCE(json_extract({_META}, '$.{name}'), 0) END"


# SQL: what the log earns, in seconds x boost % x rate %; and what it adds to the rank, in seconds x rate %
_POINTS = f"duration * (100 + COALESCE(json_extract({_META}, '$.yen_boost'), 0)) * {_rate('yen_rate')}"
_RANK = f"duration * {_rate('rank_rate')}"


@dataclass
class Facts:
    """What a member's logs add up to."""
    seconds: int = 0         # towards ranks: anime, and 10% of other media
    points: int = 0          # all media, towards 金: seconds x (100 + boost %) x rate %
    month_seconds: int = 0   # anime this month
    month_rank: int = 0      # towards ranks this month
    days: Set[date] = field(default_factory=set)   # days that count towards streaks
    protected: Set[date] = field(default_factory=set)   # days with streak protection


# ---------------------------------------------------------------------------
# The streak notifications button in /profile
# ---------------------------------------------------------------------------
class StreakNotifyButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"streak_notify:(?P<user_id>[0-9]+)",
):
    """Turns the member's own streak notifications off, and on again. Keeps working after
    the bot restarts (registered in EconomyCog.cog_load)."""

    def __init__(self, user_id: int, enabled: bool = True):
        super().__init__(discord.ui.Button(custom_id=f"streak_notify:{user_id}"))
        self.user_id = user_id
        self.show(enabled)

    def show(self, enabled: bool):
        self.item.label = "Turn off streak notifications" if enabled else "Turn on streak notifications"
        self.item.emoji = "🔕" if enabled else "🔔"
        self.item.style = discord.ButtonStyle.secondary if enabled else discord.ButtonStyle.success

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(int(match["user_id"]))

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "This button is for the owner of this profile. Use `/profile` to see yours.", ephemeral=True)
            return
        economy = interaction.client.get_cog("EconomyCog")
        if economy is None:
            await interaction.response.send_message("Streaks aren't available right now.", ephemeral=True)
            return
        enabled = await economy.toggle_streak_notifications(str(self.user_id))
        self.show(enabled)
        await interaction.response.edit_message(view=self.view)
        await interaction.followup.send(
            "🔔 Streak notifications are on: you'll be pinged when your streak earns a role or is about to end."
            if enabled else
            "🔕 Streak notifications are off. Your streak, its roles and its 金 boost keep working.",
            ephemeral=True,
        )


class CannotPay(Exception):
    """A payment that didn't happen. The text is meant for the member."""


Send = Callable[..., Awaitable[Any]]


class EconomyCog(commands.Cog):
    """金, ranks in between, monthly roles and streaks for the anime bot"""

    def __init__(self, bot):
        self.bot = bot
        # The main data/ folder (next to vnbot.db), which Docker keeps between rebuilds
        data_dir = Path(__file__).resolve().parents[3] / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = str(data_dir / "anime_yen.db")
        self.lock = asyncio.Lock()
        self.last_full_sync: Optional[datetime] = None

    async def cog_load(self):
        await self.init_db()
        self.bot.add_dynamic_items(StreakNotifyButton)
        missing = self.missing_roles()
        if missing:
            logger.warning(f"[Economy] Role IDs not filled in yet ({len(missing)}): {', '.join(missing)}")
        self.upkeep.start()

    async def cog_unload(self):
        self.upkeep.cancel()

    @staticmethod
    def missing_roles(guild: Optional[discord.Guild] = None) -> List[str]:
        """Roles whose ID isn't filled in, or (given a server) that don't exist there."""
        def missing(role_id: Optional[int]) -> bool:
            return not role_id or (guild is not None and guild.get_role(role_id) is None)
        return ([f"{h}h rank" for h, role_id in INTERMEDIATE_ROLE_IDS.items() if missing(role_id)]
                + [f"{h}h this month" for h, role_id, _ in MONTHLY_ROLES if missing(role_id)]
                + [f"{d}-day streak" for d, role_id in STREAK_ROLE_IDS.items() if missing(role_id)])

    # ---------------- storage ----------------

    async def init_db(self):
        async with aiosqlite.connect(self.db_path) as db:
            await db.executescript("""
                -- Every ¥ that isn't from hours logged. amount is in hundredths of ¥. The key
                -- says what it was for, so nothing is ever paid twice.
                CREATE TABLE IF NOT EXISTS yen_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    key TEXT NOT NULL,
                    amount INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE (user_id, key)
                );
                CREATE TABLE IF NOT EXISTS yen_members (
                    user_id TEXT PRIMARY KEY,
                    streak_notify INTEGER NOT NULL DEFAULT 1,
                    streak_role INTEGER NOT NULL DEFAULT 0,   -- days of the streak role last seen
                    streak_days INTEGER NOT NULL DEFAULT 0,   -- streak last seen
                    streak_start TEXT NOT NULL DEFAULT '',    -- first day of the last streak that had a role
                    streak_top INTEGER NOT NULL DEFAULT 0,    -- days of the highest role that streak got
                    month_role TEXT NOT NULL DEFAULT '',      -- "2026-12:20" = the 20h role
                    warned_day TEXT NOT NULL DEFAULT ''       -- last day they were warned
                );
                CREATE TABLE IF NOT EXISTS yen_settings (key TEXT PRIMARY KEY, value TEXT);
                -- Members who can only write in Japanese (/japanese_only)
                CREATE TABLE IF NOT EXISTS yen_japanese_only (user_id TEXT PRIMARY KEY, until TEXT NOT NULL);
                -- Members with a nickname someone else paid for (/rename), and the one they had before
                CREATE TABLE IF NOT EXISTS yen_nicknames (
                    user_id TEXT PRIMARY KEY,
                    original TEXT,
                    nickname TEXT NOT NULL
                );
                -- Days with streak protection (bought in /shop)
                CREATE TABLE IF NOT EXISTS yen_protected (
                    user_id TEXT NOT NULL,
                    day TEXT NOT NULL,
                    PRIMARY KEY (user_id, day)
                );
            """)
            await db.commit()

    async def _write(self, sql: str, args: tuple = ()):
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(sql, args)
            await db.commit()

    async def get_setting(self, key: str) -> Optional[str]:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute("SELECT value FROM yen_settings WHERE key = ?", (key,)) as cur:
                row = await cur.fetchone()
        return row[0] if row else None

    async def set_setting(self, key: str, value: str):
        await self._write("INSERT OR REPLACE INTO yen_settings (key, value) VALUES (?, ?)", (key, value))

    async def member_state(self, user_id: str) -> Optional[Dict[str, Any]]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM yen_members WHERE user_id = ?", (user_id,)) as cur:
                row = await cur.fetchone()
        return dict(row) if row else None

    async def update_state(self, user_id: str, **values):
        columns = ", ".join(f"{name} = ?" for name in values)
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("INSERT OR IGNORE INTO yen_members (user_id) VALUES (?)", (user_id,))
            await db.execute(f"UPDATE yen_members SET {columns} WHERE user_id = ?", (*values.values(), user_id))
            await db.commit()

    async def toggle_streak_notifications(self, user_id: str) -> bool:
        """Switch their streak notifications; returns whether they're on now."""
        enabled = not await self.streak_notifications(user_id)
        await self.update_state(user_id, streak_notify=int(enabled))
        return enabled

    async def streak_notifications(self, user_id: str) -> bool:
        state = await self.member_state(user_id)
        return bool(state["streak_notify"]) if state else True

    async def award(self, user_id: str, key: str, yen: float) -> bool:
        """Pay a one-off bonus. The same key never pays twice. True if it was paid now."""
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                "INSERT OR IGNORE INTO yen_ledger (user_id, key, amount, created_at) VALUES (?, ?, ?, ?)",
                (str(user_id), key, cents(yen), now_utc().isoformat()),
            )
            await db.commit()
            return cur.rowcount > 0

    async def spend(self, user_id: str, key: str, yen: float, already: str = "You already have this.") -> int:
        """Take ¥ for something, if they have enough. The same key is never paid twice (`already`
        is said then). Returns what they have left, in hundredths; raises CannotPay."""
        async with self.lock:
            return await self._spend(user_id, key, yen, already)

    async def _spend(self, user_id: str, key: str, yen: float, already: str = "You already have this.") -> int:
        """spend(), for callers that already hold the lock."""
        balance = await self.balance(user_id, await self.load_facts(user_id))
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute("SELECT 1 FROM yen_ledger WHERE user_id = ? AND key = ?", (user_id, key)) as cur:
                if await cur.fetchone():
                    raise CannotPay(already)
            if balance < cents(yen):
                raise CannotPay(f"You don't have enough 金: this costs {show_yen(cents(yen))} and you have {show_yen(balance)}.")
            await db.execute("INSERT INTO yen_ledger (user_id, key, amount, created_at) VALUES (?, ?, ?, ?)",
                             (user_id, key, -cents(yen), now_utc().isoformat()))
            await db.commit()
        return balance - cents(yen)

    async def take_back(self, user_id: str, key: str):
        """Undo one ledger entry, e.g. a purchase that couldn't be carried out."""
        await self._write("DELETE FROM yen_ledger WHERE user_id = ? AND key = ?", (user_id, key))

    async def owned(self, user_id: str, prefix: str) -> Set[str]:
        """What they've bought: the part after `prefix` of their ledger keys, e.g. owned(id, "color:")."""
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute("SELECT key FROM yen_ledger WHERE user_id = ? AND substr(key, 1, ?) = ?",
                                  (user_id, len(prefix), prefix)) as cur:
                return {key[len(prefix):] for (key,) in await cur.fetchall()}

    async def transfer(self, sender: str, receiver: str, yen: int) -> int:
        """Move ¥ from one member to another. Returns what the sender has left; raises CannotPay."""
        key = f"pay:{secrets.token_hex(8)}"
        async with self.lock:
            left = await self._spend(sender, key, yen)
            await self.award(receiver, key, yen)
        return left

    async def balance_of(self, user_id: str) -> int:
        return await self.balance(user_id, await self.load_facts(user_id))

    async def all_balances(self) -> Dict[str, int]:
        """Everyone's 金 in hundredths of ¥."""
        totals: Dict[str, int] = {}
        async with aiosqlite.connect(self.immersion.db.db_path) as db:
            async with db.execute(
                f"""SELECT user_id, SUM({_POINTS}) FROM immersion_activities
                    WHERE {_EARNS} AND deleted_at IS NULL AND {COUNTED} GROUP BY user_id""",
            ) as cur:
                async for user_id, points in cur:
                    totals[str(user_id)] = earned_whole_yen(int(points or 0)) * 100
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute("SELECT user_id, SUM(amount) FROM yen_ledger GROUP BY user_id") as cur:
                async for user_id, amount in cur:
                    totals[user_id] = totals.get(user_id, 0) + int(amount)
        for blocked in await self.immersion.db.get_blacklisted_user_ids():
            totals.pop(str(blocked), None)
        return totals

    async def protect_streak(self, member: discord.Member, days: int, yen: float) -> date:
        """Sell `days` days of streak protection, from today (or from after the days already
        logged or protected). Returns the last protected day; raises CannotPay."""
        user_id, guild_id = str(member.id), str(member.guild.id)
        async with self.lock:
            facts, streak = await self.read(user_id, guild_id)
            if not streak.days:
                raise CannotPay("You don't have a streak to protect right now. Log some immersion to start one first.")
            today = await self.local_today(user_id, guild_id)
            first = max([today, *(day + timedelta(days=1) for day in facts.protected)])
            if first == today and today in facts.days:
                first += timedelta(days=1)   # today is already logged
            await self._spend(user_id, f"protect:{secrets.token_hex(8)}", yen)
            async with aiosqlite.connect(self.db_path) as db:
                await db.executemany("INSERT OR IGNORE INTO yen_protected (user_id, day) VALUES (?, ?)",
                                     [(user_id, (first + timedelta(days=n)).isoformat()) for n in range(days)])
                await db.commit()
            return first + timedelta(days=days - 1)

    async def ledger_total(self, user_id: str) -> int:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute("SELECT COALESCE(SUM(amount), 0) FROM yen_ledger WHERE user_id = ?", (user_id,)) as cur:
                return int((await cur.fetchone())[0])

    # ---------------- what the logs add up to ----------------

    @property
    def immersion(self):
        return self.bot.get_cog("ImmersionCog")

    async def rank_seconds_by_user(self) -> Dict[str, int]:
        """Everyone's time that counts towards ranks: anime, and 10% of other media."""
        return await self._sum_by_user(f"SUM({_RANK}) / 100", _EARNS)

    async def anime_seconds_by_user(self, month: str) -> Dict[str, int]:
        """Everyone's anime time that counts in one month ("YYYY-MM")."""
        return await self._sum_by_user("SUM(duration)", "media_type = 'anime' AND date >= ? AND date < ?",
                                       (f"{month}-01", f"{shift_month(month, 1)}-01"))

    async def _sum_by_user(self, total: str, where: str, args: tuple = ()) -> Dict[str, int]:
        async with aiosqlite.connect(self.immersion.db.db_path) as db:
            async with db.execute(
                f"SELECT user_id, {total} FROM immersion_activities "
                f"WHERE {where} AND deleted_at IS NULL AND {COUNTED} GROUP BY user_id", args,
            ) as cur:
                totals = {str(user_id): int(seconds or 0) async for user_id, seconds in cur}
        for blocked in await self.immersion.db.get_blacklisted_user_ids():
            totals.pop(str(blocked), None)
        return totals

    async def load_facts(self, user_id: str) -> Facts:
        """Everything one member's logs add up to (nothing for blacklisted members)."""
        if user_id in await self.immersion.db.get_blacklisted_user_ids():
            return Facts()
        month = month_key(now_utc())
        dates = (f"{month}-01", f"{shift_month(month, 1)}-01")
        where = f"user_id = ? AND {_EARNS} AND deleted_at IS NULL AND {COUNTED}"
        async with aiosqlite.connect(self.immersion.db.db_path) as db:
            async with db.execute(
                f"""SELECT SUM({_RANK}) / 100,
                           SUM({_POINTS}),
                           SUM(CASE WHEN media_type = 'anime' AND date >= ? AND date < ? THEN duration ELSE 0 END),
                           SUM(CASE WHEN date >= ? AND date < ? THEN {_RANK} ELSE 0 END) / 100
                    FROM immersion_activities WHERE {where}""",
                (*dates, *dates, user_id),
            ) as cur:
                facts = Facts(*(int(value or 0) for value in await cur.fetchone()))
            # The log's own streak day; logs from before streaks existed count for their date
            # if they were logged within about a day of it. Time given by an admin doesn't count.
            # (Manga, books and VNs can be logged without a duration: those days count too.)
            async with db.execute(
                f"""SELECT DISTINCT COALESCE(
                           json_extract({_META}, '$.streak_day'),
                           CASE WHEN ABS(julianday(created_at) - julianday(date)) < 2 THEN substr(date, 1, 10) END)
                    FROM immersion_activities
                    WHERE {where} AND (duration > 0 OR media_type IS NOT 'anime')
                          AND json_extract({_META}, '$.admin_adjustment') IS NULL""",
                (user_id,),
            ) as cur:
                for (day,) in await cur.fetchall():
                    if day:
                        facts.days.add(date.fromisoformat(day))
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute("SELECT day FROM yen_protected WHERE user_id = ?", (user_id,)) as cur:
                facts.protected = {date.fromisoformat(day) for (day,) in await cur.fetchall()}
        return facts

    async def local_today(self, user_id: str, guild_id: Optional[str]) -> date:
        tz = await self.immersion.time_service.get_time_location(user_id, guild_id)
        return now_utc().astimezone(tz).date()

    # ---------------- bonuses for ranks and streaks ----------------

    @staticmethod
    def earned_bonuses(facts: Facts, streak: Streak) -> Dict[str, int]:
        """The rank and streak bonuses their logs have earned: key -> hundredths of ¥."""
        due = {f"rank:{h}": cents(yen) for h, yen in ALL_RANK_BONUSES.items() if facts.seconds >= h * 3600}
        for run in streak.runs:
            previous = 0
            for days in STREAK_DAYS:
                if days <= run.length:
                    due[f"streak:{run.start}:{days}"] = cents(days - previous)
                previous = days
        return due

    async def settle(self, user_id: str, facts: Facts, streak: Streak) -> Dict[Tuple[str, int], int]:
        """Bring their rank and streak bonuses in line with their logs: pay new ones, take back
        ones whose logs were undone. Returns what changed: (kind, hours or days) -> amount."""
        due = self.earned_bonuses(facts, streak)
        changes: Dict[Tuple[str, int], int] = {}

        def note(key: str, amount: int):
            kind, value = key.split(":")[0], int(key.rsplit(":", 1)[1])
            changes[(kind, value)] = changes.get((kind, value), 0) + amount

        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT key, amount FROM yen_ledger WHERE user_id = ? AND (key LIKE 'rank:%' OR key LIKE 'streak:%')",
                (user_id,),
            ) as cur:
                paid = dict(await cur.fetchall())
            for key in paid.keys() - due.keys():
                await db.execute("DELETE FROM yen_ledger WHERE user_id = ? AND key = ?", (user_id, key))
                note(key, -paid[key])
            for key, amount in due.items():
                if paid.get(key) != amount:
                    await db.execute(
                        "INSERT INTO yen_ledger (user_id, key, amount, created_at) VALUES (?, ?, ?, ?) "
                        "ON CONFLICT (user_id, key) DO UPDATE SET amount = excluded.amount",
                        (user_id, key, amount, now_utc().isoformat()),
                    )
                    note(key, amount - paid.get(key, 0))
            await db.commit()
        return {k: v for k, v in changes.items() if v}

    async def read(self, user_id: str, guild_id: Optional[str]) -> Tuple[Facts, Streak]:
        facts = await self.load_facts(user_id)
        return facts, streak_of(facts.days, await self.local_today(user_id, guild_id), facts.protected)

    @staticmethod
    def pace_this_month(seconds: int) -> float:
        """This month's seconds so far -> seconds a day (the 1st counts as a whole day)."""
        now = now_utc()
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return seconds / max((now - month_start) / timedelta(days=1), 1)

    async def balance(self, user_id: str, facts: Facts) -> int:
        """Their 金 in hundredths of ¥."""
        return earned_whole_yen(facts.points) * 100 + await self.ledger_total(user_id)

    # ---------------- on each log (called by the anime ImmersionCog) ----------------

    async def prepare_log(self, activity):
        """Before a log is saved: note whether it counts, its streak day, its boost and its rates."""
        anime = activity.media_type == "anime"
        user_id, guild_id = str(activity.user_id), activity.guild_id
        tz = await self.immersion.time_service.get_time_location(user_id, guild_id)
        today = now_utc().astimezone(tz).date()
        day = activity.date.astimezone(tz).date()
        ago = (today - day).days
        activity.set_meta("streak_day", min(day, today).isoformat() if ago <= 1 else "")
        if ago > OLD_LOG_DAYS:
            activity.set_meta("no_level", True)
            return
        facts = await self.load_facts(user_id)
        days = facts.days
        if ago <= 1 and (activity.duration > 0 or not anime):
            days = days | {min(day, today)}   # this log counts for its own streak
        activity.set_meta("yen_boost", streak_of(days, today, facts.protected).boost)
        if not anime:
            activity.set_meta("yen_rate", OTHER_MEDIA_PERCENT)
            activity.set_meta("rank_rate", OTHER_MEDIA_RANK_PERCENT)

    async def log_field(self, activity) -> Optional[Tuple[str, str]]:
        """The 金 section of the log message: what this log earned, and the new total."""
        meta = activity.meta or {}
        if meta.get("no_level"):
            return "金", OLD_LOG_NOTE
        user_id = str(activity.user_id)
        async with self.lock:
            facts, streak = await self.read(user_id, activity.guild_id)
            changes = await self.settle(user_id, facts, streak)
            balance = await self.balance(user_id, facts)
        anime, boost = activity.media_type == "anime", int(meta.get("yen_boost") or 0)
        weight = (100 + boost) * (100 if anime else int(meta.get("yen_rate") or 0))
        before = facts.points - int(activity.duration) * weight
        earned = earned_whole_yen(facts.points) - earned_whole_yen(before)
        notes = ([] if anime else ["half rate"]) + ([f"with your +{boost}% streak boost"] if boost else [])
        if not earned and weight:
            missing = POINTS_PER_YEN - facts.points * YEN_PER_HOUR % POINTS_PER_YEN
            to_next = math.ceil(missing / (weight * YEN_PER_HOUR) / 60)
            notes.append(f"next ¥ after {to_next}m more{' anime' if anime else ''}")
        lines = [f"+{earned:,}¥" + (f" ({', '.join(notes)})" if notes else "") if activity.duration else NO_DURATION_NOTE]
        for (kind, value), amount in sorted(changes.items()):
            if amount > 0:
                what = f"the {value:,}h rank" if kind == "rank" else f"a {value}-day streak"
                lines.append(f"+{show_yen(amount)} bonus for {what}")
        lines.append(f"Total: {show_yen(balance)}")
        if not anime and activity.duration:
            rate = int(meta.get("rank_rate") or 0)
            lines.append(RANK_LINE.format(time=_format_duration_value(int(activity.duration) * rate // 100), rate=rate))
        if streak.days:
            lines.append(f"🔥 Streak: {streak.days} day{'s' if streak.days != 1 else ''}")
        return "金", "\n".join(lines)

    async def after_change(self, member: discord.Member, send: Send):
        """After a log, undo or admin change: update the member's monthly and streak roles, and
        tell them about new ones with `send` (the channel they're logging in)."""
        if member.bot or not self.runs_in(member.guild):
            return
        user_id = str(member.id)
        async with self.lock:
            facts, streak = await self.read(user_id, str(member.guild.id))
            await self.settle(user_id, facts, streak)
            state = await self.member_state(user_id) or {}
            tier, month = monthly_tier(facts.month_seconds), month_key(now_utc())
            old_month, _, old_hours = (state.get("month_role") or "").partition(":")
            new_tier = tier is not None and (old_month != month or tier[0] > int(old_hours or 0))
            new_streak = streak.role_days > (state.get("streak_role") or 0)
            await self.apply_roles(member, tier, streak)
            await self.remember(user_id, tier, streak)
        mentions = discord.AllowedMentions(everyone=False, roles=False, users=[member])
        if new_tier:
            await send(MONTHLY_ROLE_MESSAGE.format(
                user=member.mention, hours=tier[0], yen=show_yen(cents(tier[2])),
                role=self.role_text(member.guild, tier[1], f"the {tier[0]}h monthly role")), allowed_mentions=mentions)
        back = state.get("streak_start") == streak.start and streak.role_days <= (state.get("streak_top") or 0)
        if new_streak and back and state.get("streak_notify", 1):
            await send(STREAK_BACK_MESSAGE.format(user=member.mention, days=streak.days, boost=streak.boost),
                       allowed_mentions=mentions)
        elif new_streak and state.get("streak_notify", 1):
            previous = max((d for d in STREAK_DAYS if d < streak.role_days), default=0)
            role = member.guild.get_role(STREAK_ROLE_IDS[streak.role_days] or 0)
            await send(STREAK_ROLE_MESSAGE.format(
                user=member.mention, days=streak.days, boost=streak.boost,
                yen=show_yen(cents(streak.role_days - previous)), role=f"{role.mention} and " if role else ""),
                allowed_mentions=mentions)

    async def remember(self, user_id: str, tier, streak: Streak):
        values = {"streak_role": streak.role_days, "streak_days": streak.days,
                  "month_role": f"{month_key(now_utc())}:{tier[0]}" if tier else ""}
        if streak.role_days:   # kept after the streak ends, in case a late log brings it back
            values.update(streak_start=streak.start, streak_top=streak.role_days)
        await self.update_state(user_id, **values)

    # ---------------- roles ----------------

    def runs_in(self, guild: Optional[discord.Guild]) -> bool:
        """Only the server with the paycheck channel (the bot is in other servers too)."""
        return guild is not None and guild.get_channel(PAYCHECK_CHANNEL_ID) is not None

    @staticmethod
    def role_text(guild: discord.Guild, role_id: Optional[int], fallback: str) -> str:
        role = guild.get_role(role_id) if role_id else None
        return role.mention if role else fallback

    async def apply_roles(self, member: discord.Member, tier, streak: Streak):
        """Give the member exactly one monthly role and one streak role (or none): the new one
        is added, any other in the same group is removed."""
        groups = [
            (tier[1] if tier else None, [role_id for _, role_id, _ in MONTHLY_ROLES if role_id], "Anime logged this month"),
            (STREAK_ROLE_IDS.get(streak.role_days), [r for r in STREAK_ROLE_IDS.values() if r], "Streak"),
        ]
        have = {role.id: role for role in member.roles}
        for wanted, group, reason in groups:
            extra = [have[role_id] for role_id in group if role_id in have and role_id != wanted]
            new = member.guild.get_role(wanted) if wanted and wanted not in have else None
            try:
                if new is not None:
                    await member.add_roles(new, reason=reason)
                if extra:
                    await member.remove_roles(*extra, reason=reason)
            except discord.HTTPException as e:
                logger.warning(f"[Economy] Can't update roles of {member} ({member.id}): {e}. "
                               "Check my role is above them and I have Manage Roles.")

    # ---------------- background work ----------------

    @tasks.loop(minutes=10)
    async def upkeep(self):
        """Pay paychecks when a new month starts; at the start of every hour, correct everyone's
        roles, warn about streaks that end in 24 hours, and note the ones that ended."""
        for guild in self.bot.guilds:
            if not self.runs_in(guild):
                continue
            try:
                await self.new_month(guild)
                hour = now_utc().replace(minute=0, second=0, microsecond=0)
                if self.last_full_sync != hour:
                    self.last_full_sync = hour
                    await self.sync_everyone(guild)
            except Exception as e:
                logger.exception(f"[Economy] Upkeep failed in {guild.name}: {e}")

    @upkeep.before_loop
    async def before_upkeep(self):
        await self.bot.wait_until_ready()

    async def pay_current_roles(self, guild: discord.Guild):
        """First start: 金 for members who already have the 15h reward role or a top 3 role.
        (Hours, ranks and streaks are worked out from the logs, so they need nothing here.)"""
        from .consequences import REWARD_ROLE_ID, TOP_ROLE_IDS
        if not guild.chunked:
            await guild.chunk(cache=True)
        current = month_key(now_utc())
        consequences = self.bot.get_cog("ConsequencesCog")
        state = consequences.guild_state(guild) if consequences is not None else {}
        rewards, top_month = state.get("rewards", {}), state.get("top_announced_month") or shift_month(current, -1)
        reward = guild.get_role(REWARD_ROLE_ID)
        for member in (reward.members if reward else []):
            earned = rewards.get(str(member.id), {}).get("earned", current)
            await self.award(str(member.id), f"reward:{earned}", REWARD_ROLE_BONUS)
        for role_id, yen in zip(TOP_ROLE_IDS, TOP_BONUSES):
            role = guild.get_role(role_id)
            for member in (role.members if role else []):
                await self.award(str(member.id), f"top:{top_month}", yen)

    async def new_month(self, guild: discord.Guild):
        """Once per month: pay last month's paychecks, announce them, and reset monthly roles."""
        current = month_key(now_utc())
        last = await self.get_setting("paid_until")
        if last is None:   # first start: this month is the first one that gets a paycheck
            await self.pay_current_roles(guild)
            await self.set_setting("paid_until", current)
            return
        if last >= current:
            return
        month = shift_month(current, -1)
        if not guild.chunked:
            await guild.chunk(cache=True)
        logged = await self.anime_seconds_by_user(month)
        paid: Dict[int, int] = {}
        for member in guild.members:
            tier = monthly_tier(logged.get(str(member.id), 0))
            if tier and not member.bot:
                await self.award(str(member.id), f"paycheck:{month}", tier[2])
                paid[tier[0]] = paid.get(tier[0], 0) + 1
        # Marked before posting, so a crash or restart can never announce it twice
        await self.set_setting("paid_until", current)
        channel = guild.get_channel(PAYCHECK_CHANNEL_ID)
        if paid and channel is not None:
            tiers = [tier for tier in reversed(MONTHLY_ROLES) if tier[0] in paid]
            lines = "\n".join(PAYCHECK_LINE.format(
                role=self.role_text(guild, tier[1], f"{tier[0]}h+ logged"), yen=show_yen(cents(tier[2])),
                count=f"{paid[tier[0]]} member{'s' if paid[tier[0]] != 1 else ''}") for tier in tiers)
            roles = [role for role in (guild.get_role(tier[1] or 0) for tier in tiers) if role]
            try:   # pings the monthly roles, before they're reset below
                await channel.send(PAYCHECK_MESSAGE.format(month=month_name(month), lines=lines),
                                   allowed_mentions=discord.AllowedMentions(everyone=False, users=False, roles=roles))
            except discord.HTTPException as e:
                logger.error(f"[Economy] Can't post the paycheck message: {e}")
        logger.info(f"[Economy] {guild.name}: paid {sum(paid.values())} paycheck(s) for {month}")
        self.last_full_sync = None   # the next step gives everyone their role for the new month

    async def sync_everyone(self, guild: discord.Guild):
        """Bring every member's bonuses and roles in line with their logs, quietly, and post
        the streak warnings that are due."""
        if not guild.chunked:
            await guild.chunk(cache=True)
        loggers = await self.all_balances()   # everyone with a log that counts, of any medium
        role_ids = {r for _, r, _ in MONTHLY_ROLES if r} | {r for r in STREAK_ROLE_IDS.values() if r}
        warn: List[Tuple[discord.Member, Streak, int]] = []
        ended: List[Tuple[discord.Member, int]] = []
        for member in list(guild.members):
            user_id = str(member.id)
            if member.bot or (user_id not in loggers and not any(role.id in role_ids for role in member.roles)):
                continue
            tz = await self.immersion.time_service.get_time_location(user_id, str(guild.id))
            local = now_utc().astimezone(tz)
            async with self.lock:
                facts, streak = await self.read(user_id, str(guild.id))
                await self.settle(user_id, facts, streak)
                state = await self.member_state(user_id) or {}
                tier = monthly_tier(facts.month_seconds)
                await self.remember(user_id, tier, streak)
                if not state.get("streak_notify", 1):
                    pass
                elif state.get("streak_role") and not streak.role_days:
                    ended.append((member, state["streak_days"]))
                elif streak.role_days and streak.at_risk and state.get("warned_day") != local.date().isoformat():
                    await self.update_state(user_id, warned_day=local.date().isoformat())
                    day_ends = datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), tzinfo=tz)
                    warn.append((member, streak, int(day_ends.timestamp())))
            await self.apply_roles(member, tier, streak)   # (outside the lock: Discord can be slow)
        channel = guild.get_channel(STREAK_CHANNEL_ID)
        if channel is None:
            return
        for start in range(0, len(warn), 20):   # up to 20 members per message
            batch = warn[start:start + 20]
            lines = "\n".join(STREAK_WARNING_LINE.format(user=m.mention, days=s.days, boost=s.boost, when=f"<t:{ends}:R>")
                              for m, s, ends in batch)
            await self._post(channel, STREAK_WARNING_MESSAGE.format(lines=lines), [m for m, _, _ in batch])
        for start in range(0, len(ended), 20):
            batch = ended[start:start + 20]
            await self._post(channel, "\n".join(STREAK_ENDED_LINE.format(user=m.mention, days=d) for m, d in batch), [])

    @staticmethod
    async def _post(channel, text: str, ping: List[discord.Member]):
        try:
            await channel.send(text, allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=ping))
        except discord.HTTPException as e:
            logger.warning(f"[Economy] Can't post in {getattr(channel, 'id', '?')}: {e}")


async def setup(bot):
    await bot.add_cog(EconomyCog(bot))

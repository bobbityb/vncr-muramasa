"""
LJTA (Learn Japanese Through Anime) - the anime stock market (anime bot only)

/stocks: buy and sell shares of anime that are airing, with 金. Prices come from AniList's public
statistics (MyAnimeList has none per episode) and are refreshed once an hour, with one request per
50 airing anime.

What a share costs:
- An anime comes onto the market at 10¥ if its latest episode has 10,000 views, and at twice as
  much with 4 times the views. So popular anime are expensive and unknown ones cheap.
- From then on the price follows the views, but stays between about 3 times and a third of that
  starting price (price_of), however extreme it gets.
"Views" are the times people logged or updated the anime on AniList in the last 7 days, which
covers one episode of a weekly anime.

Attention for an anime follows patterns everyone knows. These are taken out of the price, or they
would be free money:
- First week: the 7 days aren't full yet, so views are compared to what's normal at that hour (FIRST_WEEK).
- First two weeks: the number of followers counts too (FOLLOWERS_WEIGHT). Some popular anime start
  with few views because they reach streaming sites later.
- Breaks: the price stays where the latest episode's own 7 days left it, and the next episode is
  compared to that one, not to the empty weeks in between.
- Finale: everyone finishes their list then, so views are compared to a normal finale (FINALE).

These numbers come from the daily statistics of 133 anime from 2026. Replaying that year, of 92
anime bought at the start and kept to the end, the best reached 3 times their price, the worst
fell to about a third, 13 at least doubled and 11 at least halved. This is meant to be a minor
income: the best simple trading rule earned 5% a month.

When: buying opens a day after episode 1 (there are no real numbers before that) and closes when
the last episode airs, or while no next episode is announced. The price freezes 2 days after the
last episode. Selling is always possible.
"""

import asyncio
import io
import logging
import math
import secrets
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands, tasks

from .economy import CannotPay, now_utc, show_yen

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# SETTINGS
# ---------------------------------------------------------------------------
VIEWS_AT_TEN_YEN = 10_000 # for the starting price
MAX_SWING, STEEPNESS = 3.3, 1.3   # how far a price can get from its starting price, and how fast
SELL_FEE_PERCENT = 3
MAX_SHARES = 100          # per member and anime
MIN_FOLLOWERS = 1000      # anime with fewer people on AniList aren't on the market...
MIN_VIEWS = 100           # ...and can't be bought while the latest episode has fewer views
PAGE_SIZE = 10

HOUR, DAY = 3600, 86400
OPENS_AFTER = DAY         # after episode 1
FREEZES_AFTER = 2 * DAY   # after the last episode

# (hours since the episode, what the last 7 days usually are compared to a full normal week)
FIRST_WEEK = [(0, .15), (6, .23), (12, .33), (24, .54), (36, .64), (48, .73), (72, .83), (96, .89), (120, .94), (144, .97), (168, 1)]
FINALE = [(0, 1), (6, 1.02), (12, 1.05), (24, 1.11), (36, 1.14), (48, 1.17)]
# (days since episode 1, how much the views count); the rest is the followers' part
FOLLOWERS_WEIGHT = [(5, .7), (7, .8), (10, .95), (14, 1)]
VIEWS_PER_FOLLOWER = .75  # (a bit above the usual, because new anime gain followers quickly)

SORTS = {
    "price": ("Most expensive", lambda s: -s["price"]),
    "cheap": ("Cheapest", lambda s: s["price"]),
    "up": ("Rising the most", lambda s: -s["change"]),
    "down": ("Falling the most", lambda s: s["change"]),
    "popular": ("Most popular", lambda s: -s["popularity"]),
}

_FIELDS = """id title { romaji english } popularity trending episodes status siteUrl coverImage { large }
nextAiringEpisode { episode airingAt } airingSchedule(perPage: 1) { nodes { episode airingAt } }
trends(sort: DATE_DESC, perPage: 25) { nodes { date trending episode } }
older: trends(sort: DATE_DESC, perPage: 25, page: 2) { nodes { date trending episode } }"""
AIRING_QUERY = f"""query ($page: Int) {{ Page(page: $page, perPage: 50) {{ pageInfo {{ hasNextPage }}
media(type: ANIME, status: RELEASING, isAdult: false, format_in: [TV, TV_SHORT, ONA], popularity_greater: {MIN_FOLLOWERS - 1},
sort: POPULARITY_DESC) {{ {_FIELDS} }} }} }}"""
IDS_QUERY = f"query ($ids: [Int]) {{ Page(perPage: 50) {{ media(id_in: $ids) {{ {_FIELDS} }} }} }}"


# ---------------------------------------------------------------------------
# Prices
# ---------------------------------------------------------------------------
def on_curve(curve: List[Tuple[float, float]], x: float) -> float:
    if x <= curve[0][0]:
        return curve[0][1]
    for (x1, y1), (x2, y2) in zip(curve, curve[1:]):
        if x <= x2:
            return y1 + (y2 - y1) * (x - x1) / (x2 - x1)
    return curve[-1][1]


def views_between(days: Dict[int, int], hours: Dict[int, int], start: float, end: float) -> float:
    """days: AniList's daily numbers, each for the 24 hours from its timestamp. The day that isn't
    over yet is filled in with our hourly ones."""
    known_until = max(days) + DAY
    total = sum(views * max(0, min(day + DAY, end) - max(day, start)) / DAY for day, views in days.items())
    if end > known_until:
        recent = [views for hour, views in hours.items() if hour >= known_until] or [days[max(days)] / 24]
        total += sum(recent) / len(recent) * (end - max(known_until, start)) / HOUR
    return total


def episode_views(days: Dict[int, int], hours: Dict[int, int], aired: List[int], at: int) -> Optional[float]:
    """Views of the latest episode at that moment. Until its 7 days are full, the rest of the 7
    days comes from the episode before it. aired: when the episodes came out.
    None if AniList's numbers don't go back far enough."""
    aired = [time for time in aired if time <= at]
    if aired:
        at = min(at, aired[-1] + 7 * DAY)   # (earlier than now on a break)
    if not days or min(days) > at - 7 * DAY:
        return None
    latest = aired[-1] if aired else at
    previous = next((time for time in reversed(aired) if time < latest - 2 * DAY), None)   # (AniList sometimes marks two days)
    if previous is None or latest - previous <= 8 * DAY or at >= latest + 7 * DAY:   # normally simply the last 7 days
        return views_between(days, hours, at - 7 * DAY, at)
    # After a break:
    if previous + at - latest < min(days):
        return None
    return views_between(days, hours, latest, at) + views_between(days, hours, previous + at - latest, previous + 7 * DAY)


def value(days: Dict[int, int], hours: Dict[int, int], followers: int, first_at: Optional[int],
          ended_at: Optional[int], at: int, aired: List[int]) -> Optional[Tuple[int, float]]:
    """(views of the latest episode, the views the price is based on) at that moment."""
    views = episode_views(days, hours, aired, at)
    if views is None:
        return None
    if first_at is not None:
        views /= on_curve(FIRST_WEEK, (at - first_at) / HOUR)
    if ended_at is not None:
        views /= on_curve(FINALE, (at - ended_at) / HOUR)
    worth = views
    if first_at is not None:
        weight = on_curve(FOLLOWERS_WEIGHT, (at - first_at) / DAY)
        worth = views ** weight * (VIEWS_PER_FOLLOWER * followers) ** (1 - weight)
    return round(views), max(worth, 1)


def price_of(worth: float, start: float) -> int:
    """A share in hundredths of ¥. start: what `worth` was when the anime came onto the market."""
    starting_price = 1000 * (start / VIEWS_AT_TEN_YEN) ** .5
    return max(1, round(starting_price * MAX_SWING ** math.tanh(STEEPNESS * math.log(worth / start, MAX_SWING))))


def daily_numbers(media: Dict[str, Any]) -> Tuple[Dict[int, int], List[int]]:
    """({day: views}, [days on which an episode came out])"""
    nodes = media["trends"]["nodes"] + (media.get("older") or {"nodes": []})["nodes"]
    return {node["date"]: node["trending"] or 0 for node in nodes}, sorted({node["date"] for node in nodes if node.get("episode")})


def air_times(days: List[int], usual: Optional[int], latest: Optional[int], previous: Optional[int]) -> List[int]:
    """When the episodes of those days came out: AniList only marks the day, so assume they came at
    the same time of day as `usual`. latest, previous: the newest episodes' times, if we know them."""
    times = [day + ((usual - day) % DAY if usual else DAY // 2) for day in days]
    return sorted([time for time in times if latest is None or time < latest - DAY / 2] + [time for time in (previous, latest) if time])


def evaluate(media: Dict[str, Any], old: Optional[Dict[str, Any]], hours: Dict[int, int], now: int) -> Optional[Dict[str, Any]]:
    """One anime's new row in the stocks table, from AniList's answer and its last row.
    None if there's nothing to save (never been on the market, or no numbers)."""
    old = old or {}
    upcoming, total = media.get("nextAiringEpisode"), media.get("episodes")
    episode, aired_at, next_at, previous_at = (old.get(key) for key in ("episode", "aired_at", "next_at", "previous_at"))
    if upcoming:
        if episode is not None and upcoming["episode"] - 1 > episode:
            aired_at, previous_at = next_at or now, aired_at
        episode, next_at = upcoming["episode"] - 1, upcoming["airingAt"]
    elif next_at and next_at <= now:   # the episode we were waiting for is out, and there's no next one
        episode, aired_at, previous_at, next_at = episode + 1, next_at, aired_at, None
    else:
        next_at = None

    ended = not upcoming and (media["status"] in ("FINISHED", "CANCELLED") or bool(total and episode and episode >= total))
    ended_at = (old.get("ended_at") or aired_at or now) if ended else None
    first_at = old.get("first_at")
    if not old:
        first = next(iter(media["airingSchedule"]["nodes"]), None)   # (long-running anime have no early episodes here)
        first_at = first["airingAt"] if first and first["episode"] <= 3 else None
    days, episode_days = daily_numbers(media)
    aired = air_times(episode_days, next_at or aired_at, aired_at, previous_at)
    at = min(now, ended_at + FREEZES_AFTER) if ended else now
    worth = value(days, hours, media["popularity"], first_at, ended_at, at, aired)
    if worth is not None:
        views, start = worth[0], old.get("start") or worth[1]
        price = price_of(worth[1], start)
    elif old:   # a very long break: the price waits until the new episode has its own 7 days
        views, start, price = old["views"], old["start"], old["price"]
    else:
        return None
    is_open = (bool(upcoming) and episode >= 1 and now >= (first_at or 0) + OPENS_AFTER and views >= MIN_VIEWS
               and media["status"] == "RELEASING")
    if not old and not is_open:
        return None
    title = media["title"]
    return {
        "anime_id": media["id"], "title": title.get("romaji") or title.get("english"), "english": title.get("english"),
        "url": media["siteUrl"], "image": (media.get("coverImage") or {}).get("large"), "popularity": media["popularity"],
        "views": views, "price": price, "start": start, "open": int(is_open), "episode": episode, "episodes": total,
        "first_at": first_at, "aired_at": aired_at, "previous_at": previous_at, "next_at": next_at, "ended_at": ended_at,
        "frozen": int(ended and now >= ended_at + FREEZES_AFTER),
    }


def past_prices(media: Dict[str, Any], row: Dict[str, Any]) -> List[Tuple[int, int]]:
    """[(time, price)] for the days before an anime came onto the market, for its chart."""
    days, episode_days = daily_numbers(media)
    aired = air_times(episode_days, row["next_at"], row["aired_at"], row["previous_at"])
    worth = {day: value(days, {}, row["popularity"], row["first_at"], None, day, aired)
             for day in sorted(days) if day >= (row["first_at"] or 0) + OPENS_AFTER}
    return [(day, price_of(then[1], row["start"])) for day, then in worth.items() if then]


def price_chart(history: List[Tuple[int, int]]) -> bytes:
    from matplotlib.dates import AutoDateLocator, DateFormatter
    from matplotlib.figure import Figure   # (not pyplot: this runs in a thread)
    times = [datetime.fromtimestamp(at, timezone.utc) for at, _ in history]
    prices = [price / 100 for _, price in history]
    color = "#3BA55D" if prices[-1] >= prices[0] else "#ED4245"
    figure = Figure(figsize=(8, 3), facecolor="#2B2D31")
    ax = figure.add_subplot(facecolor="#2B2D31")
    ax.plot(times, prices, color=color, linewidth=2.5)
    low, high = min(prices), max(prices)
    margin = max((high - low) * .15, high * .02)
    ax.set_ylim(max(0, low - margin), high + margin)
    ax.fill_between(times, prices, ax.get_ylim()[0], color=color, alpha=.15)
    ax.yaxis.set_major_formatter(lambda y, _: f"{y:g}¥")
    ax.xaxis.set_major_locator(AutoDateLocator(maxticks=8))
    ax.xaxis.set_major_formatter(DateFormatter("%d %b"))
    ax.grid(True, alpha=.2, color="#9e9e9e", linestyle="--", linewidth=.5)
    ax.tick_params(colors="white", labelsize=10)
    for side in ax.spines.values():
        side.set_visible(False)
    out = io.BytesIO()
    figure.savefig(out, format="png", dpi=100, bbox_inches="tight")
    return out.getvalue()


# ---------------------------------------------------------------------------
# Texts
# ---------------------------------------------------------------------------
def signed(amount: int) -> str:
    return f"{'+' if amount >= 0 else ''}{show_yen(amount)}"


def arrow(change: float) -> str:
    return "▬ 0%" if abs(change) < .05 else f"{'▲' if change > 0 else '▼'} {abs(change):.1f}%"


def short(title: str, length: int = 45) -> str:
    return title if len(title) <= length else title[:length - 1].rstrip() + "…"


def link(stock: Dict[str, Any]) -> str:
    title = short(stock["title"]).replace("[", "(").replace("]", ")")
    return f"[{discord.utils.escape_markdown(title)}]({stock['url']})"


def shares_text(count: int) -> str:
    return f"{count:,} share" if count == 1 else f"{count:,} shares"


def why_closed(stock: Dict[str, Any], now: int) -> Optional[str]:
    """Why this stock can't be bought right now (None if it can)."""
    if stock["frozen"]:
        return "It's over, and its price is frozen."
    if stock["ended_at"] or (stock["episodes"] and stock["episode"] + 1 >= stock["episodes"] and stock["next_at"] and now >= stock["next_at"]):
        return "The last episode is out."
    if not stock["next_at"]:
        return "There's no next episode announced."
    return None if stock["open"] else f"It has under {MIN_VIEWS} views."


class TradeModal(discord.ui.Modal):
    """How many shares to buy or sell."""

    def __init__(self, view: "StocksView", stock: Dict[str, Any], buying: bool):
        super().__init__(title=("Buy: " if buying else "Sell: ") + short(stock["title"], 38))
        self.view, self.stock, self.buying = view, stock, buying
        self.amount = discord.ui.TextInput(label=f"How many shares? ({show_yen(stock['price'])} each)", max_length=5,
                                           placeholder="e.g. 5" if buying else "e.g. 5, or all")
        self.add_item(self.amount)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer()
        text, cog = self.amount.value.strip().lower(), self.view.cog
        try:
            if text == "all" and not self.buying:
                count = None
            elif text.isdecimal() and int(text) > 0:
                count = int(text)
            else:
                raise CannotPay("Please enter a whole number of shares.")
            trade = cog.buy if self.buying else cog.sell
            self.view.result = "✅ " + await trade(interaction.user, self.stock["anime_id"], count, self.stock["price"])
        except CannotPay as e:
            self.view.result = f"❌ {e}"
        await self.view.show(interaction)


class StocksView(discord.ui.View):
    """The market, one stock, or someone's stocks. Only the member who opened it sees it."""

    def __init__(self, cog: "StocksCog", member: discord.Member, anime_id: Optional[int] = None,
                 owner: Optional[discord.Member] = None):
        super().__init__(timeout=600)
        self.cog, self.member = cog, member
        self.anime_id, self.owner = anime_id, owner   # what's open; neither = the market
        self.page, self.sort, self.result = 0, "price", ""

    async def show(self, interaction: discord.Interaction):
        await interaction.edit_original_response(**await self.render())

    async def render(self) -> dict:
        self.clear_items()
        if self.anime_id is not None:
            embed, files = await self.stock_page()
        elif self.owner is not None:
            embed, files = await self.owner_page(), []
        else:
            embed, files = await self.market_page(), []
        if self.result:
            embed.add_field(name="\u200b", value=self.result, inline=False)
            self.result = ""
        balance = show_yen(await self.cog.economy.balance_of(str(self.member.id)))
        embed.set_footer(text=f"You have {balance} • Prices update every hour")
        return {"embed": embed, "view": self, "attachments": files}

    # ---------------- parts ----------------

    def button(self, label: str, action, style=discord.ButtonStyle.secondary, row: int = 2, disabled: bool = False):
        button = discord.ui.Button(label=label, style=style, row=row, disabled=disabled)

        async def pressed(interaction: discord.Interaction):
            await interaction.response.defer()
            action()
            await self.show(interaction)
        button.callback = pressed
        self.add_item(button)

    def select(self, placeholder: str, options: List[discord.SelectOption], action, row: int):
        select = discord.ui.Select(placeholder=placeholder, options=options, row=row)

        async def picked(interaction: discord.Interaction):
            await interaction.response.defer()
            action(select.values[0])
            await self.show(interaction)
        select.callback = picked
        self.add_item(select)

    def go(self, anime_id: Optional[int] = None, owner: Optional[discord.Member] = None):
        self.anime_id, self.owner = anime_id, owner

    def stock_menu(self, stocks: List[Dict[str, Any]]):
        if stocks:
            self.select("Open a stock", [discord.SelectOption(label=short(s["title"], 90), value=str(s["anime_id"]),
                                                              description=f"{show_yen(s['price'])} a share") for s in stocks[:25]],
                        lambda value: self.go(anime_id=int(value), owner=self.owner), row=0)

    async def market_page(self) -> discord.Embed:
        embed = discord.Embed(title="📈 Anime Stock Market", color=0xE8B93C)
        stocks = await self.cog.stocks("open = 1")
        if not stocks:
            embed.description = "No stocks can be bought right now. Please check again in an hour."
        else:
            stocks.sort(key=lambda s: (SORTS[self.sort][1](s), s["title"]))
            pages = (len(stocks) - 1) // PAGE_SIZE + 1
            self.page = min(max(self.page, 0), pages - 1)
            shown = stocks[self.page * PAGE_SIZE:(self.page + 1) * PAGE_SIZE]
            embed.description = (
                "Prices follow the views each episode gets on AniList. A hit can triple its starting price, and a flop can fall "
                "to a third. Buy from a day after episode 1 until the last one airs. The price freezes 2 days later. "
                f"Selling costs {SELL_FEE_PERCENT}%.\n\n"
                + "\n".join(f"{link(s)}\n-# {show_yen(s['price'])} {arrow(s['change'])} · {s['popularity']:,} followers" for s in shown))
            self.stock_menu(shown)
            self.select("Sort by", [discord.SelectOption(label=label, value=key, default=key == self.sort)
                                    for key, (label, _) in SORTS.items()], self.sort_by, row=1)
            if pages > 1:
                self.button("◀", lambda: self.turn(-1), disabled=self.page == 0)
                self.button(f"Page {self.page + 1} of {pages}", lambda: None, disabled=True)
                self.button("▶", lambda: self.turn(1), disabled=self.page == pages - 1)
        self.button("My stocks", lambda: self.go(owner=self.member), style=discord.ButtonStyle.primary)
        return embed

    def sort_by(self, key: str):
        self.sort, self.page = key, 0

    def turn(self, step: int):
        self.page += step

    async def owner_page(self) -> discord.Embed:
        owned = await self.cog.owned(str(self.owner.id))
        embed = discord.Embed(title=f"📈 {self.owner.display_name}'s stocks", color=0xE8B93C)
        if owned:
            worth, spent = sum(s["price"] * s["shares"] for s in owned), sum(s["spent"] for s in owned)
            lines = [f"{link(s)}\n-# {shares_text(s['shares'])} · {show_yen(s['price'] * s['shares'])} "
                     f"({signed(s['price'] * s['shares'] - s['spent'])})" + (" · 🧊 frozen" if s["frozen"] else "") for s in owned[:20]]
            if len(owned) > 20:
                lines.append(f"-# and {len(owned) - 20} more")
            embed.description = f"Worth {show_yen(worth)} in total ({signed(worth - spent)})\n\n" + "\n".join(lines)
            self.stock_menu(owned)
        else:
            embed.description = "No stocks yet."
        self.button("Market", self.go)
        return embed

    async def stock_page(self) -> Tuple[discord.Embed, List[discord.File]]:
        stock = await self.cog.stock(self.anime_id)
        if stock is None:
            self.button("Market", self.go)
            return discord.Embed(description="That anime isn't on the market.", color=0xE8B93C), []
        now = int(now_utc().timestamp())
        closed = why_closed(stock, now)
        holders = await self.cog.holders(stock["anime_id"], self.member.guild)
        mine = next((h for h in await self.cog.owned(str(self.member.id)) if h["anime_id"] == stock["anime_id"]), None)

        embed = discord.Embed(title=short(stock["title"], 200), url=stock["url"], color=0xE8B93C)
        if stock["english"] and stock["english"] != stock["title"]:
            embed.description = short(stock["english"], 200)
        if stock["image"]:
            embed.set_thumbnail(url=stock["image"])
        embed.add_field(name="💴 Price", value=f"{show_yen(stock['price'])} a share\n" + (
            "🧊 frozen" if stock["frozen"] else f"{arrow(stock['change'])} in a day"))
        embed.add_field(name="👀 Latest episode", value=f"{stock['views']:,} views\nEpisode {stock['episode']}"
                        + (f" of {stock['episodes']}" if stock["episodes"] else ""))
        embed.add_field(name="⭐ Popularity", value=f"{stock['popularity']:,} followers")
        embed.add_field(name="📺 Next episode" if not closed else "🔒 Buying is closed",
                        value=closed or f"Episode {stock['episode'] + 1} <t:{stock['next_at']}:R>"
                        + (" (the last one)" if stock["episode"] + 1 == stock["episodes"] else ""))
        embed.add_field(name="🧾 Your shares", value=f"{mine['shares']:,}, worth {show_yen(mine['price'] * mine['shares'])}\n"
                        f"({signed(mine['price'] * mine['shares'] - mine['spent'])})" if mine else "None")
        shown = "\n".join(f"{member.mention}: {shares_text(count)}" for member, count in holders[:10])
        embed.add_field(name=f"👥 Shareholders ({len(holders)})", inline=False,
                        value=(shown + (f"\nand {len(holders) - 10} more" if len(holders) > 10 else "")) or "Nobody yet")
        files, chart = [], await self.cog.chart(stock["anime_id"])
        if chart:
            files = [discord.File(io.BytesIO(chart), filename="price.png")]
            embed.set_image(url="attachment://price.png")

        def trade(label: str, buying: bool, disabled: bool):
            button = discord.ui.Button(label=label, disabled=disabled, row=0,
                                       style=discord.ButtonStyle.success if buying else discord.ButtonStyle.danger)

            async def pressed(interaction: discord.Interaction):
                await interaction.response.send_modal(TradeModal(self, stock, buying))
            button.callback = pressed
            self.add_item(button)
        trade("Buy", True, bool(closed))
        trade("Sell", False, mine is None)
        back = self.owner
        self.button("Back", lambda: self.go(owner=back), row=0)
        return embed, files


class StocksButton(discord.ui.DynamicItem[discord.ui.Button], template=r"stocks:(?P<user_id>[0-9]+)"):
    """In /profile: that member's stocks. Anyone may look. Keeps working after the bot restarts."""

    def __init__(self, user_id: int):
        super().__init__(discord.ui.Button(label="Stocks", emoji="📈", style=discord.ButtonStyle.primary, custom_id=f"stocks:{user_id}"))
        self.user_id = user_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(int(match["user_id"]))

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("StocksCog")
        owner = interaction.guild.get_member(self.user_id) if interaction.guild else None
        if cog is None or owner is None:
            await interaction.response.send_message("These stocks aren't available right now.", ephemeral=True)
            return
        await cog.open(interaction, owner=owner)


class StocksCog(commands.Cog):
    """/stocks"""

    def __init__(self, bot):
        self.bot = bot

    @property
    def economy(self):
        return self.bot.get_cog("EconomyCog")

    @property
    def db_path(self) -> str:
        return self.economy.db_path

    async def cog_load(self):
        await self.init_db()
        self.bot.add_dynamic_items(StocksButton)
        self.hourly.start()

    async def cog_unload(self):
        self.hourly.cancel()

    async def init_db(self):
        async with aiosqlite.connect(self.db_path) as db:
            await db.executescript("""
                CREATE TABLE IF NOT EXISTS stocks (
                    anime_id INTEGER PRIMARY KEY, title TEXT, english TEXT, url TEXT, image TEXT, popularity INTEGER,
                    views INTEGER, price INTEGER, start REAL, open INTEGER, episode INTEGER, episodes INTEGER,
                    first_at INTEGER, aired_at INTEGER, previous_at INTEGER, next_at INTEGER, ended_at INTEGER, frozen INTEGER
                );
                CREATE TABLE IF NOT EXISTS stock_prices (
                    anime_id INTEGER, at INTEGER, price INTEGER, PRIMARY KEY (anime_id, at)
                );
                CREATE TABLE IF NOT EXISTS stock_hours (
                    anime_id INTEGER, at INTEGER, views INTEGER, PRIMARY KEY (anime_id, at)
                );
                CREATE TABLE IF NOT EXISTS stock_shares (
                    user_id TEXT, anime_id INTEGER, shares INTEGER, spent INTEGER, PRIMARY KEY (user_id, anime_id)
                );
            """)
            await db.commit()

    # ---------------- prices, once an hour ----------------

    @tasks.loop(minutes=10)
    async def hourly(self):
        """Refreshes the prices in every new hour. If AniList doesn't answer, tries again in 10 minutes."""
        try:
            if self.economy is None or not any(self.economy.runs_in(guild) for guild in self.bot.guilds):
                return
            hour = int(now_utc().timestamp()) // HOUR
            if await self.economy.get_setting("stocks_hour") != str(hour) and await self.refresh():
                await self.economy.set_setting("stocks_hour", str(hour))
        except Exception as e:
            logger.exception(f"[Stocks] Refreshing the prices failed: {e}")

    @hourly.before_loop
    async def before_hourly(self):
        await self.bot.wait_until_ready()

    async def ask(self, query: str, variables: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """AniList's answer, or None. Uses the AniList cog's queue, so its rate limit is respected."""
        status, data, errors = await self.bot.get_cog("AniListCog")._gql(query, variables)
        page = data.get("Page")
        if status != 200 or not page:
            logger.warning(f"[Stocks] AniList answered {status}: {errors[:1]}")
            return None
        return page

    async def refresh(self) -> bool:
        """Get the numbers of every airing anime and set the new prices. False if AniList didn't answer."""
        media: Dict[int, Dict[str, Any]] = {}
        for number in range(1, 11):
            page = await self.ask(AIRING_QUERY, {"page": number})
            if page is None:
                return False
            media.update({item["id"]: item for item in page["media"]})
            if not page["pageInfo"]["hasNextPage"]:
                break
        known = {s["anime_id"]: s for s in await self.stocks("frozen = 0")}
        missing = [anime_id for anime_id in known if anime_id not in media]   # just ended, or on a break
        for start in range(0, len(missing), 50):
            page = await self.ask(IDS_QUERY, {"ids": missing[start:start + 50]})
            if page is None:
                return False
            media.update({item["id"]: item for item in page["media"]})

        now = int(now_utc().timestamp())
        hour = now - now % HOUR
        async with aiosqlite.connect(self.db_path) as db:
            await db.executemany("INSERT OR REPLACE INTO stock_hours (anime_id, at, views) VALUES (?, ?, ?)",
                                 [(item["id"], hour, item["trending"] or 0) for item in media.values()])
            hours: Dict[int, Dict[int, int]] = {}
            async with db.execute("SELECT anime_id, at, views FROM stock_hours WHERE at > ?", (now - 4 * DAY,)) as cur:
                async for anime_id, at, views in cur:
                    hours.setdefault(anime_id, {})[at] = views
            async with db.execute("SELECT anime_id FROM stocks WHERE frozen = 1") as cur:
                done = {anime_id for (anime_id,) in await cur.fetchall()}
            for anime_id, item in media.items():
                if anime_id in done:
                    continue
                try:
                    row = evaluate(item, known.get(anime_id), hours.get(anime_id, {}), now)
                except (KeyError, TypeError, ValueError, ZeroDivisionError) as e:
                    logger.warning(f"[Stocks] Couldn't work out the price of anime {anime_id}: {e!r}")
                    continue
                if row is None:
                    continue
                prices = [(hour, row["price"])]
                if anime_id not in known:
                    prices = past_prices(item, row) + prices
                await db.execute(f"INSERT OR REPLACE INTO stocks ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
                await db.executemany("INSERT OR REPLACE INTO stock_prices (anime_id, at, price) VALUES (?, ?, ?)",
                                     [(anime_id, at, price) for at, price in prices])
            await db.execute("DELETE FROM stock_hours WHERE at < ?", (now - 4 * DAY,))
            await db.execute("DELETE FROM stock_prices WHERE at < ? AND at % ? != 0", (now - 14 * DAY, DAY))   # one a day is enough
            await db.commit()
        return True

    # ---------------- reading ----------------

    async def _rows(self, sql: str, values: tuple = ()) -> List[Dict[str, Any]]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql, values) as cur:
                return [dict(row) for row in await cur.fetchall()]

    async def stocks(self, where: str, values: tuple = ()) -> List[Dict[str, Any]]:
        """Stocks, each with "change": how much the price moved in a day, in %."""
        rows = await self._rows(
            f"""SELECT s.*, COALESCE((SELECT price FROM stock_prices p WHERE p.anime_id = s.anime_id AND p.at <= ?
                                      ORDER BY p.at DESC LIMIT 1), s.price) AS before
                FROM stocks s WHERE {where}""", (int(now_utc().timestamp()) - DAY, *values))
        for row in rows:
            row["change"] = 100 * (row["price"] / row.pop("before") - 1)
        return rows

    async def stock(self, anime_id: int) -> Optional[Dict[str, Any]]:
        return next(iter(await self.stocks("s.anime_id = ?", (anime_id,))), None)

    async def owned(self, user_id: str) -> List[Dict[str, Any]]:
        """Everything a member holds, most valuable first."""
        return await self._rows("""SELECT s.*, h.shares, h.spent FROM stock_shares h JOIN stocks s ON s.anime_id = h.anime_id
                                   WHERE h.user_id = ? ORDER BY s.price * h.shares DESC, s.title""", (user_id,))

    async def holders(self, anime_id: int, guild: discord.Guild) -> List[Tuple[discord.Member, int]]:
        rows = await self._rows("SELECT user_id, shares FROM stock_shares WHERE anime_id = ? ORDER BY shares DESC, user_id", (anime_id,))
        return [(member, row["shares"]) for row in rows if (member := guild.get_member(int(row["user_id"])))]

    async def chart(self, anime_id: int) -> Optional[bytes]:
        history = [(row["at"], row["price"]) for row in await self._rows(
            "SELECT at, price FROM stock_prices WHERE anime_id = ? ORDER BY at", (anime_id,))]
        if len(history) < 2:
            return None
        try:
            return await asyncio.to_thread(price_chart, history)
        except Exception as e:
            logger.exception(f"[Stocks] Couldn't draw the chart of {anime_id}: {e}")
            return None

    # ---------------- trading ----------------

    async def _hold(self, user_id: str, anime_id: int, shares: int, spent: int):
        async with aiosqlite.connect(self.db_path) as db:
            if shares:
                await db.execute("INSERT OR REPLACE INTO stock_shares (user_id, anime_id, shares, spent) VALUES (?, ?, ?, ?)",
                                 (user_id, anime_id, shares, spent))
            else:
                await db.execute("DELETE FROM stock_shares WHERE user_id = ? AND anime_id = ?", (user_id, anime_id))
            await db.commit()

    async def _check(self, user_id: str, anime_id: int, seen_price: int) -> Tuple[Dict[str, Any], int, int]:
        """(stock, shares held, 金 spent on them). Raises CannotPay if the price isn't what they saw."""
        stock = await self.stock(anime_id)
        if stock is None:
            raise CannotPay("That anime isn't on the market.")
        if stock["price"] != seen_price:
            raise CannotPay(f"The price just changed to {show_yen(stock['price'])}. Please try again if that's fine.")
        held = next(iter(await self._rows("SELECT shares, spent FROM stock_shares WHERE user_id = ? AND anime_id = ?",
                                          (user_id, anime_id))), {"shares": 0, "spent": 0})
        return stock, held["shares"], held["spent"]

    async def buy(self, member: discord.Member, anime_id: int, count: int, seen_price: int) -> str:
        user_id, key = str(member.id), f"stock:{secrets.token_hex(8)}"
        async with self.economy.lock:
            stock, shares, spent = await self._check(user_id, anime_id, seen_price)
            closed = why_closed(stock, int(now_utc().timestamp()))
            if closed:
                raise CannotPay(f"You can't buy this now. {closed}")
            if shares + count > MAX_SHARES:
                raise CannotPay(f"You can have up to {MAX_SHARES} shares of an anime" + (f", and you have {shares}." if shares else "."))
            cost = stock["price"] * count
            await self.economy._spend(user_id, key, cost / 100)
            try:
                await self._hold(user_id, anime_id, shares + count, spent + cost)
            except Exception:
                await self.economy.take_back(user_id, key)
                raise
        return f"You bought {shares_text(count)} for {show_yen(cost)}."

    async def sell(self, member: discord.Member, anime_id: int, count: Optional[int], seen_price: int) -> str:
        """count None sells all of them."""
        user_id = str(member.id)
        async with self.economy.lock:
            stock, shares, spent = await self._check(user_id, anime_id, seen_price)
            count = count or shares
            if not shares or count > shares:
                raise CannotPay(f"You only have {shares_text(shares)}." if shares else "You don't have any shares of this.")
            gain, left = stock["price"] * count * (100 - SELL_FEE_PERCENT) // 100, shares - count
            paid = spent - spent * left // shares   # what these shares had cost
            await self._hold(user_id, anime_id, left, spent - paid)
            await self.economy.award(user_id, f"stock:{secrets.token_hex(8)}", gain / 100)
        return f"You sold {shares_text(count)} for {show_yen(gain)} after the {SELL_FEE_PERCENT}% fee ({signed(gain - paid)} in total)."

    # ---------------- command ----------------

    async def open(self, interaction: discord.Interaction, anime_id: Optional[int] = None, owner: Optional[discord.Member] = None):
        if self.economy is None or not self.economy.runs_in(interaction.guild):
            await interaction.response.send_message("金 isn't available in this server.", ephemeral=True)
            return
        # thinking=True: a button in /profile answers with a new private message
        await interaction.response.defer(ephemeral=True, thinking=True)
        await StocksView(self, interaction.user, anime_id, owner).show(interaction)

    @app_commands.command(name="stocks", description="Buy and sell shares of airing anime with 金")
    @app_commands.guild_only()
    @app_commands.describe(anime="Open one anime's stock", user="See someone's stocks")
    async def stocks_command(self, interaction: discord.Interaction, anime: Optional[str] = None, user: Optional[discord.Member] = None):
        anime_id = None
        if anime:
            # An ID when picked from the list, otherwise whatever they typed ("86" could be either)
            matches = [int(anime)] if anime.isdecimal() and await self.stock(int(anime)) else [s["anime_id"] for s in await self.search(anime)]
            anime_id = matches[0] if matches else 0   # (0: "isn't on the market")
        await self.open(interaction, anime_id, user)

    async def search(self, text: str) -> List[Dict[str, Any]]:
        """Stocks with this in their title; the ones that can be bought first, then by popularity."""
        rows = await self._rows("SELECT * FROM stocks ORDER BY open DESC, popularity DESC")
        text = text.casefold().strip()
        return [row for row in rows if text in row["title"].casefold() or text in (row["english"] or "").casefold()]

    @stocks_command.autocomplete("anime")
    async def anime_autocomplete(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
        return [app_commands.Choice(name=f"{short(row['title'], 80)} ({show_yen(row['price'])})", value=str(row["anime_id"]))
                for row in (await self.search(current))[:25]]


async def setup(bot):
    await bot.add_cog(StocksCog(bot))

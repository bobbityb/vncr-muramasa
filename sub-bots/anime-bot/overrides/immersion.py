"""
LJTA (Learn Japanese Through Anime) - Immersion Override
Customizes role progression to use anime time instead of VN time.

This override maintains cross-server data tracking while applying
anime-specific roles based on total anime watching time.

OVERRIDES PROVIDED:
✅ _sync_reward_roles() - Uses anime time for role assignments (core override)
✅ _sync_roles_and_notify() - Also tells the consequences cog after each log/undo
✅ log_undo + Undo Log button - Admins can undo other members' logs
✅ log_anime - Blocked for members with the logging-ban role (LOG_BAN_ROLE_ID);
   episodes also takes "complete"
✅ Ranks in between, 金 on each log, monthly/streak roles after each change (economy.py)
✅ _anime_total_episodes() - Caps each member's logs of an anime at MyAnimeList's episode count (AniList fallback)
✅ manage_anime_time - Admins give or remove a member's anime watch time
✅ profile - Shows anime-focused immersion profile
✅ Helper methods for anime class progress display

INHERITED FROM PARENT (no override needed):
✅ log_anime, log_vn, log_manga, log_book, log_video, log_manual, log_game
✅ All validation (comment length, daily limits, date restrictions)
✅ Undo buttons and error handling
✅ Autocomplete functionality
✅ All other commands and features

The parent ImmersionCog already handles everything correctly - this sub-bot only
needs to customize role progression behavior for the anime server.
"""

import discord
from discord import app_commands
from datetime import datetime, timezone, timedelta
import sys
from pathlib import Path
from typing import Dict, Any, Optional, Union, List, Tuple
import copy
import logging
import asyncio

logger = logging.getLogger(__name__)

# Import parent immersion cog and database
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))
from cogs.immersion import (
    ImmersionCog as ParentImmersionCog,
    DEFAULT_SPECIAL_RANK_ROLES,
    ANIME_CLASS_ROLE_DEFINITIONS,
    UndoLogButton,
    _format_duration_value,
    _format_hours_display,
)
from utils.database import Database
from utils.immersion_repository import ActivityRepository, GoalRepository, UserRepository
from utils.immersion_services import UserTimeService, GoalService, GuildRepository
from utils.immersion_media import MediaSearcher
from utils.immersion_models import Activity, ActivityType, MediaType
from .economy import (
    ALL_RANK_BONUSES, INTERMEDIATE_ROLE_IDS, StreakNotifyButton, cents, show_yen,
)
from .shop import WardrobeButton

# Any past date can be logged; anime from over 2 weeks ago doesn't count for ranks (economy.py)
DATE_HELP = "Date of activity, e.g. 'yesterday', '-2', '2026-05-30'. Defaults to today. Any past date works."
ANIME_DATE_HELP = "e.g. 'yesterday', '-2', '2026-05-30'. Defaults to today. Over 2 weeks ago won't count for your rank."

# Members with this role can't use /log_anime (the only command that logs anime)
LOG_BAN_ROLE_ID = 1570445186394226709
LOG_BAN_MESSAGE = "Uh oh! It seems like you've been naughty and aren't allowed to use the log command."


class ImmersionCog(ParentImmersionCog):
    """Extended immersion cog with anime-focused role progression"""
    
    def __init__(self, bot):
        # Don't call super().__init__ yet - the database path must be set up first
        self.bot = bot
        self._display_name_cache: Dict[int, str] = {}
        
        # 🎯 CRITICAL: Use absolute path to parent database for cross-server tracking
        parent_dir = Path(__file__).resolve().parent.parent.parent.parent
        db_path = parent_dir / "data" / "vnbot.db"
        
        logger.info(f"LJTA Immersion Cog - Using shared database at: {db_path}")
        self.db = Database(str(db_path))
        
        # Initialize repositories and services (same as parent)
        self.activity_repo = ActivityRepository(self.db)
        self.user_repo = UserRepository(self.db)
        self.goal_repo = GoalRepository(self.db)
        self.guild_repo = GuildRepository(self.db)
        
        # Initialize services
        self.time_service = UserTimeService(self.user_repo, self.guild_repo)
        self.goal_service = GoalService(self.goal_repo, self.time_service, self.activity_repo)
        self.media_searcher = MediaSearcher()

        # Copy the rest of the parent initialization
        import asyncio

        self._default_class_role_definitions = self._normalize_class_role_definitions(ANIME_CLASS_ROLE_DEFINITIONS)
        self._default_rank_role_definitions = self._normalize_rank_role_definitions(DEFAULT_SPECIAL_RANK_ROLES)
        self.role_sync_lock = asyncio.Lock()
        self._initial_sync_task = None
        
        # Every /log_* command here accepts any past date: say so in its date hint. (Changes this
        # cog's own copies of the commands only, so the main bot keeps its 7-day hint.)
        for command in self.__cog_app_commands__:
            params = getattr(command, "_params", None)
            if command.name.startswith("log_") and params and "date" in params:
                date_param = copy.copy(params["date"])
                date_param.description = app_commands.locale_str(
                    ANIME_DATE_HELP if command.name == "log_anime" else DATE_HELP)
                params["date"] = date_param

        logger.info("LJTA Immersion Cog initialized - using anime time for role progression")
    
    async def cog_load(self):
        """Initialize the cog"""
        await self.db.initialize()
        logger.info("Immersion tracking cog loaded")

        # Undo buttons on log messages keep working across restarts
        self.bot.add_dynamic_items(UndoLogButton)

        if not self.class_role_sync.is_running():
            self.class_role_sync.start()

        if not self._initial_sync_task:
            self._initial_sync_task = asyncio.create_task(self._initial_role_sync())
        
        logger.info("Anime immersion cog ready with custom command overrides")

    async def _sync_roles_and_notify(
        self,
        interaction: discord.Interaction,
        source: str,
        actor: Optional[Union[discord.Member, discord.User]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Parent role sync, plus a nudge to the consequences cog (penalty/reward roles).

        Runs after every log and undo, so a penalty is lifted or a reward given straight away.
        """
        if interaction is not None and interaction.guild is not None and actor is not None:
            self.bot.dispatch("anime_log_changed", interaction.guild, actor)
        stats = await super()._sync_roles_and_notify(interaction, source, actor)
        if interaction is not None and interaction.guild is not None and actor is not None:
            await self._update_economy(interaction.guild.get_member(actor.id), interaction.followup.send)
        return stats

    async def _sync_roles_for_member(self, member, channel, source: str) -> Optional[Dict[str, Any]]:
        """Same for logs that come in without a command (MyAnimeList/AniList)."""
        stats = await super()._sync_roles_for_member(member, channel, source)
        await self._update_economy(member, channel.send)
        return stats

    async def _update_economy(self, member: Optional[discord.Member], send):
        """Monthly and streak roles, told to the member with `send` where they're logging."""
        economy = self.bot.get_cog("EconomyCog")
        if economy is None or member is None:
            return
        try:
            await economy.after_change(member, send)
        except Exception as e:
            logger.exception(f"Updating 金/streak roles failed for {member}: {e}")

    # ---------------- what the shared log builder asks (see _log_anime_core) ----------------

    async def _prepare_anime_activity(self, activity: Activity) -> None:
        economy = self.bot.get_cog("EconomyCog")
        if economy is not None:
            try:
                await economy.prepare_log(activity)
            except Exception as e:   # the log itself must still go through
                logger.exception(f"Preparing 金/streak data failed for a log of {activity.user_id}: {e}")

    async def _anime_rank_seconds(self, user_id: str) -> int:
        economy = self.bot.get_cog("EconomyCog")
        if economy is None:
            return await super()._anime_rank_seconds(user_id)
        return (await economy.load_facts(user_id)).seconds

    def _anime_rank_ladder(self, guild_id: Optional[str]) -> List[Dict[str, Any]]:
        guild = self.bot.get_guild(int(guild_id)) if guild_id else None
        return self._get_class_role_definitions_for_guild(guild) if guild else super()._anime_rank_ladder(guild_id)

    async def _anime_log_extra_fields(self, activity: Activity) -> List[Tuple[str, str]]:
        """The 金 section of the log message (only in the server that has 金)."""
        economy = self.bot.get_cog("EconomyCog")
        guild = self.bot.get_guild(int(activity.guild_id)) if activity.guild_id else None
        if economy is None or not economy.runs_in(guild):
            return []
        try:
            section = await economy.log_field(activity)
            return [section] if section else []
        except Exception as e:
            logger.exception(f"The 金 section failed for log {activity.id}: {e}")
            return []

    # ---------------- log dates ----------------

    async def _validate_log_date(self, activity_date: datetime, user_tz) -> Optional[str]:
        """Anime bot: any past date is fine (what counts is decided in economy.prepare_log).
        Error message, or None if allowed."""
        today = datetime.now(timezone.utc).astimezone(user_tz).date()
        if (activity_date.astimezone(user_tz).date() - today).days > 1:
            return ("❌ Cannot log activities more than 1 day in the future. "
                    "For a date in an earlier year, write it in full, like `2025-05-30`.")
        return None

    # ---------------- logging ban ----------------

    @staticmethod
    def _is_banned_from_logging(member: Union[discord.Member, discord.User]) -> bool:
        return any(role.id == LOG_BAN_ROLE_ID for role in getattr(member, "roles", []))

    # Same name, options and autocomplete as the parent's /log_anime (keep them in step).
    # It adds the ban check, and `episodes` also takes "complete" (log the episodes not
    # logged yet); the episode cap itself is in the parent's _log_anime_core.
    @app_commands.command(name="log_anime", description="Log anime watching")
    @app_commands.describe(
        name="Name of the anime",
        episodes="Number of episodes watched, or 'complete' to log the episodes you haven't logged yet",
        episode_duration="Duration per episode in minutes (default: 24)",
        date=ANIME_DATE_HELP,
        comment="Optional comment or note about this log entry"
    )
    @app_commands.autocomplete(date=ParentImmersionCog._date_autocomplete)
    async def log_anime(self, interaction: discord.Interaction, name: str,
                        episodes: str, episode_duration: int = 24, date: str = None, comment: str = None):
        """Log anime watching, unless the member has the logging-ban role."""
        if self._is_banned_from_logging(interaction.user):
            await interaction.response.send_message(LOG_BAN_MESSAGE, ephemeral=True)
            return
        text = (episodes or "").strip().lower()
        if text == "complete":
            episode_value: Union[int, str] = "complete"
        elif text.isdecimal() and int(text) > 0:
            episode_value = int(text)
        else:
            await interaction.response.send_message(
                "❌ Episodes must be a number (like `3`) or `complete`.", ephemeral=True
            )
            return
        await ParentImmersionCog.log_anime.callback(
            self, interaction, name, episode_value, episode_duration, date, comment
        )
        # If their MyAnimeList/AniList sync can't work (their link, or the server's MAL
        # connection, has expired), tell them right here, only visible to them
        for cog_name in ("MalCog", "AniListCog"):
            try:
                site = self.bot.get_cog(cog_name)
                if site is not None and hasattr(site, "log_notice"):
                    notice = await site.log_notice(interaction.guild, interaction.user)
                    if notice:
                        await interaction.followup.send(notice, ephemeral=True)
            except Exception as e:
                logger.warning(f"{cog_name} notice after /log_anime failed: {e}")

    @log_anime.autocomplete("name")
    async def log_anime_name_autocomplete(self, interaction: discord.Interaction, current: str):
        """AniList title suggestions, same as the parent's /log_anime."""
        return await super().log_anime_name_autocomplete(interaction, current)

    @log_anime.autocomplete("episodes")
    async def log_anime_episodes_autocomplete(self, interaction: discord.Interaction, current: str):
        """Suggests "complete" next to whatever number is being typed."""
        typed = (current or "").strip()
        choices = []
        if typed.isdecimal() and int(typed) > 0:
            choices.append(app_commands.Choice(name=typed, value=typed))
        if not typed or "complete".startswith(typed.lower()) or typed.isdecimal():
            choices.append(app_commands.Choice(name="complete (log the episodes you haven't logged yet)", value="complete"))
        return choices

    async def _anime_total_episodes(self, anime_context: Dict[str, Any]) -> Tuple[Optional[int], Optional[str], bool]:
        """The anime's episode count for the /log_anime cap and "complete": MyAnimeList's
        (public data, only needs the bot's MAL Client ID), else AniList's. Neither known =
        no cap. Also says whether it's still airing ("complete" isn't allowed then)."""
        status = str(anime_context.get("status") or "").upper()
        still_airing = status in ("RELEASING", "NOT_YET_RELEASED")
        mal_id = ((anime_context.get("meta") or {}).get("anilist") or {}).get("mal_id")
        mal = self.bot.get_cog("MalCog")
        if mal_id and mal is not None and hasattr(mal, "anime_info"):
            try:
                info = await mal.anime_info(int(mal_id))
            except Exception as e:
                logger.warning(f"MAL episode count lookup failed for {mal_id}: {e}")
                info = None
            if info is not None:
                total, still_airing = info
                if total:
                    return total, "MyAnimeList", still_airing
        total = anime_context.get("total_episodes")
        if total:
            return int(total), "AniList", still_airing
        return None, None, still_airing

    # ---------------- undoing logs: admins can undo anyone's ----------------

    @staticmethod
    def _is_log_admin(member: Union[discord.Member, discord.User]) -> bool:
        perms = getattr(member, "guild_permissions", None)
        return bool(perms and perms.administrator)

    def _can_undo_log(self, member: Union[discord.Member, discord.User], owner_id: int) -> bool:
        """The Undo Log button works for the log's owner and for admins."""
        return super()._can_undo_log(member, owner_id) or self._is_log_admin(member)

    @app_commands.command(name="log_undo", description="Undo your last activity (admins can undo anyone's)")
    @app_commands.describe(
        activity_id="Specific activity ID to undo (optional; admins can use anyone's)",
        user="Admins only: undo this member's most recent log",
    )
    async def log_undo(
        self,
        interaction: discord.Interaction,
        activity_id: Optional[int] = None,
        user: Optional[discord.Member] = None,
    ):
        """Undo your own last log, or (admins) another member's log."""
        try:
            await interaction.response.defer()

            caller = interaction.user
            is_admin = self._is_log_admin(caller)
            guild_id = str(interaction.guild_id) if interaction.guild_id else None
            target = user or caller
            activity = None
            failure = None

            if target.id != caller.id and not is_admin:
                failure = "Only admins can undo other members' logs."
            elif activity_id:
                activity = await self.activity_repo.get_activity_by_id(activity_id)
                if (
                    activity is None
                    or (str(activity.user_id) != str(caller.id) and not is_admin)
                    or (user is not None and str(activity.user_id) != str(user.id))
                ):
                    failure = "Activity not found or you don't have permission to undo it."
            else:
                activity = await self.activity_repo.get_latest_activity(str(target.id), guild_id)
                if activity is None:
                    who = "You don't" if target.id == caller.id else f"{target.display_name} doesn't"
                    embed = discord.Embed(
                        title="No Logs to Undo",
                        description=f"{who} have any recent logs to undo.",
                        color=discord.Color.blue(),
                    )
                    await interaction.followup.send(embed=embed)
                    return

            success = False
            if failure is None:
                owner_id = str(activity.user_id)
                success = await self._undo_activity(activity.id, owner_id)
                if not success:
                    failure = "Failed to undo the activity."

            if failure:
                embed = discord.Embed(title="Undo Failed", description=failure, color=discord.Color.red())
                await interaction.followup.send(embed=embed)
                return

            await self.goal_service.refresh_user_goals(owner_id)
            description = f"Removed: {activity.name} ({_format_duration_value(activity.duration)})"
            if owner_id != str(caller.id):
                description += f"\nLogged by <@{owner_id}>, undone by {caller.mention}"
            embed = discord.Embed(title="Activity Undone", description=description, color=discord.Color.green())
            await interaction.followup.send(embed=embed)

            # Role sync and penalty/reward checks are about the log's owner
            owner = interaction.guild.get_member(int(owner_id)) if interaction.guild else None
            await self._sync_roles_and_notify(
                interaction,
                source="activity_undo",
                actor=owner or caller,
            )

        except Exception as e:
            logger.error(f"Error in log_undo command: {e}")
            await interaction.followup.send("An error occurred while undoing the activity.", ephemeral=True)

    # ---------------- admins: give or remove anime watch time ----------------

    async def _remove_anime_time(self, user_id: str, seconds: int) -> Tuple[int, List[str]]:
        """Take `seconds` off the member's most recent anime logs, newest first: logs that
        are used up are removed (soft delete, like an undo) and the last one is shortened.
        Returns (seconds actually removed, description of each changed log)."""
        import aiosqlite

        removed, changed, guilds = 0, [], set()
        async with aiosqlite.connect(self.db.db_path) as db:
            async with db.execute(
                "SELECT id, guild_id, name, duration FROM immersion_activities "
                "WHERE user_id = ? AND media_type = 'anime' AND deleted_at IS NULL AND duration > 0 "
                "ORDER BY date DESC, id DESC",
                (user_id,),
            ) as cursor:
                rows = await cursor.fetchall()
            for activity_id, guild_id, name, duration in rows:
                if removed >= seconds:
                    break
                take = min(duration, seconds - removed)
                if take == duration:
                    await db.execute(
                        "UPDATE immersion_activities SET deleted_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (activity_id,),
                    )
                    changed.append(f"`{activity_id}` {name}: removed ({_format_duration_value(duration)})")
                else:
                    await db.execute(
                        "UPDATE immersion_activities SET duration = ? WHERE id = ?",
                        (duration - take, activity_id),
                    )
                    changed.append(
                        f"`{activity_id}` {name}: {_format_duration_value(duration)} → "
                        f"{_format_duration_value(duration - take)}"
                    )
                removed += take
                guilds.add(guild_id)
            await db.commit()
        for guild_id in guilds:
            self.activity_repo.invalidate_user_cache(user_id, guild_id)
        return removed, changed

    @app_commands.command(name="manage_anime_time", description="[ADMIN] Give or remove anime watch time for a member")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    @app_commands.describe(
        action="Give or remove time",
        user="The member whose anime watch time changes",
        amount="How much, e.g. 30m, 1h30m, 1.5h, or 90 (minutes)",
        reason="Optional note, saved with the added time",
    )
    @app_commands.choices(action=[
        app_commands.Choice(name="Give", value="give"),
        app_commands.Choice(name="Remove", value="remove"),
    ])
    async def manage_anime_time(
        self,
        interaction: discord.Interaction,
        action: app_commands.Choice[str],
        user: discord.Member,
        amount: str,
        reason: Optional[str] = None,
    ):
        """Give time as a new anime log, or remove time from the member's latest anime logs."""
        if not self._is_log_admin(interaction.user):
            await interaction.response.send_message("You need administrator permission for this.", ephemeral=True)
            return
        if user.bot:
            await interaction.response.send_message("Bots don't have watch time.", ephemeral=True)
            return
        try:
            seconds = self._parse_duration(amount.strip())
        except ValueError:
            seconds = 0
        if seconds <= 0:
            await interaction.response.send_message(
                "Please give an amount like 30m, 1h30m, 1.5h, or 90 (minutes).", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        try:
            user_id = str(user.id)
            if action.value == "give":
                activity = Activity(
                    user_id=user_id,
                    guild_id=str(interaction.guild_id),
                    name="Watch time added by an admin",
                    primary_type=ActivityType.LISTENING.value,
                    media_type=MediaType.ANIME.value,
                    duration=seconds,
                    date=datetime.now(timezone.utc),
                    meta={"admin_adjustment": True, "admin_id": str(interaction.user.id)},
                    comment=reason,
                )
                activity_id = await self.activity_repo.create_activity(activity)
                if not activity_id:
                    await interaction.followup.send("❌ Couldn't add the time. Check the bot logs.", ephemeral=True)
                    return
                reply = (
                    f"✅ Gave {user.mention} {_format_duration_value(seconds)} of anime watch time "
                    f"(log ID `{activity_id}`). To take it back: `/log_undo activity_id:{activity_id}`."
                )
            else:
                removed, changed = await self._remove_anime_time(user_id, seconds)
                if removed == 0:
                    await interaction.followup.send(f"{user.mention} has no anime watch time to remove.", ephemeral=True)
                    return
                reply = f"✅ Removed {_format_duration_value(removed)} of anime watch time from {user.mention}"
                if removed < seconds:
                    reply += f" (that was all they had; you asked for {_format_duration_value(seconds)})"
                shown = "\n".join(f"• {line}" for line in changed[:15])
                if len(changed) > 15:
                    shown += f"\n• …and {len(changed) - 15} more"
                reply += f".\nLogs changed, newest first:\n{shown}"
            logger.info(
                f"[Anime time] {interaction.user} ({interaction.user.id}) {action.value} "
                f"{seconds}s for {user} ({user.id}); reason: {reason!r}"
            )
            await interaction.followup.send(reply, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except Exception as e:
            logger.error(f"Error in manage_anime_time: {e}")
            await interaction.followup.send("An error occurred while changing the watch time.", ephemeral=True)
            return

        # The time has changed: goals, class roles and the penalty/reward checks follow
        # the new total. A failure here is only logged, so it can't hide the success above.
        try:
            await self.goal_service.refresh_user_goals(user_id)
            await self._sync_roles_and_notify(interaction, source="admin_time", actor=user)
        except Exception as e:
            logger.error(f"Error updating roles/goals after manage_anime_time: {e}")

    def _get_class_role_definitions_for_guild(self, guild: discord.Guild) -> List[Dict[str, Any]]:
        """The rank ladder in this server: the major ranks, plus the ranks in between whose role
        (by ID, economy.py) exists here. Those have a "role_id" and are named after their role."""
        ladder = list(super()._get_class_role_definitions_for_guild(guild))
        names = {definition["name"] for definition in ladder}
        for hours, role_id in INTERMEDIATE_ROLE_IDS.items():
            role = guild.get_role(role_id) if role_id else None
            if role is not None:
                name = role.name if role.name not in names else f"{role.name} ({hours}h)"
                names.add(name)
                ladder.append({"name": name, "min_hours": float(hours), "role_id": role_id})
        return sorted(ladder, key=lambda definition: definition["min_hours"])

    async def ensure_class_roles_exist(self, guild: discord.Guild, role_definitions: List[Dict[str, Any]]) -> Dict[str, discord.Role]:
        """Ranks in between are looked up by ID and never created; the rest as in the parent."""
        roles = await super().ensure_class_roles_exist(guild, [d for d in role_definitions if not d.get("role_id")])
        for definition in role_definitions:
            role = guild.get_role(definition["role_id"]) if definition.get("role_id") else None
            if role is not None:
                roles[definition["name"]] = role
        return roles

    async def _apply_class_roles(self, guild, members, role_definitions, role_map, duration_map, source):
        """Give each member exactly one rank role: the highest they've reached. Every lower (or
        higher) rank role is removed. Compares roles by ID, so equal role names are fine."""
        ladder = [(d["name"], role_map[d["name"]]) for d in role_definitions if d["name"] in role_map]
        position = {role.id: index for index, (_, role) in enumerate(ladder)}
        blacklisted = await self.db.get_blacklisted_user_ids()
        assigned, removed, changes = 0, 0, []
        for member in members:
            seconds = duration_map.get(str(member.id), 0)
            if str(member.id) in blacklisted:
                target = ladder[0][1] if ladder else None   # kept at the first rank
            else:
                target = self._select_class_role(seconds, role_definitions, role_map)
            current = sorted((role for role in member.roles if role.id in position), key=lambda role: position[role.id])
            extra = [role for role in current if target is None or role.id != target.id]
            new = target if target is not None and all(role.id != target.id for role in current) else None
            if not extra and new is None:
                continue
            try:
                if new is not None:
                    await member.add_roles(new, reason=f"Anime rank ({source})")
                    assigned += 1
                if extra:
                    await member.remove_roles(*extra, reason=f"Anime rank ({source})")
                    removed += len(extra)
            except discord.HTTPException as exc:
                logger.warning("Failed to update rank roles for %s: %s", member, exc)
                continue
            before = position[current[-1].id] if current else None
            after = position[target.id] if target is not None else None
            if before != after:
                changes.append({
                    "member_id": member.id,
                    "previous_role": current[-1] if current else None,
                    "previous_role_name": ladder[before][0] if before is not None else None,
                    "previous_index": before,
                    "new_role": target,
                    "new_role_name": ladder[after][0] if after is not None else None,
                    "new_index": after,
                    "total_seconds": seconds,
                    "bonus": self._rank_bonus_between(role_definitions, ladder, before, after),
                })
        return assigned, removed, changes

    @staticmethod
    def _rank_bonus_between(role_definitions, ladder, before: Optional[int], after: Optional[int]) -> int:
        """金 (hundredths of ¥) for the ranks passed in this promotion."""
        hours = {d["name"]: d["min_hours"] for d in role_definitions}
        low = hours[ladder[before][0]] if before is not None else 0
        high = hours[ladder[after][0]] if after is not None else 0
        return sum(cents(yen) for h, yen in ALL_RANK_BONUSES.items() if low < h <= high)

    async def _sync_reward_roles(self, guild: discord.Guild, source: str) -> Dict[str, int]:
        """
        Override role sync to use anime time instead of VN time for LJTA.
        
        This maintains the same structure as the parent but filters by anime
        media type instead of visual_novel.
        """
        role_definitions = self._get_class_role_definitions_for_guild(guild)
        if not role_definitions:
            logger.debug("No class role definitions found for guild %s", guild.name)
            return {"class_assigned": 0, "class_removed": 0, "rank_assigned": 0, "rank_removed": 0}

        class_roles = await self.ensure_class_roles_exist(guild, role_definitions)
        if not class_roles:
            logger.warning("Unable to prepare class roles for guild %s", guild.name)
            return {"class_assigned": 0, "class_removed": 0, "rank_assigned": 0, "rank_removed": 0}

        now = datetime.now(timezone.utc)
        guild_id_str = str(guild.id)

        if not guild.chunked:
            try:
                await guild.chunk(cache=True)
            except Exception as exc:
                logger.warning("Failed to chunk members for %s during anime role sync: %s", guild.name, exc)

        members = [member for member in guild.members if self._should_sync_member(member)]
        if not members:
            logger.debug("Anime class role sync found no eligible members in %s", guild.name)

        # 🎌 LJTA MODIFICATION: Use anime time instead of VN time
        # Note: Cross-server tracking is maintained - anime time is aggregated across ALL servers
        economy = self.bot.get_cog("EconomyCog")
        if economy is not None:   # without logs that don't count (dated over 2 weeks ago)
            all_time_durations = await economy.seconds_by_user()
        else:
            all_time_durations = await self._get_anime_durations_by_user()
        
        class_assigned, class_removed, class_changes = await self._apply_class_roles(
            guild,
            members,
            role_definitions,
            class_roles,
            all_time_durations,
            source
        )

        # 🎌 LJTA MODIFICATION: Skip special rank roles (天上天下唯我独尊, 魔王, 四天王)
        # These are awarded based on VN time leaderboards and should only be given by the main bot
        rank_assigned = 0
        rank_removed = 0

        return {
            "class_assigned": class_assigned,
            "class_removed": class_removed,
            "rank_assigned": rank_assigned,
            "rank_removed": rank_removed,
            "class_changes": class_changes,
        }
    
    async def _get_anime_durations_by_user(
        self,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
        limit: Optional[int] = None
    ) -> Dict[str, int]:
        """
        Get anime watching time (seconds) per user across all servers.
        
        Similar to get_vn_durations_by_user but filters by anime media type.
        Cross-server tracking is intentional - all anime time counts toward roles.
        """
        try:
            import aiosqlite

            clauses = ["media_type = 'anime'", "deleted_at IS NULL"]
            params = []

            if start_date:
                clauses.append("date >= ?")
                params.append(start_date.isoformat())

            if end_date:
                clauses.append("date <= ?")
                params.append(end_date.isoformat())

            where_clause = " AND ".join(clauses)

            sql = [
                "SELECT user_id, SUM(duration) AS total_duration",
                "FROM immersion_activities",
                f"WHERE {where_clause}",
                "GROUP BY user_id",
                "HAVING total_duration > 0",
                "ORDER BY total_duration DESC"
            ]

            if limit and limit > 0:
                sql.append("LIMIT ?")
                params.append(limit)

            query = "\n".join(sql)

            results: Dict[str, int] = {}
            async with aiosqlite.connect(self.db.db_path) as db:
                db.row_factory = aiosqlite.Row
                async with db.execute(query, params) as cursor:
                    async for row in cursor:
                        user_id = row["user_id"]
                        total_duration = int(row["total_duration"] or 0)
                        results[user_id] = total_duration

            if results:
                blacklisted_ids = await self.db.get_blacklisted_user_ids()
                for blacklisted_id in blacklisted_ids:
                    results.pop(blacklisted_id, None)

            logger.debug(f"Retrieved anime durations for {len(results)} users")
            return results

        except Exception as exc:
            logger.error(f"Error getting anime durations: {exc}", exc_info=True)
            return {}
    
    def _determine_class_progress(
        self,
        total_hours: float,
        class_definitions: Optional[List[Dict[str, Any]]],
    ) -> Dict[str, Optional[Any]]:
        """Determine current and next class definitions for a given total."""
        if not class_definitions:
            return {
                "current": None,
                "next": None,
            }

        current_definition = class_definitions[0]
        next_definition: Optional[Dict[str, Any]] = None

        for definition in class_definitions:
            min_hours = float(definition.get("min_hours", 0.0) or 0.0)
            if total_hours >= min_hours:
                current_definition = definition
                continue
            next_definition = definition
            break

        return {
            "current": current_definition,
            "next": next_definition,
        }

    def _build_class_progress_value(
        self,
        total_hours: float,
        current_definition: Optional[Dict[str, Any]],
        next_definition: Optional[Dict[str, Any]],
        media_label: str,
        class_type: str = "anime"
    ) -> Optional[str]:
        """Create a readable class progress block for embeds."""
        if not current_definition:
            return None

        current_name = current_definition.get("name", "Unranked")
        current_min = float(current_definition.get("min_hours", 0.0) or 0.0)

        if next_definition:
            next_min = float(next_definition.get("min_hours", 0.0) or 0.0)
            
            # Calculate progress within current tier
            progress_in_tier = total_hours - current_min
            tier_width = next_min - current_min
            progress_ratio = min(max(progress_in_tier / tier_width, 0.0), 1.0) if tier_width > 0 else 1.0
            
            # Shorter progress bar for mobile
            progress_bar = self._create_detailed_progress_bar(progress_ratio, width=12)
            
            # Special message for base tier with no logs
            if total_hours == 0 and current_name == "人間":
                return (
                    f"**Rank:** {current_name}\n"
                    f"{progress_bar}\n"
                    f"**Get started:** Log your first session to advance!"
                )
            else:
                # Show progress within current tier explicitly
                hours_to_next = max(next_min - total_hours, 0.0)
                return (
                    f"**Rank:** {current_name} ({current_min:.0f}h)\n"
                    f"{progress_bar}\n"
                    f"**Next rank at {next_min:,.0f}h:** {_format_hours_display(hours_to_next)} to go"
                )

        # Max tier reached
        progress_bar = "████████████"
        return (
            f"**Rank:** {current_name} ({current_min:.0f}h)\n"
            f"**Status:** ✨ MAX TIER\n"
            f"{progress_bar}\n"
            f"**{media_label} Time:** {_format_hours_display(total_hours)}"
        )

    @app_commands.command(name="profile", description="View an immersion profile for yourself or another member")
    @app_commands.describe(user="Member to inspect (defaults to yourself)")
    async def profile(self, interaction: discord.Interaction, user: Optional[discord.Member] = None):
        """
        Override profile command to show anime-focused stats for LJTA.
        Shows anime time for class progression instead of VN time.
        Removes VN completion stats.
        """
        from utils.immersion_models import MediaType
        from cogs.immersion import _ensure_utc, _format_timespan
        
        guild = interaction.guild
        if not guild:
            if interaction.response.is_done():
                await interaction.followup.send("This command can only be used inside a server.", ephemeral=True)
            else:
                await interaction.response.send_message("This command can only be used inside a server.", ephemeral=True)
            return

        target_member: Optional[discord.Member]
        if user:
            target_member = user
        elif isinstance(interaction.user, discord.Member):
            target_member = interaction.user
        else:
            target_member = guild.get_member(interaction.user.id)

        if not target_member:
            if interaction.response.is_done():
                await interaction.followup.send("I couldn't find that member in this server.", ephemeral=True)
            else:
                await interaction.response.send_message("I couldn't find that member in this server.", ephemeral=True)
            return

        await interaction.response.defer()

        user_id = str(target_member.id)
        summary_task = asyncio.create_task(self.activity_repo.get_user_activity_summary(user_id))
        # 🎌 LJTA: Get anime time instead of VN time
        anime_duration_task = asyncio.create_task(
            self.activity_repo.sum_activity_duration(user_id, media_type=MediaType.ANIME.value)
        )
        blacklist_task = asyncio.create_task(self.db.is_user_blacklisted(user_id))
        primary_guild_task = asyncio.create_task(self.activity_repo.get_user_primary_guild(user_id))

        summary, anime_seconds, is_blacklisted, primary_guild = await asyncio.gather(
            summary_task,
            anime_duration_task,
            blacklist_task,
            primary_guild_task
        )

        now = datetime.now(timezone.utc)
        join_date = _ensure_utc(target_member.joined_at)
        time_in_server_text = _format_timespan(now - join_date) if join_date else None

        # LJTA has no quiz levels - use role inference or default to 0
        quiz_level = self._infer_quiz_level_from_roles(target_member)

        class_definitions = self._get_class_role_definitions_for_guild(guild)
        anime_hours = (anime_seconds or 0) / 3600
        rank_hours = await self._anime_rank_seconds(user_id) / 3600   # without logs added over 2 weeks late
        if not class_definitions:
            class_definitions = list(self._default_class_role_definitions)

        economy = self.bot.get_cog("EconomyCog")
        if economy is not None and not economy.runs_in(guild):
            economy = None
        if economy is not None:
            facts, streak = await economy.read(user_id, str(guild.id))
            yen_balance = await economy.balance(user_id, facts)

        class_progress = self._determine_class_progress(rank_hours, class_definitions)
        current_definition = class_progress.get("current")
        next_definition = class_progress.get("next")
        current_class = current_definition.get("name", "Unranked") if current_definition else "Unranked"

        summary = summary or {}
        total_logs = summary.get("total_logs", 0) or 0
        total_hours = (summary.get("total_duration", 0) or 0) / 3600
        reading_hours = (summary.get("reading_duration", 0) or 0) / 3600
        listening_hours = (summary.get("listening_duration", 0) or 0) / 3600
        avg_minutes = (summary.get("avg_duration", 0) or 0) / 60

        # Create mobile-friendly profile
        embed_color = 0x7289DA  # Discord blurple
        if is_blacklisted:
            embed_color = discord.Color.dark_red().value

        embed = discord.Embed(
            title=f"📊 {target_member.display_name}",
            color=embed_color,
            timestamp=now
        )

        # User avatar
        avatar_url = target_member.display_avatar.url if target_member.display_avatar else None
        embed.set_thumbnail(url=avatar_url)

        # Build compact description with key info (no level for anime bot)
        desc_lines = [
            f"**{current_class}**",
            f"{target_member.mention}",
        ]

        if is_blacklisted:
            desc_lines.append("🚫 **Blacklisted**")
        
        if time_in_server_text:
            desc_lines.append(f"*Member for {time_in_server_text}*")
        
        embed.description = "\n".join(desc_lines)

        # Primary guild information
        if primary_guild:
            guild_id_value = primary_guild.get("guild_id")
            guild_source = primary_guild.get("source", "detected")
            guild_name = primary_guild.get("guild_name")
            guild_icon_url = None

            if guild_id_value:
                # First try to get guild info from database cache
                try:
                    cached_guild = await self.db.get_guild_info(int(guild_id_value))
                    if cached_guild:
                        guild_name = cached_guild.get("guild_name") or guild_name
                        guild_icon_url = cached_guild.get("guild_icon_url")
                except Exception:
                    pass
                
                # If not in cache, try direct bot access
                if not guild_name:
                    try:
                        guild_obj = self.bot.get_guild(int(guild_id_value))
                        if guild_obj:
                            guild_name = guild_obj.name
                            guild_icon_url = guild_obj.icon.url if guild_obj.icon else None
                            try:
                                await self.db.sync_guild_info(str(guild_obj.id), guild_name, guild_icon_url)
                            except Exception:
                                pass
                    except (TypeError, ValueError):
                        pass
                
                # Final fallback
                if not guild_name:
                    guild_name = f"Server #{str(guild_id_value)[-4:]}" if guild_id_value else "Unknown Server"

            if not guild_id_value:
                guild_display = "Unknown Server"
            else:
                guild_display = guild_name or f"Server {guild_id_value}"

            detail_lines = [guild_display]

            if guild_id_value:
                detail_lines.append(f"`{guild_id_value}`")

            if guild_source == "override":
                detail_lines.append("*Set manually*")
            else:
                total_duration = primary_guild.get("total_duration") or 0
                if total_duration:
                    detected_hours = total_duration / 3600
                    detail_lines.append(f"*Auto-detected ({detected_hours:.1f}h logged)*")
                else:
                    detail_lines.append("*Auto-detected*")

            embed.add_field(name="Primary Server", value="\n".join(detail_lines), inline=False)
        else:
            embed.add_field(name="Primary Server", value="Not determined yet", inline=False)

        # Immersion Stats (consolidated) - anime-focused
        reading_pct = (reading_hours/total_hours*100) if total_hours > 0 else 0
        listening_pct = (listening_hours/total_hours*100) if total_hours > 0 else 0
        
        month_line = f"📅 **Anime This Month:** {facts.month_seconds / 3600:.1f}h\n" if economy is not None else ""
        stats_value = (
            f"📺 **Anime Time:** {anime_hours:.1f}h\n"
            f"{month_line}"
            f"📚 **Reading:** {reading_hours:.1f}h ({reading_pct:.0f}%)\n"
            f"🎧 **Listening:** {listening_hours:.1f}h ({listening_pct:.0f}%)\n"
            f"⏱️ **Total:** {total_hours:.1f}h • {total_logs:,} logs\n"
            f"📈 **Avg:** {avg_minutes:.1f}m per log"
        )
        
        embed.add_field(name="📊 Immersion Stats", value=stats_value, inline=False)

        if economy is not None:
            def days_text(days: int) -> str:
                return f"{days} day" if days == 1 else f"{days} days"

            boost = f" (+{streak.boost}% 金)" if streak.boost else ""
            today = await economy.local_today(user_id, str(guild.id))
            shield = max((day for day in facts.protected if day >= today), default=None)
            shield = f"\n🧊 Protected until {shield:%d %B}" if shield and streak.days else ""
            embed.add_field(name="金", value=show_yen(yen_balance), inline=True)
            embed.add_field(name="🔥 Current Streak", value=days_text(streak.days) + boost + shield, inline=True)
            embed.add_field(name="🏆 Best Streak", value=days_text(streak.best), inline=True)

        # Class Progress: only their current rank
        progress_value = self._build_class_progress_value(
            rank_hours,
            current_definition,
            next_definition,
            media_label="Anime",
        )

        embed.add_field(name="⚔️ Anime Class Progress", value=progress_value, inline=False)

        # Simplified footer
        embed.set_footer(text=f"Profile • {total_hours:.1f}h logged", icon_url=avatar_url)

        # On your own profile: buttons for streak notifications and the wardrobe
        if economy is not None and target_member.id == interaction.user.id:
            view = discord.ui.View(timeout=None)
            view.add_item(StreakNotifyButton(target_member.id, await economy.streak_notifications(user_id)))
            view.add_item(WardrobeButton(target_member.id))
            await interaction.followup.send(embed=embed, view=view)
        else:
            await interaction.followup.send(embed=embed)

    # ==================================================================================
    # The logging commands (/log_anime, /log_vn and the rest) are inherited from the parent
    # ImmersionCog unchanged. Overridden here is only what differs for an anime server:
    # reward roles and class progress count anime time instead of VN time, which changes
    # /profile, class announcements, /manage_class_roles and /log_server_leaderboard.
    # ==================================================================================

    
    def _build_class_change_embed(
        self,
        actor: Union[discord.Member, discord.User],
        change: Dict[str, Any],
        source: str,
        direction: Optional[str] = None,
        class_type: str = "anime"
    ) -> Optional[discord.Embed]:
        """
        Show correct time label for class change embed.
        """
        from discord import Embed, Color
        from cogs.immersion import _format_duration_value
        
        previous_name = change.get("previous_role_name") or "Unranked"
        new_name = change.get("new_role_name") or "Unranked"
        total_seconds = change.get("total_seconds") or 0
        total_hours = max(total_seconds / 3600, 0)

        if direction is None:
            direction = self._get_class_change_direction(change)

        trigger_map = {
            "activity_log": "after your latest log.",
            "activity_undo": "after undoing a log.",
            "manual": "after a manual sync.",
            "admin_time": "after an admin changed your anime watch time.",
            "mal_import": "after your MyAnimeList update.",
            "anilist_import": "after your AniList update.",
        }
        trigger_phrase = trigger_map.get(source, "after your recent activity.")

        if direction == "promotion":
            title = "🎉 Class Promotion!"
            description = (
                f"Congrats {actor.mention}! You advanced from **{previous_name}** to **{new_name}** "
                f"{trigger_phrase} Keep going!"
            )
            color = Color.brand_green()
        elif direction in {"demotion", "removal"}:
            title = "Class Rank Update"
            encouragement = "Steady immersion will have you climbing again!"
            description = (
                f"Heads up {actor.mention}: your class changed from **{previous_name}** to "
                f"**{new_name}** {trigger_phrase} {encouragement}"
            )
            color = Color.orange()
        else:
            title = "Class Rank Update"
            description = (
                f"{actor.mention}, your class role is now **{new_name}** {trigger_phrase}"
            )
            color = Color.blurple()

        embed = Embed(
            title=title,
            description=description,
            color=color,
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="New Class", value=new_name, inline=True)
        label = "Anime Time Logged" if class_type == "anime" else "VN Time Logged"
        embed.add_field(name=label, value=_format_duration_value(total_seconds), inline=True)
        if direction == "promotion" and change.get("bonus"):
            embed.add_field(name="金", value=f"+{show_yen(change['bonus'])}", inline=True)

        if direction == "promotion" and previous_name != "Unranked":
            embed.add_field(name="Previous Class", value=previous_name, inline=True)
        elif direction in {"demotion", "removal"} and previous_name:
            embed.add_field(name="Previous Class", value=previous_name, inline=True)

        return embed

    async def _announce_class_promotion(
        self,
        interaction: discord.Interaction,
        actor: Union[discord.Member, discord.User],
        change: Dict[str, Any],
    ) -> None:
        """Send class promotions to the announcement channel."""
        guild = getattr(interaction, "guild", None)
        if guild is None:
            return

        channel_id = 1415732490815016972

        if channel_id:
            channel = guild.get_channel(int(channel_id))
            if channel is not None:
                new_name = change.get("new_role_name") or "their new class"
                bonus = f" +{show_yen(change['bonus'])}" if change.get("bonus") else ""
                
                # Find the minimum hours for this anime class rank
                min_hours = None
                for class_def in self._get_class_role_definitions_for_guild(guild):
                    if class_def.get("name") == new_name:
                        min_hours = class_def.get("min_hours")
                        break
                
                # Format the message with hours requirement
                if min_hours is not None and min_hours > 0:
                    hours_text = f"{min_hours:,.0f}h" if min_hours == int(min_hours) else f"{min_hours:.1f}h"
                    message = f"⚔️ **Class Promotion** · {actor.mention} advanced to **{new_name}** ({hours_text})!{bonus}"
                else:
                    message = f"⚔️ **Class Promotion** · {actor.mention} advanced to **{new_name}**!{bonus}"
                    
                try:
                    await channel.send(message)
                except Exception as exc:
                    logger.warning(
                        "Failed to announce anime class promotion in guild %s: %s",
                        getattr(guild, "id", "unknown"),
                        exc,
                    )
                return

        await super()._announce_class_promotion(interaction, actor, change)

    @app_commands.command(name="manage_class_roles", description="[ADMIN] Force refresh of anime class and ranking roles")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def class_roles_sync(self, interaction: discord.Interaction):
        """Manually trigger anime class role synchronization."""
        try:
            await interaction.response.defer(ephemeral=True)

            if not interaction.guild:
                await interaction.followup.send("This command can only be used in a server.", ephemeral=True)
                return

            stats = await self.sync_reward_roles_for_guild(interaction.guild, source="manual")
            await interaction.followup.send(
                "Anime class roles have been synchronized. "
                f"Assigned: {stats.get('class_assigned', 0)} anime class roles, "
                f"Removed: {stats.get('class_removed', 0)}. "
                f"Ranking roles → assigned: {stats.get('rank_assigned', 0)}, removed: {stats.get('rank_removed', 0)}.",
                ephemeral=True
            )

        except discord.Forbidden:
            await interaction.followup.send("I don't have permission to modify roles.", ephemeral=True)
        except Exception as exc:
            logger.error(f"Error while running class_roles_sync: {exc}")
            await interaction.followup.send("An error occurred while syncing roles.", ephemeral=True)

    @app_commands.command(name="log_server_leaderboard", description="View server rankings by total immersion time")
    @app_commands.describe(
        timeframe="Time period for the leaderboard",
        media_type="Filter by specific media type (optional)",
        activity_type="Filter by activity type (optional)",
        page="Page number to view (default: 1)"
    )
    @app_commands.choices(timeframe=[
        app_commands.Choice(name="Today", value="today"),
        app_commands.Choice(name="This Week", value="week"),
        app_commands.Choice(name="This Month", value="month"),
        app_commands.Choice(name="This Year", value="year"),
        app_commands.Choice(name="All Time", value="all")
    ], media_type=[
        app_commands.Choice(name="Book", value="book"),
        app_commands.Choice(name="Manga", value="manga"),
        app_commands.Choice(name="Anime", value="anime"),
        app_commands.Choice(name="Visual Novel", value="visual_novel"),
        app_commands.Choice(name="Video", value="video")
    ], activity_type=[
        app_commands.Choice(name="Reading", value="reading"),
        app_commands.Choice(name="Listening", value="listening")
    ])
    async def log_server_leaderboard(
        self,
        interaction: discord.Interaction,
        timeframe: str = "all",
        media_type: str = None,
        activity_type: str = None,
        page: int = 1,
    ):
        """Show server rankings based on total immersion time"""
        try:
            await interaction.response.defer()
            
            # Calculate time range
            now = datetime.now(timezone.utc)
            start_date = None
            
            if timeframe == "today":
                start_date = now.replace(hour=0, minute=0, second=0, microsecond=0)
            elif timeframe == "week":
                days_since_monday = now.weekday()
                start_date = (now - timedelta(days=days_since_monday)).replace(hour=0, minute=0, second=0, microsecond=0)
            elif timeframe == "month":
                start_date = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            elif timeframe == "year":
                start_date = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)

            # Get server totals from database
            try:
                import aiosqlite
                
                # Build filters
                filters = ["deleted_at IS NULL"]
                params = []
                
                if start_date:
                    filters.append("date >= ?")
                    params.append(start_date.isoformat())
                    filters.append("date <= ?")
                    params.append(now.isoformat())
                    
                if media_type:
                    filters.append("media_type = ?")
                    params.append(media_type)

                if activity_type:
                    filters.append("primary_type = ?")
                    params.append(activity_type)
                
                # Exclude blacklisted users
                filters.append("user_id NOT IN (SELECT user_id FROM user_blacklist)")
                
                # Build WHERE clause
                where_clause = " AND ".join(filters)

                async with aiosqlite.connect(self.db.db_path) as db:
                    db.row_factory = aiosqlite.Row

                    query = f"""
                        SELECT 
                            guild_id,
                            COUNT(DISTINCT user_id) AS unique_users,
                            SUM(duration) AS total_duration,
                            COUNT(*) AS activity_count
                        FROM immersion_activities 
                        WHERE {where_clause} AND guild_id IS NOT NULL
                        GROUP BY guild_id 
                        HAVING total_duration > 0
                        ORDER BY total_duration DESC
                    """

                    async with db.execute(query, params) as cursor:
                        rows = await cursor.fetchall()

                # Convert to list of dicts
                server_data = [
                    {
                        "guild_id": row["guild_id"],
                        "unique_users": row["unique_users"],
                        "total_duration": row["total_duration"],
                        "activity_count": row["activity_count"]
                    }
                    for row in rows
                ]

            except Exception as e:
                logger.error(f"Error fetching server leaderboard data: {e}")
                await interaction.followup.send("An error occurred while fetching server data.", ephemeral=True)
                return

            if not server_data:
                await interaction.followup.send("No server data found for the selected timeframe.", ephemeral=True)
                return

            # Pagination
            page_size = 10
            total_servers = len(server_data)
            page_count = (total_servers + page_size - 1) // page_size
            page = max(1, min(page, page_count))
            
            start_idx = (page - 1) * page_size
            end_idx = start_idx + page_size
            page_data = server_data[start_idx:end_idx]

            # Build filter text for embed
            filter_parts = []
            if media_type:
                media_labels = {
                    "book": "Book",
                    "manga": "Manga",
                    "anime": "Anime",
                    "visual_novel": "Visual Novel",
                    "video": "Video"
                }
                filter_parts.append(media_labels.get(media_type, media_type.title()))
            if activity_type:
                filter_parts.append(activity_type.title())
            
            filter_text = ""
            if filter_parts:
                filter_text = f" ({', '.join(filter_parts)})"

            # Create embed with dynamic color based on position
            from cogs.immersion import _format_duration_value
            
            # Dynamic color for current user's server
            embed_color = discord.Color.gold()
            if interaction.guild_id:
                current_guild_id = str(interaction.guild_id)
                for idx, server in enumerate(page_data, start=start_idx + 1):
                    if server["guild_id"] == current_guild_id:
                        if idx == 1:
                            embed_color = discord.Color.from_rgb(255, 215, 0)  # Gold
                        elif idx == 2:
                            embed_color = discord.Color.from_rgb(192, 192, 192)  # Silver
                        elif idx == 3:
                            embed_color = discord.Color.from_rgb(205, 127, 50)  # Bronze
                        else:
                            embed_color = discord.Color.blurple()
                        break
            
            embed = discord.Embed(
                title=f"🏆 Server Leaderboard - {timeframe.title()}{filter_text}",
                color=embed_color,
                timestamp=now
            )
            
            # Add server entries with improved formatting
            leaderboard_lines = []
            for idx, server in enumerate(page_data, start=start_idx + 1):
                guild_id = server["guild_id"]
                duration = server["total_duration"]
                users = server["unique_users"]
                logs = server["activity_count"]
                
                # Try to get guild name and icon from multiple sources
                guild_name = None
                guild_icon_url = None
                
                try:
                    guild_id_int = int(guild_id)
                    
                    # First try: Get from current bot instance
                    guild_obj = self.bot.get_guild(guild_id_int)
                    if guild_obj:
                        guild_name = guild_obj.name
                        guild_icon_url = guild_obj.icon.url if guild_obj.icon else None
                        # Sync to database for other bot instances
                        await self.db.sync_guild_info(guild_id, guild_name, guild_icon_url)
                    else:
                        # Second try: Get from database cache (synced by other bot instances)
                        cached_info = await self.db.get_guild_info(guild_id)
                        if cached_info:
                            guild_name = cached_info.get("guild_name")
                            guild_icon_url = cached_info.get("guild_icon_url")
                except (ValueError, TypeError):
                    pass
                
                # Fallback: Show shortened ID
                if not guild_name:
                    try:
                        guild_id_short = str(guild_id)[-4:]  # Last 4 digits
                        guild_name = f"Server ***{guild_id_short}"
                    except:
                        guild_name = f"Server {guild_id}"
                
                # Medal emojis for top 3
                rank_emoji = ""
                if idx == 1:
                    rank_emoji = "🥇 "
                elif idx == 2:
                    rank_emoji = "🥈 "
                elif idx == 3:
                    rank_emoji = "🥉 "
                
                # Highlight current server
                is_current_server = interaction.guild_id and str(interaction.guild_id) == guild_id
                server_display = f"**{guild_name}**" if not is_current_server else f"**{guild_name}** ⭐"
                
                duration_display = _format_duration_value(duration)
                avg_per_user = duration / users if users > 0 else 0
                avg_display = _format_duration_value(int(avg_per_user))
                
                leaderboard_lines.append(
                    f"{rank_emoji}**#{idx}**: {server_display}\n"
                    f"└ 📊 {duration_display} • {users} users • {logs:,} logs • {avg_display}/user"
                )
            
            embed.description = "\n\n".join(leaderboard_lines)
            
            # Add server icon as thumbnail when showing top servers
            if page == 1 and page_data:
                try:
                    top_guild_id = page_data[0]["guild_id"]
                    guild_id_int = int(top_guild_id)
                    
                    # Try to get icon from current bot or cache
                    guild_obj = self.bot.get_guild(guild_id_int)
                    if guild_obj and guild_obj.icon:
                        embed.set_thumbnail(url=guild_obj.icon.url)
                    else:
                        cached_info = await self.db.get_guild_info(top_guild_id)
                        if cached_info and cached_info.get("guild_icon_url"):
                            embed.set_thumbnail(url=cached_info["guild_icon_url"])
                except Exception as e:
                    logger.debug(f"Could not set thumbnail: {e}")
            
            # Add footer with pagination info
            embed.set_footer(text=f"Page {page}/{page_count} • {total_servers} servers total • ⭐ = Your server")
            
            await interaction.followup.send(embed=embed)

        except Exception as e:
            logger.error(f"Error in log_server_leaderboard command: {e}", exc_info=True)
            await interaction.followup.send("An error occurred while generating the server leaderboard.", ephemeral=True)

async def setup(bot):
    await bot.add_cog(ImmersionCog(bot))

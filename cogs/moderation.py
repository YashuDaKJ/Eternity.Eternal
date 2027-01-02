"""Eternity moderation cog, plus the shared core that community_admin.py imports.

MongoDB layout
  guild_settings  {_id: "<guild>", features{}, log_channel, notice_target,
                   timeout_role_id, timeout_max_minutes, appeal_info}
  moderation_logs {guild_id, case_id:int, user_id, mod_id, topic, reason, timestamp,
                   duration_min?, timeout_until?, history[]}   shown as ET-(1000+case_id)
  audit_events    {event_id, guild_id, event, actor_id, details{}, timestamp, snapshot?, expires_at?}
  counters, afk, role_reactions, lockdowns"""
import asyncio
import os
import re
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from enum import IntEnum
from typing import Optional
from uuid import uuid4

import discord
from discord import app_commands, ui
from discord.ext import commands
from pymongo import ASCENDING, DESCENDING, ReturnDocument


# ======================================================================
# SHARED CORE (also used by community_admin.py)
# ======================================================================
SETTINGS_TTL = 30
CASE_OFFSET = 1000
NO_PING = discord.AllowedMentions.none()
MESSAGE_LOG_DAYS = int(os.getenv("MESSAGE_LOG_RETENTION_DAYS", "30"))


def log(msg: str):
    print(msg, flush=True)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def aware(dt: datetime) -> datetime:
    """MongoDB returns naive UTC datetimes by default."""
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def trim(text, n: int) -> str:
    text = str(text)
    return text if len(text) <= n else text[: n - 1] + "…"


def norm_topic(topic: str) -> str:
    return " ".join(str(topic).split()).lower()[:50]


def case_label(case_id) -> str:
    return f"ET-{CASE_OFFSET + case_id}" if isinstance(case_id, int) else "ET-?"


def parse_case_id(text: str):
    """'ET-1042', '#ET-1042' or '1042' -> 42. None if invalid."""
    raw = str(text).strip().lstrip("#").upper().removeprefix("ET-")
    if not raw.isdigit() or len(raw) > 12:
        return None
    number = int(raw) - CASE_OFFSET
    return number if number > 0 else None


# ---------------------------------------------------------------- settings
class SettingsStore:
    """One TTL cache shared by both cogs; every write invalidates it."""

    def __init__(self, bot):
        self.bot = bot
        self._cache = {}

    async def get(self, guild_id: int) -> dict:
        hit = self._cache.get(guild_id)
        if hit and time.monotonic() - hit[0] < SETTINGS_TTL:
            return hit[1]
        if self.bot.db is None:
            return {}
        try:
            doc = await self.bot.db["guild_settings"].find_one({"_id": str(guild_id)}) or {}
        except Exception as e:
            log(f"⚠️ guild_settings read failed: {e!r}")
            return hit[1] if hit else {}      # never cache a failed read
        self._cache[guild_id] = (time.monotonic(), doc)
        return doc

    async def update(self, guild_id: int, values: dict):
        try:
            await self.bot.db["guild_settings"].update_one(
                {"_id": str(guild_id)}, {"$set": values}, upsert=True)
        finally:
            self.invalidate(guild_id)

    def invalidate(self, guild_id: int):
        self._cache.pop(guild_id, None)

    async def enabled(self, guild_id: int, feature: str) -> bool:
        return bool((await self.get(guild_id)).get("features", {}).get(feature, False))

    async def log_channel(self, guild: discord.Guild):
        cid = (await self.get(guild.id)).get("log_channel")
        channel = guild.get_channel(cid) if cid else None
        return channel if isinstance(channel, discord.abc.Messageable) else None


def store_for(bot) -> SettingsStore:
    if getattr(bot, "eternity_store", None) is None:
        bot.eternity_store = SettingsStore(bot)
    return bot.eternity_store


# ---------------------------------------------------------------- staff tiers
class Tier(IntEnum):
    PLAYER = 0
    TIMEOUT_STAFF = 1
    FULL_MOD = 2
    ADMIN = 3
    OWNER = 4


TIER_NAMES = {Tier.PLAYER: "player", Tier.TIMEOUT_STAFF: "timeout_staff",
              Tier.FULL_MOD: "full_mod", Tier.ADMIN: "admin", Tier.OWNER: "owner"}


async def get_tier(bot, member) -> Tier:
    guild = getattr(member, "guild", None)
    if guild is None:
        return Tier.PLAYER
    if member.id == guild.owner_id:
        return Tier.OWNER
    if member.id in getattr(bot, "ADMIN_IDS", []) or member.guild_permissions.administrator:
        return Tier.ADMIN
    role_ids = {r.id for r in member.roles}
    if getattr(bot, "MODERATOR_ROLE_ID", None) in role_ids:
        return Tier.FULL_MOD
    if (await store_for(bot).get(guild.id)).get("timeout_role_id") in role_ids:
        return Tier.TIMEOUT_STAFF
    return Tier.PLAYER


async def require(bot, interaction: discord.Interaction, minimum: Tier):
    """Return the caller's tier, or reply with a refusal and return None."""
    tier = await get_tier(bot, interaction.user) if interaction.guild else Tier.PLAYER
    if interaction.guild and tier >= minimum:
        return tier
    await interaction.response.send_message(
        f"❌ This needs the **{TIER_NAMES[minimum]}** tier or higher.", ephemeral=True)
    return None


async def can_moderate_target(bot, actor: discord.Member, target: discord.Member, bot_must_act=True):
    """Return an error string, or None if `actor` may act on `target`."""
    guild = actor.guild
    if target.id == actor.id:
        return "You can't target yourself."
    if target.id == bot.user.id:
        return "I can't act on myself."
    if target.id == guild.owner_id:
        return "Nobody can act on the server owner."
    if actor.id != guild.owner_id:
        actor_tier, target_tier = await get_tier(bot, actor), await get_tier(bot, target)
        if target_tier >= actor_tier:
            return "That member's staff tier is equal to or above yours."
        if target.top_role >= actor.top_role:
            return "That member's top role is equal to or above yours."
    if bot_must_act and target.top_role >= guild.me.top_role:
        return "My role must be above that member's top role."
    return None


# ---------------------------------------------------------------- data
async def audit(bot, guild_id: int, event: str, details: dict, actor_id=None,
                snapshot=None, expire_days=None):
    if bot.db is None:
        return None
    record = {"event_id": uuid4().hex, "guild_id": guild_id, "event": event,
              "actor_id": actor_id, "details": details, "timestamp": utcnow()}
    if snapshot is not None:
        record["snapshot"] = snapshot
    if expire_days:
        record["expires_at"] = record["timestamp"] + timedelta(days=expire_days)
    try:
        await bot.db["audit_events"].insert_one(record)
    except Exception as e:
        log(f"⚠️ Audit write failed: {e!r}")
        return None
    return record["event_id"]


async def save_case(bot, guild_id: int, topic: str, mod_id: int, reason: str, user_id=None, **extra):
    """Insert a moderation case and return its integer id (None on failure)."""
    if bot.db is None:
        return None
    try:
        counter = await bot.db["counters"].find_one_and_update(
            {"_id": f"cases:{guild_id}"}, {"$inc": {"seq": 1}},
            upsert=True, return_document=ReturnDocument.AFTER)
        case_id = counter["seq"]
        await bot.db["moderation_logs"].insert_one({
            "case_id": case_id, "guild_id": guild_id, "user_id": user_id, "mod_id": mod_id,
            "topic": norm_topic(topic), "reason": reason, "timestamp": utcnow(), **extra})
        return case_id
    except Exception as e:
        log(f"⚠️ Case save failed: {e!r}")
        return None


async def ensure_indexes(db):
    """Safe to call from both cogs; a failing index never stops startup."""
    if db is None:
        return
    has = lambda field: {field: {"$exists": True}}
    specs = [
        ("moderation_logs", [("guild_id", ASCENDING), ("case_id", ASCENDING)],
         {"unique": True, "partialFilterExpression": {**has("guild_id"), **has("case_id")}}),
        ("moderation_logs", [("guild_id", ASCENDING), ("user_id", ASCENDING),
                             ("topic", ASCENDING), ("case_id", DESCENDING)], {}),
        ("moderation_logs", [("guild_id", ASCENDING), ("topic", ASCENDING), ("case_id", DESCENDING)], {}),
        ("moderation_logs", [("guild_id", ASCENDING), ("mod_id", ASCENDING),
                             ("topic", ASCENDING), ("timestamp", DESCENDING)], {}),
        ("audit_events", [("event_id", ASCENDING)],
         {"unique": True, "partialFilterExpression": has("event_id")}),
        ("audit_events", [("guild_id", ASCENDING), ("timestamp", DESCENDING)], {}),
        ("audit_events", [("guild_id", ASCENDING), ("actor_id", ASCENDING), ("timestamp", DESCENDING)], {}),
        ("audit_events", [("expires_at", ASCENDING)], {"expireAfterSeconds": 0}),
        ("role_reactions", [("guild_id", ASCENDING), ("message_id", ASCENDING), ("emoji", ASCENDING)],
         {"unique": True}),
        ("lockdowns", [("guild_id", ASCENDING), ("channel_id", ASCENDING)], {"unique": True}),
    ]
    for collection, keys, options in specs:
        try:
            await db[collection].create_index(keys, **options)
        except Exception as e:
            log(f"⚠️ Index on {collection} {keys} skipped: {e!r}")


# ======================================================================
# MODERATION COG
# ======================================================================
MAX_TIMEOUT_MIN = 40320                                           # Discord's 28 day limit
DEFAULT_HELPER_CAP = 60
BURST_LIMIT = int(os.getenv("HELPER_BURST_LIMIT", "5"))           # timeouts...
BURST_WINDOW = int(os.getenv("HELPER_BURST_WINDOW", "600"))       # ...per this many seconds
BURST_PAUSE = int(os.getenv("HELPER_BURST_PAUSE", "1800"))
HELPER_EDIT_HOURS = 24
MAX_COPY_FILES = 10                                               # Discord's per-message limit
RESERVED_TOPICS = {"timeout", "unmute", "warn", "kick", "ban", "unban", "report", "clear", "lockdown", "unlock"}


MESSAGE_LINK = re.compile(
    r"<?https?://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/channels/\d+/(\d+)/(\d+)/?>?")


def parse_message_ref(value: str):
    """Message link, 'channelID-messageID' or bare ID -> (channel_id or None, message_id), else None."""
    value = value.strip()
    match = MESSAGE_LINK.fullmatch(value) or re.fullmatch(r"(\d{17,20})-(\d{17,20})", value)
    if match:
        return int(match.group(1)), int(match.group(2))
    return (None, int(value)) if re.fullmatch(r"\d{17,20}", value) else None


def _fmt_record(rec: dict) -> str:
    target = f"<@{rec['user_id']}>" if rec.get("user_id") else "N/A"
    mod = f"<@{rec['mod_id']}>" if rec.get("mod_id") else "System"
    return f"**Target:** {target}\n**Logged By:** {mod}\n**Details:** {trim(rec.get('reason') or 'No notes.', 300)}"


def _records_embed(title: str, records: list, description: str = None, show_staff: bool = True):
    embed = discord.Embed(title=trim(title, 256), description=description, color=discord.Color.blue())
    for rec in records[:10]:
        when = f"<t:{int(aware(rec['timestamp']).timestamp())}:R>" if rec.get("timestamp") else ""
        value = _fmt_record(rec) if show_staff else trim(rec.get("reason") or "No notes.", 300)
        embed.add_field(name=f"{case_label(rec.get('case_id'))} · {rec.get('topic', '?')}",
                        value=trim(f"{value}\n{when}", 550), inline=False)
    return embed


def _action_embed(title, color, target, case_id, reason, **extra):
    embed = discord.Embed(title=title, color=color)
    embed.add_field(name="Target", value=target, inline=True)
    embed.add_field(name="Case", value=case_label(case_id) if case_id else "not saved", inline=True)
    for name, value in extra.items():
        embed.add_field(name=name.replace("_", " ").title(), value=str(value), inline=True)
    embed.add_field(name="Reason", value=trim(reason, 1000), inline=False)
    return embed


class TopicSelectView(ui.View):
    def __init__(self, cog, topics: list, guild_id: int, user_id: int):
        super().__init__(timeout=60)
        self.cog, self.guild_id, self.user_id = cog, guild_id, user_id
        menu = ui.Select(placeholder="🔍 Select a category...", options=[
            discord.SelectOption(label=trim(t.title(), 100), value=t[:100], emoji="📂") for t in topics[:25]])
        menu.callback = self.picked
        self.menu = menu
        self.add_item(menu)

    async def picked(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            return await interaction.response.send_message("❌ This menu isn't yours.", ephemeral=True)
        if await require(self.cog.bot, interaction, Tier.FULL_MOD) is None:
            return
        topic = norm_topic(self.menu.values[0])
        records = await self.cog.cases.find({"guild_id": self.guild_id, "topic": topic}) \
            .sort("case_id", -1).to_list(length=10)
        if not records:
            return await interaction.response.send_message("ℹ️ No entries.", ephemeral=True)
        await interaction.response.send_message(
            embed=_records_embed(f"📁 {topic.title()}", records), ephemeral=True)


class Moderation(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.store = store_for(bot)
        self.afk: dict = {}
        self.helper_hits = defaultdict(deque)
        self.helper_paused: dict = {}
        self._migration = None

    @property
    def cases(self):
        return self.bot.db["moderation_logs"]

    async def cog_load(self):
        if self.bot.db is None:
            return
        await ensure_indexes(self.bot.db)
        self._migration = asyncio.create_task(self._backfill_guild_ids())
        try:
            for d in await self.bot.db["afk"].find({}).to_list(length=5000):
                self.afk[(d["guild_id"], d["user_id"])] = {"reason": d.get("reason", ""), "since": d.get("since", 0)}
        except Exception as e:
            log(f"⚠️ Could not load AFK list: {e!r}")

    async def cog_unload(self):
        if self._migration:
            self._migration.cancel()

    async def _backfill_guild_ids(self):
        """One-off: give pre-guild_id records an owner so every query can be guild-scoped."""
        await self.bot.wait_until_ready()
        gid = int(os.getenv("LEGACY_GUILD_ID", "0") or 0)
        if not gid and len(self.bot.guilds) == 1:
            gid = self.bot.guilds[0].id
        try:
            if gid:
                await self.cases.update_many({"guild_id": {"$exists": False}}, {"$set": {"guild_id": gid}})
            elif await self.cases.find_one({"guild_id": {"$exists": False}}):
                log("⚠️ Old records have no guild_id. Set LEGACY_GUILD_ID to restore access to them.")
        except Exception as e:
            log(f"⚠️ Legacy backfill failed: {e!r}")

    async def cog_app_command_error(self, interaction, error):
        if isinstance(error, app_commands.CommandOnCooldown):
            msg = f"⏳ Try again in {error.retry_after:.0f}s."
        else:
            log(f"⚠️ Command error: {error!r}")
            msg = "❌ Something went wrong running that command."
        send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        try:
            await send(msg, ephemeral=True)
        except discord.HTTPException:
            pass

    # ---------- helpers ----------
    async def _db_ready(self, interaction) -> bool:
        if self.bot.db is not None:
            return True
        await interaction.response.send_message("❌ Database unavailable.", ephemeral=True)
        return False

    async def _refuse(self, interaction, message: str):
        await interaction.response.send_message(f"❌ {message}", ephemeral=True)

    async def _fail(self, interaction, e: Exception):
        msg = ("I lack permission (check my role position and permissions)."
               if isinstance(e, discord.Forbidden) else f"Action failed: {trim(e, 200)}")
        await interaction.followup.send(f"❌ {msg}", ephemeral=True)

    async def _post(self, guild, embed, content=None, roles=()):
        channel = await self.store.log_channel(guild)
        if channel is None:
            return False
        try:
            await channel.send(content=content, embed=embed, allowed_mentions=discord.AllowedMentions(
                everyone=False, users=False, roles=list(roles)))
            return True
        except discord.HTTPException:
            return False

    async def _record(self, interaction, action, reason, target_id=None, color=None, **extra):
        guild, mod = interaction.guild, interaction.user
        case_id = await save_case(self.bot, guild.id, action, mod.id, reason, target_id, **extra)
        await audit(self.bot, guild.id, f"mod_{action}",
                    {"target_id": target_id, "case": case_label(case_id), "reason": trim(reason, 500)}, mod.id)
        embed = discord.Embed(title=f"📋 {case_label(case_id)} · {action.title()}",
                              color=color or discord.Color.orange(), timestamp=utcnow())
        embed.add_field(name="Target", value=f"<@{target_id}> (`{target_id}`)" if target_id else "N/A")
        embed.add_field(name="Moderator", value=mod.mention)
        embed.add_field(name="Reason", value=trim(reason, 1000), inline=False)
        await self._post(guild, embed)
        return case_id

    async def _guarded(self, interaction, target, minimum=Tier.FULL_MOD, bot_must_act=True):
        """Tier + hierarchy check. Returns the actor's tier, or None after replying."""
        tier = await require(self.bot, interaction, minimum)
        if tier is None:
            return None
        error = await can_moderate_target(self.bot, interaction.user, target, bot_must_act)
        if error:
            await self._refuse(interaction, error)
            return None
        return tier

    async def _burst_blocked(self, interaction) -> Optional[str]:
        """Rate guard for timeout staff. Reserves a slot synchronously, so parallel calls can't slip by."""
        key = (interaction.guild.id, interaction.user.id)
        now = time.monotonic()
        if self.helper_paused.get(key, 0) > now:
            return f"Your timeout access is paused for {int((self.helper_paused[key] - now) // 60) + 1} more min."
        hits = self.helper_hits[key]
        while hits and now - hits[0] > BURST_WINDOW:
            hits.popleft()
        if len(hits) < BURST_LIMIT:
            hits.append(now)
            return None
        self.helper_paused[key] = now + BURST_PAUSE
        mod_role = getattr(self.bot, "MODERATOR_ROLE_ID", None)
        embed = discord.Embed(
            title="🚨 Timeout burst blocked", color=discord.Color.dark_red(),
            description=f"{interaction.user.mention} tried more than {BURST_LIMIT} timeouts in "
                        f"{BURST_WINDOW // 60} min and is paused for {BURST_PAUSE // 60} min.\n"
                        "Check `/staff_timeouts`. Lift the pause with `/staff_resume`.")
        await self._post(interaction.guild, embed, f"<@&{mod_role}>" if mod_role else None,
                         [discord.Object(id=mod_role)] if mod_role else [])
        await audit(self.bot, interaction.guild.id, "timeout_burst_blocked", {}, interaction.user.id)
        return "Burst limit reached. Your timeout access is paused and admins were alerted."

    # ---------- settings ----------
    @app_commands.command(name="setlogchannel", description="Set the moderation log and report channel (Admin)")
    @app_commands.guild_only()
    async def setlogchannel(self, interaction: discord.Interaction, channel: discord.TextChannel):
        if await require(self.bot, interaction, Tier.ADMIN) is None or not await self._db_ready(interaction):
            return
        perms = channel.permissions_for(interaction.guild.me)
        if not (perms.view_channel and perms.send_messages and perms.embed_links and perms.attach_files):
            return await self._refuse(interaction, "I need View, Send Messages, Embed Links and Attach Files there.")
        await self.store.update(interaction.guild.id, {"log_channel": channel.id})
        await interaction.response.send_message(
            f"✅ Log channel set to {channel.mention}. Keep it staff-only: it contains deleted messages.",
            ephemeral=True)

    @app_commands.command(name="set_timeout_role", description="Set the low-tier timeout staff role (Admin)")
    @app_commands.guild_only()
    @app_commands.describe(role="Leave empty to disable", max_minutes="Longest timeout this role may give")
    async def set_timeout_role(self, interaction: discord.Interaction, role: discord.Role = None,
                               max_minutes: app_commands.Range[int, 1, MAX_TIMEOUT_MIN] = DEFAULT_HELPER_CAP):
        if await require(self.bot, interaction, Tier.ADMIN) is None or not await self._db_ready(interaction):
            return
        if role and (role.is_default() or role.managed
                     or role.id == getattr(self.bot, "MODERATOR_ROLE_ID", None)):
            return await self._refuse(interaction, "Pick a normal role, not @everyone, a bot role or the mod role.")
        if role and await self.bot.db["role_reactions"].find_one({"guild_id": interaction.guild.id, "role_id": role.id}):
            return await self._refuse(interaction, "That role is self-assignable through reactions.")
        await self.store.update(interaction.guild.id, {"timeout_role_id": role.id if role else None,
                                                       "timeout_max_minutes": max_minutes})
        await audit(self.bot, interaction.guild.id, "timeout_role_set",
                    {"role_id": role.id if role else None, "max_minutes": max_minutes}, interaction.user.id)
        text = f"✅ {role.mention} can now time out for up to {max_minutes} min." if role else "✅ Timeout role disabled."
        await interaction.response.send_message(text, ephemeral=True, allowed_mentions=NO_PING)

    @app_commands.command(name="set_appeal_info", description="Set the text shown by /appeal_info (Admin)")
    @app_commands.guild_only()
    async def set_appeal_info(self, interaction: discord.Interaction, text: app_commands.Range[str, 1, 1000]):
        if await require(self.bot, interaction, Tier.ADMIN) is None or not await self._db_ready(interaction):
            return
        await self.store.update(interaction.guild.id, {"appeal_info": text})
        await interaction.response.send_message("✅ Appeal information saved.", ephemeral=True)

    # ---------- enforcement ----------
    @app_commands.command(name="timeout", description="Time out a member")
    @app_commands.guild_only()
    @app_commands.describe(target="Member", minutes="Duration in minutes", reason="Required reason")
    async def timeout(self, interaction: discord.Interaction, target: discord.Member,
                      minutes: app_commands.Range[int, 1, MAX_TIMEOUT_MIN],
                      reason: app_commands.Range[str, 3, 500]):
        tier = await self._guarded(interaction, target, Tier.TIMEOUT_STAFF)
        if tier is None:
            return
        if target.guild_permissions.administrator:
            return await self._refuse(interaction, "Discord doesn't allow timing out administrators.")
        if tier == Tier.TIMEOUT_STAFF:
            if not await self._db_ready(interaction):
                return
            cap = (await self.store.get(interaction.guild.id)).get("timeout_max_minutes", DEFAULT_HELPER_CAP)
            if minutes > cap:
                return await self._refuse(interaction, f"Your maximum is {cap} minutes.")
            if target.is_timed_out():        # otherwise a short timeout would overwrite a mod's long one
                return await self._refuse(interaction, "They're already timed out. Ask a full moderator.")
        await interaction.response.defer()
        if tier == Tier.TIMEOUT_STAFF:
            blocked = await self._burst_blocked(interaction)
            if blocked:
                return await interaction.followup.send(f"❌ {blocked}", ephemeral=True)
        until = utcnow() + timedelta(minutes=minutes)
        try:
            await target.timeout(until, reason=trim(f"{interaction.user}: {reason}", 500))
        except discord.HTTPException as e:
            return await self._fail(interaction, e)
        case_id = await self._record(interaction, "timeout", reason, target.id, discord.Color.gold(),
                                     duration_min=minutes, timeout_until=until)
        await interaction.followup.send(embed=_action_embed(
            "🔇 Member Timed Out", discord.Color.gold(), target.mention, case_id, reason,
            duration=f"{minutes} min"))

    @app_commands.command(name="unmute", description="Remove a member's timeout")
    @app_commands.guild_only()
    async def unmute(self, interaction: discord.Interaction, target: discord.Member,
                     reason: app_commands.Range[str, 3, 500] = None):
        tier = await self._guarded(interaction, target, Tier.TIMEOUT_STAFF)
        if tier is None:
            return
        if not target.is_timed_out():
            return await self._refuse(interaction, "That member isn't timed out.")
        if tier == Tier.TIMEOUT_STAFF:
            if not reason:
                return await self._refuse(interaction, "A reason is required.")
            if not await self._db_ready(interaction):
                return
            last = await self.cases.find_one(
                {"guild_id": interaction.guild.id, "user_id": target.id, "topic": "timeout"},
                sort=[("case_id", -1)])
            until = (last or {}).get("timeout_until")
            # Must be their own case AND the timeout currently active (not one set by someone else since).
            current = target.timed_out_until        # can change while we wait on the database
            if not current:
                return await self._refuse(interaction, "That member isn't timed out anymore.")
            if (not last or last.get("mod_id") != interaction.user.id or not until
                    or abs((aware(until) - aware(current)).total_seconds()) > 60):
                return await self._refuse(interaction, "You can only lift a timeout that you issued.")
        reason = reason or "Timeout lifted."
        await interaction.response.defer()
        try:
            await target.timeout(None, reason=trim(f"{interaction.user}: {reason}", 500))
        except discord.HTTPException as e:
            return await self._fail(interaction, e)
        case_id = await self._record(interaction, "unmute", reason, target.id, discord.Color.green())
        await interaction.followup.send(embed=_action_embed(
            "🔊 Timeout Lifted", discord.Color.green(), target.mention, case_id, reason))

    @app_commands.command(name="warn", description="Issue a formal warning")
    @app_commands.guild_only()
    async def warn(self, interaction: discord.Interaction, target: discord.Member,
                   reason: app_commands.Range[str, 1, 500]):
        if await self._guarded(interaction, target, bot_must_act=False) is None:
            return
        await interaction.response.defer()
        case_id = await self._record(interaction, "warn", reason, target.id, discord.Color.red())
        total = "?"
        if self.bot.db is not None:
            total = await self.cases.count_documents(
                {"guild_id": interaction.guild.id, "user_id": target.id, "topic": "warn"})
        await interaction.followup.send(embed=_action_embed(
            "⚠️ Warning Issued", discord.Color.red(), target.mention, case_id, reason, total_warnings=total))

    async def _remove_member(self, interaction, target, reason, action):
        if await self._guarded(interaction, target) is None:
            return
        await interaction.response.defer()
        dm = None
        try:
            dm = await target.send(f"You received a **{action}** in **{interaction.guild.name}**.\nReason: {reason}")
        except discord.HTTPException:
            pass
        try:
            await getattr(target, action)(reason=trim(f"{interaction.user}: {reason}", 500))
        except discord.HTTPException as e:
            if dm:                                  # don't leave a false notice behind
                try:
                    await dm.delete()
                except discord.HTTPException:
                    pass
            return await self._fail(interaction, e)
        color = discord.Color.red() if action == "ban" else discord.Color.orange()
        case_id = await self._record(interaction, action, reason, target.id, color)
        title = "🔨 Member Banned" if action == "ban" else "👢 Member Kicked"
        await interaction.followup.send(embed=_action_embed(
            title, color, f"{target} (`{target.id}`)", case_id, reason))

    @app_commands.command(name="kick", description="Kick a member")
    @app_commands.guild_only()
    async def kick(self, interaction: discord.Interaction, target: discord.Member,
                   reason: app_commands.Range[str, 1, 500] = "No reason given."):
        await self._remove_member(interaction, target, reason, "kick")

    @app_commands.command(name="ban", description="Ban a member")
    @app_commands.guild_only()
    async def ban(self, interaction: discord.Interaction, target: discord.Member,
                  reason: app_commands.Range[str, 1, 500] = "Violation of server rules."):
        await self._remove_member(interaction, target, reason, "ban")

    @app_commands.command(name="unban", description="Unban a user by ID")
    @app_commands.guild_only()
    async def unban(self, interaction: discord.Interaction, user_id: str,
                    reason: app_commands.Range[str, 1, 500] = "Sanction period expired."):
        if await require(self.bot, interaction, Tier.FULL_MOD) is None:
            return
        if not user_id.strip().isdigit():
            return await self._refuse(interaction, "That isn't a valid user ID.")
        uid = int(user_id.strip())
        await interaction.response.defer()
        try:
            await interaction.guild.unban(discord.Object(id=uid), reason=trim(f"{interaction.user}: {reason}", 500))
        except discord.NotFound:
            return await interaction.followup.send("❌ That user isn't banned.", ephemeral=True)
        except discord.HTTPException as e:
            return await self._fail(interaction, e)
        case_id = await self._record(interaction, "unban", reason, uid, discord.Color.green())
        await interaction.followup.send(embed=_action_embed(
            "🔓 User Unbanned", discord.Color.green(), f"`{uid}`", case_id, reason))

    @app_commands.command(name="clear", description="Delete recent messages in this channel")
    @app_commands.guild_only()
    async def clear(self, interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
        if await require(self.bot, interaction, Tier.FULL_MOD) is None:
            return
        await interaction.response.defer(ephemeral=True)
        try:
            deleted = await interaction.channel.purge(limit=amount)
        except (discord.HTTPException, AttributeError) as e:
            return await self._fail(interaction, e)
        await self._record(interaction, "clear", f"Purged {len(deleted)} messages in #{interaction.channel.name}",
                           color=discord.Color.light_grey())
        await interaction.followup.send(f"✅ Purged `{len(deleted)}` messages.", ephemeral=True)

    # ---------- lockdown ----------
    LOCK_PERMS = ("send_messages", "send_messages_in_threads", "create_public_threads", "create_private_threads")

    async def _lock_channel(self, channel, reason) -> bool:
        role = channel.guild.default_role
        overwrite = channel.overwrites_for(role)
        if overwrite.send_messages is False or overwrite.view_channel is False:
            return False                             # already read-only or hidden: leave it alone
        previous = {p: getattr(overwrite, p) for p in self.LOCK_PERMS}
        key = {"guild_id": channel.guild.id, "channel_id": channel.id}
        await self.bot.db["lockdowns"].update_one(key, {"$setOnInsert": {**key, "previous": previous}}, upsert=True)
        overwrite.update(**{p: False for p in self.LOCK_PERMS})
        try:
            await channel.set_permissions(role, overwrite=overwrite, reason=reason)
            return True
        except discord.HTTPException:
            await self.bot.db["lockdowns"].delete_one(key)
            return False

    async def _unlock_channel(self, channel, previous, reason) -> bool:
        role = channel.guild.default_role
        overwrite = channel.overwrites_for(role)
        overwrite.update(**previous)
        try:
            await channel.set_permissions(role, overwrite=None if overwrite.is_empty() else overwrite, reason=reason)
        except discord.HTTPException:
            return False
        await self.bot.db["lockdowns"].delete_one({"guild_id": channel.guild.id, "channel_id": channel.id})
        return True

    @app_commands.command(name="lockdown", description="Stop @everyone from posting (raid control)")
    @app_commands.guild_only()
    @app_commands.describe(server_wide="Lock every public channel", channel="Defaults to this channel")
    async def lockdown(self, interaction: discord.Interaction, reason: app_commands.Range[str, 3, 300],
                       server_wide: bool = False, channel: discord.TextChannel = None):
        if await require(self.bot, interaction, Tier.FULL_MOD) is None or not await self._db_ready(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        targets = ([c for c in guild.channels if isinstance(c, (discord.TextChannel, discord.ForumChannel))]
                   if server_wide else [channel or interaction.channel])
        audit_reason = trim(f"Lockdown by {interaction.user}: {reason}", 500)
        count = 0
        for target in targets:
            if isinstance(target, (discord.TextChannel, discord.ForumChannel)):
                count += await self._lock_channel(target, audit_reason)
        await self._record(interaction, "lockdown", f"{reason} ({count} channel(s))", color=discord.Color.dark_red())
        await interaction.followup.send(f"🔒 Locked {count} channel(s). Use `/unlock` to restore.", ephemeral=True)

    @app_commands.command(name="unlock", description="Restore channels locked by /lockdown")
    @app_commands.guild_only()
    async def unlock(self, interaction: discord.Interaction, server_wide: bool = False,
                     channel: discord.TextChannel = None):
        if await require(self.bot, interaction, Tier.FULL_MOD) is None or not await self._db_ready(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        query = {"guild_id": interaction.guild.id}
        if not server_wide:
            query["channel_id"] = (channel or interaction.channel).id
        count = failed = 0
        for doc in await self.bot.db["lockdowns"].find(query).to_list(length=500):
            target = interaction.guild.get_channel(doc["channel_id"])
            if target is None:
                await self.bot.db["lockdowns"].delete_one({"_id": doc["_id"]})
            elif await self._unlock_channel(target, doc["previous"], f"Unlock by {interaction.user}"):
                count += 1
            else:
                failed += 1
        await self._record(interaction, "unlock", f"{count} channel(s) unlocked", color=discord.Color.green())
        await interaction.followup.send(
            f"🔓 Unlocked {count} channel(s)." + (f" {failed} failed; check my permissions." if failed else ""),
            ephemeral=True)

    # ---------- cases and logs ----------
    @app_commands.command(name="edit_reason", description="Change the reason on a case")
    @app_commands.guild_only()
    @app_commands.describe(case_id="Example: ET-1042", new_reason="Replacement reason")
    async def edit_reason(self, interaction: discord.Interaction, case_id: str,
                          new_reason: app_commands.Range[str, 3, 500]):
        tier = await require(self.bot, interaction, Tier.TIMEOUT_STAFF)
        if tier is None or not await self._db_ready(interaction):
            return
        number = parse_case_id(case_id)
        record = await self.cases.find_one({"guild_id": interaction.guild.id, "case_id": number}) if number else None
        if not record:
            return await self._refuse(interaction, "Case not found.")
        if tier == Tier.TIMEOUT_STAFF and not (
                record.get("topic") == "timeout" and record.get("mod_id") == interaction.user.id
                and utcnow() - aware(record["timestamp"]) <= timedelta(hours=HELPER_EDIT_HOURS)):
            return await self._refuse(interaction,
                                      f"You can only edit your own timeout cases from the last {HELPER_EDIT_HOURS}h.")
        old = record.get("reason", "")
        change = {"old": old, "new": new_reason, "by": interaction.user.id, "at": utcnow()}
        await self.cases.update_one({"_id": record["_id"]},
                                    {"$set": {"reason": new_reason}, "$push": {"history": change}})
        await audit(self.bot, interaction.guild.id, "case_reason_edited",
                    {"case": case_label(number), "old_reason": old, "new_reason": new_reason}, interaction.user.id)
        embed = discord.Embed(title=f"✏️ {case_label(number)} reason edited", color=discord.Color.teal())
        embed.add_field(name="Old", value=trim(old or "None", 1000), inline=False)
        embed.add_field(name="New", value=trim(new_reason, 1000), inline=False)
        embed.add_field(name="Edited by", value=interaction.user.mention)
        await self._post(interaction.guild, embed)
        await interaction.response.send_message(f"✅ Updated {case_label(number)}.", ephemeral=True)

    @app_commands.command(name="add_log", description="Create a general or user-specific log entry")
    @app_commands.guild_only()
    async def add_log(self, interaction: discord.Interaction, topic: app_commands.Range[str, 1, 50],
                      reason: app_commands.Range[str, 1, 1000], target: discord.Member = None):
        if await require(self.bot, interaction, Tier.FULL_MOD) is None or not await self._db_ready(interaction):
            return
        topic = norm_topic(topic)
        if not topic or topic in RESERVED_TOPICS:
            return await self._refuse(interaction, "That category is empty or reserved for real actions.")
        await interaction.response.defer(ephemeral=True)
        case_id = await save_case(self.bot, interaction.guild.id, topic, interaction.user.id, reason,
                                  target.id if target else None)
        await interaction.followup.send(
            f"✅ Saved as {case_label(case_id)}." if case_id else "❌ Could not save.", ephemeral=True)

    @app_commands.command(name="browse_categories", description="Browse log categories")
    @app_commands.guild_only()
    async def browse_categories(self, interaction: discord.Interaction):
        if await require(self.bot, interaction, Tier.FULL_MOD) is None or not await self._db_ready(interaction):
            return
        raw = await self.cases.distinct("topic", {"guild_id": interaction.guild.id})
        topics = sorted({norm_topic(t) for t in raw if t and str(t).strip()})
        if not topics:
            return await interaction.response.send_message("📂 No categories yet.", ephemeral=True)
        view = TopicSelectView(self, topics, interaction.guild.id, interaction.user.id)
        await interaction.response.send_message(
            f"📂 **{len(topics)}** categories (showing up to 25).", view=view, ephemeral=True)

    @app_commands.command(name="search_logs", description="Search log records")
    @app_commands.guild_only()
    async def search_logs(self, interaction: discord.Interaction, topic: str,
                          target: discord.Member = None, is_public: bool = False):
        if await require(self.bot, interaction, Tier.FULL_MOD) is None or not await self._db_ready(interaction):
            return
        query = {"guild_id": interaction.guild.id, "topic": norm_topic(topic)}
        if target:
            query["user_id"] = target.id
        records = await self.cases.find(query).sort("case_id", -1).to_list(length=10)
        if not records:
            return await self._refuse(interaction, "No matching records.")
        await interaction.response.send_message(
            embed=_records_embed(f"📋 Results: {query['topic']}", records), ephemeral=not is_public)

    @app_commands.command(name="warnings", description="View a member's warnings")
    @app_commands.guild_only()
    async def warnings(self, interaction: discord.Interaction, target: discord.Member):
        if await require(self.bot, interaction, Tier.FULL_MOD) is None or not await self._db_ready(interaction):
            return
        query = {"guild_id": interaction.guild.id, "user_id": target.id, "topic": "warn"}
        total = await self.cases.count_documents(query)
        records = await self.cases.find(query).sort("case_id", -1).to_list(length=10)
        await interaction.response.send_message(embed=_records_embed(
            f"⚠️ Warnings: {target.display_name}", records, f"Total: **{total}**"), ephemeral=True)

    # ---------- timeout staff oversight ----------
    @app_commands.command(name="timeout_info", description="Your timeout limits")
    @app_commands.guild_only()
    async def timeout_info(self, interaction: discord.Interaction):
        tier = await require(self.bot, interaction, Tier.TIMEOUT_STAFF)
        if tier is None:
            return
        settings = await self.store.get(interaction.guild.id)
        if tier == Tier.TIMEOUT_STAFF:
            text = (f"Max duration: **{settings.get('timeout_max_minutes', DEFAULT_HELPER_CAP)} min**\n"
                    f"Burst limit: **{BURST_LIMIT}** per {BURST_WINDOW // 60} min\n"
                    "Reasons are required. You can only lift your own timeouts.")
        else:
            text = f"Max duration: **{MAX_TIMEOUT_MIN} min** (Discord limit). No burst limit."
        await interaction.response.send_message(f"Tier: `{TIER_NAMES[tier]}`\n{text}", ephemeral=True)

    @app_commands.command(name="staff_timeouts", description="Review recent timeouts issued by staff (Admin)")
    @app_commands.guild_only()
    async def staff_timeouts(self, interaction: discord.Interaction, staff: discord.Member = None,
                             hours: app_commands.Range[int, 1, 720] = 24):
        if await require(self.bot, interaction, Tier.ADMIN) is None or not await self._db_ready(interaction):
            return
        query = {"guild_id": interaction.guild.id, "topic": "timeout",
                 "timestamp": {"$gte": utcnow() - timedelta(hours=hours)}}
        if staff:
            query["mod_id"] = staff.id
        total = await self.cases.count_documents(query)
        records = await self.cases.find(query).sort("case_id", -1).to_list(length=10)
        await interaction.response.send_message(embed=_records_embed(
            f"Timeouts, last {hours}h", records, f"Total: **{total}**"), ephemeral=True)

    @app_commands.command(name="staff_resume", description="Lift a timeout-staff burst pause (Admin)")
    @app_commands.guild_only()
    async def staff_resume(self, interaction: discord.Interaction, staff: discord.Member):
        if await require(self.bot, interaction, Tier.ADMIN) is None:
            return
        key = (interaction.guild.id, staff.id)
        self.helper_paused.pop(key, None)
        self.helper_hits.pop(key, None)
        await audit(self.bot, interaction.guild.id, "timeout_pause_lifted",
                    {"target_id": staff.id}, interaction.user.id)
        await interaction.response.send_message("✅ Pause cleared.", ephemeral=True)

    # ---------- covert copy ----------
    async def _find_message(self, interaction, ref, default_channel):
        """Resolve (channel_id, message_id) in this server. Returns (message, error)."""
        channel_id, message_id = ref
        channel = default_channel
        try:
            if channel_id:
                channel = (interaction.guild.get_channel_or_thread(channel_id)
                           or await interaction.guild.fetch_channel(channel_id))
            if not channel.permissions_for(interaction.user).view_channel:
                return None, "You can't view that channel."
            return await channel.fetch_message(message_id), None
        except discord.NotFound:
            return None, ("Message not found. A bare ID only works in this channel (or `target_channel`). "
                          "For anywhere else, use the message link.")
        except discord.Forbidden:
            return None, "I need View Channel and Read Message History there."
        except (discord.HTTPException, discord.InvalidData, AttributeError):
            return None, "I couldn't open that message. Check that the link is from this server."

    def _remember_copy(self, destination, sent, replied, reason):
        """Store the sent message as the bot's own. The reason never reaches Discord or the database."""
        memory = getattr(self.bot, "memory", None)
        if memory is None:
            return
        key = str(destination.id)
        if replied and replied.id not in memory.index:
            memory.add(key, replied.id, replied.author.display_name,
                       self.bot.message_text(replied), in_window=False)
        memory.add_copy(key, sent.id, self.bot.user.display_name, self.bot.message_text(sent),
                        replied.id if replied else None, reason)

    @app_commands.command(name="copy", description="Send, reply or clone a message as the bot (Admin)")
    @app_commands.guild_only()
    @app_commands.describe(message_input="Text to send, or a message link/ID to clone",
                           reply_to="Message link or ID to reply to with your text",
                           target_channel="Where to send or clone (ignored for replies)",
                           reason="Private note for the bot's memory. Never posted.")
    async def copy(self, interaction: discord.Interaction, message_input: str,
                   reply_to: str = None, target_channel: discord.TextChannel = None,
                   reason: app_commands.Range[str, 1, 500] = None):
        if await require(self.bot, interaction, Tier.ADMIN) is None:
            return
        await interaction.response.defer(ephemeral=True)
        refuse = lambda text: interaction.followup.send(f"❌ {text}", ephemeral=True)
        destination = target_channel or interaction.channel
        safe = discord.AllowedMentions(everyone=False, roles=False, users=True)
        source_ref = parse_message_ref(message_input)
        reply_ref = parse_message_ref(reply_to) if reply_to else None
        if reply_to and not reply_ref:
            return await refuse("`reply_to` must be a message link or message ID.")

        original = replied = None
        if source_ref:
            original, error = await self._find_message(interaction, source_ref, interaction.channel)
            if error:
                return await refuse(error)
        if reply_ref:
            replied, error = await self._find_message(interaction, reply_ref, destination)
            if error:
                return await refuse(error)
            destination = replied.channel

        text = original.content if original else message_input
        if len(text) > 2000:
            return await refuse("That text is over Discord's 2000 character limit.")
        files, used, skipped = [], 0, 0
        try:
            for att in (original.attachments if original else []):
                if len(files) >= MAX_COPY_FILES or used + att.size > interaction.guild.filesize_limit:
                    skipped += 1
                    continue
                files.append(await att.to_file(spoiler=att.is_spoiler()))
                used += att.size
            if not text and not files:
                return await refuse("Nothing to send: no text, and no attachment within the size limit.")
            send = replied.reply if replied else destination.send
            sent = await send(text or None, files=files, allowed_mentions=safe)
        except discord.HTTPException as e:
            return await self._fail(interaction, e)
        self._remember_copy(destination, sent, replied, reason)
        await audit(self.bot, interaction.guild.id, "bot_copy_used",
                    {"channel_id": destination.id, "text": trim(text, 300)}, interaction.user.id)
        note = f" Skipped {skipped} attachment(s) over the limit." if skipped else ""
        action = "Replied" if replied else "Sent"
        await interaction.followup.send(f"🤫 {action}: {sent.jump_url}{note}", ephemeral=True)

    # ---------- player commands ----------
    @app_commands.command(name="my_timeouts", description="See your own timeout history")
    @app_commands.guild_only()
    async def my_timeouts(self, interaction: discord.Interaction):
        if not await self._db_ready(interaction):
            return
        records = await self.cases.find(
            {"guild_id": interaction.guild.id, "user_id": interaction.user.id, "topic": "timeout"}
        ).sort("case_id", -1).to_list(length=10)
        await interaction.response.send_message(embed=_records_embed(
            "Your timeouts", records, None if records else "No timeouts recorded.", show_staff=False),
            ephemeral=True)

    @app_commands.command(name="appeal_info", description="How to appeal a moderation action")
    @app_commands.guild_only()
    async def appeal_info(self, interaction: discord.Interaction):
        text = (await self.store.get(interaction.guild.id)).get("appeal_info") or (
            "Contact a moderator or open a ticket with `/ticket_open`, and include your case ID.")
        await interaction.response.send_message(text, ephemeral=True, allowed_mentions=NO_PING)

    @app_commands.command(name="serverinfo", description="Details about this server")
    @app_commands.guild_only()
    async def serverinfo(self, interaction: discord.Interaction):
        guild = interaction.guild
        embed = discord.Embed(title=f"🏰 {guild.name}", color=discord.Color.teal())
        if guild.icon:
            embed.set_thumbnail(url=guild.icon.url)
        embed.add_field(name="Members", value=str(guild.member_count))
        embed.add_field(name="Channels", value=str(len(guild.channels)))
        embed.add_field(name="Roles", value=str(len(guild.roles) - 1))
        embed.add_field(name="Created", value=f"<t:{int(guild.created_at.timestamp())}:D>")
        embed.add_field(name="Owner", value=f"<@{guild.owner_id}>")
        await interaction.response.send_message(embed=embed, allowed_mentions=NO_PING)

    @app_commands.command(name="userinfo", description="Details about a member")
    @app_commands.guild_only()
    async def userinfo(self, interaction: discord.Interaction, target: discord.Member = None):
        user = target or interaction.user
        roles = [r.mention for r in user.roles if not r.is_default()]
        embed = discord.Embed(title=f"👤 {user.name}", color=discord.Color.teal())
        embed.set_thumbnail(url=user.display_avatar.url)
        embed.add_field(name="User ID", value=f"`{user.id}`")
        embed.add_field(name="Account Created", value=user.created_at.strftime("%Y-%m-%d"))
        embed.add_field(name="Joined", value=user.joined_at.strftime("%Y-%m-%d") if user.joined_at else "Unknown")
        embed.add_field(name="Roles", value=trim(", ".join(roles) or "No roles", 1000), inline=False)
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="avatar", description="Show a member's avatar")
    @app_commands.guild_only()
    async def avatar(self, interaction: discord.Interaction, target: discord.Member = None):
        user = target or interaction.user
        embed = discord.Embed(title=f"🖼️ Avatar: {user.name}", color=discord.Color.purple())
        embed.set_image(url=user.display_avatar.url)
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="report", description="Report a user to the moderation team")
    @app_commands.guild_only()
    @app_commands.checks.cooldown(2, 60.0)
    async def report(self, interaction: discord.Interaction, target: discord.Member,
                     reason: app_commands.Range[str, 3, 1000]):
        await interaction.response.defer(ephemeral=True)
        case_id = await save_case(self.bot, interaction.guild.id, "report", interaction.user.id, reason, target.id)
        embed = discord.Embed(title="🚨 User Report", color=discord.Color.dark_red(), timestamp=utcnow())
        embed.add_field(name="Reported", value=target.mention)
        embed.add_field(name="Filed By", value=interaction.user.mention)
        embed.add_field(name="Reason", value=trim(reason, 1000), inline=False)
        embed.set_footer(text=case_label(case_id))
        mod_role = getattr(self.bot, "MODERATOR_ROLE_ID", None)
        delivered = await self._post(interaction.guild, embed, f"<@&{mod_role}>" if mod_role else None,
                                     [discord.Object(id=mod_role)] if mod_role else [])
        if delivered:
            msg = "✅ Report sent to the moderation team."
        elif case_id:
            msg = f"⚠️ Saved as {case_label(case_id)}, but mods weren't pinged. Please tell one."
        else:
            msg = "❌ I couldn't save your report. Please contact a moderator."
        await interaction.followup.send(msg, ephemeral=True)

    # ---------- AFK ----------
    @app_commands.command(name="afk", description="Mark yourself as away")
    @app_commands.guild_only()
    async def afk_cmd(self, interaction: discord.Interaction, reason: str = "Away from keyboard"):
        reason = trim(discord.utils.escape_mentions(reason), 100)
        key, since = (interaction.guild.id, interaction.user.id), int(time.time())
        self.afk[key] = {"reason": reason, "since": since}
        await interaction.response.send_message(
            f"🌙 {interaction.user.mention} is now AFK: {reason}", allowed_mentions=NO_PING)
        if self.bot.db is not None:
            await self.bot.db["afk"].update_one(
                {"_id": f"{key[0]}:{key[1]}"},
                {"$set": {"guild_id": key[0], "user_id": key[1], "reason": reason, "since": since}}, upsert=True)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.guild is None or not self.afk:
            return
        gid = message.guild.id
        if self.afk.pop((gid, message.author.id), None):
            if self.bot.db is not None:
                try:
                    await self.bot.db["afk"].delete_one({"_id": f"{gid}:{message.author.id}"})
                except Exception as e:
                    log(f"⚠️ AFK delete failed: {e!r}")
            try:
                await message.channel.send(f"👋 Welcome back {message.author.mention}, AFK removed.", delete_after=8)
            except discord.HTTPException:
                pass
        notes = []
        for member in {m.id: m for m in message.mentions}.values():
            info = self.afk.get((gid, member.id))
            if info and member.id != message.author.id:
                notes.append(f"💤 **{member.display_name}** is AFK: {info['reason']} (<t:{info['since']}:R>)")
        if notes:
            try:
                await message.reply("\n".join(notes[:5]), mention_author=False,
                                    allowed_mentions=NO_PING, delete_after=15)
            except discord.HTTPException:
                pass


async def setup(bot):
    await bot.add_cog(Moderation(bot))

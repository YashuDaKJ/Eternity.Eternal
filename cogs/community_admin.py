import asyncio
import os
import re
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import discord
from discord import app_commands
from discord.ext import commands

FEATURES = ("anti_raid", "audit_logs", "role_reactions", "tickets", "content_scanner")

# ---- Scanner notice settings ----
NOTICE_TARGETS = ("same_channel", "log_channel")
_env_target = os.getenv("MODERATION_NOTICE_DEFAULT", "same_channel").strip().lower()
DEFAULT_NOTICE_TARGET = _env_target if _env_target in NOTICE_TARGETS else "same_channel"
NOTICE_DELETE_AFTER = 30          # seconds; only applies to same-channel notices
# Messages the AI couldn't check are re-scanned for a while, then deleted afterwards if bad.
RETRY_INTERVAL = 15               # seconds between retry rounds
RETRY_WINDOW = 600                # give up on a message after this many seconds
RETRY_PER_ROUND = 4               # messages re-scanned per round (protects API quota)
RETRY_MAX_ATTEMPTS = 8            # stop retrying one message after this many failed re-scans
RETRY_QUEUE_MAX = 200
DEFAULT_REASON = "It appeared to break this community's PG-13+ guidelines."
SETTINGS_TTL = 30                 # seconds of per-guild settings caching
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)

# ---- Audit-log display mapping (storage keeps raw IDs; display shows mentions/names) ----
USER_KEYS = {"member_id", "author_id", "target_id", "user_id", "closed_by", "actor_id"}
CHANNEL_KEYS = {"channel_id"}
ROLE_KEYS = {"role_id"}
ROLE_LIST_KEYS = {"added_role_ids", "removed_role_ids"}
CODE_KEYS = {"message_id", "source_event_id"}

NO_PING = discord.AllowedMentions.none()


def _print(msg: str):
    print(msg, flush=True)


class CommunityAdmin(commands.Cog):
    """Opt-in, guild-scoped community tools with bounded in-memory state."""

    def __init__(self, bot):
        self.bot = bot
        self.recent_joins = defaultdict(deque)
        self._settings_cache = {}                       # guild_id -> (timestamp, doc)
        self._scan_deleted_ids = deque(maxlen=200)      # avoid double-logging scanner deletions
        self._retry_queue = deque(maxlen=RETRY_QUEUE_MAX)  # (message, first_failed_monotonic, attempts)
        self._retry_task = None

    # ------------------------------------------------------------------
    # Permissions
    # ------------------------------------------------------------------
    def _is_admin(self, interaction: discord.Interaction) -> bool:
        return bool(interaction.guild and (
            interaction.user.id in getattr(self.bot, "ADMIN_IDS", [])
            or interaction.user.guild_permissions.administrator
        ))

    def _can_restore(self, interaction: discord.Interaction) -> bool:
        """High-impact restore actions are restricted to actual server admins and owners.
        The hard-coded bot admin IDs are explicitly denied so they cannot perform
        destructive server-level restoration from the bot itself.
        """
        if not interaction.guild:
            return False
        if interaction.user.id in getattr(self.bot, "ADMIN_IDS", []):
            return False
        return (
            interaction.user.id == interaction.guild.owner_id
            or interaction.user.guild_permissions.administrator
        )

    # ------------------------------------------------------------------
    # Settings (cached briefly so the scanner doesn't hit Mongo per message)
    # ------------------------------------------------------------------
    async def _settings(self, guild_id: int) -> dict:
        now = time.monotonic()
        cached = self._settings_cache.get(guild_id)
        if cached and now - cached[0] < SETTINGS_TTL:
            return cached[1]
        doc = {}
        if self.bot.db is not None:
            try:
                doc = await self.bot.db["guild_settings"].find_one({"_id": str(guild_id)}) or {}
            except Exception as exc:
                _print(f"⚠️ guild_settings read failed: {exc!r}")
                doc = {}
        self._settings_cache[guild_id] = (now, doc)
        return doc

    def _invalidate_settings(self, guild_id: int):
        self._settings_cache.pop(guild_id, None)

    async def _enabled(self, guild_id: int, feature: str) -> bool:
        if self.bot.db is None:
            return False
        doc = await self._settings(guild_id)
        return bool(doc.get("features", {}).get(feature, False))

    # ------------------------------------------------------------------
    # Human-readable reference helpers (mentions + names, safe fallbacks)
    # ------------------------------------------------------------------
    @staticmethod
    def _pretty(text: str) -> str:
        return str(text).replace("_", " ").title()

    @staticmethod
    def _label(key: str) -> str:
        for suffix in ("_ids", "_id"):
            if key.endswith(suffix):
                key = key[: -len(suffix)]
                break
        return key.replace("_", " ").title()

    @staticmethod
    def _ts(dt) -> str:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return f"<t:{int(dt.timestamp())}:f>"

    def _user_ref(self, guild, user_id, name_hint=None) -> str:
        if not user_id:
            return "Unknown"
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return str(user_id)
        person = (guild.get_member(uid) if guild else None) or self.bot.get_user(uid)
        name = person.display_name if person else name_hint
        if name:
            return f"<@{uid}> ({discord.utils.escape_markdown(str(name))})"
        return f"<@{uid}> (ID `{uid}`)"

    def _channel_ref(self, guild, channel_id, name_hint=None) -> str:
        try:
            cid = int(channel_id)
        except (TypeError, ValueError):
            return str(channel_id)
        channel = guild.get_channel(cid) or guild.get_thread(cid)
        if channel:
            return channel.mention
        if name_hint:
            return f"`#{name_hint}` (deleted)"
        return f"a deleted channel (ID `{cid}`)"

    def _role_ref(self, guild, role_id, name_hint=None) -> str:
        try:
            rid = int(role_id)
        except (TypeError, ValueError):
            return str(role_id)
        role = guild.get_role(rid)
        if role:
            return role.mention
        if name_hint:
            return f"`@{name_hint}` (deleted)"
        return f"a deleted role (ID `{rid}`)"

    def _entity_ref(self, guild, entity_id, name_hint=None) -> str:
        """For IDs that may be a role or a channel (e.g. restored objects)."""
        try:
            eid = int(entity_id)
        except (TypeError, ValueError):
            return str(entity_id)
        role = guild.get_role(eid)
        if role:
            return role.mention
        channel = guild.get_channel(eid)
        if channel:
            return channel.mention
        return f"`{name_hint}`" if name_hint else f"`{eid}`"

    def _format_value(self, guild, key, value, details) -> str:
        if value is None or value == "":
            return "None"
        if key in USER_KEYS:
            hint = details.get(f"{key[:-3]}_name") if key.endswith("_id") else None
            return self._user_ref(guild, value, hint)
        if key in CHANNEL_KEYS:
            return self._channel_ref(guild, value, details.get("name"))
        if key in ROLE_KEYS:
            return self._role_ref(guild, value, details.get("name"))
        if key in ROLE_LIST_KEYS:
            return " ".join(self._role_ref(guild, r) for r in value) if value else "None"
        if key == "restored_id":
            return self._entity_ref(guild, value, details.get("restored_name"))
        if key in CODE_KEYS:
            return f"`{value}`"
        if key == "account_created":
            try:
                return self._ts(datetime.fromisoformat(str(value)))
            except ValueError:
                return str(value)[:100]
        if isinstance(value, bool):
            return "Yes" if value else "No"
        if isinstance(value, (list, tuple, set)):
            return ", ".join(str(v) for v in value)[:700] or "None"
        return discord.utils.escape_markdown(str(value))[:700]

    def _detail_pairs(self, guild, details: dict):
        hidden = set()
        for key in details:
            if key in USER_KEYS and key.endswith("_id"):
                hidden.add(f"{key[:-3]}_name")
        if "channel_id" in details or "role_id" in details:
            hidden.add("name")
        if "restored_id" in details:
            hidden.add("restored_name")
        return [(self._label(k), self._format_value(guild, k, v, details))
                for k, v in details.items() if k not in hidden]

    # ------------------------------------------------------------------
    # Audit logging
    # ------------------------------------------------------------------
    async def _log(self, guild: discord.Guild, event: str, details: dict, actor_id=None,
                   snapshot=None, post: bool = True):
        if self.bot.db is None:
            return None
        record = {
            "event_id": uuid4().hex,
            "guild_id": guild.id,
            "event": event,
            "actor_id": actor_id,
            "details": details,
            "timestamp": datetime.now(timezone.utc),
        }
        if snapshot is not None:
            record["snapshot"] = snapshot
        await self.bot.db["audit_events"].insert_one(record)
        if not post:
            return record["event_id"]
        settings = await self._settings(guild.id)
        channel = guild.get_channel(settings.get("log_channel", 0))
        if channel and await self._enabled(guild.id, "audit_logs"):
            try:
                summary = discord.Embed(title=f"Audit: {self._pretty(event)}", color=discord.Color.blurple(),
                                        timestamp=record["timestamp"])
                summary.description = "\n".join(
                    f"**{label}:** {value}" for label, value in self._detail_pairs(guild, details))[:4000]
                if actor_id:
                    summary.add_field(name="Actor", value=self._user_ref(guild, actor_id), inline=False)
                summary.set_footer(text=f"Event ID: {record['event_id']}")
                await channel.send(embed=summary, allowed_mentions=NO_PING)
            except discord.HTTPException:
                pass
        return record["event_id"]

    async def _find_executor(self, guild: discord.Guild, action, target_id: int):
        """Best-effort audit-log attribution; needs the bot's View Audit Log permission."""
        try:
            async for entry in guild.audit_logs(limit=6, action=action):
                age = (discord.utils.utcnow() - entry.created_at).total_seconds()
                if age <= 20 and getattr(entry.target, "id", None) == target_id:
                    return entry.user.id if entry.user else None
        except (discord.Forbidden, discord.HTTPException):
            pass
        return None

    # ------------------------------------------------------------------
    # Silent content scanner enforcement
    # ------------------------------------------------------------------
    @staticmethod
    def _clean_reason(reason) -> str:
        text = _URL_RE.sub("[link removed]", str(reason or ""))
        text = discord.utils.escape_mentions(text)
        text = " ".join(text.split())[:200]
        return text or DEFAULT_REASON

    async def _send_safe(self, destination, text: str, **kwargs) -> bool:
        try:
            await destination.send(text, **kwargs)
            return True
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            return False

    async def cog_load(self):
        self._retry_task = asyncio.create_task(self._retry_loop())

    async def cog_unload(self):
        if self._retry_task:
            self._retry_task.cancel()

    async def scan_and_enforce(self, message: discord.Message) -> bool:
        """Called from the main bot's on_message (and on edits). Returns True if the message was deleted.
        Never raises. If the AI couldn't check the message, it is queued and re-scanned shortly."""
        try:
            guild = message.guild
            if guild is None or message.author.bot or self.bot.db is None:
                return False
            if not await self._enabled(guild.id, "content_scanner"):
                return False

            scanner = self.bot.get_cog("Moderation")
            if scanner is None:
                return False
            result = await scanner.scan_message(message)

            if result.get("failed"):
                self._retry_queue.append((message, time.monotonic(), 0))
                return False
            return await self._apply_result(message, result)
        except Exception as exc:
            _print(f"🛡️ scan_and_enforce error (ignored): {exc!r}")
        return False

    async def _apply_result(self, message: discord.Message, result: dict) -> bool:
        if result.get("action") == "DELETE":
            return await self._enforce_deletion(message, result.get("reason"))
        # Clean link(s): silent ✅ reaction only — no message.
        if result.get("scanned") and result.get("has_links"):
            try:
                await message.add_reaction("✅")
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                pass
        return False

    async def _retry_loop(self):
        """Re-scan messages the AI couldn't check (overload, timeouts, pauses) for up to RETRY_WINDOW."""
        await self.bot.wait_until_ready()
        while True:
            try:
                await asyncio.sleep(RETRY_INTERVAL)
                if not self._retry_queue:
                    continue
                scanner = self.bot.get_cog("Moderation")
                if scanner is None or scanner.scanner_paused():
                    continue
                for _ in range(min(RETRY_PER_ROUND, len(self._retry_queue))):
                    message, first_failed, attempts = self._retry_queue.popleft()
                    if time.monotonic() - first_failed > RETRY_WINDOW:
                        continue                                   # too old, give up
                    try:
                        fresh = await message.channel.fetch_message(message.id)
                    except (discord.NotFound, discord.Forbidden):
                        continue                                   # already deleted / not visible
                    except discord.HTTPException:
                        self._retry_queue.append((message, first_failed, attempts))
                        continue
                    if not await self._enabled(fresh.guild.id, "content_scanner"):
                        continue
                    result = await scanner.scan_message(fresh)
                    if result.get("failed"):
                        if attempts + 1 < RETRY_MAX_ATTEMPTS:
                            self._retry_queue.append((message, first_failed, attempts + 1))
                        break                                      # AI still struggling; wait a round
                    await self._apply_result(fresh, result)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _print(f"🛡️ retry loop error (ignored): {exc!r}")

    async def _enforce_deletion(self, message: discord.Message, reason) -> bool:
        guild, author, channel = message.guild, message.author, message.channel
        reason = self._clean_reason(reason)
        settings = await self._settings(guild.id)
        target = settings.get("notice_target", DEFAULT_NOTICE_TARGET)
        log_channel = guild.get_channel(settings.get("log_channel", 0))
        if not isinstance(log_channel, discord.abc.Messageable):
            log_channel = None

        self._scan_deleted_ids.append(message.id)
        deleted = False
        try:
            await message.delete()
            deleted = True
        except discord.NotFound:
            deleted = True            # already gone — treat as handled
        except discord.Forbidden:
            _print(f"🛡️ Cannot delete flagged message in #{getattr(channel, 'name', '?')}: missing Manage Messages.")
        except discord.HTTPException as exc:
            _print(f"🛡️ Delete failed: {exc!r}")

        if not deleted:
            if log_channel:
                await self._send_safe(
                    log_channel,
                    f"⚠️ Flagged a message from {author.mention} in {channel.mention} "
                    f"({reason}) but couldn't delete it. Check my **Manage Messages** permission.",
                    allowed_mentions=NO_PING)
            return False

        # ❌ notice — same channel (default) or log channel; falls back to the other if one is unavailable.
        to_log = target == "log_channel" and log_channel is not None
        notice_sent = False
        if to_log:
            notice_sent = await self._send_safe(
                log_channel,
                f"❌ A message from {author.mention} in {channel.mention} was flagged and deleted.\n"
                f"**Why:** {reason}",
                allowed_mentions=NO_PING)
        if not notice_sent:
            notice_sent = await self._send_safe(
                channel,
                f"❌ {author.mention}, your message was flagged and deleted.\n**Why:** {reason}",
                allowed_mentions=discord.AllowedMentions(users=[author]),
                delete_after=NOTICE_DELETE_AFTER)
            to_log = False
        if not notice_sent and log_channel and not to_log:
            to_log = await self._send_safe(
                log_channel,
                f"❌ A message from {author.mention} in {channel.mention} was flagged and deleted.\n"
                f"**Why:** {reason}",
                allowed_mentions=NO_PING)

        try:
            await self._log(guild, "content_scan_deleted", {
                "author_id": author.id, "author_name": str(author),
                "channel_id": channel.id, "name": getattr(channel, "name", None),
                "message_id": message.id, "reason": reason,
            }, actor_id=self.bot.user.id if self.bot.user else None, post=not to_log)
        except Exception as exc:
            _print(f"🛡️ Audit record failed: {exc!r}")
        return True

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        """Catch 'post clean, edit to scam' tricks. Embed-only updates are ignored (content unchanged)."""
        if after.guild is None or after.author.bot or before.content == after.content:
            return
        await self.scan_and_enforce(after)

    # ------------------------------------------------------------------
    # Snapshots / restore
    # ------------------------------------------------------------------
    @staticmethod
    def _permission_overwrites(channel):
        result = []
        for target, overwrite in channel.overwrites.items():
            target_type = "role" if isinstance(target, discord.Role) else "member"
            allow, deny = overwrite.pair()
            result.append({"type": target_type, "id": target.id,
                           "allow": allow.value, "deny": deny.value})
        return result

    async def _channel_snapshot(self, channel):
        data = {
            "kind": "channel", "channel_type": str(channel.type),
            "name": channel.name, "category_id": channel.category_id,
            "position": channel.position,
            "overwrites": self._permission_overwrites(channel),
        }
        if isinstance(channel, discord.TextChannel):
            data.update(topic=channel.topic, nsfw=channel.nsfw,
                        slowmode_delay=channel.slowmode_delay)
        elif isinstance(channel, discord.VoiceChannel):
            data.update(bitrate=channel.bitrate, user_limit=channel.user_limit)
        elif isinstance(channel, discord.CategoryChannel):
            data["kind"] = "category"
        else:
            data["restorable"] = False
        return data

    async def _restore_channel(self, guild, snapshot):
        overwrites = {}
        for item in snapshot.get("overwrites", []):
            target = guild.get_role(item["id"]) if item["type"] == "role" else guild.get_member(item["id"])
            if target is not None:
                overwrites[target] = discord.PermissionOverwrite.from_pair(
                    discord.Permissions(item["allow"]), discord.Permissions(item["deny"]))
        category = guild.get_channel(snapshot.get("category_id")) if snapshot.get("category_id") else None
        reason = "Admin-confirmed restore from Eternity snapshot"
        kind = snapshot.get("kind")
        if kind == "category":
            channel = await guild.create_category(snapshot["name"], overwrites=overwrites,
                                                  position=snapshot.get("position"), reason=reason)
        elif kind == "channel" and snapshot.get("channel_type") == "text":
            channel = await guild.create_text_channel(
                snapshot["name"], category=category if isinstance(category, discord.CategoryChannel) else None,
                topic=snapshot.get("topic"), nsfw=snapshot.get("nsfw", False),
                slowmode_delay=snapshot.get("slowmode_delay", 0), overwrites=overwrites,
                position=snapshot.get("position"), reason=reason)
        elif kind == "channel" and snapshot.get("channel_type") == "voice":
            channel = await guild.create_voice_channel(
                snapshot["name"], category=category if isinstance(category, discord.CategoryChannel) else None,
                bitrate=snapshot.get("bitrate"), user_limit=snapshot.get("user_limit", 0),
                overwrites=overwrites, position=snapshot.get("position"), reason=reason)
        else:
            raise ValueError("This deleted channel type is not supported for automatic restoration.")
        return channel

    # ------------------------------------------------------------------
    # Feature toggles & settings commands
    # ------------------------------------------------------------------
    async def _feature_guard(self, interaction, feature):
        if not await self._enabled(interaction.guild_id, feature):
            await interaction.response.send_message(
                "This feature is off. An administrator can enable it with `/feature_toggle`.", ephemeral=True)
            return False
        return True

    @app_commands.command(name="feature_toggle", description="Turn an optional community feature on or off")
    @app_commands.guild_only()
    @app_commands.describe(feature="Feature to configure", enabled="Whether the feature should be enabled")
    @app_commands.choices(feature=[app_commands.Choice(name=x.replace("_", " ").title(), value=x) for x in FEATURES])
    async def feature_toggle(self, interaction: discord.Interaction, feature: app_commands.Choice[str], enabled: bool):
        if not self._is_admin(interaction):
            return await interaction.response.send_message("Administrator permission required.", ephemeral=True)
        if self.bot.db is None:
            return await interaction.response.send_message("MongoDB is required to persist feature settings.", ephemeral=True)
        await self.bot.db["guild_settings"].update_one(
            {"_id": str(interaction.guild_id)},
            {"$set": {f"features.{feature.value}": enabled}}, upsert=True)
        self._invalidate_settings(interaction.guild_id)
        await interaction.response.send_message(
            f"✅ **{feature.name}** is now {'on' if enabled else 'off'}.", ephemeral=True)

    @app_commands.command(name="feature_status", description="Show which optional community features are enabled")
    @app_commands.guild_only()
    async def feature_status(self, interaction: discord.Interaction):
        states = [f"**{name.replace('_', ' ').title()}:** {'on' if await self._enabled(interaction.guild_id, name) else 'off'}"
                  for name in FEATURES]
        settings = await self._settings(interaction.guild_id)
        log_channel = interaction.guild.get_channel(settings.get("log_channel", 0))
        notice = settings.get("notice_target", DEFAULT_NOTICE_TARGET)
        states.append(f"**Log channel:** {log_channel.mention if log_channel else 'not set'}")
        states.append(f"**Scanner ❌ notices:** {'audit/log channel' if notice == 'log_channel' else 'same channel'}")
        await interaction.response.send_message("\n".join(states), ephemeral=True)

    @app_commands.command(name="scanner_notice", description="Choose where ❌ deletion notices are posted")
    @app_commands.guild_only()
    @app_commands.describe(location="Where the scanner should post its ❌ notice")
    @app_commands.choices(location=[
        app_commands.Choice(name="Same channel as the deleted message", value="same_channel"),
        app_commands.Choice(name="Audit/log channel", value="log_channel"),
    ])
    async def scanner_notice(self, interaction: discord.Interaction, location: app_commands.Choice[str]):
        if not self._is_admin(interaction):
            return await interaction.response.send_message("Administrator permission required.", ephemeral=True)
        if self.bot.db is None:
            return await interaction.response.send_message("MongoDB is required to persist settings.", ephemeral=True)
        await self.bot.db["guild_settings"].update_one(
            {"_id": str(interaction.guild_id)}, {"$set": {"notice_target": location.value}}, upsert=True)
        self._invalidate_settings(interaction.guild_id)
        msg = f"✅ Scanner ❌ notices will be posted in: **{location.name}**."
        if location.value == "log_channel":
            settings = await self._settings(interaction.guild_id)
            if not interaction.guild.get_channel(settings.get("log_channel", 0)):
                msg += "\n⚠️ No log channel is set yet — use `/setlogchannel`. Until then notices fall back to the same channel."
        await interaction.response.send_message(msg, ephemeral=True)

    # ------------------------------------------------------------------
    # Event listeners
    # ------------------------------------------------------------------
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        guild = member.guild
        now = datetime.now(timezone.utc)
        joins = self.recent_joins[guild.id]
        joins.append(now)
        while joins and (now - joins[0]).total_seconds() > 60:
            joins.popleft()
        if await self._enabled(guild.id, "anti_raid") and len(joins) >= 5:
            await self._log(guild, "anti_raid_join_burst", {"joins_in_60_seconds": len(joins), "window_seconds": 60})
        if await self._enabled(guild.id, "audit_logs"):
            await self._log(guild, "member_join", {
                "member_id": member.id, "member_name": str(member),
                "account_created": member.created_at.isoformat()})

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        if await self._enabled(member.guild.id, "audit_logs"):
            await self._log(member.guild, "member_leave", {"member_id": member.id, "member_name": str(member)})

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if not await self._enabled(after.guild.id, "audit_logs"):
            return
        before_ids = {r.id for r in before.roles}
        after_ids = {r.id for r in after.roles}
        if before_ids != after_ids:
            await self._log(after.guild, "member_roles_changed", {
                "member_id": after.id, "member_name": str(after),
                "added_role_ids": sorted(after_ids - before_ids),
                "removed_role_ids": sorted(before_ids - after_ids),
            })

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel):
        if await self._enabled(channel.guild.id, "audit_logs"):
            await self._log(channel.guild, "channel_created", {"channel_id": channel.id, "name": channel.name})

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        if not await self._enabled(channel.guild.id, "audit_logs"):
            return
        snapshot = await self._channel_snapshot(channel)
        actor = await self._find_executor(channel.guild, discord.AuditLogAction.channel_delete, channel.id)
        await self._log(channel.guild, "channel_deleted", {
            "channel_id": channel.id, "name": channel.name,
            "restorable": snapshot.get("restorable", True),
        }, actor_id=actor, snapshot=snapshot)

    @commands.Cog.listener()
    async def on_guild_role_create(self, role):
        if await self._enabled(role.guild.id, "audit_logs"):
            await self._log(role.guild, "role_created", {"role_id": role.id, "name": role.name})

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role):
        if not await self._enabled(role.guild.id, "audit_logs"):
            return
        actor = await self._find_executor(role.guild, discord.AuditLogAction.role_delete, role.id)
        snapshot = {
            "kind": "role", "name": role.name, "permissions": role.permissions.value,
            "colour": role.colour.value, "hoist": role.hoist,
            "mentionable": role.mentionable, "position": role.position,
        }
        await self._log(role.guild, "role_deleted", {"role_id": role.id, "name": role.name},
                        actor_id=actor, snapshot=snapshot)

    @commands.Cog.listener()
    async def on_message_delete(self, message):
        if message.id in self._scan_deleted_ids:
            return  # already recorded as content_scan_deleted
        if message.guild and not message.author.bot and await self._enabled(message.guild.id, "audit_logs"):
            await self._log(message.guild, "message_deleted", {
                "message_id": message.id, "channel_id": message.channel.id,
                "author_id": message.author.id, "author_name": str(message.author)})

    @app_commands.command(name="restore_snapshot", description="Preview or restore a deleted role/channel snapshot")
    @app_commands.guild_only()
    @app_commands.describe(event_id="ID shown in the audit event report", confirm="Set true to perform the restore")
    async def restore_snapshot(self, interaction: discord.Interaction, event_id: str, confirm: bool = False):
        # Explicitly block the configured bot admin ID from high-impact restoration.
        if not self._can_restore(interaction):
            return await interaction.response.send_message(
                "Only a server administrator or the server owner may restore snapshots. The configured bot admin ID is blocked.",
                ephemeral=True)
        if self.bot.db is None:
            return await interaction.response.send_message("MongoDB is required for stored snapshots.", ephemeral=True)
        record = await self.bot.db["audit_events"].find_one({
            "guild_id": interaction.guild_id, "event_id": event_id.strip(),
            "event": {"$in": ["role_deleted", "channel_deleted"]}, "snapshot": {"$exists": True},
        })
        if not record:
            return await interaction.response.send_message("No matching deleted role/channel snapshot was found.", ephemeral=True)
        snapshot = record["snapshot"]
        if not confirm:
            label = record.get('details', {}).get('name', snapshot.get('name', 'unknown'))
            preview = (
                f"Event: **{self._pretty(record['event'])}**\n"
                f"Deleted object: **{discord.utils.escape_markdown(str(label))}**\n"
                f"Snapshot ID: `{event_id}`\n\n"
                "Run `/restore_snapshot` again with `confirm: true` to recreate it. "
                "Note: the recreated object gets a new Discord ID."
            )
            return await interaction.response.send_message(preview, ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        try:
            if snapshot.get("kind") == "role":
                role = await interaction.guild.create_role(
                    name=snapshot["name"], permissions=discord.Permissions(snapshot["permissions"]),
                    colour=discord.Colour(snapshot.get("colour", 0)), hoist=snapshot.get("hoist", False),
                    mentionable=snapshot.get("mentionable", False), reason="Admin-confirmed restore from Eternity snapshot")
                try:
                    await role.edit(position=snapshot.get("position", role.position),
                                    reason="Restore approximate role position")
                except discord.HTTPException:
                    pass
                restored = role
            else:
                if snapshot.get("restorable") is False:
                    raise ValueError("This channel type was snapshotted for metadata only and cannot be recreated automatically.")
                restored = await self._restore_channel(interaction.guild, snapshot)
            await self._log(interaction.guild, "snapshot_restored", {
                "source_event_id": event_id, "restored_id": restored.id,
                "restored_name": restored.name, "restored_kind": snapshot.get("kind"),
            }, actor_id=interaction.user.id)
            await interaction.followup.send(
                f"✅ Restored {restored.mention} (**{discord.utils.escape_markdown(restored.name)}**). "
                "Discord treats it as a brand-new object, so update any references or roles tied to the deleted one.",
                ephemeral=True, allowed_mentions=NO_PING)
        except (discord.Forbidden, discord.HTTPException, ValueError, KeyError) as exc:
            await interaction.followup.send(f"Restore failed: {str(exc)[:500]}", ephemeral=True)

    # ------------------------------------------------------------------
    # Reaction roles
    # ------------------------------------------------------------------
    @app_commands.command(name="role_reaction_add", description="Attach an emoji role to an existing message")
    @app_commands.guild_only()
    async def role_reaction_add(self, interaction: discord.Interaction, message_id: str,
                                emoji: str, role: discord.Role):
        if not self._is_admin(interaction):
            return await interaction.response.send_message("Administrator permission required.", ephemeral=True)
        if not await self._feature_guard(interaction, "role_reactions"):
            return
        try:
            mid = int(message_id)
            message = await interaction.channel.fetch_message(mid)
            await message.add_reaction(emoji)
            await self.bot.db["role_reactions"].update_one(
                {"guild_id": interaction.guild_id, "message_id": mid, "emoji": emoji},
                {"$set": {"role_id": role.id}}, upsert=True)
            await interaction.response.send_message(f"✅ {emoji} now grants {role.mention} on that message.", ephemeral=True)
        except (ValueError, discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
            await interaction.response.send_message(f"Could not configure reaction role: {str(exc)[:300]}", ephemeral=True)

    async def _apply_reaction_role(self, payload, add: bool):
        if payload.guild_id is None or self.bot.db is None or not await self._enabled(payload.guild_id, "role_reactions"):
            return
        mapping = await self.bot.db["role_reactions"].find_one({
            "guild_id": payload.guild_id, "message_id": payload.message_id, "emoji": str(payload.emoji)})
        guild = self.bot.get_guild(payload.guild_id)
        member = guild.get_member(payload.user_id) if guild else None
        role = guild.get_role(mapping["role_id"]) if guild and mapping else None
        if member and role and not member.bot:
            try:
                await (member.add_roles(role, reason="Self-service reaction role") if add
                       else member.remove_roles(role, reason="Self-service reaction role removed"))
            except discord.HTTPException:
                pass

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload):
        await self._apply_reaction_role(payload, True)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload):
        await self._apply_reaction_role(payload, False)

    # ------------------------------------------------------------------
    # Tickets
    # ------------------------------------------------------------------
    @app_commands.command(name="ticket_open", description="Open a private support ticket")
    @app_commands.guild_only()
    async def ticket_open(self, interaction: discord.Interaction):
        if not await self._feature_guard(interaction, "tickets"):
            return
        guild = interaction.guild
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
        }
        staff_role = guild.get_role(getattr(self.bot, "MODERATOR_ROLE_ID", 0))
        if staff_role:
            overwrites[staff_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
        await interaction.response.defer(ephemeral=True)
        try:
            channel = await guild.create_text_channel(
                f"ticket-{interaction.user.name[:12]}".lower().replace(" ", "-"),
                overwrites=overwrites, reason=f"Support ticket opened by {interaction.user} ({interaction.user.id})")
            await channel.send(f"{interaction.user.mention} opened a ticket. Staff can help here; use `/ticket_close` when resolved.")
            await self._log(guild, "ticket_opened", {
                "channel_id": channel.id, "name": channel.name,
                "user_id": interaction.user.id, "user_name": str(interaction.user)})
            await interaction.followup.send(f"Your private ticket is {channel.mention}.", ephemeral=True)
        except discord.HTTPException as exc:
            await interaction.followup.send(f"Could not create ticket: {str(exc)[:300]}", ephemeral=True)

    @app_commands.command(name="ticket_close", description="Close and delete this ticket channel")
    @app_commands.guild_only()
    async def ticket_close(self, interaction: discord.Interaction):
        if not await self._feature_guard(interaction, "tickets"):
            return
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel) or not channel.name.startswith("ticket-"):
            return await interaction.response.send_message("Use this command inside a ticket channel.", ephemeral=True)
        is_staff = self._is_admin(interaction) or any(
            role.id == getattr(self.bot, "MODERATOR_ROLE_ID", None) for role in interaction.user.roles)
        if not is_staff:
            opener = channel.overwrites_for(interaction.user).view_channel
            if opener is not True:
                return await interaction.response.send_message("You cannot close this ticket.", ephemeral=True)
        await interaction.response.send_message("Closing ticket…", ephemeral=True)
        await self._log(interaction.guild, "ticket_closed", {
            "channel_id": channel.id, "name": channel.name, "closed_by": interaction.user.id})
        await channel.delete(reason=f"Ticket closed by {interaction.user} ({interaction.user.id})")

    # ------------------------------------------------------------------
    # Reports & moderation helpers
    # ------------------------------------------------------------------
    @app_commands.command(name="review_actions", description="Report logged actions by actor over a recent time window")
    @app_commands.guild_only()
    @app_commands.describe(hours="Look back up to 168 hours", actor="Optional actor to filter by")
    async def review_actions(self, interaction: discord.Interaction,
                             hours: app_commands.Range[int, 1, 168], actor: discord.Member = None):
        if not self._is_admin(interaction):
            return await interaction.response.send_message("Administrator permission required.", ephemeral=True)
        if self.bot.db is None:
            return await interaction.response.send_message("MongoDB is required for action history.", ephemeral=True)
        query = {"guild_id": interaction.guild_id, "timestamp": {"$gte": datetime.now(timezone.utc) - timedelta(hours=hours)}}
        if actor:
            query["actor_id"] = actor.id
        rows = await self.bot.db["audit_events"].find(query).sort("timestamp", -1).to_list(length=50)

        guild = interaction.guild
        lines, used = [], 0
        for r in rows:
            pairs = "; ".join(f"{k}: {v}" for k, v in self._detail_pairs(guild, r.get("details", {})))
            by = f" — by {self._user_ref(guild, r['actor_id'])}" if r.get("actor_id") else ""
            line = (f"• {self._ts(r['timestamp'])} **{self._pretty(r['event'])}**{by}"
                    f" — {pairs or 'no details'} (event `{r.get('event_id', 'legacy')}`)")
            if used + len(line) + 1 > 1700:
                lines.append("…more records omitted.")
                break
            lines.append(line)
            used += len(line) + 1
        text = "\n".join(lines) if lines else "No recorded actions match that filter."
        await interaction.response.send_message(
            f"**Action report (last {hours}h, up to 50 records)**\n{text}",
            ephemeral=True, allowed_mentions=NO_PING)

    @app_commands.command(name="untimeout", description="Remove a member's active timeout")
    @app_commands.guild_only()
    async def untimeout(self, interaction: discord.Interaction, target: discord.Member, reason: str = "Timeout removed."):
        if not self._is_admin(interaction):
            return await interaction.response.send_message("Administrator permission required.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        try:
            await target.timeout(None, reason=reason[:500])
            await self._log(interaction.guild, "untimeout", {
                "target_id": target.id, "target_name": str(target), "reason": reason[:500]}, interaction.user.id)
            await interaction.followup.send(f"✅ Removed timeout for {target.mention}.", ephemeral=True)
        except discord.HTTPException as exc:
            await interaction.followup.send(f"Could not remove timeout: {str(exc)[:300]}", ephemeral=True)

    @app_commands.command(name="unkick", description="Send a kicked user a one-use invite to rejoin")
    @app_commands.guild_only()
    async def unkick(self, interaction: discord.Interaction, user_id: str):
        if not self._is_admin(interaction):
            return await interaction.response.send_message("Administrator permission required.", ephemeral=True)
        try:
            user = await self.bot.fetch_user(int(user_id))
            invite = await interaction.channel.create_invite(max_age=86400, max_uses=1, unique=True,
                                                             reason=f"Rejoin invite requested by {interaction.user} ({interaction.user.id})")
            await user.send(f"You have been invited to rejoin **{interaction.guild.name}**: {invite.url}")
            await self._log(interaction.guild, "unkick_reinvite_sent", {
                "target_id": user.id, "target_name": str(user)}, interaction.user.id)
            await interaction.response.send_message(
                f"✅ Sent a one-use, 24-hour rejoin invite by DM to {user.mention}.",
                ephemeral=True, allowed_mentions=NO_PING)
        except (ValueError, discord.Forbidden, discord.HTTPException) as exc:
            await interaction.response.send_message(f"Could not send rejoin invite: {str(exc)[:300]}", ephemeral=True)


async def setup(bot):
    await bot.add_cog(CommunityAdmin(bot))

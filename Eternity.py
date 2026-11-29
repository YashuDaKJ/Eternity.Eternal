import os
import re
import sys
import time
import asyncio
import random
import certifi
import aiohttp
from threading import Thread
from typing import Literal, Optional
from flask import Flask

import discord
from discord.ext import commands
from discord import app_commands
import google.generativeai as genai
import motor.motor_asyncio

# ==========================================
# 0. UNBUFFERED LOGGING
# ==========================================
try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass


def log(msg: str):
    print(msg, flush=True)


# Secret Files path must be added BEFORE importing core_data
if os.path.exists('/etc/secrets'):
    sys.path.append('/etc/secrets')

try:
    import core_data as faction_data
except ModuleNotFoundError as e:
    log(f"⚠️ Warning: Failed to import core_data: {e}")

    class FactionDataFallback:
        SYSTEM_PROMPT = ""
        FACTION_PROMPT = ""

    faction_data = FactionDataFallback()

# Browser-like UA (same as the working bot) so Cloudflare/CDN never blocks downloads
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_TRACKED_USERS = 300

# Known-working models FIRST (same ones your working bot uses),
# the others are only extra fallbacks.
GEMINI_MODELS = (
    'models/gemini-3.6-flash',
    'models/gemini-3.5-flash-lite',
    'models/gemini-3.5-flash',
    'models/gemini-3.8-flash',
)

NAME_PATTERN = re.compile(r"\beternity\b", re.IGNORECASE)

# ==========================================
# 1. RENDER PORT BINDING VIA FLASK
# ==========================================
app = Flask(__name__)


@app.route('/')
def home():
    return "Eternity status: Active", 200


@app.route('/health')
def health():
    return "OK", 200


def run_web_server():
    port = int(os.environ.get("PORT", 10000))
    import logging
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    log(f"🌐 Web server binding on 0.0.0.0:{port}...")
    app.run(host='0.0.0.0', port=port, debug=False, use_reloader=False)


Thread(target=run_web_server, daemon=True).start()

# ==========================================
# 2. ENVIRONMENT VARIABLES
# ==========================================
DISCORD_TOKEN = os.getenv('ETERNITY_TOKEN') or os.getenv('DISCORD_TOKEN')
PROXY_URL = os.getenv('DISCORD_PROXY_URL')
MONGO_URI = os.getenv('MONGO_URI')
OWNER_ID = int(os.getenv('OWNER_ID', 1477528681709830297))
API_KEYS = [k for k in (os.getenv('GEMINI_API_KEY'),
                        os.getenv('GEMINI_KEY_1'),
                        os.getenv('GEMINI_KEY_2')) if k]

if not DISCORD_TOKEN:
    raise ValueError("ETERNITY_TOKEN or DISCORD_TOKEN must be set!")
if not API_KEYS:
    raise ValueError("At least one GEMINI API key must be set!")

log(f"🔑 Loaded {len(API_KEYS)} Gemini API key(s).")

if PROXY_URL:
    discord.http.Route.BASE = PROXY_URL.rstrip('/')
    log(f"🌐 REST proxy active: {PROXY_URL.rstrip('/')}")
else:
    log("⚠️ No DISCORD_PROXY_URL set — REST calls go directly to Discord.")


# ==========================================
# 3. BOT CLASS
# ==========================================
class EternityBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        super().__init__(command_prefix='?', intents=intents, help_command=None)

        self.SPECIAL_CHANNEL_ID = 1500095634588569600
        self.ADMIN_IDS = [1477528681709830297]
        self.MODERATOR_ROLE_ID = 1485660896746541259
        self.SYSTEM_PROMPT = getattr(faction_data, 'SYSTEM_PROMPT', '')
        self.session = None
        self.db_client = None
        self.db = None
        self.profiles = None
        self.conversation_history = {}
        self.chat_cooldowns = {}

    async def setup_hook(self):
        self.session = aiohttp.ClientSession(headers=DEFAULT_HEADERS)
        self.tree.on_error = self.on_app_command_error

        if MONGO_URI:
            try:
                self.db_client = motor.motor_asyncio.AsyncIOMotorClient(
                    MONGO_URI, tlsCAFile=certifi.where()
                )
                self.db = self.db_client["eternal_faction_db"]
                self.profiles = self.db["user_profiles"]
                log("🛰️ MongoDB Atlas connected.")
            except Exception as e:
                log(f"MongoDB Async Error: {e}")

        initial_extensions = ['cogs.moderation', 'cogs.reactions', 'cogs.community_admin']
        if os.path.exists("cogs/utility.py"):
            initial_extensions.append('cogs.utility')
        elif os.path.exists("cogs/utilities.py"):
            initial_extensions.append('cogs.utilities')

        for extension in initial_extensions:
            try:
                await self.load_extension(extension)
                log(f"⚡ Extension '{extension}' loaded successfully!")
            except Exception as e:
                log(f"❌ Failed to load extension '{extension}': {e}")

    async def close(self):
        if self.session and not self.session.closed:
            await self.session.close()
        if self.db_client:
            self.db_client.close()
        await super().close()

    # ---------- Gemini ----------
    def _remember(self, user_id, role: str, text: str):
        if user_id not in self.conversation_history:
            if len(self.conversation_history) >= MAX_TRACKED_USERS:
                self.conversation_history.pop(next(iter(self.conversation_history)), None)
            self.conversation_history[user_id] = []
        history = self.conversation_history[user_id]
        history.append({"role": role, "parts": [text]})
        if len(history) > 15:
            self.conversation_history[user_id] = history[-15:]

    async def get_gemini_response(self, user_message: str, user_id, attachment_data=None) -> str:
        instructions = (
            f"{self.SYSTEM_PROMPT}\n\nCore Faction Knowledge Base:\n"
            f"{getattr(faction_data, 'FACTION_PROMPT', '')}"
        )

        track = attachment_data is None
        if track:
            self._remember(user_id, "user", user_message)
            contents = list(self.conversation_history[user_id])
        else:
            contents = [user_message, attachment_data]

        keys_to_try = API_KEYS.copy()
        random.shuffle(keys_to_try)

        for key in keys_to_try:
            genai.configure(api_key=key)
            for model_name in GEMINI_MODELS:
                try:
                    model = genai.GenerativeModel(
                        model_name=model_name,
                        system_instruction=instructions
                    )
                    response = await asyncio.to_thread(model.generate_content, contents)
                    answer = (response.text or "").strip()
                    if not answer:
                        raise ValueError("Empty response from Gemini")

                    if track:
                        self._remember(user_id, "model", answer)
                    return answer

                except Exception as e:
                    err = str(e)
                    log(f"❌ Gemini error ({model_name}): {err[:300]}")
                    if "429" in err or "quota" in err.lower() or "resource_exhausted" in err.lower():
                        await asyncio.sleep(2)
                    # FIX: always try the next model instead of breaking out
                    continue

        # All attempts failed: drop the unanswered user turn so history stays valid
        if track and self.conversation_history.get(user_id):
            self.conversation_history[user_id].pop()
        return "💠 The AI service is temporarily unavailable. Please try again shortly."

    # ---------- Error handling ----------
    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError):
        if isinstance(error, commands.CommandNotFound):
            return
        log(f"❌ Prefix command error: {error!r}")

    async def on_app_command_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        name = interaction.command.name if interaction.command else "unknown"
        log(f"❌ Command Error in /{name}: {error!r}")
        msg = ("❌ You lack the required permission."
               if isinstance(error, app_commands.MissingPermissions)
               else "💠 Something went wrong. Try again shortly.")
        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except discord.HTTPException:
            pass

    async def on_ready(self):
        log(f'✨ {self.user.name} is online! (id={self.user.id})')
        await self.change_presence(
            activity=discord.Activity(type=discord.ActivityType.watching, name="over ETERNAL")
        )

    # ---------- Message handling ----------
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.mention_everyone:
            return

        # DEBUG: proves the bot actually receives messages (remove later if too noisy)
        log(f"📩 msg from {message.author} in {message.channel.id}: {message.content[:80]!r}")

        # DMs
        if message.guild is None and message.author.id != OWNER_ID:
            try:
                await message.reply("🔒 Direct messages are disabled for AI processing.")
            except discord.HTTPException:
                pass
            return

        # FIX: only treat as a command if it is a REAL command; otherwise fall through to AI
        if message.content.startswith(self.command_prefix):
            ctx = await self.get_context(message)
            if ctx.valid:
                await self.invoke(ctx)
                return

        if message.guild is None:
            return

        content_lower = message.content.lower().strip()
        if content_lower == "protect the faction":
            return

        is_gif = ("tenor.com" in content_lower or "giphy.com" in content_lower
                  or any(a.filename.lower().endswith('.gif') for a in message.attachments))

        # Pinged OR replying to one of the bot's messages
        is_pinged_or_replied = self.user.mentioned_in(message)
        if not is_pinged_or_replied and message.reference:
            replied_to = message.reference.resolved or message.reference.cached_message
            if replied_to is None and message.reference.message_id:
                try:
                    replied_to = await message.channel.fetch_message(message.reference.message_id)
                except Exception:
                    replied_to = None
            if replied_to is not None and getattr(replied_to, "author", None) == self.user:
                is_pinged_or_replied = True

        name_called = bool(NAME_PATTERN.search(message.content))
        should_reply = (message.channel.id == self.SPECIAL_CHANNEL_ID) or is_pinged_or_replied or name_called
        if not should_reply:
            return

        # Cooldown (now tells the user instead of failing silently)
        now = time.time()
        last = self.chat_cooldowns.get(message.author.id)
        if last is not None and now - last < 5:
            remaining = int(5 - (now - last)) + 1
            try:
                await message.reply(f"⏳ Please wait {remaining}s before sending another message.",
                                    delete_after=3, mention_author=False)
            except Exception:
                pass
            return
        self.chat_cooldowns[message.author.id] = now

        try:
            async with message.channel.typing():
                clean = (message.content
                         .replace(f'<@{self.user.id}>', '')
                         .replace(f'<@!{self.user.id}>', '')
                         .strip())
                if not clean:
                    if is_gif:
                        clean = "Scan this GIF asset I sent you!"
                    elif message.attachments:
                        clean = "Scan this asset!"
                    else:
                        clean = "Hello"

                attachment = None
                if message.attachments and self.session:
                    try:
                        att = message.attachments[0]
                        if att.size > MAX_ATTACHMENT_BYTES:
                            await message.reply("📦 That file is too big (max 10 MB).", mention_author=False)
                            return
                        if att.content_type:
                            async with self.session.get(att.url, headers=DEFAULT_HEADERS) as resp:
                                if resp.status == 200:
                                    attachment = {
                                        'mime_type': att.content_type.split(';')[0],
                                        'data': await resp.read(),
                                    }
                    except Exception as e:
                        log(f"Attachment download failed: {e}")

                answer = await self.get_gemini_response(clean, message.author.id, attachment)

                for i in range(0, len(answer), 1900):
                    await message.reply(answer[i:i + 1900], mention_author=False)

        except discord.errors.HTTPException as http_err:
            log(f"⚠️ Discord HTTP error while replying ({http_err.status}): {http_err}")
        except Exception as e:
            log(f"❌ on_message error: {e!r}")


# ==========================================
# 4. GATEWAY WITH RETRY / BACKOFF
# ==========================================
async def start_gateway():
    retry_delay = 60
    attempt = 0

    while True:
        attempt += 1
        log(f"🚀 Initializing Gateway Attempt {attempt}...")
        bot = EternityBot()

        @bot.command(name='ping')
        async def ping(ctx):
            await ctx.send(f"Pong! {round(bot.latency * 1000)}ms")

        @bot.command(name='sync')
        async def sync(ctx, spec: Optional[Literal["clear", "global"]] = None):
            if ctx.author.id != OWNER_ID or ctx.guild is None:
                return await ctx.send("Owner-only; run this command in a server.")
            if spec == "global":
                synced = await bot.tree.sync()
            else:
                if spec == "clear":
                    bot.tree.clear_commands(guild=ctx.guild)
                else:
                    bot.tree.copy_global_to(guild=ctx.guild)
                synced = await bot.tree.sync(guild=ctx.guild)
            await ctx.send(f"Synced {len(synced)} commands.")

        try:
            async with bot:
                await bot.start(DISCORD_TOKEN)
            log("✅ Bot shut down cleanly. Exiting loop.")
            break
        except discord.LoginFailure:
            log("❌ Invalid Discord token. Fix ETERNITY_TOKEN / DISCORD_TOKEN and redeploy.")
            break
        except discord.PrivilegedIntentsRequired:
            log("❌ Privileged intents missing! Enable MESSAGE CONTENT + SERVER MEMBERS intents "
                "in the Discord Developer Portal for THIS bot's application.")
            break
        except discord.errors.HTTPException as e:
            if e.status == 429:
                log(f"⚠️ Discord 429 rate limit (attempt {attempt}). Retrying in {retry_delay}s...")
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 900)
            else:
                log(f"❌ HTTP Error: {e}")
                await asyncio.sleep(15)
        except Exception as e:
            log(f"❌ Connection Error: {e}")
            await asyncio.sleep(15)


if __name__ == "__main__":
    asyncio.run(start_gateway())

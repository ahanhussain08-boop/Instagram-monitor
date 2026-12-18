# REVENANT MEDIA | DISCORD INSTAGRAM PUBLIC-AVAILABILITY MONITOR
# Render Build: pip install -r requirements.txt
# Render Start: python bot.py
# Render Environment: DISCORD_TOKEN=<Discord bot token>
#
# Discord Developer Portal:
# - Enable MESSAGE CONTENT INTENT only if you want !prefix commands.
# - Invite with OAuth2 scopes: bot + applications.commands.
#
# IMPORTANT:
# This bot checks whether a public Instagram URL responds. Instagram may block
# automated requests or return login/challenge pages. "Unavailable" is NOT proof
# of a ban or deletion; "Accessible" is NOT proof of account health. The bot
# cannot ban/unban accounts, submit appeals, or bypass Instagram restrictions.
# Monitor only public content you own or are authorized to track. Checks are
# deliberately rate-limited; this is not an Instagram scraping or mass-tracking tool.

import os
import re
import time
import sqlite3
import asyncio
import logging
import urllib.request
import urllib.error
from threading import Thread
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands, tasks
from flask import Flask

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
PREFIX = "!"
DB_PATH = os.getenv("DB_PATH", "revenant_media.db")
USER_LIMIT = 10
GLOBAL_LIMIT = 100
CHECK_INTERVAL_MINUTES = 15

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

# -------------------- FLASK HEALTH CHECK (RENDER WEB SERVICE) --------------------

app = Flask(__name__)

@app.get("/")
def home():
    return "Revenant Media Discord bot is alive!", 200

@app.get("/health")
def health():
    return {"status": "ok", "service": "Revenant Media"}, 200

def keep_alive():
    port = int(os.environ.get("PORT", "10000"))
    Thread(
        target=lambda: app.run(host="0.0.0.0", port=port, use_reloader=False),
        daemon=True
    ).start()

# -------------------- SQLITE STORAGE --------------------

def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS monitors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                guild_id INTEGER,
                kind TEXT NOT NULL,
                url TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'not_checked',
                last_checked REAL,
                created_at REAL NOT NULL,
                active INTEGER NOT NULL DEFAULT 1
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                user_id INTEGER PRIMARY KEY,
                notifications INTEGER NOT NULL DEFAULT 1
            )
        """)

def valid_instagram_url(value: str):
    value = value.strip()
    if not value.startswith(("https://", "http://")):
        value = "https://" + value
    match = re.match(r"^https?://(?:www\.)?instagram\.com/([A-Za-z0-9._-]+)/?(?:\?.*)?$", value, re.I)
    if not match:
        return None
    reserved = {"p", "reel", "reels", "stories", "explore", "accounts", "direct"}
    slug = match.group(1)
    if slug.lower() in reserved:
        return None
    return f"https://www.instagram.com/{slug}/"

def valid_content_url(value: str, kind: str):
    value = value.strip()
    if not value.startswith(("https://", "http://")):
        value = "https://" + value
    match = re.match(
        r"^https?://(?:www\.)?instagram\.com/(p|reel|reels)/([A-Za-z0-9_-]+)/?(?:\?.*)?$",
        value, re.I
    )
    if not match:
        return None
    path_kind = match.group(1).lower()
    if kind == "post" and path_kind != "p":
        return None
    if kind in ("reel", "verified") and path_kind not in ("reel", "reels"):
        return None
    return value.split("?")[0].rstrip("/") + "/"

def normalize_url(value: str, kind: str):
    if kind == "account":
        return valid_instagram_url(value)
    if kind in ("post", "reel", "post_delete", "verified"):
        if kind == "post_delete":
            return valid_content_url(value, "post")
        if kind == "verified":
            # Verification is a profile attribute; accept a profile URL.
            return valid_instagram_url(value)
        return valid_content_url(value, kind)
    return None

def add_monitor(user_id, guild_id, kind, url):
    with db() as con:
        user_count = con.execute(
            "SELECT COUNT(*) FROM monitors WHERE user_id=? AND active=1",
            (user_id,)
        ).fetchone()[0]
        total = con.execute(
            "SELECT COUNT(*) FROM monitors WHERE active=1"
        ).fetchone()[0]
        if user_count >= USER_LIMIT:
            return None, "limit_user"
        if total >= GLOBAL_LIMIT:
            return None, "limit_global"
        duplicate = con.execute(
            "SELECT id FROM monitors WHERE user_id=? AND url=? AND active=1",
            (user_id, url)
        ).fetchone()
        if duplicate:
            return None, "duplicate"
        cur = con.execute(
            """INSERT INTO monitors(user_id,guild_id,kind,url,created_at)
               VALUES(?,?,?,?,?)""",
            (user_id, guild_id, kind, url, time.time())
        )
        return cur.lastrowid, "ok"

def get_user_monitors(user_id):
    with db() as con:
        return con.execute(
            "SELECT * FROM monitors WHERE user_id=? AND active=1 ORDER BY id DESC",
            (user_id,)
        ).fetchall()

def get_monitor(monitor_id, user_id=None):
    with db() as con:
        if user_id is None:
            return con.execute(
                "SELECT * FROM monitors WHERE id=? AND active=1",
                (monitor_id,)
            ).fetchone()
        return con.execute(
            "SELECT * FROM monitors WHERE id=? AND user_id=? AND active=1",
            (monitor_id, user_id)
        ).fetchone()

def remove_monitor(monitor_id, user_id):
    with db() as con:
        cur = con.execute(
            "UPDATE monitors SET active=0 WHERE id=? AND user_id=? AND active=1",
            (monitor_id, user_id)
        )
        return cur.rowcount > 0

def save_state(monitor_id, state):
    with db() as con:
        con.execute(
            "UPDATE monitors SET state=?, last_checked=? WHERE id=?",
            (state, time.time(), monitor_id)
        )

def get_setting(user_id):
    with db() as con:
        row = con.execute(
            "SELECT notifications FROM settings WHERE user_id=?",
            (user_id,)
        ).fetchone()
        return True if row is None else bool(row["notifications"])

def set_setting(user_id, enabled):
    with db() as con:
        con.execute(
            """INSERT INTO settings(user_id,notifications) VALUES(?,?)
               ON CONFLICT(user_id) DO UPDATE SET notifications=excluded.notifications""",
            (user_id, int(enabled))
        )

# -------------------- PUBLIC URL CHECK --------------------

def check_public_url(url):
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; RevenantMediaStatusCheck/1.0)"}
    )
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            status = response.getcode()
            if status == 200:
                return "accessible", "The public URL responded successfully."
            if status in (404, 410):
                return "unavailable", f"The URL returned HTTP {status}."
            return "unknown", f"Instagram returned HTTP {status}; status is inconclusive."
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 410):
            return "unavailable", f"The URL returned HTTP {exc.code}."
        return "unknown", f"Instagram returned HTTP {exc.code}; it may be blocking automated checks."
    except Exception as exc:
        return "unknown", f"Could not verify the URL ({type(exc).__name__})."

async def perform_check(row):
    state, detail = await asyncio.to_thread(check_public_url, row["url"])
    save_state(row["id"], state)
    return state, detail

def status_label(state):
    return {
        "accessible": "🟢 Public URL responded",
        "unavailable": "🟠 URL unavailable",
        "unknown": "⚪ Unknown / check blocked",
        "not_checked": "⚪ Not checked yet"
    }.get(state, "⚪ Unknown")

def kind_label(kind):
    return {
        "account": "Account Monitor",
        "post": "Post Monitor",
        "reel": "Reel Monitor",
        "verified": "Verified-status Watch",
        "post_delete": "Post Availability Watcher"
    }.get(kind, kind.title())

def main_embed(user):
    monitors = get_user_monitors(user.id)
    embed = discord.Embed(
        title="REVENANT MEDIA",
        description=(
            f"Welcome, {user.mention}.\\n"
            "Instagram public-availability monitoring dashboard."
        ),
        color=discord.Color.from_rgb(105, 75, 190)
    )
    embed.add_field(name="Your active monitors", value=str(len(monitors)), inline=True)
    embed.add_field(name="Your monitor limit", value=f"{USER_LIMIT}", inline=True)
    embed.add_field(name="Check interval", value=f"{CHECK_INTERVAL_MINUTES} minutes", inline=True)
    embed.add_field(
        name="Monitoring types",
        value="Post • Account • Reel • Verified-status • Post availability",
        inline=False
    )
    embed.set_footer(text="Revenant Media • Public URL checks only")
    return embed

# -------------------- DISCORD UI --------------------

class AddMonitorModal(discord.ui.Modal):
    def __init__(self, kind):
        super().__init__(title=f"Add {kind_label(kind)}")
        self.kind = kind
        hint = "Instagram profile URL or username" if kind == "account" or kind == "verified" else "Public Instagram post/reel URL"
        self.target = discord.ui.TextInput(
            label=hint,
            placeholder="@username or https://www.instagram.com/...",
            max_length=250
        )
        self.add_item(self.target)

    async def on_submit(self, interaction: discord.Interaction):
        raw = str(self.target.value).strip()
        if raw.startswith("@") and self.kind in ("account", "verified"):
            raw = "https://www.instagram.com/" + raw[1:] + "/"
        url = normalize_url(raw, self.kind)
        if not url:
            await interaction.response.send_message(
                "That URL doesn't match the selected monitor type. Please submit a valid public Instagram URL.",
                ephemeral=True
            )
            return
        monitor_id, result = add_monitor(
            interaction.user.id,
            interaction.guild_id,
            self.kind,
            url
        )
        messages = {
            "limit_user": f"You have reached the limit of {USER_LIMIT} active monitors.",
            "limit_global": "The global monitor capacity is currently full.",
            "duplicate": "You are already monitoring that URL."
        }
        if result != "ok":
            await interaction.response.send_message(messages[result], ephemeral=True)
            return
        await interaction.response.send_message(
            f"✅ Added **{kind_label(self.kind)}**. Monitor ID: **#{monitor_id}**\\n"
            "The first status check will run during the next monitoring cycle. "
            "Use `/monitor check` to check it now.",
            ephemeral=True
        )

class MonitorTypeSelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(label="Account Monitor", value="account", description="Track public profile URL availability", emoji="👥"),
            discord.SelectOption(label="Post Monitor", value="post", description="Track a public post URL", emoji="🔗"),
            discord.SelectOption(label="Reel Monitor", value="reel", description="Track a public reel URL", emoji="🎬"),
            discord.SelectOption(label="Verified-status Watch", value="verified", description="Open profile for manual public verification review", emoji="✅"),
            discord.SelectOption(label="Post Availability Watcher", value="post_delete", description="Detect when a public post URL stops responding", emoji="🗑️")
        ]
        super().__init__(placeholder="Choose what you want to monitor...", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(AddMonitorModal(self.values[0]))

class MonitorTypeView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        self.add_item(MonitorTypeSelect())

class DashboardView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=300)

    @discord.ui.button(label="Add Monitor", emoji="➕", style=discord.ButtonStyle.success, row=0)
    async def add_monitor(self, interaction, button):
        await interaction.response.send_message(
            "Choose a monitoring type:", view=MonitorTypeView(), ephemeral=True
        )

    @discord.ui.button(label="My Monitors", emoji="📌", style=discord.ButtonStyle.primary, row=0)
    async def my_monitors(self, interaction, button):
        await send_monitor_list(interaction)

    @discord.ui.button(label="Check Status", emoji="🔎", style=discord.ButtonStyle.primary, row=1)
    async def check_status(self, interaction, button):
        rows = get_user_monitors(interaction.user.id)
        if not rows:
            await interaction.response.send_message("You have no monitors yet. Choose **Add Monitor** first.", ephemeral=True)
            return
        lines = [f"`#{r['id']}` — {kind_label(r['kind'])} — {status_label(r['state'])}" for r in rows[:20]]
        lines.append("\\nUse `/monitor check monitor_id:<ID>` to run a fresh check.")
        await interaction.response.send_message("\\n".join(lines), ephemeral=True)

    @discord.ui.button(label="Test Alert", emoji="🧪", style=discord.ButtonStyle.secondary, row=1)
    async def test_alert(self, interaction, button):
        embed = discord.Embed(
            title="🧪 TEST ALERT — NOT A REAL INCIDENT",
            description="This is a simulated Revenant Media notification. No Instagram account was checked or changed.",
            color=discord.Color.orange()
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="Watchers", emoji="👀", style=discord.ButtonStyle.secondary, row=2)
    async def watchers(self, interaction, button):
        rows = get_user_monitors(interaction.user.id)
        active = sum(1 for r in rows if r["state"] == "accessible")
        unavailable = sum(1 for r in rows if r["state"] == "unavailable")
        unknown = len(rows) - active - unavailable
        embed = discord.Embed(title="👀 YOUR WATCHERS", color=discord.Color.blurple())
        embed.add_field(name="Responding", value=str(active), inline=True)
        embed.add_field(name="Unavailable", value=str(unavailable), inline=True)
        embed.add_field(name="Unknown / unchecked", value=str(unknown), inline=True)
        embed.set_footer(text="These are URL response states, not ban determinations.")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="Webhook", emoji="🔗", style=discord.ButtonStyle.secondary, row=2)
    async def webhook(self, interaction, button):
        await interaction.response.send_message(
            "Webhook notifications are not configured in this build. "
            "For now, status results are available in your dashboard and `/monitor` commands.",
            ephemeral=True
        )

    @discord.ui.button(label="My Account", emoji="👤", style=discord.ButtonStyle.secondary, row=3)
    async def my_account(self, interaction, button):
        rows = get_user_monitors(interaction.user.id)
        embed = discord.Embed(title="👤 MY ACCOUNT", color=discord.Color.blurple())
        embed.add_field(name="Discord user", value=interaction.user.mention, inline=False)
        embed.add_field(name="User ID", value=str(interaction.user.id), inline=True)
        embed.add_field(name="Active monitors", value=f"{len(rows)}/{USER_LIMIT}", inline=True)
        embed.add_field(name="Notifications", value="Enabled" if get_setting(interaction.user.id) else "Disabled", inline=True)
        embed.add_field(name="Plan", value="Basic access (payment plans not connected)", inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="Settings", emoji="⚙️", style=discord.ButtonStyle.secondary, row=3)
    async def settings(self, interaction, button):
        await interaction.response.send_message(
            f"Monitoring interval: **{CHECK_INTERVAL_MINUTES} minutes**.\\n"
            "Use `/notifications on` or `/notifications off` to control status-change alerts.",
            ephemeral=True
        )

    @discord.ui.button(label="Help", emoji="❓", style=discord.ButtonStyle.secondary, row=4)
    async def help_button(self, interaction, button):
        await interaction.response.send_message(embed=help_embed(), ephemeral=True)

    @discord.ui.button(label="Developer", emoji="🤝", style=discord.ButtonStyle.secondary, row=4)
    async def developer(self, interaction, button):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Developer tools are restricted to server administrators.", ephemeral=True)
            return
        embed = discord.Embed(title="🤝 DEVELOPER PANEL", color=discord.Color.dark_purple())
        embed.add_field(name="Servers", value=str(len(bot.guilds)), inline=True)
        embed.add_field(name="Stored active monitors", value=str(count_all_monitors()), inline=True)
        embed.add_field(name="Check interval", value=f"{CHECK_INTERVAL_MINUTES} min", inline=True)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="Buy / Extend Access", emoji="💎", style=discord.ButtonStyle.primary, row=5)
    async def buy_access(self, interaction, button):
        await interaction.response.send_message(
            "Membership payments and automatic activation are not connected yet. "
            "Contact the server administrator for access information.",
            ephemeral=True
        )

async def send_monitor_list(interaction):
    rows = get_user_monitors(interaction.user.id)
    if not rows:
        await interaction.response.send_message(
            "📭 No active monitors. Select **Add Monitor** to begin.",
            ephemeral=True
        )
        return
    embed = discord.Embed(title="📌 MY MONITORS", color=discord.Color.blurple())
    for row in rows[:20]:
        checked = "Never" if not row["last_checked"] else datetime.fromtimestamp(row["last_checked"], timezone.utc).strftime("%d %b %Y %H:%M UTC")
        embed.add_field(
            name=f"#{row['id']} • {kind_label(row['kind'])}",
            value=f"{row['url']}\\n{status_label(row['state'])}\\nLast checked: {checked}",
            inline=False
        )
    if len(rows) > 20:
        embed.set_footer(text=f"Showing 20 of {len(rows)} monitors. Use /monitor list for the full list.")
    await interaction.response.send_message(embed=embed, ephemeral=True)

def help_embed():
    embed = discord.Embed(title="REVENANT MEDIA | HELP", color=discord.Color.blurple())
    embed.add_field(name="/dashboard", value="Open the interactive monitoring panel.", inline=False)
    embed.add_field(name="/monitor add", value="Add a public Instagram URL to monitoring.", inline=False)
    embed.add_field(name="/monitor list", value="List your monitors.", inline=False)
    embed.add_field(name="/monitor check", value="Run a one-time public URL check.", inline=False)
    embed.add_field(name="/monitor remove", value="Remove one of your monitors.", inline=False)
    embed.add_field(name="/notifications", value="Enable or disable status-change alerts.", inline=False)
    embed.add_field(name="Legacy prefix commands", value="`!ping`, `!help`, `!setup` (Message Content Intent required).", inline=False)
    embed.add_field(
        name="Accuracy note",
        value="Public URL checks cannot confirm bans, unbans, deletions, or account recovery. Instagram may block automated checks.",
        inline=False
    )
    embed.set_footer(text="REVENANT MEDIA")
    return embed

# -------------------- BOT + SLASH COMMANDS --------------------

class RevenantBot(commands.Bot):
    async def setup_hook(self):
        try:
            synced = await self.tree.sync()
            logging.info("Synced %d global application commands.", len(synced))
        except Exception:
            logging.exception("Slash command sync failed.")
        if not monitor_loop.is_running():
            monitor_loop.start()

intents = discord.Intents.default()
intents.message_content = True
bot = RevenantBot(command_prefix=PREFIX, intents=intents, help_command=None)

@bot.event
async def on_ready():
    logging.info("BOT ONLINE: %s | Servers: %s", bot.user, len(bot.guilds))
    await bot.change_presence(
        status=discord.Status.online,
        activity=discord.Game(name="Revenant Media | /dashboard")
    )

@bot.tree.command(name="dashboard", description="Open the Revenant Media monitoring dashboard.")
async def dashboard_command(interaction: discord.Interaction):
    await interaction.response.send_message(
        embed=main_embed(interaction.user),
        view=DashboardView(),
        ephemeral=True
    )

@bot.tree.command(name="help", description="Show Revenant Media commands.")
async def help_command(interaction: discord.Interaction):
    await interaction.response.send_message(embed=help_embed(), ephemeral=True)

@bot.tree.command(name="ping", description="Check bot latency.")
async def ping_command(interaction: discord.Interaction):
    await interaction.response.send_message(
        f"🏓 Pong! **{round(bot.latency * 1000)} ms**", ephemeral=True
    )

@bot.tree.command(name="notifications", description="Enable or disable your monitor alerts.")
@app_commands.describe(mode="Choose whether status-change alerts are enabled.")
@app_commands.choices(mode=[
    app_commands.Choice(name="On", value="on"),
    app_commands.Choice(name="Off", value="off")
])
async def notifications_command(interaction: discord.Interaction, mode: app_commands.Choice[str]):
    enabled = mode.value == "on"
    set_setting(interaction.user.id, enabled)
    await interaction.response.send_message(
        f"Monitor notifications **{'enabled' if enabled else 'disabled'}**.",
        ephemeral=True
    )

monitor_group = app_commands.Group(name="monitor", description="Manage your Instagram public-availability monitors.")

@monitor_group.command(name="add", description="Add a public Instagram URL to monitoring.")
@app_commands.describe(
    kind="What kind of public URL do you want to monitor?",
    url="Instagram username or public profile/post/reel URL."
)
@app_commands.choices(kind=[
    app_commands.Choice(name="Account", value="account"),
    app_commands.Choice(name="Post", value="post"),
    app_commands.Choice(name="Reel", value="reel"),
    app_commands.Choice(name="Verified-status watch (profile)", value="verified"),
    app_commands.Choice(name="Post availability watcher", value="post_delete")
])
async def monitor_add(interaction: discord.Interaction, kind: app_commands.Choice[str], url: str):
    raw = url.strip()
    if raw.startswith("@") and kind.value in ("account", "verified"):
        raw = "https://www.instagram.com/" + raw[1:] + "/"
    normalized = normalize_url(raw, kind.value)
    if not normalized:
        await interaction.response.send_message(
            "Invalid URL for that monitor type. Please use a public Instagram profile, post, or reel URL.",
            ephemeral=True
        )
        return
    monitor_id, result = add_monitor(interaction.user.id, interaction.guild_id, kind.value, normalized)
    if result != "ok":
        messages = {
            "limit_user": f"You reached your limit of {USER_LIMIT} active monitors.",
            "limit_global": "The global monitor capacity is full.",
            "duplicate": "That URL is already in your monitor list."
        }
        await interaction.response.send_message(messages[result], ephemeral=True)
        return
    await interaction.response.send_message(
        f"✅ Added **{kind_label(kind.value)}** as monitor **#{monitor_id}**. "
        "Use `/monitor check` for a one-time check.",
        ephemeral=True
    )

@monitor_group.command(name="list", description="List your active monitors.")
async def monitor_list(interaction: discord.Interaction):
    await send_monitor_list(interaction)

@monitor_group.command(name="remove", description="Remove one of your monitors.")
@app_commands.describe(monitor_id="The monitor ID shown in /monitor list.")
async def monitor_remove(interaction: discord.Interaction, monitor_id: int):
    if remove_monitor(monitor_id, interaction.user.id):
        await interaction.response.send_message(f"🗑️ Removed monitor **#{monitor_id}**.", ephemeral=True)
    else:
        await interaction.response.send_message("Monitor not found in your active list.", ephemeral=True)

@monitor_group.command(name="check", description="Run a one-time public URL availability check.")
@app_commands.describe(monitor_id="The monitor ID shown in /monitor list.")
async def monitor_check(interaction: discord.Interaction, monitor_id: int):
    row = get_monitor(monitor_id, interaction.user.id)
    if not row:
        await interaction.response.send_message("Monitor not found in your active list.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    state, detail = await perform_check(row)
    embed = discord.Embed(
        title=f"REVENANT MEDIA • MONITOR #{monitor_id}",
        description=f"**{status_label(state)}**\\n{detail}",
        color=discord.Color.green() if state == "accessible" else discord.Color.orange() if state == "unavailable" else discord.Color.light_grey()
    )
    embed.add_field(name="Type", value=kind_label(row["kind"]), inline=True)
    embed.add_field(name="URL", value=row["url"], inline=False)
    embed.set_footer(text="This is a URL response check, not an Instagram ban/unban determination.")
    await interaction.followup.send(embed=embed, ephemeral=True)

bot.tree.add_command(monitor_group)

@bot.tree.command(name="setup", description="Create the basic Revenant Media server layout (Administrator only).")
@app_commands.checks.has_permissions(administrator=True)
async def setup_command(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("Use this command inside a server.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    layouts = {
        "START HERE": ["welcome", "rules", "announcements"],
        "CUSTOMER SUPPORT": ["tickets", "purchase-info", "access-help"],
        "PREMIUM AREA": ["premium-chat", "premium-updates"]
    }
    created = 0
    for category_name, channel_names in layouts.items():
        category = discord.utils.get(interaction.guild.categories, name=category_name)
        if category is None:
            category = await interaction.guild.create_category(category_name)
            created += 1
        existing = {channel.name for channel in category.text_channels}
        for channel_name in channel_names:
            if channel_name not in existing:
                await interaction.guild.create_text_channel(channel_name, category=category)
                created += 1
    await interaction.followup.send(f"✅ Setup complete. Created {created} categories/channels.", ephemeral=True)

@setup_command.error
async def setup_error(interaction: discord.Interaction, error):
    message = "You need Administrator permission to use `/setup`."
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)

# -------------------- MONITORING LOOP --------------------

def count_all_monitors():
    with db() as con:
        return con.execute("SELECT COUNT(*) FROM monitors WHERE active=1").fetchone()[0]

@tasks.loop(minutes=CHECK_INTERVAL_MINUTES)
async def monitor_loop():
    with db() as con:
        rows = con.execute(
            "SELECT * FROM monitors WHERE active=1 ORDER BY last_checked ASC LIMIT 10"
        ).fetchall()
    for row in rows:
        old_state = row["state"]
        state, detail = await perform_check(row)
        if state != old_state and old_state != "not_checked":
            if get_setting(row["user_id"]):
                try:
                    user = await bot.fetch_user(row["user_id"])
                    embed = discord.Embed(
                        title=f"📡 Monitor update • #{row['id']}",
                        description=f"{status_label(old_state)} → **{status_label(state)}**\\n{detail}",
                        color=discord.Color.blurple()
                    )
                    embed.add_field(name="Monitored URL", value=row["url"], inline=False)
                    embed.set_footer(text="URL availability change only; not proof of a ban or recovery.")
                    await user.send(embed=embed)
                except Exception:
                    logging.info("Could not DM monitor update to user %s", row["user_id"])
        await asyncio.sleep(2)

@monitor_loop.before_loop
async def before_monitor_loop():
    await bot.wait_until_ready()

# -------------------- PREFIX COMPATIBILITY --------------------

@bot.command()
async def ping(ctx):
    await ctx.reply(f"🏓 Pong! Latency: {round(bot.latency * 1000)} ms")

@bot.command(name="help")
async def prefix_help(ctx):
    await ctx.reply(embed=help_embed())

@bot.command(name="setup")
@commands.has_permissions(administrator=True)
async def prefix_setup(ctx):
    if ctx.guild is None:
        await ctx.reply("Use this command inside a server.")
        return
    layouts = {
        "START HERE": ["welcome", "rules", "announcements"],
        "CUSTOMER SUPPORT": ["tickets", "purchase-info", "access-help"],
        "PREMIUM AREA": ["premium-chat", "premium-updates"]
    }
    created = 0
    for category_name, channel_names in layouts.items():
        category = discord.utils.get(ctx.guild.categories, name=category_name)
        if category is None:
            category = await ctx.guild.create_category(category_name)
            created += 1
        existing = {channel.name for channel in category.text_channels}
        for channel_name in channel_names:
            if channel_name not in existing:
                await ctx.guild.create_text_channel(channel_name, category=category)
                created += 1
    await ctx.reply(f"✅ Setup complete. Created {created} categories/channels.")

@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.MissingPermissions):
        await ctx.reply("You need Administrator permission.")
        return
    logging.error("Prefix command error: %s", error)
    await ctx.reply("Something went wrong. Check the Render logs.")

# -------------------- START --------------------

async def main():
    if not TOKEN:
        raise RuntimeError("Missing DISCORD_TOKEN environment variable. Add it in Render -> Environment.")
    init_db()
    keep_alive()
    async with bot:
        await bot.start(TOKEN)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("Revenant Media stopped.")
    except Exception:
        logging.exception("Revenant Media crashed.")
        raise

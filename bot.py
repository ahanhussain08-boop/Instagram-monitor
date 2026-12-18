"""
REVENANT MEDIA — Discord Instagram Account Monitor
---------------------------------------------------
Render:
  Build command: pip install -r requirements.txt
  Start command: python bot.py

Environment variables:
  DISCORD_TOKEN  Required Discord bot token
  PORT           Optional; Render supplies this automatically
  DB_PATH        Optional SQLite path (default: revenant_media.db)

Important:
- Instagram status checks only estimate public profile accessibility.
- They cannot prove an account was banned, unbanned, or restored.
- Ban/restoration timestamps are recorded manually by authorized staff.
"""

import os
import re
import time
import sqlite3
import asyncio
import logging
import urllib.request
import urllib.error
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands
from flask import Flask
from threading import Thread

# ---------------- CONFIG ----------------

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "revenant_media.db")
PORT = int(os.environ.get("PORT", "10000"))
MAX_MONITORS_PER_USER = 30

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)
log = logging.getLogger("revenant-media")

# ---------------- RENDER HEALTH SERVER ----------------

app = Flask(__name__)

@app.get("/")
def home():
    return "Revenant Media Discord bot is alive.", 200

@app.get("/health")
def health():
    return {"status": "ok"}, 200

def keep_alive():
    Thread(
        target=lambda: app.run(host="0.0.0.0", port=PORT, use_reloader=False),
        daemon=True
    ).start()

# ---------------- DATABASE ----------------

def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                owner_id INTEGER NOT NULL,
                username TEXT NOT NULL COLLATE NOCASE,
                profile_url TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'Unknown',
                checked_at REAL,
                created_at REAL NOT NULL,
                UNIQUE(guild_id, owner_id, username)
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                username TEXT NOT NULL COLLATE NOCASE,
                event_type TEXT NOT NULL,
                event_at REAL NOT NULL,
                operator_id INTEGER NOT NULL,
                note TEXT DEFAULT ''
            )
        """)

def normalize_username(value: str):
    value = value.strip()
    if value.startswith(("https://", "http://")):
        match = re.match(
            r"^https?://(?:www\.)?instagram\.com/([A-Za-z0-9._]+)/?(?:\?.*)?$",
            value,
            re.IGNORECASE
        )
        if not match:
            return None
        value = match.group(1)
    value = value.lstrip("@")
    if not re.fullmatch(r"[A-Za-z0-9._]{1,30}", value):
        return None
    if value.lower() in {
        "p", "reel", "reels", "stories", "explore",
        "accounts", "direct", "about", "developer"
    }:
        return None
    return value

def get_account(guild_id: int, username: str):
    with db() as con:
        return con.execute(
            """SELECT * FROM accounts
               WHERE guild_id=? AND username=? COLLATE NOCASE
               ORDER BY id LIMIT 1""",
            (guild_id, username)
        ).fetchone()

def add_account(guild_id: int, owner_id: int, username: str):
    with db() as con:
        count = con.execute(
            "SELECT COUNT(*) FROM accounts WHERE guild_id=? AND owner_id=?",
            (guild_id, owner_id)
        ).fetchone()[0]
        if count >= MAX_MONITORS_PER_USER:
            return "limit"
        try:
            con.execute(
                """INSERT INTO accounts
                   (guild_id, owner_id, username, profile_url, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    guild_id, owner_id, username,
                    f"https://www.instagram.com/{username}/", time.time()
                )
            )
            return "ok"
        except sqlite3.IntegrityError:
            return "duplicate"

def fmt_time(timestamp):
    if not timestamp:
        return "Not recorded"
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%d %b %Y • %I:%M:%S %p UTC")

def duration_text(seconds):
    seconds = max(0, int(seconds))
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    parts.append(f"{seconds}s")
    return " ".join(parts)

def record_event(guild_id, username, event_type, operator_id, note=""):
    with db() as con:
        con.execute(
            """INSERT INTO events
               (guild_id, username, event_type, event_at, operator_id, note)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (guild_id, username, event_type, time.time(), operator_id, note[:300])
        )

def latest_event(guild_id, username, event_type):
    with db() as con:
        return con.execute(
            """SELECT * FROM events
               WHERE guild_id=? AND username=? COLLATE NOCASE AND event_type=?
               ORDER BY event_at DESC LIMIT 1""",
            (guild_id, username, event_type)
        ).fetchone()

# ---------------- PROFILE CHECK ----------------

def check_profile(url):
    """
    Conservative public-page check.

    Instagram frequently returns HTTP 200 for login/challenge pages, so a 200
    response alone must NEVER be treated as proof that an account is active.
    """
    username_match = re.search(r"instagram\.com/([^/?#]+)/?", url, re.IGNORECASE)
    username = username_match.group(1).lower() if username_match else ""

    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 Chrome/122.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml"
        }
    )

    unavailable_markers = (
        "sorry, this page isn't available",
        "sorry, this page isn't available.",
        "the link you followed may be broken",
        "the page may have been removed",
        "profile isn't available",
        "this account is not available",
    )
    login_markers = (
        "login to instagram",
        "log in to instagram",
        "accounts/login",
        "challenge_required",
        "consent_required",
    )

    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            status_code = response.status
            body = response.read(1_500_000).decode("utf-8", errors="ignore").lower()

        if any(marker in body for marker in unavailable_markers):
            return (
                "Cooked 💨 (unconfirmed)",
                "Instagram's returned page says the profile is unavailable. "
                "This does not prove the account was banned."
            )

        if any(marker in body for marker in login_markers):
            return (
                "Unknown",
                "Instagram returned a login/challenge page (HTTP 200). "
                "The account status cannot be verified by this check."
            )

        # Require the requested username to appear in profile-specific page data.
        profile_evidence = (
            f'"username":"{username}"' in body
            or f'"username": "{username}"' in body
            or f'instagram.com/{username}/' in body
        )
        generic_error = any(
            marker in body for marker in (
                "please wait a few minutes",
                "try again later",
                "rate limit",
                "something went wrong",
            )
        )

        if status_code == 200 and profile_evidence and not generic_error:
            return (
                "Active",
                "The response contains profile-specific public-page data. "
                "This is an availability estimate, not an account-standing check."
            )

        return (
            "Unknown",
            "Instagram returned HTTP 200, but no reliable profile evidence was found. "
            "It may be a login page, a restricted response, or an anti-bot page."
        )

    except urllib.error.HTTPError as exc:
        if exc.code in (404, 410):
            return (
                "Cooked 💨 (unconfirmed)",
                f"Instagram returned HTTP {exc.code}. This indicates unavailability, "
                "not confirmed ban status."
            )
        if exc.code in (401, 403, 429):
            return (
                "Unknown",
                f"Instagram returned HTTP {exc.code}; access may be restricted or rate-limited."
            )
        return "Unknown", f"Instagram returned HTTP {exc.code}; status is inconclusive."

    except Exception as exc:
        return "Unknown", f"Check inconclusive: {type(exc).__name__}."

async def run_profile_check(row):
    status, detail = await asyncio.to_thread(check_profile, row["profile_url"])
    with db() as con:
        con.execute(
            "UPDATE accounts SET status=?, checked_at=? WHERE id=?",
            (status, time.time(), row["id"])
        )
    return status, detail

def status_color(status):
    if status == "Active":
        return discord.Color.green()
    if status.startswith("Cooked"):
        return discord.Color.orange()
    return discord.Color.light_grey()

def status_embed(username, status, detail=None):
    embed = discord.Embed(
        title="📸 INSTAGRAM ACCOUNT STATUS",
        description=f"**Target:** @{username}\n**Status:** {status}",
        color=status_color(status)
    )
    embed.add_field(
        name="Profile",
        value=f"https://www.instagram.com/{username}/",
        inline=False
    )
    if detail:
        embed.add_field(name="Check details", value=detail, inline=False)
    embed.set_footer(
        text="Revenant Media • Availability estimate only; ban/unban is not verified"
    )
    return embed

# ---------------- SINGLE MAIN BUTTON ----------------

class AddAccountModal(discord.ui.Modal, title="Instagram Accounts Monitor"):
    username = discord.ui.TextInput(
        label="Instagram username or profile link",
        placeholder="@username",
        max_length=250
    )

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "Use this feature inside a server.", ephemeral=True
            )
            return

        username = normalize_username(str(self.username))
        if not username:
            await interaction.response.send_message(
                "❌ Please enter a valid Instagram username or profile URL.",
                ephemeral=True
            )
            return

        result = add_account(interaction.guild_id, interaction.user.id, username)
        if result == "limit":
            await interaction.response.send_message(
                f"You can add up to {MAX_MONITORS_PER_USER} accounts.",
                ephemeral=True
            )
            return
        if result == "duplicate":
            await interaction.response.send_message(
                "That account is already in your monitor list.",
                ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        row = get_account(interaction.guild_id, username)
        status, detail = await run_profile_check(row)
        await interaction.followup.send(
            embed=status_embed(username, status, detail),
            ephemeral=True
        )

class MonitorPanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Instagram Accounts Monitor",
        emoji="📸",
        style=discord.ButtonStyle.primary,
        custom_id="revenant:instagram_accounts_monitor"
    )
    async def monitor_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await interaction.response.send_modal(AddAccountModal())

# ---------------- BOT + SLASH COMMANDS ----------------

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)

monitor_group = app_commands.Group(
    name="monitor",
    description="Manage Instagram account availability monitors"
)

@monitor_group.command(name="add", description="Add an Instagram account to monitoring")
@app_commands.describe(username="Instagram username or profile URL")
async def monitor_add(interaction: discord.Interaction, username: str):
    if interaction.guild_id is None:
        await interaction.response.send_message("Use this command in a server.", ephemeral=True)
        return
    clean = normalize_username(username)
    if not clean:
        await interaction.response.send_message("Invalid Instagram username or URL.", ephemeral=True)
        return
    result = add_account(interaction.guild_id, interaction.user.id, clean)
    if result == "limit":
        await interaction.response.send_message(
            f"Monitor limit reached ({MAX_MONITORS_PER_USER}).", ephemeral=True
        )
        return
    if result == "duplicate":
        await interaction.response.send_message("Already monitoring that account.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    row = get_account(interaction.guild_id, clean)
    status, detail = await run_profile_check(row)
    await interaction.followup.send(embed=status_embed(clean, status, detail), ephemeral=True)

@monitor_group.command(name="list", description="List your monitored Instagram accounts")
async def monitor_list(interaction: discord.Interaction):
    if interaction.guild_id is None:
        await interaction.response.send_message("Use this command in a server.", ephemeral=True)
        return
    with db() as con:
        rows = con.execute(
            """SELECT username, status, checked_at FROM accounts
               WHERE guild_id=? AND owner_id=? ORDER BY created_at DESC LIMIT 30""",
            (interaction.guild_id, interaction.user.id)
        ).fetchall()
    if not rows:
        await interaction.response.send_message("You have no monitored accounts yet.", ephemeral=True)
        return
    lines = [
        f"**@{r['username']}** — {r['status']}  ·  Last check: {fmt_time(r['checked_at'])}"
        for r in rows
    ]
    embed = discord.Embed(
        title="📋 YOUR INSTAGRAM MONITORS",
        description="\n".join(lines),
        color=discord.Color.blurple()
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)

@monitor_group.command(name="check", description="Check one of your monitored accounts")
@app_commands.describe(username="Instagram username")
async def monitor_check(interaction: discord.Interaction, username: str):
    if interaction.guild_id is None:
        await interaction.response.send_message("Use this command in a server.", ephemeral=True)
        return
    clean = normalize_username(username)
    if not clean:
        await interaction.response.send_message("Invalid username.", ephemeral=True)
        return
    with db() as con:
        row = con.execute(
            """SELECT * FROM accounts
               WHERE guild_id=? AND owner_id=? AND username=? COLLATE NOCASE""",
            (interaction.guild_id, interaction.user.id, clean)
        ).fetchone()
    if not row:
        await interaction.response.send_message("That account is not in your monitor list.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    status, detail = await run_profile_check(row)
    await interaction.followup.send(embed=status_embed(clean, status, detail), ephemeral=True)

@monitor_group.command(name="remove", description="Remove one of your monitored accounts")
@app_commands.describe(username="Instagram username")
async def monitor_remove(interaction: discord.Interaction, username: str):
    if interaction.guild_id is None:
        await interaction.response.send_message("Use this command in a server.", ephemeral=True)
        return
    clean = normalize_username(username)
    if not clean:
        await interaction.response.send_message("Invalid username.", ephemeral=True)
        return
    with db() as con:
        cur = con.execute(
            """DELETE FROM accounts
               WHERE guild_id=? AND owner_id=? AND username=? COLLATE NOCASE""",
            (interaction.guild_id, interaction.user.id, clean)
        )
    if cur.rowcount:
        await interaction.response.send_message(f"Removed **@{clean}** from your monitors.", ephemeral=True)
    else:
        await interaction.response.send_message("Account not found in your monitor list.", ephemeral=True)

bot.tree.add_command(monitor_group)

# Manual staff records for ban/disable and restoration timestamps.
# These commands do NOT contact Instagram or perform account actions.

def staff_only():
    return app_commands.checks.has_permissions(manage_guild=True)

@app_commands.command(name="ban_record", description="Manually record when an account was reported disabled/banned")
@app_commands.describe(username="Instagram username", note="Optional case note")
@staff_only()
async def ban_record(interaction: discord.Interaction, username: str, note: str = ""):
    if interaction.guild_id is None:
        await interaction.response.send_message("Use this command in a server.", ephemeral=True)
        return
    clean = normalize_username(username)
    if not clean:
        await interaction.response.send_message("Invalid username.", ephemeral=True)
        return
    record_event(interaction.guild_id, clean, "ban", interaction.user.id, note)
    embed = discord.Embed(
        title="📝 BAN/DISABLE TIME RECORDED",
        description=f"**Target:** @{clean}\n**Recorded at:** {fmt_time(time.time())}\n**By:** {interaction.user.mention}",
        color=discord.Color.orange()
    )
    embed.set_footer(text="Manual staff record — not verified by Instagram.")
    await interaction.response.send_message(embed=embed, ephemeral=True)

@app_commands.command(name="restore_record", description="Manually record when an account became accessible again")
@app_commands.describe(username="Instagram username", note="Optional case note")
@staff_only()
async def restore_record(interaction: discord.Interaction, username: str, note: str = ""):
    if interaction.guild_id is None:
        await interaction.response.send_message("Use this command in a server.", ephemeral=True)
        return
    clean = normalize_username(username)
    if not clean:
        await interaction.response.send_message("Invalid username.", ephemeral=True)
        return
    ban = latest_event(interaction.guild_id, clean, "ban")
    restored_at = time.time()
    record_event(interaction.guild_id, clean, "restore", interaction.user.id, note)
    if ban:
        tat = duration_text(restored_at - ban["event_at"])
        banned_at = fmt_time(ban["event_at"])
    else:
        tat = "Unavailable — no earlier ban/disable record found."
        banned_at = "Not recorded"
    embed = discord.Embed(
        title="🟢 ACCOUNT RESTORED",
        description=(
            f"**Target:** @{clean}\n"
            f"**By:** {interaction.user.mention}\n\n"
            f"**Banned at:** {banned_at}\n"
            f"**Restored at:** {fmt_time(restored_at)}\n"
            f"**TAT:** {tat}"
        ),
        color=discord.Color.green()
    )
    embed.set_footer(text="Restoration time is a manual staff record.")
    await interaction.response.send_message(embed=embed)

@app_commands.command(name="tat", description="Show turnaround time from recorded ban to restoration")
@app_commands.describe(username="Instagram username")
@staff_only()
async def tat_command(interaction: discord.Interaction, username: str):
    if interaction.guild_id is None:
        await interaction.response.send_message("Use this command in a server.", ephemeral=True)
        return
    clean = normalize_username(username)
    if not clean:
        await interaction.response.send_message("Invalid username.", ephemeral=True)
        return
    ban = latest_event(interaction.guild_id, clean, "ban")
    restore = latest_event(interaction.guild_id, clean, "restore")
    if not ban or not restore or restore["event_at"] < ban["event_at"]:
        await interaction.response.send_message(
            f"No complete ban/restoration pair found for **@{clean}**.", ephemeral=True
        )
        return
    embed = discord.Embed(
        title="⏱️ TURNAROUND TIME",
        description=(
            f"**Target:** @{clean}\n"
            f"**Banned at:** {fmt_time(ban['event_at'])}\n"
            f"**Restored at:** {fmt_time(restore['event_at'])}\n"
            f"**TAT:** {duration_text(restore['event_at'] - ban['event_at'])}"
        ),
        color=discord.Color.blurple()
    )
    embed.set_footer(text="Calculated from manually recorded timestamps.")
    await interaction.response.send_message(embed=embed, ephemeral=True)

@app_commands.command(name="history", description="Show recent manually recorded events for an account")
@app_commands.describe(username="Instagram username")
@staff_only()
async def history_command(interaction: discord.Interaction, username: str):
    if interaction.guild_id is None:
        await interaction.response.send_message("Use this command in a server.", ephemeral=True)
        return
    clean = normalize_username(username)
    if not clean:
        await interaction.response.send_message("Invalid username.", ephemeral=True)
        return
    with db() as con:
        rows = con.execute(
            """SELECT event_type, event_at, operator_id, note FROM events
               WHERE guild_id=? AND username=? COLLATE NOCASE
               ORDER BY event_at DESC LIMIT 10""",
            (interaction.guild_id, clean)
        ).fetchall()
    if not rows:
        await interaction.response.send_message(f"No history found for **@{clean}**.", ephemeral=True)
        return
    lines = []
    for row in rows:
        label = "Ban/disable recorded" if row["event_type"] == "ban" else "Restoration recorded"
        line = f"• **{label}** — {fmt_time(row['event_at'])} — <@{row['operator_id']}>"
        if row["note"]:
            line += f"\n  Note: {row['note']}"
        lines.append(line)
    embed = discord.Embed(
        title=f"📜 HISTORY — @{clean}",
        description="\n".join(lines),
        color=discord.Color.blurple()
    )
    embed.set_footer(text="Manual staff records.")
    await interaction.response.send_message(embed=embed, ephemeral=True)

@app_commands.command(name="report", description="Generate a restoration report for an account")
@app_commands.describe(username="Instagram username")
@staff_only()
async def report_command(interaction: discord.Interaction, username: str):
    if interaction.guild_id is None:
        await interaction.response.send_message("Use this command in a server.", ephemeral=True)
        return
    clean = normalize_username(username)
    if not clean:
        await interaction.response.send_message("Invalid username.", ephemeral=True)
        return
    ban = latest_event(interaction.guild_id, clean, "ban")
    restore = latest_event(interaction.guild_id, clean, "restore")
    if not ban or not restore or restore["event_at"] < ban["event_at"]:
        await interaction.response.send_message(
            f"No complete restoration record found for **@{clean}**.", ephemeral=True
        )
        return
    embed = discord.Embed(
        title="REVENANT MEDIA — ACCOUNT RESTORED",
        description=(
            f"**Target:** @{clean}\n"
            f"**By:** <@{restore['operator_id']}>\n"
            f"**Banned at:** {fmt_time(ban['event_at'])}\n"
            f"**Restored at:** {fmt_time(restore['event_at'])}\n"
            f"**TAT:** {duration_text(restore['event_at'] - ban['event_at'])}"
        ),
        color=discord.Color.green()
    )
    embed.set_footer(text="REVENANT MEDIA • Manually recorded case report")
    await interaction.response.send_message(embed=embed)

bot.tree.add_command(ban_record)
bot.tree.add_command(restore_record)
bot.tree.add_command(tat_command)
bot.tree.add_command(history_command)
bot.tree.add_command(report_command)

@bot.tree.command(name="dashboard", description="Post the Revenant Media Instagram monitor button")
@app_commands.checks.has_permissions(manage_guild=True)
async def dashboard(interaction: discord.Interaction):
    embed = discord.Embed(
        title="REVENANT MEDIA",
        description=(
            "📸 **Instagram Accounts Monitor**\n"
            "Add an Instagram username to check public profile availability.\n\n"
            "🟢 Active — profile appears accessible\n"
            "💨 Cooked — profile appears unavailable\n"
            "⚪ Unknown — status could not be confirmed"
        ),
        color=discord.Color.blurple()
    )
    embed.set_footer(text="Public availability checks do not confirm bans or unbans.")
    await interaction.response.send_message(embed=embed, view=MonitorPanel())

@bot.tree.command(name="help", description="Show Revenant Media commands")
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(
        title="REVENANT MEDIA — COMMANDS",
        description=(
            "**Monitor commands**\n"
            "`/dashboard` — Post the single monitor button\n"
            "`/monitor add` — Add an account\n"
            "`/monitor list` — List your accounts\n"
            "`/monitor check` — Check an account\n"
            "`/monitor remove` — Remove an account\n\n"
            "**Staff commands (Manage Server permission)**\n"
            "`/ban_record` — Record ban/disable time\n"
            "`/restore_record` — Record restoration time and calculate TAT\n"
            "`/tat` — View TAT\n"
            "`/history` — View case history\n"
            "`/report` — Generate restoration report"
        ),
        color=discord.Color.blurple()
    )
    embed.set_footer(text="Ban/restoration events are manual staff records.")
    await interaction.response.send_message(embed=embed, ephemeral=True)

@bot.event
async def on_ready():
    log.info("Logged in as %s (%s)", bot.user, bot.user.id)
    if not getattr(bot, "_synced", False):
        try:
            synced = await bot.tree.sync()
            log.info("Synced %s application commands.", len(synced))
            bot._synced = True
        except Exception:
            log.exception("Failed to sync application commands.")
    bot.add_view(MonitorPanel())

@bot.event
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        message = "You need **Manage Server** permission to use this staff command."
    else:
        log.exception("Application command error", exc_info=error)
        message = "Something went wrong. Check the Render logs."
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        pass

async def main():
    if not TOKEN:
        raise RuntimeError(
            "Missing DISCORD_TOKEN environment variable. "
            "Add DISCORD_TOKEN in Render → Environment."
        )
    init_db()
    keep_alive()
    async with bot:
        await bot.start(TOKEN)

if __name__ == "__main__":
    asyncio.run(main())

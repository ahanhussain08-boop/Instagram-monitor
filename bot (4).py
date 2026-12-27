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

Upgrade notes:
- Periodic availability checks run every 30 minutes (conservative polling).
- Configure alerts with /monitor alerts.
- Staff cases use unique case IDs, so each TAT is paired correctly.
- Slash commands defer before database/network work to avoid Discord interaction timeouts.\n- SQLite connections are closed after each operation.\n- Instagram public-page responses remain estimates, not ban verification.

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
from contextlib import contextmanager

import discord
from discord import app_commands
from discord.ext import commands, tasks
from flask import Flask
from threading import Thread

# ---------------- CONFIG ----------------

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "revenant_media.db")
PORT = int(os.environ.get("PORT", "10000"))
MAX_MONITORS_PER_USER = 30
AUTO_CHECK_MINUTES = 30  # conservative polling interval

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

@contextmanager
def db():
    """Open a short-lived SQLite connection and always close it."""
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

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
        con.execute("""
            CREATE TABLE IF NOT EXISTS guild_settings (
                guild_id INTEGER PRIMARY KEY,
                alert_channel_id INTEGER
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS cases (
                case_id TEXT PRIMARY KEY,
                guild_id INTEGER NOT NULL,
                username TEXT NOT NULL COLLATE NOCASE,
                opened_at REAL NOT NULL,
                opened_by INTEGER NOT NULL,
                opened_note TEXT DEFAULT '',
                restored_at REAL,
                restored_by INTEGER,
                restored_note TEXT DEFAULT ''
            )
        """)
        # Safe, additive migrations for databases created by earlier versions.
        columns = {row[1] for row in con.execute("PRAGMA table_info(accounts)").fetchall()}
        if "last_detail" not in columns:
            con.execute("ALTER TABLE accounts ADD COLUMN last_detail TEXT DEFAULT ''")
        event_columns = {row[1] for row in con.execute("PRAGMA table_info(events)").fetchall()}
        if "case_id" not in event_columns:
            con.execute("ALTER TABLE events ADD COLUMN case_id TEXT")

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

def open_case(guild_id, username, operator_id, note=""):
    import uuid
    case_id = uuid.uuid4().hex[:10].upper()
    now = time.time()
    with db() as con:
        con.execute(
            "INSERT INTO cases(case_id,guild_id,username,opened_at,opened_by,opened_note) VALUES(?,?,?,?,?,?)",
            (case_id, guild_id, username, now, operator_id, note[:300])
        )
        con.execute(
            "INSERT INTO events(guild_id,username,event_type,event_at,operator_id,note,case_id) VALUES(?,?,?,?,?,?,?)",
            (guild_id, username, "ban", now, operator_id, note[:300], case_id)
        )
    return case_id, now

def close_open_case(guild_id, username, operator_id, note=""):
    now = time.time()
    with db() as con:
        case = con.execute(
            "SELECT * FROM cases WHERE guild_id=? AND username=? COLLATE NOCASE AND restored_at IS NULL ORDER BY opened_at DESC LIMIT 1",
            (guild_id, username)
        ).fetchone()
        if not case:
            return None
        con.execute(
            "UPDATE cases SET restored_at=?, restored_by=?, restored_note=? WHERE case_id=?",
            (now, operator_id, note[:300], case["case_id"])
        )
        con.execute(
            "INSERT INTO events(guild_id,username,event_type,event_at,operator_id,note,case_id) VALUES(?,?,?,?,?,?,?)",
            (guild_id, username, "restore", now, operator_id, note[:300], case["case_id"])
        )
    return dict(case), now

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
            "UPDATE accounts SET status=?, checked_at=?, last_detail=? WHERE id=?",
            (status, time.time(), detail[:500], row["id"])
        )
    return status, detail

def status_color(status):
    if status == "Active":
        return discord.Color.green()
    if status.startswith("Cooked"):
        return discord.Color.orange()
    return discord.Color.light_grey()

def status_embed(username, status, detail=None, started_at=None, checked_at=None):
    embed = discord.Embed(
        title="📸 REVENANT MEDIA — INSTAGRAM MONITOR",
        description=f"**Target:** @{username}\n**Status:** {status}\n**Monitoring:** Watching",
        color=status_color(status)
    )
    if started_at:
        embed.add_field(name="Started", value=fmt_time(started_at), inline=False)
        embed.add_field(name="Elapsed", value=duration_text(time.time() - started_at), inline=True)
    if checked_at:
        embed.add_field(name="Last check", value=fmt_time(checked_at), inline=True)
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
            embed=status_embed(username, status, detail, row["created_at"], time.time()),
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
        await interaction.followup.send("Use this command in a server.", ephemeral=True)
        return
    clean = normalize_username(username)
    if not clean:
        await interaction.followup.send("Invalid Instagram username or URL.", ephemeral=True)
        return
    result = add_account(interaction.guild_id, interaction.user.id, clean)
    if result == "limit":
        await interaction.followup.send(
            f"Monitor limit reached ({MAX_MONITORS_PER_USER}).", ephemeral=True
        )
        return
    if result == "duplicate":
        await interaction.followup.send("Already monitoring that account.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    row = get_account(interaction.guild_id, clean)
    status, detail = await run_profile_check(row)
    await interaction.followup.send(embed=status_embed(clean, status, detail, row["created_at"], time.time()), ephemeral=True)

@monitor_group.command(name="list", description="List your monitored Instagram accounts")
async def monitor_list(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if interaction.guild_id is None:
        await interaction.followup.send("Use this command in a server.", ephemeral=True)
        return
    with db() as con:
        rows = con.execute(
            """SELECT username, status, checked_at FROM accounts
               WHERE guild_id=? AND owner_id=? ORDER BY created_at DESC LIMIT 30""",
            (interaction.guild_id, interaction.user.id)
        ).fetchall()
    if not rows:
        await interaction.followup.send("You have no monitored accounts yet.", ephemeral=True)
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
    await interaction.followup.send(embed=embed, ephemeral=True)

@monitor_group.command(name="check", description="Check one of your monitored accounts")
@app_commands.describe(username="Instagram username")
async def monitor_check(interaction: discord.Interaction, username: str):
    if interaction.guild_id is None:
        await interaction.followup.send("Use this command in a server.", ephemeral=True)
        return
    clean = normalize_username(username)
    if not clean:
        await interaction.followup.send("Invalid username.", ephemeral=True)
        return
    with db() as con:
        row = con.execute(
            """SELECT * FROM accounts
               WHERE guild_id=? AND owner_id=? AND username=? COLLATE NOCASE""",
            (interaction.guild_id, interaction.user.id, clean)
        ).fetchone()
    if not row:
        await interaction.followup.send("That account is not in your monitor list.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    status, detail = await run_profile_check(row)
    await interaction.followup.send(embed=status_embed(clean, status, detail, row["created_at"], time.time()), ephemeral=True)

@monitor_group.command(name="remove", description="Remove one of your monitored accounts")
@app_commands.describe(username="Instagram username")
async def monitor_remove(interaction: discord.Interaction, username: str):
    await interaction.response.defer(ephemeral=True)
    if interaction.guild_id is None:
        await interaction.followup.send("Use this command in a server.", ephemeral=True)
        return
    clean = normalize_username(username)
    if not clean:
        await interaction.followup.send("Invalid username.", ephemeral=True)
        return
    with db() as con:
        cur = con.execute(
            """DELETE FROM accounts
               WHERE guild_id=? AND owner_id=? AND username=? COLLATE NOCASE""",
            (interaction.guild_id, interaction.user.id, clean)
        )
    if cur.rowcount:
        await interaction.followup.send(f"Removed **@{clean}** from your monitors.", ephemeral=True)
    else:
        await interaction.followup.send("Account not found in your monitor list.", ephemeral=True)

@monitor_group.command(name="alerts", description="Set the channel for automatic availability-change alerts")
@app_commands.describe(channel="Channel where monitor changes should be posted")
@app_commands.checks.has_permissions(manage_guild=True)
async def monitor_alerts(interaction: discord.Interaction, channel: discord.TextChannel):
    await interaction.response.defer(ephemeral=True)
    if interaction.guild_id is None:
        await interaction.followup.send("Use this command in a server.", ephemeral=True)
        return
    with db() as con:
        con.execute("INSERT INTO guild_settings(guild_id,alert_channel_id) VALUES(?,?) ON CONFLICT(guild_id) DO UPDATE SET alert_channel_id=excluded.alert_channel_id", (interaction.guild_id, channel.id))
    await interaction.followup.send(f"Automatic availability-change alerts will be posted in {channel.mention}.", ephemeral=True)

bot.tree.add_command(monitor_group)

# Manual staff records for ban/disable and restoration timestamps.
# These commands do NOT contact Instagram or perform account actions.

def staff_only():
    return app_commands.checks.has_permissions(manage_guild=True)

@app_commands.command(name="ban_record", description="Open a staff case for a reported disable/unavailability event")
@app_commands.describe(username="Instagram username", note="Optional case note")
@staff_only()
async def ban_record(interaction: discord.Interaction, username: str, note: str = ""):
    await interaction.response.defer(ephemeral=True)
    if interaction.guild_id is None:
        await interaction.followup.send("Use this command in a server.", ephemeral=True)
        return
    clean = normalize_username(username)
    if not clean:
        await interaction.followup.send("Invalid username.", ephemeral=True)
        return
    case_id, opened = open_case(interaction.guild_id, clean, interaction.user.id, note)
    embed = discord.Embed(
        title="💨 WIPED! — BAN/DISABLE RECORDED",
        description=(
            f"**Target:** @{clean}\n"
            f"**Status:** 💨 WIPED! (staff-recorded)\n"
            f"**Case ID:** `{case_id}`\n"
            f"**Recorded at:** {fmt_time(opened)}\n"
            f"**Staff:** {interaction.user.mention}"
        ),
        color=discord.Color.orange()
    )
    embed.set_footer(text="WIPED! is a staff-entered case label; public-page checks alone cannot confirm an Instagram ban.")
    await interaction.followup.send(embed=embed, ephemeral=True)

@app_commands.command(name="restore_record", description="Close the latest open staff case for an account")
@app_commands.describe(username="Instagram username", note="Optional case note")
@staff_only()
async def restore_record(interaction: discord.Interaction, username: str, note: str = ""):
    await interaction.response.defer(ephemeral=True)
    if interaction.guild_id is None:
        await interaction.followup.send("Use this command in a server.", ephemeral=True)
        return
    clean = normalize_username(username)
    if not clean:
        await interaction.followup.send("Invalid username.", ephemeral=True)
        return
    result = close_open_case(interaction.guild_id, clean, interaction.user.id, note)
    if not result:
        await interaction.followup.send(f"No open case found for **@{clean}**.", ephemeral=True)
        return
    case, restored_at = result
    tat = duration_text(restored_at - case["opened_at"])
    embed = discord.Embed(
        title="🟢 CASE CLOSED — RESTORATION RECORDED",
        description=(f"**Target:** @{clean}\n**Case ID:** `{case['case_id']}`\n**Opened:** {fmt_time(case['opened_at'])}\n"
                     f"**Restoration recorded:** {fmt_time(restored_at)}\n**TAT:** {tat}\n**Staff:** {interaction.user.mention}"),
        color=discord.Color.green()
    )
    embed.set_footer(text="Restoration is a manual staff record, not an Instagram API confirmation.")
    await interaction.followup.send(embed=embed)

@app_commands.command(name="tat", description="Show all completed case turnaround times")
@app_commands.describe(username="Instagram username")
@staff_only()
async def tat_command(interaction: discord.Interaction, username: str):
    await interaction.response.defer(ephemeral=True)
    if interaction.guild_id is None:
        await interaction.followup.send("Use this command in a server.", ephemeral=True)
        return
    clean = normalize_username(username)
    if not clean:
        await interaction.followup.send("Invalid username.", ephemeral=True)
        return
    with db() as con:
        rows = con.execute(
            "SELECT * FROM cases WHERE guild_id=? AND username=? COLLATE NOCASE AND restored_at IS NOT NULL ORDER BY opened_at DESC LIMIT 10",
            (interaction.guild_id, clean)
        ).fetchall()
    if not rows:
        await interaction.followup.send(f"No completed cases found for **@{clean}**.", ephemeral=True)
        return
    lines = [f"`{r['case_id']}` — {duration_text(r['restored_at']-r['opened_at'])} — {fmt_time(r['opened_at'])}" for r in rows]
    embed = discord.Embed(title=f"⏱️ CASE TAT HISTORY — @{clean}", description="\n".join(lines), color=discord.Color.blurple())
    embed.set_footer(text="Each TAT is paired to its own case ID.")
    await interaction.followup.send(embed=embed, ephemeral=True)

@app_commands.command(name="history", description="Show recent manually recorded events for an account")
@app_commands.describe(username="Instagram username")
@staff_only()
async def history_command(interaction: discord.Interaction, username: str):
    await interaction.response.defer(ephemeral=True)
    if interaction.guild_id is None:
        await interaction.followup.send("Use this command in a server.", ephemeral=True)
        return
    clean = normalize_username(username)
    if not clean:
        await interaction.followup.send("Invalid username.", ephemeral=True)
        return
    with db() as con:
        rows = con.execute(
            """SELECT event_type, event_at, operator_id, note FROM events
               WHERE guild_id=? AND username=? COLLATE NOCASE
               ORDER BY event_at DESC LIMIT 10""",
            (interaction.guild_id, clean)
        ).fetchall()
    if not rows:
        await interaction.followup.send(f"No history found for **@{clean}**.", ephemeral=True)
        return
    lines = []
    for row in rows:
        label = "Ban/disable recorded" if row["event_type"] == "ban" else "Restoration recorded"
        case_label = f" — Case `{row['case_id']}`" if row["case_id"] else " — Legacy record"
        line = f"• **{label}**{case_label} — {fmt_time(row['event_at'])} — <@{row['operator_id']}>"
        if row["note"]:
            line += f"\n  Note: {row['note']}"
        lines.append(line)
    embed = discord.Embed(
        title=f"📜 HISTORY — @{clean}",
        description="\n".join(lines),
        color=discord.Color.blurple()
    )
    embed.set_footer(text="Manual staff records.")
    await interaction.followup.send(embed=embed, ephemeral=True)

@app_commands.command(name="report", description="Generate a report for the latest completed case")
@app_commands.describe(username="Instagram username")
@staff_only()
async def report_command(interaction: discord.Interaction, username: str):
    await interaction.response.defer(ephemeral=True)
    if interaction.guild_id is None:
        await interaction.followup.send("Use this command in a server.", ephemeral=True)
        return
    clean = normalize_username(username)
    if not clean:
        await interaction.followup.send("Invalid username.", ephemeral=True)
        return
    with db() as con:
        case = con.execute(
            "SELECT * FROM cases WHERE guild_id=? AND username=? COLLATE NOCASE AND restored_at IS NOT NULL ORDER BY opened_at DESC LIMIT 1",
            (interaction.guild_id, clean)
        ).fetchone()
    if not case:
        await interaction.followup.send(f"No completed case found for **@{clean}**.", ephemeral=True)
        return
    embed = discord.Embed(
        title="REVENANT MEDIA — CASE REPORT",
        description=(f"**Target:** @{clean}\n**Case ID:** `{case['case_id']}`\n**Opened:** {fmt_time(case['opened_at'])}\n"
                     f"**Restored:** {fmt_time(case['restored_at'])}\n**TAT:** {duration_text(case['restored_at']-case['opened_at'])}\n"
                     f"**Opened by:** <@{case['opened_by']}>\n**Closed by:** <@{case['restored_by']}>") ,
        color=discord.Color.green()
    )
    embed.set_footer(text="Staff-maintained case record; not independently verified by Instagram.")
    await interaction.followup.send(embed=embed)

bot.tree.add_command(ban_record)
bot.tree.add_command(restore_record)
bot.tree.add_command(tat_command)
bot.tree.add_command(history_command)
bot.tree.add_command(report_command)

@bot.tree.command(name="dashboard", description="Post the Revenant Media Instagram monitor button")
@app_commands.checks.has_permissions(manage_guild=True)
async def dashboard(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=False)
    embed = discord.Embed(
        title="REVENANT MEDIA",
        description=(
            "📸 **Instagram Accounts Monitor**\n"
            "Add an Instagram username to check public profile availability.\n\n"
            "🟢 Active — profile appears accessible\n"
            "💨 WIPED! — staff-recorded ban/disable status\n"
            "⚪ Unknown — status could not be confirmed\n\n"
            "Automatic checks run every 30 minutes. Alerts report availability changes only; they do not confirm bans."
        ),
        color=discord.Color.blurple()
    )
    embed.set_footer(text="Public availability checks do not confirm bans or unbans.")
    await interaction.followup.send(embed=embed, view=MonitorPanel())

@bot.tree.command(name="help", description="Show Revenant Media commands")
async def help_command(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    embed = discord.Embed(
        title="REVENANT MEDIA — COMMANDS",
        description=(
            "**Monitor commands**\n"
            "`/dashboard` — Post the single monitor button\n"
            "`/monitor add` — Add an account\n"
            "`/monitor list` — List your accounts\n"
            "`/monitor check` — Check an account\n"
            "`/monitor remove` — Remove an account\n"
            "`/monitor alerts` — Set automatic alert channel (Manage Server)\n\n"
            "**Staff commands (Manage Server permission)**\n"
            "`/ban_record` — Record WIPED! ban/disable status\n"
            "`/restore_record` — Record restoration time and calculate TAT\n"
            "`/tat` — View TAT\n"
            "`/history` — View case history\n"
            "`/report` — Generate restoration report"
        ),
        color=discord.Color.blurple()
    )
    embed.set_footer(text="Ban/restoration events are manual staff records.")
    await interaction.followup.send(embed=embed, ephemeral=True)

@tasks.loop(minutes=AUTO_CHECK_MINUTES)
async def periodic_monitor_checks():
    """Conservative public-availability checks; never classify a ban as confirmed."""
    with db() as con:
        rows = con.execute("SELECT * FROM accounts ORDER BY checked_at ASC LIMIT 120").fetchall()
    for row in rows:
        try:
            previous = row["status"]
            status, detail = await run_profile_check(row)
            if previous and previous != "Unknown" and status != previous:
                with db() as con:
                    setting = con.execute(
                        "SELECT alert_channel_id FROM guild_settings WHERE guild_id=?",
                        (row["guild_id"],)
                    ).fetchone()
                if setting and setting["alert_channel_id"]:
                    channel = bot.get_channel(setting["alert_channel_id"])
                    if channel is None:
                        try:
                            channel = await bot.fetch_channel(setting["alert_channel_id"])
                        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                            channel = None
                    if channel:
                        embed = status_embed(
                            row["username"], status, detail,
                            row["created_at"], time.time()
                        )
                        embed.title = "🔔 REVENANT MEDIA — AVAILABILITY CHANGED"
                        embed.add_field(name="Previous result", value=previous, inline=True)
                        await channel.send(embed=embed)
        except Exception:
            log.exception("Periodic monitor check failed for account row %s", row["id"])
        await asyncio.sleep(2)

@periodic_monitor_checks.before_loop
async def before_periodic_monitor_checks():
    await bot.wait_until_ready()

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
    if not periodic_monitor_checks.is_running():
        periodic_monitor_checks.start()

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

"""
REVENANT NEXUS — standalone Discord bot.

Pydroid setup:
  pip install discord.py Pillow python-dotenv
  Put this file and a .env file in the same folder, then run this file.

.env must contain DISCORD_TOKEN and OWNER_ID. No local project modules are needed.
"""
from __future__ import annotations

import io
import logging
import os
import sqlite3
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv
from flask import Flask
import threading

app = Flask(__name__)

@app.route('/')
def home():
    return "Bot is Online!"

def run_web():
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)

threading.Thread(target=run_web, daemon=True).start()


try:
    from PIL import Image, ImageDraw, ImageFont, ImageFilter
    PILLOW_AVAILABLE = True
except ImportError:
    Image = ImageDraw = ImageFont = ImageFilter = None
    PILLOW_AVAILABLE = False


# Configuration is read from the same directory as this file.
ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
TOKEN = os.getenv("DISCORD_TOKEN")
OWNER_ID = int(os.getenv("OWNER_ID", "692345858292842526") or 0)
ADMIN_IDS = {
    int(item.strip()) for item in os.getenv("ADMIN_IDS", "").split(",")
    if item.strip().isdigit()
}
if OWNER_ID:
    ADMIN_IDS.add(OWNER_ID)
GUILD_ID = int(os.getenv("GUILD_ID", "0") or 0)
REVIEW_CHANNEL_ID = int(os.getenv("REVIEW_CHANNEL_ID", "0") or 0)
SUPPORT_CHANNEL_ID = int(os.getenv("SUPPORT_CHANNEL_ID", "0") or 0)
PREMIUM_ROLE_ID = int(os.getenv("PREMIUM_ROLE_ID", "0") or 0)
SUPPORT_SERVER = os.getenv("SUPPORT_SERVER", "").strip()
FREE_REVIEW_LIMIT = int(os.getenv("FREE_REVIEW_LIMIT", "2"))
BASIC_REVIEW_LIMIT = int(os.getenv("BASIC_REVIEW_LIMIT", "10"))
DB_PATH = Path(os.getenv("DATABASE_PATH", str(ROOT / "data" / "revenant.db")))
if not DB_PATH.is_absolute():
    DB_PATH = ROOT / DB_PATH
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

PLANS = {
    "FREE": {"price": 0.0, "days": 0, "label": "Free"},
    "BASIC": {
        "price": float(os.getenv("BASIC_PRICE", "4.99")),
        "days": int(os.getenv("BASIC_DURATION_DAYS", "30")),
        "label": "Basic",
    },
    "PREMIUM": {
        "price": float(os.getenv("PREMIUM_PRICE", "9.99")),
        "days": int(os.getenv("PREMIUM_DURATION_DAYS", "30")),
        "label": "Premium",
    },
    "ELITE": {
        "price": float(os.getenv("ELITE_PRICE", "19.99")),
        "days": int(os.getenv("ELITE_DURATION_DAYS", "30")),
        "label": "Elite",
    },
}
BRAND = "REVENANT NEXUS"
ACCENT = 0x9B5CFF

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("revenant_nexus")


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return now().isoformat()


def date_text(value: str | None) -> str:
    if not value:
        return "No expiry"
    try:
        return datetime.fromisoformat(value).strftime("%b %d, %Y")
    except (TypeError, ValueError):
        return "Unknown"


def valid_instagram_url(value: str) -> bool:
    parsed = urlparse(value.strip())
    return (
        parsed.scheme in {"http", "https"}
        and parsed.netloc.lower() in {"instagram.com", "www.instagram.com"}
        and bool(parsed.path.strip("/"))
    )


def is_admin(interaction: discord.Interaction) -> bool:
    if interaction.user.id in ADMIN_IDS:
        return True
    return bool(
        interaction.guild
        and isinstance(interaction.user, discord.Member)
        and interaction.user.guild_permissions.administrator
    )


async def require_admin(interaction: discord.Interaction) -> bool:
    if is_admin(interaction):
        return True
    text = "This action is restricted to authorized administrators."
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)
    return False


def embed(title: str, description: str = "", color: int = ACCENT) -> discord.Embed:
    result = discord.Embed(title=title, description=description, color=color)
    result.set_footer(text=BRAND)
    return result


def error_embed(text: str) -> discord.Embed:
    return embed("Something went wrong", text, 0xE5484D)


def pillow_unavailable(interaction: discord.Interaction) -> discord.Embed:
    return error_embed(
        "Pillow is not installed in this Pydroid environment, so image cards are unavailable. "
        "Install the package named `Pillow` from Pydroid's Pip screen, then restart the bot."
    )


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=15000")
        return db

    def initialize(self) -> None:
        schema = """
        CREATE TABLE IF NOT EXISTS users(
          user_id TEXT PRIMARY KEY, username TEXT NOT NULL, created_at TEXT NOT NULL,
          account_status TEXT NOT NULL DEFAULT 'ACTIVE');
        CREATE TABLE IF NOT EXISTS plans(
          name TEXT PRIMARY KEY, price REAL NOT NULL, duration_days INTEGER NOT NULL,
          benefits TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS subscriptions(
          subscription_id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(user_id),
          plan TEXT NOT NULL, started_at TEXT NOT NULL, expires_at TEXT, status TEXT NOT NULL,
          payment_reference TEXT, created_by TEXT);
        CREATE INDEX IF NOT EXISTS subscriptions_user_idx ON subscriptions(user_id,status,expires_at);
        CREATE TABLE IF NOT EXISTS review_requests(
          request_id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(user_id),
          profile_url TEXT NOT NULL, goals TEXT NOT NULL, details TEXT NOT NULL,
          status TEXT NOT NULL, admin_notes TEXT NOT NULL DEFAULT '',
          submitted_at TEXT NOT NULL, updated_at TEXT NOT NULL, processed_by TEXT);
        CREATE INDEX IF NOT EXISTS reviews_user_idx ON review_requests(user_id,submitted_at);
        CREATE INDEX IF NOT EXISTS reviews_status_idx ON review_requests(status,submitted_at);
        CREATE TABLE IF NOT EXISTS review_history(
          id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL REFERENCES review_requests(request_id),
          actor_id TEXT NOT NULL, old_status TEXT, new_status TEXT NOT NULL,
          note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS guild_settings(
          guild_id TEXT PRIMARY KEY, review_channel_id TEXT, support_channel_id TEXT,
          premium_role_id TEXT);
        CREATE TABLE IF NOT EXISTS admin_logs(
          id INTEGER PRIMARY KEY AUTOINCREMENT, actor_id TEXT NOT NULL, action TEXT NOT NULL,
          target_id TEXT, details TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS support_tickets(
          ticket_id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(user_id),
          subject TEXT NOT NULL, message TEXT NOT NULL, status TEXT NOT NULL,
          created_at TEXT NOT NULL, closed_at TEXT);
        """
        benefits = {
            "FREE": "Basic commands; basic profile card; limited review requests",
            "BASIC": "Extended review access; personal dashboard; membership status card",
            "PREMIUM": "Advanced dashboard; priority review queue; premium profile card",
            "ELITE": "Full premium access; priority support; elite membership card; exclusive role",
        }
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(schema)
            for name, cfg in PLANS.items():
                db.execute(
                    """INSERT INTO plans(name,price,duration_days,benefits) VALUES(?,?,?,?)
                       ON CONFLICT(name) DO UPDATE SET price=excluded.price,
                       duration_days=excluded.duration_days, benefits=excluded.benefits""",
                    (name, cfg["price"], cfg["days"], benefits[name]),
                )

    def one(self, sql: str, values: tuple = ()) -> dict | None:
        with self.connect() as db:
            row = db.execute(sql, values).fetchone()
            return dict(row) if row else None

    def all(self, sql: str, values: tuple = ()) -> list[dict]:
        with self.connect() as db:
            return [dict(row) for row in db.execute(sql, values).fetchall()]

    def execute(self, sql: str, values: tuple = ()) -> int:
        with self.connect() as db:
            cur = db.execute(sql, values)
            return cur.lastrowid or 0

    def ensure_user(self, user_id: int, username: str) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT INTO users(user_id,username,created_at) VALUES(?,?,?)
                   ON CONFLICT(user_id) DO UPDATE SET username=excluded.username""",
                (str(user_id), username, iso_now()),
            )
            found = db.execute(
                "SELECT 1 FROM subscriptions WHERE user_id=? LIMIT 1", (str(user_id),)
            ).fetchone()
            if not found:
                db.execute(
                    """INSERT INTO subscriptions(subscription_id,user_id,plan,started_at,expires_at,status)
                       VALUES(?,?,'FREE',?,NULL,'ACTIVE')""",
                    (str(uuid.uuid4()), str(user_id), iso_now()),
                )

    def subscription(self, user_id: int) -> dict | None:
        return self.one(
            """SELECT * FROM subscriptions WHERE user_id=? AND status='ACTIVE'
               AND (expires_at IS NULL OR expires_at>?)
               ORDER BY CASE plan WHEN 'ELITE' THEN 4 WHEN 'PREMIUM' THEN 3
               WHEN 'BASIC' THEN 2 ELSE 1 END DESC, started_at DESC LIMIT 1""",
            (str(user_id), iso_now()),
        )

    def grant(self, user_id: int, username: str, plan: str, days: int, actor: int) -> str:
        self.ensure_user(user_id, username)
        started = now()
        expires = (started + timedelta(days=days)).isoformat() if days else None
        sub_id = str(uuid.uuid4())
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE subscriptions SET status='EXPIRED' WHERE user_id=? AND status='ACTIVE'",
                (str(user_id),),
            )
            db.execute(
                """INSERT INTO subscriptions(subscription_id,user_id,plan,started_at,expires_at,
                   status,created_by) VALUES(?,?,?,?,?,'ACTIVE',?)""",
                (sub_id, str(user_id), plan, started.isoformat(), expires, str(actor)),
            )
        return sub_id

    def expire(self) -> list[dict]:
        current = iso_now()
        expired = self.all(
            """SELECT subscription_id,user_id FROM subscriptions
               WHERE status='ACTIVE' AND expires_at IS NOT NULL AND expires_at<=?""",
            (current,),
        )
        self.execute(
            """UPDATE subscriptions SET status='EXPIRED'
               WHERE status='ACTIVE' AND expires_at IS NOT NULL AND expires_at<=?""",
            (current,),
        )
        return expired

    def create_review(self, user_id: int, profile: str, goals: str, details: str) -> str:
        request_id, stamp = uuid.uuid4().hex[:10].upper(), iso_now()
        with self.connect() as db:
            db.execute(
                """INSERT INTO review_requests(request_id,user_id,profile_url,goals,details,
                   status,submitted_at,updated_at) VALUES(?,?,?,?,?,'PENDING',?,?)""",
                (request_id, str(user_id), profile, goals, details, stamp, stamp),
            )
            db.execute(
                """INSERT INTO review_history(request_id,actor_id,old_status,new_status,note,created_at)
                   VALUES(?,? ,NULL,'PENDING','Request submitted',?)""",
                (request_id, str(user_id), stamp),
            )
        return request_id

    def update_review(self, request_id: str, status: str, actor: int, note: str) -> dict | None:
        request_id = request_id.upper()
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM review_requests WHERE request_id=?", (request_id,)
            ).fetchone()
            if not row:
                return None
            stamp = iso_now()
            db.execute(
                """UPDATE review_requests SET status=?,admin_notes=?,updated_at=?,processed_by=?
                   WHERE request_id=?""",
                (status, note, stamp, str(actor), request_id),
            )
            db.execute(
                """INSERT INTO review_history(request_id,actor_id,old_status,new_status,note,created_at)
                   VALUES(?,?,?,?,?,?)""",
                (request_id, str(actor), row["status"], status, note, stamp),
            )
            return dict(db.execute(
                "SELECT * FROM review_requests WHERE request_id=?", (request_id,)
            ).fetchone())

    def user_stats(self, user_id: int) -> dict:
        row = self.one(
            """SELECT COUNT(*) total,
               SUM(CASE WHEN status='COMPLETED' THEN 1 ELSE 0 END) completed,
               SUM(CASE WHEN status='PENDING' THEN 1 ELSE 0 END) pending
               FROM review_requests WHERE user_id=?""",
            (str(user_id),),
        ) or {}
        return {key: int(row.get(key) or 0) for key in ("total", "completed", "pending")}

    def stats(self) -> dict:
        return {
            "users": int((self.one("SELECT COUNT(*) n FROM users") or {}).get("n", 0)),
            "members": int((self.one(
                """SELECT COUNT(DISTINCT user_id) n FROM subscriptions WHERE status='ACTIVE'
                   AND plan IN('BASIC','PREMIUM','ELITE') AND (expires_at IS NULL OR expires_at>?)""",
                (iso_now(),),
            ) or {}).get("n", 0)),
            "reviews": int((self.one("SELECT COUNT(*) n FROM review_requests") or {}).get("n", 0)),
            "pending": int((self.one(
                "SELECT COUNT(*) n FROM review_requests WHERE status='PENDING'"
            ) or {}).get("n", 0)),
        }

    def audit(self, actor: int, action: str, target: str | None, details: str) -> None:
        self.execute(
            "INSERT INTO admin_logs(actor_id,action,target_id,details,created_at) VALUES(?,?,?,?,?)",
            (str(actor), action, target, details, iso_now()),
        )


# Pillow card renderer, intentionally self-contained and font-independent.
CW, CH = 1200, 600
BG, PURPLE, CRIMSON = (8, 8, 15), (157, 83, 255), (230, 48, 82)
WHITE, MUTED = (244, 241, 252), (164, 157, 183)


def font(size: int, bold: bool = False):
    candidates = [
        ROOT / "assets" / "fonts" / ("Inter-Bold.ttf" if bold else "Inter-Regular.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else
             "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    ]
    for path in candidates:
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def card_base(title: str, subtitle: str = ""):
    if not PILLOW_AVAILABLE:
        raise RuntimeError("Pillow is required to generate image cards.")
    image = Image.new("RGB", (CW, CH), BG).convert("RGBA")
    glow = Image.new("RGBA", (CW, CH), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse((750, -300, 1370, 320), fill=(*PURPLE, 45))
    gd.ellipse((-280, 390, 350, 1030), fill=(*CRIMSON, 27))
    image = Image.alpha_composite(image, glow.filter(ImageFilter.GaussianBlur(90)))
    d = ImageDraw.Draw(image, "RGBA")
    for x in range(0, CW, 48):
        d.line((x, 0, x, CH), fill=(125, 92, 175, 16))
    for y in range(0, CH, 48):
        d.line((0, y, CW, y), fill=(125, 92, 175, 16))
    d.rounded_rectangle((24, 24, CW-24, CH-24), 28, outline=(*PURPLE, 190), width=2)
    d.rounded_rectangle((34, 34, CW-34, CH-34), 24, outline=(*CRIMSON, 75), width=1)
    d.text((64, 48), "REVENANT", font=font(19, True), fill=(*PURPLE, 255))
    d.text((64, 70), "NEXUS / INTELLIGENCE NETWORK", font=font(12, True), fill=(*MUTED, 255))
    d.text((64, 128), title, font=font(34, True), fill=(*WHITE, 255))
    if subtitle:
        d.text((66, 174), subtitle, font=font(15), fill=(*MUTED, 255))
    return image, d


def panel(draw, box):
    draw.rounded_rectangle(box, radius=18, fill=(14, 13, 23, 220), outline=(*PURPLE, 90), width=1)


def card_text(draw, x: int, y: int, label: str, value: str, size: int = 22):
    draw.text((x, y), label.upper(), font=font(11, True), fill=(*MUTED, 255))
    draw.text((x, y+22), str(value)[:46], font=font(size, True), fill=(*WHITE, 255))


def finish_card(image) -> bytes:
    output = io.BytesIO()
    image.convert("RGB").save(output, "PNG", optimize=True)
    return output.getvalue()


async def avatar_data(user) -> bytes | None:
    try:
        return await user.display_avatar.with_size(256).read()
    except (discord.HTTPException, AttributeError):
        return None


def draw_avatar(image, data: bytes | None, x: int, y: int, size: int = 90):
    try:
        avatar = Image.open(io.BytesIO(data or b"")).convert("RGB").resize((size, size))
    except Exception:
        avatar = Image.new("RGB", (size, size), (44, 27, 65))
        ImageDraw.Draw(avatar).text((size//3, size//3), "RN", font=font(size//3, True), fill=WHITE)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size-1, size-1), fill=255)
    border = Image.new("RGBA", (size+12, size+12), (0, 0, 0, 0))
    ImageDraw.Draw(border).ellipse((1, 1, size+10, size+10), outline=(*PURPLE, 255), width=5)
    image.paste(border, (x-6, y-6), border)
    image.paste(avatar, (x, y), mask)


def status_png(stats: dict, guilds: int, uptime: str, latency: float, avatar: bytes | None):
    image, d = card_base("SYSTEM STATUS", "Live service telemetry / all systems monitored")
    draw_avatar(image, avatar, 990, 58, 80)
    d = ImageDraw.Draw(image, "RGBA")
    panel(d, (64, 224, 1136, 520))
    d.rounded_rectangle((88,247,264,284),12,fill=(44,155,112,42),outline=(79,224,158,150))
    d.ellipse((104,259,116,271),fill=(83,235,159,255))
    d.text((127,254),"ONLINE / OPERATIONAL",font=font(13,True),fill=(130,244,187,255))
    for x, label, value in [
        (88,"Discord servers",guilds),(340,"Registered users",stats["users"]),
        (594,"Premium members",stats["members"]),(848,"Review queue",stats["pending"]),
    ]:
        card_text(d,x,318,label,str(value))
    d.text((88,416),f"UPTIME  {uptime}",font=font(14,True),fill=(*WHITE,255))
    d.text((430,416),f"API LATENCY  {latency:.0f} ms",font=font(14,True),fill=(*WHITE,255))
    d.text((770,416),"INSTAGRAM REVIEWS  ACTIVE",font=font(14,True),fill=(*PURPLE,255))
    d.text((88,475),f"Generated {now().strftime('%Y-%m-%d %H:%M UTC')}",font=font(12),fill=(*MUTED,255))
    return finish_card(image)


def profile_png(username: str, user_id: int, plan: str, expiry: str, stats: dict,
                created: str, avatar: bytes | None, account_status: str):
    image, _ = card_base("MEMBER PROFILE", "Identity card / private account overview")
    draw_avatar(image, avatar, 978, 57, 92)
    d = ImageDraw.Draw(image, "RGBA")
    panel(d,(64,224,1136,520))
    d.text((88,250),username[:32],font=font(29,True),fill=(*WHITE,255))
    d.text((90,291),f"DISCORD ID  {user_id}",font=font(13),fill=(*MUTED,255))
    for x,label,value in [
        (88,"Membership",plan),(340,"Account status",account_status),
        (594,"Review requests",str(stats["total"])),
        (848,"Completed / pending",f'{stats["completed"]} / {stats["pending"]}'),
    ]:
        card_text(d,x,340,label,value,19)
    d.text((88,442),f"EXPIRES  {expiry}",font=font(13,True),fill=(*PURPLE,255))
    d.text((594,442),f"MEMBER SINCE  {created}",font=font(13,True),fill=(*MUTED,255))
    d.text((88,480),"REVIEW COMPLETION",font=font(11,True),fill=(*MUTED,255))
    d.rounded_rectangle((250,480,1110,492),6,fill=(47,42,59,255))
    if stats["total"]:
        d.rounded_rectangle((250,480,250+int(860*stats["completed"]/stats["total"]),492),
                            6,fill=(*PURPLE,255))
    return finish_card(image)


def membership_png(username: str, plan: str, started: str, expiry: str,
                   status: str, membership_id: str, avatar: bytes | None):
    image, _ = card_base("MEMBERSHIP PASS", "Administrator-verified digital member credential")
    draw_avatar(image, avatar, 978, 57, 92)
    d = ImageDraw.Draw(image, "RGBA")
    panel(d,(64,224,1136,520))
    d.text((88,251),username[:34],font=font(28,True),fill=(*WHITE,255))
    d.rounded_rectangle((88,300,214,337),12,fill=(*PURPLE,43),outline=(*PURPLE,160))
    d.text((108,310),plan,font=font(14,True),fill=(*WHITE,255))
    for x,label,value in [(88,"Status",status),(340,"Activated",started),(594,"Expires",expiry)]:
        card_text(d,x,367,label,value,19)
    d.text((848,389),f"ID  {membership_id[:18]}",font=font(14,True),fill=(*CRIMSON,255))
    return finish_card(image)


def review_png(row: dict):
    image, d = card_base("REVIEW REQUEST", "Transparent workflow / request tracking")
    panel(d,(64,224,1136,520))
    d.text((88,255),f"REQUEST  {row['request_id']}",font=font(20,True),fill=(*PURPLE,255))
    d.text((88,305),"INSTAGRAM PROFILE",font=font(11,True),fill=(*MUTED,255))
    d.text((88,328),row["profile_url"][:74],font=font(16,True),fill=(*WHITE,255))
    card_text(d,88,382,"Status",row["status"],19)
    card_text(d,420,382,"Submitted",date_text(row["submitted_at"]),18)
    d.text((748,382),"ADMIN NOTE",font=font(11,True),fill=(*MUTED,255))
    d.text((748,405),(row.get("admin_notes") or "No administrator notes")[:36],
           font=font(14,True),fill=(*WHITE,255))
    return finish_card(image)


def simple_png(title: str, rows: list[tuple[str, str]]):
    image, d = card_base(title, "REVENANT NEXUS / live community data")
    panel(d,(64,224,1136,520))
    for index,(label,value) in enumerate(rows[:6]):
        card_text(d,92+(index%2)*510,253+(index//2)*78,label,value,19)
    return finish_card(image)


def image_embed(title: str, filename: str) -> discord.Embed:
    result = embed(title)
    result.set_image(url=f"attachment://{filename}")
    return result


class NexusBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True
        intents.message_content = True
        super().__init__(command_prefix="!", intents=intents, help_command=None)
        self.db = Database(DB_PATH)
        self.started_at = now()

    async def setup_hook(self):
        self.db.initialize()
        if GUILD_ID:
            target = discord.Object(id=GUILD_ID)
            self.tree.copy_global_to(guild=target)
            synced = await self.tree.sync(guild=target)
        else:
            synced = await self.tree.sync()
        log.info("Synchronized %d slash commands", len(synced))
        self.expiry_task.start()

    async def on_ready(self):
        log.info("Ready as %s in %s servers", self.user, len(self.guilds))

    async def on_tree_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        log.exception("Slash command failed", exc_info=error)
        text = "That command could not be completed. Please try again."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=True)
            else:
                await interaction.response.send_message(text, ephemeral=True)
        except discord.HTTPException:
            log.exception("Could not send slash command error response")

    @tasks.loop(hours=12)
    async def expiry_task(self):
        try:
            current = now()
            expiring = self.db.all(
                """SELECT subscription_id,user_id,plan,expires_at FROM subscriptions
                   WHERE status='ACTIVE' AND expires_at>? AND expires_at<=?""",
                (current.isoformat(), (current+timedelta(hours=72)).isoformat()),
            )
            for sub in expiring:
                reminded = self.db.one(
                    "SELECT 1 found FROM admin_logs WHERE action='expiry_reminder' AND target_id=?",
                    (sub["subscription_id"],),
                )
                if reminded:
                    continue
                try:
                    user = self.get_user(int(sub["user_id"])) or await self.fetch_user(int(sub["user_id"]))
                    await user.send(f"Your {sub['plan']} membership expires {date_text(sub['expires_at'])}. Use `/subscribe` to renew.")
                    self.db.audit(0, "expiry_reminder", sub["subscription_id"], "Reminder delivered")
                except discord.Forbidden:
                    self.db.audit(0, "expiry_reminder", sub["subscription_id"], "DM unavailable")
                except discord.HTTPException:
                    log.exception("Membership reminder delivery failed")
            expired = self.db.expire()
            for sub in expired:
                member_id = int(sub["user_id"])
                for guild in self.guilds:
                    member = guild.get_member(member_id)
                    role = guild.get_role(PREMIUM_ROLE_ID) if PREMIUM_ROLE_ID else None
                    if member and role and role in member.roles:
                        try:
                            await member.remove_roles(role, reason="Nexus membership expired")
                        except discord.HTTPException:
                            log.exception("Could not remove expired membership role")
        except Exception:
            log.exception("Subscription expiry task failed")

    @expiry_task.before_loop
    async def before_expiry_task(self):
        await self.wait_until_ready()


bot = NexusBot()
bot.tree.on_error = bot.on_tree_error


class HelpView(discord.ui.View):
    @discord.ui.select(
        placeholder="Choose a command category",
        options=[
            discord.SelectOption(label="Community", value="community"),
            discord.SelectOption(label="Reviews", value="reviews"),
            discord.SelectOption(label="Membership", value="membership"),
            discord.SelectOption(label="Administration", value="admin"),
        ],
    )
    async def category(self, interaction: discord.Interaction, select: discord.ui.Select):
        content = {
            "community": "`/start` `/help` `/status` `/profile` `/ping` `/serverinfo` `/leaderboard` `/faq`",
            "reviews": "`/review` `/reviewhistory` `/reviewstatus` `/reviewqueue` `/approve` `/reject`",
            "membership": "`/plans` `/subscribe` `/membership`",
            "admin": "`/admin` `/grantpremium` `/removepremium` `/extendpremium` `/userinfo` "
                     "`/banuser` `/unbanuser` `/broadcast` `/botstats` `/setplan` `/setprice` `/setchannel`",
        }[select.values[0]]
        await interaction.response.send_message(embed=embed("Command directory", content), ephemeral=True)


class WelcomeView(discord.ui.View):
    @discord.ui.button(label="Start here", style=discord.ButtonStyle.primary, emoji="🚀")
    async def start_here(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_message(
            embed=embed("Welcome aboard", "Use `/review` for human-reviewed profile feedback or `/membership` to see your access."),
            ephemeral=True,
        )

    @discord.ui.button(label="Help", style=discord.ButtonStyle.secondary, emoji="📖")
    async def help_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_message(
            embed=embed("Nexus command system", "Select a category below."),
            view=HelpView(), ephemeral=True,
        )

    @discord.ui.button(label="Plans", style=discord.ButtonStyle.secondary, emoji="💠")
    async def plans_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        lines = []
        for name, plan in PLANS.items():
            cost = "Free" if not plan["price"] else f"${plan['price']:.2f} / {plan['days']} days"
            lines.append(f"**{name.title()}** — {cost}")
        await interaction.response.send_message(
            embed=embed("Membership plans", "\n".join(lines)+"\n\nUse `/subscribe` for instructions."),
            ephemeral=True,
        )

    @discord.ui.button(label="Support", style=discord.ButtonStyle.secondary, emoji="🛟")
    async def support_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        text = f"Support server: {SUPPORT_SERVER}" if SUPPORT_SERVER else "Use `/support` to open a support ticket."
        await interaction.response.send_message(text, ephemeral=True)


class ReviewModal(discord.ui.Modal, title="Instagram profile review request"):
    profile_url = discord.ui.TextInput(
        label="Instagram profile URL", placeholder="https://www.instagram.com/yourprofile/", max_length=200
    )
    goals = discord.ui.TextInput(
        label="What feedback are you looking for?", max_length=200,
        placeholder="Bio, profile clarity, content presentation, etc.",
    )
    details = discord.ui.TextInput(
        label="Context and additional details", required=False, max_length=800,
        style=discord.TextStyle.paragraph,
        placeholder="Do not include passwords or private credentials.",
    )

    async def on_submit(self, interaction: discord.Interaction):
        profile = str(self.profile_url.value).strip()
        if not valid_instagram_url(profile):
            await interaction.response.send_message(
                embed=error_embed("Enter a valid Instagram profile URL."), ephemeral=True
            )
            return
        try:
            bot.db.ensure_user(interaction.user.id, interaction.user.name)
            sub = bot.db.subscription(interaction.user.id) or {"plan": "FREE"}
            limits = {"FREE": FREE_REVIEW_LIMIT, "BASIC": BASIC_REVIEW_LIMIT}
            limit = limits.get(sub["plan"])
            if limit is not None:
                since = (now()-timedelta(days=30)).isoformat()
                count = bot.db.one(
                    "SELECT COUNT(*) n FROM review_requests WHERE user_id=? AND submitted_at>=?",
                    (str(interaction.user.id), since),
                )["n"]
                if count >= limit:
                    await interaction.response.send_message(
                        embed=error_embed(
                            f"Your {sub['plan']} plan allows {limit} requests per rolling 30 days. "
                            "Use `/plans` to view upgrades."
                        ), ephemeral=True,
                    )
                    return
            request_id = bot.db.create_review(
                interaction.user.id, profile, str(self.goals.value).strip(),
                str(self.details.value).strip(),
            )
            await interaction.response.send_message(
                embed=embed(
                    "Review request received",
                    f"Request **{request_id}** is **PENDING**. Use `/reviewstatus` to track it.",
                ), ephemeral=True,
            )
            channel_id = REVIEW_CHANNEL_ID
            if interaction.guild_id:
                settings = bot.db.one(
                    "SELECT review_channel_id FROM guild_settings WHERE guild_id=?",
                    (str(interaction.guild_id),),
                )
                if settings and settings["review_channel_id"]:
                    channel_id = int(settings["review_channel_id"])
            try:
                channel = bot.get_channel(channel_id) if channel_id else None
                if channel:
                    await channel.send(embed=embed(
                        f"New review request · {request_id}",
                        f"From: {interaction.user.mention} (`{interaction.user.id}`)\n"
                        f"Profile: {profile}\nGoals: {self.goals.value}",
                    ))
                elif OWNER_ID:
                    user = bot.get_user(OWNER_ID) or await bot.fetch_user(OWNER_ID)
                    await user.send(embed=embed(
                        f"New review request · {request_id}",
                        f"From: {interaction.user} (`{interaction.user.id}`)\nProfile: {profile}\nGoals: {self.goals.value}",
                    ))
                else:
                    log.warning("Review %s has no configured destination", request_id)
            except Exception:
                log.exception("Review %s saved but notification failed", request_id)
        except Exception:
            log.exception("Could not create review request")
            if interaction.response.is_done():
                await interaction.followup.send(embed=error_embed("Request could not be saved."), ephemeral=True)
            else:
                await interaction.response.send_message(embed=error_embed("Request could not be saved."), ephemeral=True)


class ReviewView(discord.ui.View):
    @discord.ui.button(label="Submit review", style=discord.ButtonStyle.primary, emoji="📸")
    async def submit(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_modal(ReviewModal())

    @discord.ui.button(label="Review history", style=discord.ButtonStyle.secondary, emoji="🗂️")
    async def history(self, interaction: discord.Interaction, _: discord.ui.Button):
        rows = bot.db.all(
            "SELECT request_id,status,submitted_at FROM review_requests WHERE user_id=? ORDER BY submitted_at DESC LIMIT 10",
            (str(interaction.user.id),),
        )
        text = "\n".join(
            f"**{row['request_id']}** · {row['status']} · {date_text(row['submitted_at'])}"
            for row in rows
        ) or "No requests yet."
        await interaction.response.send_message(embed=embed("Your review history", text), ephemeral=True)

    @discord.ui.button(label="Check latest status", style=discord.ButtonStyle.secondary, emoji="🔎")
    async def latest(self, interaction: discord.Interaction, _: discord.ui.Button):
        row = bot.db.one(
            "SELECT * FROM review_requests WHERE user_id=? ORDER BY submitted_at DESC LIMIT 1",
            (str(interaction.user.id),),
        )
        if not row:
            await interaction.response.send_message(embed=embed("No requests yet", "Use Submit review to begin."), ephemeral=True)
            return
        await send_review_card(interaction, row)

    @discord.ui.button(label="Contact support", style=discord.ButtonStyle.secondary, emoji="🛟")
    async def support(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_message("Use `/support` to open a ticket.", ephemeral=True)


async def send_review_card(interaction: discord.Interaction, row: dict, ephemeral: bool = True):
    filename = "nexus-review.png"
    await interaction.response.send_message(
        embed=image_embed("Review request status", filename),
        file=discord.File(io.BytesIO(review_png(row)), filename=filename),
        ephemeral=ephemeral,
    )


class PlanSelect(discord.ui.Select):
    def __init__(self):
        options = []
        for name, plan in PLANS.items():
            price = "Free" if not plan["price"] else f"${plan['price']:.2f}"
            options.append(discord.SelectOption(
                label=f"{name.title()} — {price}", value=name,
                description=f"{plan['days']} days" if plan["days"] else "No expiry",
            ))
        super().__init__(placeholder="Choose a membership plan", options=options)

    async def callback(self, interaction: discord.Interaction):
        plan = self.values[0]
        if plan == "FREE":
            await interaction.response.send_message(
                embed=embed("Free access", "Your free membership is active. Use `/membership` to view it."),
                ephemeral=True,
            )
            return
        cfg = PLANS[plan]
        await interaction.response.send_message(
            embed=embed(
                f"{plan.title()} subscription request",
                f"**Price:** ${cfg['price']:.2f} USD / {cfg['days']} days\n\n"
                "Contact an administrator for payment instructions. Access is activated only after "
                "administrator verification; this bot does not verify external payments.",
            ), ephemeral=True,
        )


class SubscribeView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        self.add_item(PlanSelect())


class MembershipView(discord.ui.View):
    @discord.ui.button(label="Upgrade or renew", style=discord.ButtonStyle.primary, emoji="💠")
    async def upgrade(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_message(
            embed=embed("Choose a plan", "Paid access requires administrator payment verification."),
            view=SubscribeView(), ephemeral=True,
        )

    @discord.ui.button(label="Membership benefits", style=discord.ButtonStyle.secondary, emoji="✨")
    async def benefits(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_message(
            embed=embed(
                "Membership benefits",
                "**FREE** — basic commands, profile card, limited reviews\n"
                "**BASIC** — extended reviews, dashboard, membership card\n"
                "**PREMIUM** — advanced dashboard, priority reviews, premium profile card\n"
                "**ELITE** — full access, priority support, elite card, exclusive role",
            ), ephemeral=True,
        )


class AdminView(discord.ui.View):
    @discord.ui.select(
        placeholder="Choose an administration area",
        options=[
            discord.SelectOption(label="Membership operations", value="memberships"),
            discord.SelectOption(label="Review workflow", value="reviews"),
            discord.SelectOption(label="Server configuration", value="server"),
        ],
    )
    async def category(self, interaction: discord.Interaction, select: discord.ui.Select):
        if not await require_admin(interaction):
            return
        texts = {
            "memberships": "`/grantpremium` `/removepremium` `/extendpremium` `/setplan` `/setprice` `/userinfo`",
            "reviews": "`/reviewqueue` `/approve` `/reject`",
            "server": "`/setchannel` `/broadcast` `/banuser` `/unbanuser` `/botstats`",
        }
        await interaction.response.send_message(
            embed=embed("Management area", texts[select.values[0]]), ephemeral=True
        )

    @discord.ui.button(label="Bot statistics", style=discord.ButtonStyle.primary, emoji="📊")
    async def stats(self, interaction: discord.Interaction, _: discord.ui.Button):
        if not await require_admin(interaction):
            return
        s = bot.db.stats()
        await interaction.response.send_message(
            embed=embed("Nexus operations",
                        f"Users: **{s['users']}** · Paid memberships: **{s['members']}** · "
                        f"Reviews: **{s['reviews']}** · Pending: **{s['pending']}** · "
                        f"Guilds: **{len(bot.guilds)}**"),
            ephemeral=True,
        )

    @discord.ui.button(label="Pending reviews", style=discord.ButtonStyle.secondary, emoji="📥")
    async def reviews(self, interaction: discord.Interaction, _: discord.ui.Button):
        if not await require_admin(interaction):
            return
        rows = bot.db.all(
            """SELECT request_id,user_id,profile_url FROM review_requests
               WHERE status='PENDING' ORDER BY submitted_at LIMIT 15"""
        )
        text = "\n".join(
            f"`{r['request_id']}` · <@{r['user_id']}> · {r['profile_url'][:48]}" for r in rows
        ) or "The queue is clear."
        await interaction.response.send_message(embed=embed("Pending reviews", text), ephemeral=True)


class CloseTicketView(discord.ui.View):
    def __init__(self, ticket_id: str):
        super().__init__(timeout=180)
        self.ticket_id = ticket_id

    @discord.ui.button(label="Close ticket", style=discord.ButtonStyle.danger, emoji="🔒")
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await require_admin(interaction):
            return
        row = bot.db.one("SELECT status FROM support_tickets WHERE ticket_id=?", (self.ticket_id,))
        if not row:
            await interaction.response.send_message(embed=error_embed("Ticket not found."), ephemeral=True)
            return
        if row["status"] == "CLOSED":
            await interaction.response.send_message("Ticket is already closed.", ephemeral=True)
            return
        bot.db.execute(
            "UPDATE support_tickets SET status='CLOSED',closed_at=? WHERE ticket_id=?",
            (iso_now(), self.ticket_id),
        )
        bot.db.audit(interaction.user.id, "close_ticket", self.ticket_id, "Closed")
        button.disabled = True
        await interaction.response.edit_message(
            embed=embed(f"Ticket closed · {self.ticket_id}", "This ticket has been closed."),
            view=self,
        )


class SupportModal(discord.ui.Modal, title="Open a support ticket"):
    subject = discord.ui.TextInput(label="Subject", max_length=100)
    message = discord.ui.TextInput(
        label="How can we help?", max_length=1200, style=discord.TextStyle.paragraph,
        placeholder="Do not include passwords or payment card details.",
    )

    async def on_submit(self, interaction: discord.Interaction):
        try:
            bot.db.ensure_user(interaction.user.id, interaction.user.name)
            ticket_id = uuid.uuid4().hex[:10].upper()
            bot.db.execute(
                """INSERT INTO support_tickets(ticket_id,user_id,subject,message,status,created_at)
                   VALUES(?,?,?,?, 'OPEN',?)""",
                (ticket_id, str(interaction.user.id), str(self.subject.value).strip(),
                 str(self.message.value).strip(), iso_now()),
            )
            await interaction.response.send_message(
                embed=embed("Support ticket opened", f"Ticket **{ticket_id}** is open."),
                ephemeral=True,
            )
            channel_id = SUPPORT_CHANNEL_ID
            if interaction.guild_id:
                settings = bot.db.one(
                    "SELECT support_channel_id FROM guild_settings WHERE guild_id=?",
                    (str(interaction.guild_id),),
                )
                if settings and settings["support_channel_id"]:
                    channel_id = int(settings["support_channel_id"])
            try:
                channel = bot.get_channel(channel_id) if channel_id else None
                ticket_embed = embed(
                    f"Support ticket · {ticket_id}",
                    f"From: {interaction.user.mention} (`{interaction.user.id}`)\n"
                    f"**{self.subject.value}**\n{self.message.value}",
                )
                if channel:
                    await channel.send(embed=ticket_embed, view=CloseTicketView(ticket_id))
                elif OWNER_ID:
                    owner = bot.get_user(OWNER_ID) or await bot.fetch_user(OWNER_ID)
                    await owner.send(embed=ticket_embed)
                else:
                    log.warning("Support ticket %s has no configured destination", ticket_id)
            except Exception:
                log.exception("Ticket %s saved but notification failed", ticket_id)
        except Exception:
            log.exception("Support ticket creation failed")
            if interaction.response.is_done():
                await interaction.followup.send(embed=error_embed("Ticket creation failed."), ephemeral=True)
            else:
                await interaction.response.send_message(embed=error_embed("Ticket creation failed."), ephemeral=True)


async def notify_review(row: dict, status: str, note: str):
    try:
        user = bot.get_user(int(row["user_id"])) or await bot.fetch_user(int(row["user_id"]))
        await user.send(embed=embed(
            f"Review request {status.lower()}",
            f"Request **{row['request_id']}** is now **{status}**.\n"
            +(f"Administrator note: {note}" if note else "No additional note was provided."),
        ))
    except discord.Forbidden:
        log.info("Could not DM review update to %s", row["user_id"])
    except discord.HTTPException:
        log.exception("Review update notification failed")


async def premium_role(member: discord.Member, add: bool):
    if not PREMIUM_ROLE_ID:
        return
    role = member.guild.get_role(PREMIUM_ROLE_ID)
    if role is None:
        log.warning("Premium role %s not found in guild %s", PREMIUM_ROLE_ID, member.guild.id)
        return
    try:
        if add and role not in member.roles:
            await member.add_roles(role, reason="Nexus membership activated")
        elif not add and role in member.roles:
            await member.remove_roles(role, reason="Nexus membership ended")
    except discord.HTTPException:
        log.exception("Could not update member role")


# Slash commands
@bot.tree.command(name="start", description="Open the REVENANT NEXUS welcome panel.")
async def start(interaction: discord.Interaction):
    bot.db.ensure_user(interaction.user.id, interaction.user.name)
    welcome = embed(
        BRAND,
        "A premium community hub for thoughtful Instagram profile feedback and membership tools.\n\n"
        "Reviews are human-evaluated. We do not automate fake reviews or platform manipulation.",
    )
    logo = ROOT / "assets" / "logo.png"
    if logo.exists():
        welcome.set_image(url="attachment://nexus-logo.png")
        await interaction.response.send_message(
            embed=welcome, view=WelcomeView(),
            file=discord.File(logo, filename="nexus-logo.png"),
        )
    else:
        await interaction.response.send_message(embed=welcome, view=WelcomeView())


@bot.tree.command(name="help", description="Browse available commands.")
async def help_command(interaction: discord.Interaction):
    await interaction.response.send_message(
        embed=embed("Nexus command system", "Select a category below."),
        view=HelpView(), ephemeral=True,
    )


@bot.tree.command(name="status", description="View the live system status card.")
async def status(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    if not PILLOW_AVAILABLE:
        await interaction.followup.send(embed=pillow_unavailable(interaction), ephemeral=True)
        return
    try:
        elapsed = int((now()-bot.started_at).total_seconds())
        uptime = f"{elapsed//86400}d {(elapsed%86400)//3600}h {(elapsed%3600)//60}m"
        data = await avatar_data(bot.user) if bot.user else None
        filename = "nexus-status.png"
        await interaction.followup.send(
            embed=image_embed("Live system status", filename),
            file=discord.File(io.BytesIO(status_png(
                bot.db.stats(), len(bot.guilds), uptime, bot.latency*1000, data
            )), filename=filename),
        )
    except Exception:
        log.exception("Status card failed")
        await interaction.followup.send(embed=error_embed("Status card could not be generated."), ephemeral=True)


@bot.tree.command(name="profile", description="Generate your personal profile card.")
async def profile(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    if not PILLOW_AVAILABLE:
        await interaction.followup.send(embed=pillow_unavailable(interaction), ephemeral=True)
        return
    try:
        bot.db.ensure_user(interaction.user.id, interaction.user.name)
        user = bot.db.one("SELECT * FROM users WHERE user_id=?", (str(interaction.user.id),)) or {}
        sub = bot.db.subscription(interaction.user.id) or {"plan": "FREE", "expires_at": None}
        filename = "nexus-profile.png"
        data = profile_png(
            interaction.user.display_name, interaction.user.id, sub["plan"],
            date_text(sub.get("expires_at")), bot.db.user_stats(interaction.user.id),
            date_text(interaction.user.created_at.isoformat()),
            await avatar_data(interaction.user), user.get("account_status", "ACTIVE"),
        )
        await interaction.followup.send(
            embed=image_embed("Personal profile", filename),
            file=discord.File(io.BytesIO(data), filename=filename), ephemeral=True,
        )
    except Exception:
        log.exception("Profile card failed")
        await interaction.followup.send(embed=error_embed("Profile card could not be generated."), ephemeral=True)


@bot.tree.command(name="review", description="Open the Instagram profile review panel.")
async def review(interaction: discord.Interaction):
    bot.db.ensure_user(interaction.user.id, interaction.user.name)
    await interaction.response.send_message(
        embed=embed(
            "Instagram review desk",
            "Request thoughtful, human-reviewed feedback on your public profile. "
            "No fake engagement, mass reports, or platform manipulation.",
        ), view=ReviewView(), ephemeral=True,
    )


@bot.tree.command(name="reviewhistory", description="View your previous review submissions.")
async def reviewhistory(interaction: discord.Interaction):
    rows = bot.db.all(
        "SELECT request_id,status,submitted_at FROM review_requests WHERE user_id=? ORDER BY submitted_at DESC LIMIT 10",
        (str(interaction.user.id),),
    )
    text = "\n".join(
        f"**{r['request_id']}** · {r['status']} · {date_text(r['submitted_at'])}" for r in rows
    ) or "No submissions found. Use `/review` to create one."
    await interaction.response.send_message(embed=embed("Review history", text), ephemeral=True)


@bot.tree.command(name="reviewstatus", description="Check a submitted review request.")
@app_commands.describe(request_id="Optional request ID; defaults to your latest request")
async def reviewstatus(interaction: discord.Interaction, request_id: str | None = None):
    if request_id:
        row = bot.db.one(
            "SELECT * FROM review_requests WHERE request_id=? AND user_id=?",
            (request_id.strip().upper(), str(interaction.user.id)),
        )
    else:
        row = bot.db.one(
            "SELECT * FROM review_requests WHERE user_id=? ORDER BY submitted_at DESC LIMIT 1",
            (str(interaction.user.id),),
        )
    if not row:
        await interaction.response.send_message(embed=embed("Request not found", "No request matches your account."), ephemeral=True)
        return
    try:
        await send_review_card(interaction, row)
    except Exception:
        log.exception("Review card failed")
        await interaction.response.send_message(embed=error_embed("Review status card could not be generated."), ephemeral=True)


@bot.tree.command(name="plans", description="View subscription plans and benefits.")
async def plans(interaction: discord.Interaction):
    result = embed("Membership plans", "Choose the access level that fits your needs.")
    benefits = {
        "FREE": "Basic commands, profile card, limited review requests",
        "BASIC": "Extended review access, personal dashboard, membership card",
        "PREMIUM": "Advanced dashboard, priority queue, premium profile card",
        "ELITE": "Full access, priority support, elite card, exclusive role",
    }
    for name, cfg in PLANS.items():
        price = "Free" if not cfg["price"] else f"${cfg['price']:.2f} / {cfg['days']} days"
        result.add_field(name=f"{name} · {price}", value=benefits[name], inline=False)
    await interaction.response.send_message(embed=result, ephemeral=True)


@bot.tree.command(name="subscribe", description="Request a membership plan.")
async def subscribe(interaction: discord.Interaction):
    bot.db.ensure_user(interaction.user.id, interaction.user.name)
    await interaction.response.send_message(
        embed=embed("Choose your membership", "Paid membership activates after administrator verification."),
        view=SubscribeView(), ephemeral=True,
    )


@bot.tree.command(name="membership", description="View your membership status and benefits.")
async def membership(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    if not PILLOW_AVAILABLE:
        await interaction.followup.send(embed=pillow_unavailable(interaction), ephemeral=True)
        return
    try:
        bot.db.ensure_user(interaction.user.id, interaction.user.name)
        bot.db.expire()
        sub = bot.db.subscription(interaction.user.id) or {
            "subscription_id": "FREE", "plan": "FREE", "started_at": None, "expires_at": None
        }
        filename = "nexus-membership.png"
        data = membership_png(
            interaction.user.display_name, sub["plan"], date_text(sub.get("started_at")),
            date_text(sub.get("expires_at")), "ACTIVE", sub["subscription_id"],
            await avatar_data(interaction.user),
        )
        await interaction.followup.send(
            embed=image_embed("Membership status", filename),
            file=discord.File(io.BytesIO(data), filename=filename),
            view=MembershipView(), ephemeral=True,
        )
    except Exception:
        log.exception("Membership card failed")
        await interaction.followup.send(embed=error_embed("Membership details unavailable."), ephemeral=True)


@bot.tree.command(name="support", description="Open a support ticket.")
async def support(interaction: discord.Interaction):
    await interaction.response.send_modal(SupportModal())


@bot.tree.command(name="faq", description="View frequently asked questions.")
async def faq(interaction: discord.Interaction):
    result = embed("Frequently asked questions")
    result.add_field(name="How do reviews work?", value="Submit a profile with `/review`; an administrator reviews it.", inline=False)
    result.add_field(name="Are reviews automated?", value="No. Feedback is human-reviewed; no fake engagement or manipulation.", inline=False)
    result.add_field(name="How do payments work?", value="Administrators manually verify payments before activating paid access.", inline=False)
    result.add_field(name="How do I get support?", value="Use `/support` to create a ticket.", inline=False)
    await interaction.response.send_message(embed=result, ephemeral=True)


@bot.tree.command(name="ping", description="Check bot response latency.")
async def ping(interaction: discord.Interaction):
    if not PILLOW_AVAILABLE:
        await interaction.response.send_message(embed=pillow_unavailable(interaction), ephemeral=True)
        return
    filename = "nexus-ping.png"
    data = simple_png("NETWORK LATENCY", [
        ("Discord gateway", f"{bot.latency*1000:.0f} ms"),
        ("Connection", "Operational"),
        ("Bot", BRAND),
        ("Timestamp", now().strftime("%Y-%m-%d %H:%M UTC")),
    ])
    await interaction.response.send_message(
        embed=image_embed("Nexus network status", filename),
        file=discord.File(io.BytesIO(data), filename=filename), ephemeral=True,
    )


@bot.tree.command(name="serverinfo", description="Generate a Discord server information card.")
@app_commands.guild_only()
async def serverinfo(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command is only available in a server.", ephemeral=True)
        return
    if not PILLOW_AVAILABLE:
        await interaction.response.send_message(embed=pillow_unavailable(interaction), ephemeral=True)
        return
    data = simple_png("COMMUNITY NODE", [
        ("Server", guild.name), ("Members", str(guild.member_count or len(guild.members))),
        ("Channels", str(len(guild.channels))), ("Roles", str(len(guild.roles))),
        ("Created", guild.created_at.strftime("%b %d, %Y")),
        ("Owner", str(guild.owner) if guild.owner else "Unavailable"),
    ])
    filename = "nexus-server.png"
    await interaction.response.send_message(
        embed=image_embed("Server intelligence", filename),
        file=discord.File(io.BytesIO(data), filename=filename),
    )


@bot.tree.command(name="leaderboard", description="See review participation leaders.")
async def leaderboard(interaction: discord.Interaction):
    rows = bot.db.all(
        """SELECT u.username,COUNT(r.request_id) reviews,
           SUM(CASE WHEN r.status='COMPLETED' THEN 1 ELSE 0 END) completed
           FROM users u LEFT JOIN review_requests r ON r.user_id=u.user_id
           GROUP BY u.user_id ORDER BY reviews DESC,completed DESC LIMIT 10"""
    )
    text = "\n".join(
        f"**{i}.** {r['username']} — {r['reviews']} requests / {r['completed'] or 0} completed"
        for i, r in enumerate(rows, 1)
    ) or "No participation data yet."
    await interaction.response.send_message(embed=embed("Participation leaderboard", text), ephemeral=True)


@bot.tree.command(name="admin", description="Open the administrator dashboard.")
async def admin(interaction: discord.Interaction):
    if not await require_admin(interaction):
        return
    stats = bot.db.stats()
    await interaction.response.send_message(
        embed=embed(
            "Nexus administrator console",
            f"**{stats['users']}** users · **{stats['members']}** paid members · "
            f"**{stats['pending']}** pending reviews. Management actions are audited.",
        ), view=AdminView(), ephemeral=True,
    )


@bot.tree.command(name="reviewqueue", description="View pending review requests.")
async def reviewqueue(interaction: discord.Interaction):
    if not await require_admin(interaction):
        return
    rows = bot.db.all(
        """SELECT r.request_id,r.user_id,r.profile_url,r.goals,
           COALESCE((SELECT CASE s.plan WHEN 'ELITE' THEN 4 WHEN 'PREMIUM' THEN 3
           WHEN 'BASIC' THEN 2 ELSE 1 END FROM subscriptions s WHERE s.user_id=r.user_id
           AND s.status='ACTIVE' AND (s.expires_at IS NULL OR s.expires_at>?)
           ORDER BY CASE s.plan WHEN 'ELITE' THEN 4 WHEN 'PREMIUM' THEN 3
           WHEN 'BASIC' THEN 2 ELSE 1 END DESC LIMIT 1),1) priority
           FROM review_requests r WHERE r.status='PENDING'
           ORDER BY priority DESC,r.submitted_at LIMIT 20""",
        (iso_now(),),
    )
    text = "\n".join(
        f"**{r['request_id']}** · <@{r['user_id']}> · {r['profile_url'][:48]}\n↳ {r['goals'][:80]}"
        for r in rows
    ) or "The queue is clear."
    await interaction.response.send_message(embed=embed("Pending review queue", text), ephemeral=True)


@bot.tree.command(name="approve", description="Approve a review and notify its owner.")
async def approve(interaction: discord.Interaction, request_id: str, note: str = ""):
    await change_review(interaction, request_id, "COMPLETED", note)


@bot.tree.command(name="reject", description="Reject a review and notify its owner.")
async def reject(interaction: discord.Interaction, request_id: str, note: str = ""):
    await change_review(interaction, request_id, "REJECTED", note)


async def change_review(interaction: discord.Interaction, request_id: str, status: str, note: str):
    if not await require_admin(interaction):
        return
    row = bot.db.update_review(request_id, status, interaction.user.id, note)
    if not row:
        await interaction.response.send_message(embed=error_embed("Review request not found."), ephemeral=True)
        return
    bot.db.audit(interaction.user.id, f"{status.lower()}_review", request_id.upper(), note)
    await interaction.response.send_message(
        embed=embed("Review updated", f"Request **{request_id.upper()}** marked **{status}**."),
        ephemeral=True,
    )
    await notify_review(row, status, note)


@bot.tree.command(name="grantpremium", description="Grant PREMIUM membership after payment verification.")
@app_commands.describe(user="Member to grant access to", days="Membership duration in days")
async def grantpremium(interaction: discord.Interaction, user: discord.Member,
                       days: app_commands.Range[int, 1, 3650] = 30):
    if not await require_admin(interaction):
        return
    bot.db.grant(user.id, user.name, "PREMIUM", days, interaction.user.id)
    await premium_role(user, True)
    bot.db.audit(interaction.user.id, "grantpremium", str(user.id), f"PREMIUM for {days} days")
    await interaction.response.send_message(
        embed=embed("Membership activated", f"Granted PREMIUM to {user.mention} for {days} days."),
        ephemeral=True,
    )
    try:
        await user.send(embed=embed("Membership activated", f"Your PREMIUM membership is active for {days} days."))
    except discord.Forbidden:
        log.info("Could not DM activation to %s", user.id)


@bot.tree.command(name="removepremium", description="Revoke paid membership access.")
async def removepremium(interaction: discord.Interaction, user: discord.Member):
    if not await require_admin(interaction):
        return
    bot.db.execute(
        """UPDATE subscriptions SET status='REVOKED'
           WHERE user_id=? AND status='ACTIVE' AND plan IN('BASIC','PREMIUM','ELITE')""",
        (str(user.id),),
    )
    await premium_role(user, False)
    bot.db.audit(interaction.user.id, "removepremium", str(user.id), "Paid access revoked")
    await interaction.response.send_message(embed=embed("Membership removed", f"Revoked paid access for {user.mention}."), ephemeral=True)


@bot.tree.command(name="extendpremium", description="Extend an active paid membership.")
async def extendpremium(interaction: discord.Interaction, user: discord.Member,
                        days: app_commands.Range[int, 1, 3650]):
    if not await require_admin(interaction):
        return
    sub = bot.db.subscription(user.id)
    if not sub or sub["plan"] == "FREE":
        await interaction.response.send_message(embed=error_embed("No active paid membership found."), ephemeral=True)
        return
    expiry = datetime.fromisoformat(sub["expires_at"]) if sub.get("expires_at") else now()
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    expiry = max(expiry, now()) + timedelta(days=days)
    bot.db.execute("UPDATE subscriptions SET expires_at=? WHERE subscription_id=?",
                   (expiry.isoformat(), sub["subscription_id"]))
    bot.db.audit(interaction.user.id, "extendpremium", str(user.id), f"Added {days} days")
    await interaction.response.send_message(
        embed=embed("Membership extended", f"{user.mention} now expires {date_text(expiry.isoformat())}."),
        ephemeral=True,
    )


@bot.tree.command(name="userinfo", description="View a user's account and membership summary.")
async def userinfo(interaction: discord.Interaction, user: discord.User):
    if not await require_admin(interaction):
        return
    bot.db.ensure_user(user.id, user.name)
    account = bot.db.one("SELECT * FROM users WHERE user_id=?", (str(user.id),)) or {}
    sub = bot.db.subscription(user.id) or {"plan": "FREE", "expires_at": None}
    stats = bot.db.user_stats(user.id)
    result = embed(f"User record · {user}", f"ID: `{user.id}`\nAccount: {account.get('account_status','ACTIVE')}")
    result.add_field(name="Membership", value=f"{sub['plan']} · expires {date_text(sub.get('expires_at'))}", inline=False)
    result.add_field(name="Reviews", value=f"{stats['total']} total · {stats['completed']} completed · {stats['pending']} pending", inline=False)
    result.add_field(name="Registered", value=date_text(account.get("created_at")))
    await interaction.response.send_message(embed=result, ephemeral=True)


@bot.tree.command(name="banuser", description="Ban a member from this server.")
@app_commands.guild_only()
async def banuser(interaction: discord.Interaction, user: discord.Member, reason: str = "No reason provided"):
    if not await require_admin(interaction):
        return
    if not interaction.guild or not interaction.guild.me or not interaction.guild.me.guild_permissions.ban_members:
        await interaction.response.send_message(embed=error_embed("Bot needs Ban Members permission."), ephemeral=True)
        return
    try:
        await user.ban(reason=f"{interaction.user}: {reason}")
    except discord.HTTPException:
        log.exception("Ban failed")
        await interaction.response.send_message(embed=error_embed("Discord could not complete the ban."), ephemeral=True)
        return
    bot.db.audit(interaction.user.id, "banuser", str(user.id), reason)
    await interaction.response.send_message(embed=embed("Member banned", f"{user} — {reason}"), ephemeral=True)


@bot.tree.command(name="unbanuser", description="Unban a user from this server.")
@app_commands.guild_only()
async def unbanuser(interaction: discord.Interaction, user_id: str, reason: str = "No reason provided"):
    if not await require_admin(interaction):
        return
    if not interaction.guild or not user_id.isdigit():
        await interaction.response.send_message(embed=error_embed("Enter a valid Discord user ID."), ephemeral=True)
        return
    try:
        await interaction.guild.unban(discord.Object(id=int(user_id)), reason=f"{interaction.user}: {reason}")
    except discord.NotFound:
        await interaction.response.send_message(embed=error_embed("User is not banned from this server."), ephemeral=True)
        return
    except discord.HTTPException:
        log.exception("Unban failed")
        await interaction.response.send_message(embed=error_embed("Discord could not complete the unban."), ephemeral=True)
        return
    bot.db.audit(interaction.user.id, "unbanuser", user_id, reason)
    await interaction.response.send_message(embed=embed("Member unbanned", f"User `{user_id}` was unbanned."), ephemeral=True)


@bot.tree.command(name="broadcast", description="Send an administrator announcement in this channel.")
@app_commands.guild_only()
async def broadcast(interaction: discord.Interaction, message: str):
    if not await require_admin(interaction):
        return
    if not message.strip() or len(message) > 1500:
        await interaction.response.send_message(embed=error_embed("Message must be 1–1500 characters."), ephemeral=True)
        return
    bot.db.audit(interaction.user.id, "broadcast", str(interaction.channel_id), message)
    await interaction.response.send_message(embed=embed("Nexus announcement", message))


@bot.tree.command(name="botstats", description="View operational bot statistics.")
async def botstats(interaction: discord.Interaction):
    if not await require_admin(interaction):
        return
    s = bot.db.stats()
    await interaction.response.send_message(
        embed=embed(
            "Bot statistics",
            f"Guilds: **{len(bot.guilds)}** · Users: **{s['users']}** · Paid: **{s['members']}** · "
            f"Reviews: **{s['reviews']}** · Pending: **{s['pending']}** · Latency: **{bot.latency*1000:.0f} ms**",
        ), ephemeral=True,
    )


PLAN_CHOICES = [
    app_commands.Choice(name="Free", value="FREE"),
    app_commands.Choice(name="Basic", value="BASIC"),
    app_commands.Choice(name="Premium", value="PREMIUM"),
    app_commands.Choice(name="Elite", value="ELITE"),
]


@bot.tree.command(name="setplan", description="Assign a membership plan to a user.")
@app_commands.choices(plan=PLAN_CHOICES)
async def setplan(interaction: discord.Interaction, user: discord.Member,
                  plan: app_commands.Choice[str], days: app_commands.Range[int, 1, 3650] | None = None):
    if not await require_admin(interaction):
        return
    selected = plan.value
    duration = 0 if selected == "FREE" else (days if days is not None else PLANS[selected]["days"])
    bot.db.grant(user.id, user.name, selected, duration, interaction.user.id)
    await premium_role(user, selected == "ELITE")
    bot.db.audit(interaction.user.id, "setplan", str(user.id), f"{selected} for {duration} days")
    duration_text = "with no expiry" if duration == 0 else f"for {duration} days"
    await interaction.response.send_message(
        embed=embed("Plan updated", f"Assigned **{selected}** to {user.mention} {duration_text}."),
        ephemeral=True,
    )


@bot.tree.command(name="setprice", description="Set a plan display price in USD.")
@app_commands.choices(plan=PLAN_CHOICES)
async def setprice(interaction: discord.Interaction, plan: app_commands.Choice[str],
                   price: app_commands.Range[float, 0, 10000]):
    if not await require_admin(interaction):
        return
    PLANS[plan.value]["price"] = float(price)
    bot.db.execute("UPDATE plans SET price=? WHERE name=?", (float(price), plan.value))
    bot.db.audit(interaction.user.id, "setprice", plan.value, f"{price:.2f} USD")
    await interaction.response.send_message(embed=embed("Plan price updated", f"{plan.value}: **${price:.2f} USD**"), ephemeral=True)


@bot.tree.command(name="setchannel", description="Set this server's review or support channel.")
@app_commands.guild_only()
@app_commands.choices(kind=[
    app_commands.Choice(name="Review submissions", value="review"),
    app_commands.Choice(name="Support tickets", value="support"),
])
async def setchannel(interaction: discord.Interaction, kind: app_commands.Choice[str],
                     channel: discord.TextChannel):
    if not await require_admin(interaction):
        return
    guild_id = str(interaction.guild_id)
    bot.db.execute("INSERT OR IGNORE INTO guild_settings(guild_id) VALUES(?)", (guild_id,))
    column = "review_channel_id" if kind.value == "review" else "support_channel_id"
    bot.db.execute(f"UPDATE guild_settings SET {column}=? WHERE guild_id=?", (str(channel.id), guild_id))
    bot.db.audit(interaction.user.id, "setchannel", str(channel.id), f"{kind.value} channel for {guild_id}")
    await interaction.response.send_message(embed=embed("Channel configured", f"{kind.name}: {channel.mention}"), ephemeral=True)


def main():
    if not TOKEN:
        raise SystemExit(
            "DISCORD_TOKEN is missing - set it in the "
            "Environment tab on Render."
        )

    print("DEBUG TOKEN_LEN:", len(TOKEN) if TOKEN else 0)
    bot.run(TOKEN, log_handler=None, reconnect=True)

if __name__ == "__main__":
    main()

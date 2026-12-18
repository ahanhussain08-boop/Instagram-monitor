# REVENANT MEDIA | DISCORD BOT | RENDER
# Render Start Command: python bot.py
# Render Build Command: pip install -r requirements.txt
# Render Environment Variable: DISCORD_TOKEN=<your Discord bot token>
#
# Discord Developer Portal:
# Bot -> Privileged Gateway Intents -> enable MESSAGE CONTENT INTENT.
#
# This file runs the Discord bot and a small Flask health-check web server.
# The Flask server is useful when deploying as a Render Web Service.

import os
import asyncio
import logging
from threading import Thread

import discord
from discord.ext import commands
from flask import Flask

# -------------------- CONFIG --------------------

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
PREFIX = "!"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

# -------------------- FLASK KEEP-ALIVE / HEALTH CHECK --------------------

app = Flask(__name__)

@app.route("/")
def home():
    return "Revenant Media Discord bot is alive!", 200

@app.route("/health")
def health():
    return {"status": "ok", "service": "Revenant Media Discord bot"}, 200

def run_web():
    port = int(os.environ.get("PORT", 10000))
    # Disable the reloader so Flask does not start a second process/thread.
    app.run(host="0.0.0.0", port=port, use_reloader=False)

def keep_alive():
    thread = Thread(target=run_web, daemon=True)
    thread.start()

# -------------------- DISCORD BOT --------------------

intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(
    command_prefix=PREFIX,
    intents=intents,
    help_command=None
)

@bot.event
async def on_ready():
    logging.info(
        "BOT ONLINE: %s | Servers: %s",
        bot.user,
        len(bot.guilds)
    )
    await bot.change_presence(
        status=discord.Status.online,
        activity=discord.Game(name="Revenant Media | !help")
    )

@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.MissingPermissions):
        await ctx.reply("You don't have permission to use this command.")
        return
    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.reply("Missing argument. Use `!help`.")
        return

    logging.error(
        "Command error: %s",
        error,
        exc_info=(type(error), error, error.__traceback__)
    )
    await ctx.reply("Something went wrong. Please try again.")

@bot.command()
async def ping(ctx):
    await ctx.reply(f"🏓 Pong! Latency: {round(bot.latency * 1000)} ms")

@bot.command(name="help")
async def help_command(ctx):
    embed = discord.Embed(
        title="REVENANT MEDIA | COMMANDS",
        description="Discord server management",
        color=discord.Color.blurple()
    )
    embed.add_field(name="!ping", value="Check bot latency.", inline=False)
    embed.add_field(name="!help", value="Show this command list.", inline=False)
    embed.add_field(
        name="!setup",
        value="Create the basic server categories and channels (Administrator only).",
        inline=False
    )
    embed.set_footer(text="REVENANT MEDIA")
    await ctx.reply(embed=embed)

@bot.command(name="setup")
@commands.has_permissions(administrator=True)
async def setup_server(ctx):
    if ctx.guild is None:
        await ctx.reply("Use this command inside a Discord server.")
        return

    layouts = {
        "START HERE": ["welcome", "rules", "announcements"],
        "CUSTOMER SUPPORT": ["tickets", "purchase-info", "access-help"],
        "PREMIUM AREA": ["premium-chat", "premium-updates"]
    }

    created = 0
    for category_name, channel_names in layouts.items():
        category = discord.utils.get(
            ctx.guild.categories,
            name=category_name
        )
        if category is None:
            category = await ctx.guild.create_category(category_name)
            created += 1

        existing = {channel.name for channel in category.text_channels}
        for channel_name in channel_names:
            if channel_name not in existing:
                await ctx.guild.create_text_channel(
                    channel_name,
                    category=category
                )
                created += 1

    await ctx.reply(
        f"✅ Setup complete. Created {created} categories/channels."
    )

# -------------------- START --------------------

async def main():
    if not TOKEN:
        raise RuntimeError(
            "Missing DISCORD_TOKEN environment variable. "
            "Add DISCORD_TOKEN in Render -> Environment."
        )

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

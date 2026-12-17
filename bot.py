# Revenant Media — Pydroid 3 Android Quick Run
# Standard-library-only Telegram bot (no aiogram/aiohttp/aiosqlite needed).
# Use only for low-frequency monitoring of accounts you own/are authorized to track.

import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = 1887105096
DB_PATH = os.getenv("DB_PATH", "revenant_monitor.db")
CHECK_EVERY_SECONDS = 90
MAX_PER_CHAT = 5
MAX_GLOBAL = 25

API = "https://api.telegram.org/bot" + BOT_TOKEN + "/"
lock = threading.Lock()
monitors = {}  # (chat_id, username) -> thread stop event

def tg(method, data=None, timeout=30):
    data = data or {}
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(API + method, data=body)
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))

MAIN_KEYBOARD = {
    "keyboard": [
        [{"text": "📡 Instagram Monitor"}, {"text": "📋 My Monitors"}],
        [{"text": "📊 Dashboard"}, {"text": "❔ Help"}],
        [{"text": "📘 Facebook"}]
    ],
    "resize_keyboard": True,
    "is_persistent": True
}

def send(chat_id, text, reply_markup=None):
    data = {"chat_id": chat_id, "text": text}
    if reply_markup:
        data["reply_markup"] = json.dumps(reply_markup)
    try:
        tg("sendMessage", data)
    except Exception as e:
        print("Telegram send error:", e)

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""CREATE TABLE IF NOT EXISTS monitors (
        chat_id INTEGER, username TEXT, status TEXT DEFAULT 'monitoring',
        added_at TEXT, requested_by TEXT, PRIMARY KEY(chat_id, username))""")
    conn.commit()
    return conn

def get_rows(chat_id=None):
    conn = db()
    if chat_id is None:
        rows = conn.execute("SELECT chat_id,username,added_at,requested_by FROM monitors").fetchall()
    else:
        rows = conn.execute("SELECT chat_id,username,added_at,requested_by FROM monitors WHERE chat_id=?", (chat_id,)).fetchall()
    conn.close()
    return rows

def ig_check(username):
    url = "https://www.instagram.com/" + urllib.parse.quote(username) + "/"
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9",
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            html = resp.read().decode("utf-8", "ignore")
            if resp.status == 200:
                canonical = re.search(r"<link[^>]+rel=[\"\']canonical[\"\'][^>]+href=[\"\']https://www\\.instagram\\.com/" + re.escape(username) + r"/?[\"\']", html, re.I)
                handle = re.search(r'@' + re.escape(username) + r'\b', html, re.I)
                followers = re.search(r'[\d.,KkMm]+\s+Followers,\s+[\d.,KkMm]+\s+Following', html, re.I)
                if canonical and handle and followers:
                    return "live"
                if any(x in html.lower() for x in ("please wait a few minutes", "challenge", "unusual activity")):
                    return "rate_limited"
                return "unavailable"
            return "unavailable"
    except Exception as e:
        print("Instagram check error:", e)
        return "error"

def monitor_worker(chat_id, username, stop_event, added_at, requester):
    while not stop_event.is_set():
        status = ig_check(username)
        if status == "live":
            elapsed = int(time.time() - added_at)
            h, rem = divmod(elapsed, 3600)
            m, s = divmod(rem, 60)
            caption = ("✅ Instagram profile appears live again!\n"
                 "🔗 https://www.instagram.com/" + username + "/\n"
                 f"⏱ Time monitored: {h}h {m}m {s}s\n"
                 f"👤 Requested by: {requester}\n"
                 "Please manually verify; public-page checks aren't definitive.")
            card = make_status_card(username, "live", requester)
            send_photo(chat_id, card, caption)
            conn = db()
            conn.execute("UPDATE monitors SET status='live' WHERE chat_id=? AND username=?", (chat_id, username))
            conn.commit()
            conn.close()
            with lock:
                monitors.pop((chat_id, username), None)
            return
        delay = CHECK_EVERY_SECONDS * 2 if status == "rate_limited" else CHECK_EVERY_SECONDS
        stop_event.wait(delay)

def start_monitor(chat_id, username, requester):
    conn = db()
    now = datetime.now(timezone.utc).isoformat()
    try:
        conn.execute("INSERT INTO monitors(chat_id,username,status,added_at,requested_by) VALUES(?,?, 'monitoring', ?, ?)",
                     (chat_id, username, now, requester))
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        return False, "Already monitoring this username in this chat."
    conn.close()
    stop = threading.Event()
    with lock:
        monitors[(chat_id, username)] = stop
    thread = threading.Thread(target=monitor_worker, args=(chat_id, username, stop, time.time(), requester), daemon=True)
    thread.start()
    return True, "Started monitoring @" + username

def restore():
    for chat_id, username, added_at, requester in get_rows():
        try:
            stamp = datetime.fromisoformat(added_at).timestamp()
        except Exception:
            stamp = time.time()
        stop = threading.Event()
        with lock:
            monitors[(chat_id, username)] = stop
        threading.Thread(target=monitor_worker, args=(chat_id, username, stop, stamp, requester or "unknown"), daemon=True).start()


# Optional image cards: install Pillow in Pydroid Terminal with: pip install pillow
def make_status_card(username, status, by="Revenant Media"):
    """Create a premium Revenant Media tracker card inspired by the user's reference."""
    try:
        from PIL import Image, ImageDraw, ImageFont
        import time
        W, H = 1536, 727
        im = Image.new("RGB", (W, H), (10, 18, 22))
        d = ImageDraw.Draw(im)
        # Subtle green edge and panel
        d.rounded_rectangle((8, 8, W-8, H-8), radius=42, outline=(65, 190, 135), width=4)
        d.rounded_rectangle((28, 28, W-28, H-28), radius=30, fill=(15, 24, 29), outline=(35, 70, 63), width=2)
        try:
            f_title = ImageFont.truetype("/system/fonts/Roboto-Bold.ttf", 27)
            f_big = ImageFont.truetype("/system/fonts/Roboto-Bold.ttf", 58)
            f_mid = ImageFont.truetype("/system/fonts/Roboto-Bold.ttf", 36)
            f_label = ImageFont.truetype("/system/fonts/Roboto-Bold.ttf", 20)
            f_num = ImageFont.truetype("/system/fonts/Roboto-Bold.ttf", 65)
            f_small = ImageFont.truetype("/system/fonts/Roboto-Regular.ttf", 24)
        except Exception:
            f_title = f_big = f_mid = f_label = f_num = f_small = ImageFont.load_default()

        d.text((78, 65), "📡  SOCIAL MEDIA BAN STATUS TRACKER", font=f_title, fill=(180, 215, 205))
        d.text((1100, 48), "REVENANT", font=f_big, fill=(75, 215, 150))
        d.text((80, 160), "@" + username, font=f_big, fill=(245, 245, 245))
        d.text((82, 240), "INSTAGRAM PROFILE  •  " + status.upper(), font=f_mid,
               fill=(90, 225, 155) if status.lower() == "live" else (220, 190, 110))
        d.text((82, 315), "Requested by: " + str(by)[:38], font=f_small, fill=(160, 175, 180))
        d.text((82, 360), "REPORT ID  RM-" + str(int(time.time()))[-8:], font=f_label, fill=(115, 145, 140))

        # Four stat tiles like the sample design
        labels = ["DAYS LEFT", "SUCCESSFUL BANS", "SUCCESSFUL UNBANS", "WATCHING"]
        values = ["—", "0", "0", "1"]
        colors = [(75, 215, 150), (245, 95, 100), (80, 145, 255), (75, 215, 150)]
        x0, y0, tile_w, tile_h = 78, 445, 345, 150
        for i, (label, value, color) in enumerate(zip(labels, values, colors)):
            x = x0 + i * tile_w
            d.rounded_rectangle((x, y0, x+tile_w-12, y0+tile_h), radius=16,
                                fill=(20, 32, 37), outline=(45, 70, 66), width=2)
            d.text((x+25, y0+17), value, font=f_num, fill=color)
            d.text((x+25, y0+105), label, font=f_label, fill=(180, 195, 195))
            d.ellipse((x+tile_w-52, y0+113, x+tile_w-38, y0+127), fill=color)

        d.line((78, 625, 1455, 625), fill=(45, 75, 68), width=2)
        d.text((80, 645), "REVENANT MEDIA  •  AUTOMATED PUBLIC-PAGE CHECK", font=f_label, fill=(120, 165, 150))
        d.text((1080, 645), "STATUS IS NOT OFFICIAL PROOF", font=f_label, fill=(125, 140, 145))
        path = "revenant_status_" + username.replace(".", "_") + ".jpg"
        im.save(path, "JPEG", quality=93)
        return path
    except Exception as e:
        print("Status image generation unavailable (install Pillow):", e)
        return None

def send_photo(chat_id, path, caption):
    if not path or not os.path.exists(path):
        send(chat_id, caption)
        return
    boundary = "----RevenantMediaBoundary"
    fields = {"chat_id": str(chat_id), "caption": caption}
    chunks = []
    for key, value in fields.items():
        chunks.append(("--" + boundary + "\r\n"
                       'Content-Disposition: form-data; name="' + key + '"\r\n\r\n' +
                       value + "\r\n").encode())
    with open(path, "rb") as f:
        filedata = f.read()
    chunks.append(("--" + boundary + "\r\n"
                   'Content-Disposition: form-data; name="photo"; filename="status.jpg"\r\n'
                   "Content-Type: image/jpeg\r\n\r\n").encode() + filedata + b"\r\n")
    chunks.append(("--" + boundary + "--\r\n").encode())
    body = b"".join(chunks)
    req = urllib.request.Request(API + "sendPhoto", data=body,
        headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            response.read()
    except Exception as e:
        print("Photo send error:", e)
        send(chat_id, caption)

def handle_message(msg):
    chat_id = msg.get("chat", {}).get("id")
    user = msg.get("from", {})
    user_id = user.get("id")
    text = (msg.get("text") or "").strip()
    if not chat_id or not text.startswith("/"):
        return
    cmd = text.split()[0].split("@")[0].lower()
    args = text.split(maxsplit=1)
    if text in ("📡 Instagram Monitor", "📋 My Monitors", "📊 Dashboard", "❔ Help", "📘 Facebook"):
        routes = {
            "📡 Instagram Monitor": "/help",
            "📋 My Monitors": "/l",
            "📊 Dashboard": "/s",
            "❔ Help": "/help",
            "📘 Facebook": "/facebook"
        }
        text = routes[text]
        cmd = text
        args = text.split(maxsplit=1)
    if cmd in ("/start", "/help"):
        send(chat_id, "🤖 REVENANT MEDIA — MONITORING CONSOLE\n\n"
             "📡 Instagram monitoring\n/m username — start monitoring\n"
             "/l — list monitors\n/r username — stop monitor\n"
             "/s — dashboard\n/facebook — Facebook menu\n/help — help\n\n"
             "Checks public-page availability only; it cannot confirm bans, recoveries, or verification.",
             reply_markup=MAIN_KEYBOARD)
        return
    if cmd == "/m":
        if len(args) < 2:
            send(chat_id, "Usage: /m username")
            return
        username = args[1].strip().lstrip("@").lower()
        if not re.fullmatch(r"[a-z0-9._]{1,30}", username):
            send(chat_id, "Invalid Instagram username.")
            return
        rows = get_rows(chat_id)
        if len(rows) >= MAX_PER_CHAT:
            send(chat_id, f"Chat monitor limit reached ({MAX_PER_CHAT}). Remove one with /r username.")
            return
        if len(get_rows()) >= MAX_GLOBAL:
            send(chat_id, "Global monitor limit reached. Try later.")
            return
        send(chat_id, "🔎 Checking Instagram reachability for @" + username + "...")
        status = ig_check(username)
        if status == "error":
            send(chat_id, "Couldn't reach Instagram right now. Try again later.")
            return
        requester = "@" + user["username"] if user.get("username") else user.get("first_name", "user")
        ok, message = start_monitor(chat_id, username, requester)
        card = make_status_card(username, "banned", requester)
        send_photo(chat_id, card, "🛰 " + message + "\nInitial public status is unavailable; this does not independently confirm a ban.\nCheck interval: about 90 seconds.")
    elif cmd == "/l":
        rows = get_rows(chat_id)
        if not rows:
            send(chat_id, "No monitors yet. Use /m username")
        else:
            send(chat_id, "📋 Your monitors:\n" + "\n".join("• @" + r[1] + " — " + r[2] for r in rows))
    elif cmd == "/r":
        if len(args) < 2:
            send(chat_id, "Usage: /r username")
            return
        username = args[1].strip().lstrip("@").lower()
        conn = db()
        cur = conn.execute("DELETE FROM monitors WHERE chat_id=? AND username=?", (chat_id, username))
        conn.commit()
        conn.close()
        with lock:
            stop = monitors.pop((chat_id, username), None)
        if stop:
            stop.set()
        send(chat_id, "🗑 Removed @" + username if cur.rowcount else "That username wasn't monitored.")
    elif cmd == "/s":
        send(chat_id, f"📊 REVENANT MEDIA | DASHBOARD\nActive database entries: {len(get_rows())}\n"
             f"Your monitors: {len(get_rows(chat_id))}\nPer-chat limit: {MAX_PER_CHAT}\n"
             f"Global limit: {MAX_GLOBAL}\nCheck interval: {CHECK_EVERY_SECONDS}s",
             reply_markup=MAIN_KEYBOARD)
    elif cmd == "/facebook":
        send(chat_id, "📘 FACEBOOK\nFacebook monitoring is not enabled in this build. "
             "This menu is a placeholder; no account actions are performed.",
             reply_markup=MAIN_KEYBOARD)
    else:
        send(chat_id, "Unknown command. Send /help")

def main():
    if not BOT_TOKEN:
        raise RuntimeError("Missing BOT_TOKEN environment variable. Set it in Railway Variables.")
    print("Revenant Media is starting on the server.")
    db().close()
    restore()
    offset = 0
    while True:
        try:
            updates = tg("getUpdates", {"offset": offset, "timeout": 25}, timeout=35).get("result", [])
            for update in updates:
                offset = update["update_id"] + 1
                if "message" in update:
                    handle_message(update["message"])
        except KeyboardInterrupt:
            print("Stopped.")
            break
        except Exception as e:
            print("Polling error:", e)
            time.sleep(5)

if __name__ == "__main__":
    main()

import os
import asyncio
import time
import traceback
import requests
import yt_dlp

from pathlib import Path
from collections import defaultdict, deque
from functools import wraps
from html import escape

from dotenv import load_dotenv
from pyrogram import Client, filters
from pyrogram.handlers import MessageHandler, CallbackQueryHandler
from pyrogram.types import (
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BotCommand,
    BotCommandScopeDefault,
    BotCommandScopeAllGroupChats,
)
from pyrogram.errors import FloodWait

from pytgcalls import PyTgCalls, filters as call_filters
from pytgcalls.types import MediaStream, AudioQuality, StreamEnded, GroupCallConfig


# ==========================================================
# SNATANI MUSIC BOT - LIGHTWEIGHT CONFIGURATION
# ==========================================================

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env", override=True)

API_ID_TEXT = os.getenv("API_ID", "").strip()
API_HASH = os.getenv("API_HASH", "").strip()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY", "").strip()

OWNER_ID_TEXT = os.getenv("OWNER_ID", "").strip()
SILLYDEV_API_KEY = os.getenv("SILLYDEV_API_KEY", "").strip()
SILLYDEV_SERVER_ID = os.getenv("SILLYDEV_SERVER_ID", "").strip()
SILLYDEV_API_URL = "https://sillydev.co.uk/panel/api/client"

BOT_TITLE = "🎵 SNATANI MUSIC BOT"
POWERED_BY = "👑 POWERED BY @The_PANDEY_G"

if not API_ID_TEXT.isdigit() or not API_HASH or not BOT_TOKEN:
    raise ValueError("API_ID, API_HASH और BOT_TOKEN .env में जाँचें।")

API_ID = int(API_ID_TEXT)

# Keep HTTP connections reusable; no preload/cache/background notification system.
http = requests.Session()

bot = None
user = None
calls = None
USER_SESSION_ID = None

queues = defaultdict(deque)
current_songs = {}
loop_enabled = set()
playback_starting = set()
skip_in_progress = set()
stop_in_progress = set()
chat_generation = defaultdict(int)
stream_started_at = {}


# ==========================================================
# BASIC HELPERS
# ==========================================================

def safe_text(value):
    return escape(str(value or "Unknown"))


def bot_header():
    return (
        f"<b>{BOT_TITLE}</b>\n"
        f"<i>{POWERED_BY}</i>\n"
        "━━━━━━━━━━━━━━━━━━\n"
    )


def duration_text(seconds):
    if seconds is None:
        return "Unknown"
    try:
        seconds = max(0, int(seconds))
    except (TypeError, ValueError):
        return "Unknown"

    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def requester_name(message):
    person = message.from_user
    if not person:
        return "Unknown"
    return " ".join(
        part for part in (person.first_name, person.last_name) if part
    ) or "Unknown"


def requester_link(user_id, name):
    if not user_id:
        return safe_text(name)
    return f'<a href="tg://user?id={int(user_id)}">{safe_text(name)}</a>'


def now_playing_text(song):
    return (
        bot_header()
        + "🎶 <b>NOW PLAYING</b>\n\n"
        + f"🎧 <b>{safe_text(song.get('title'))}</b>\n"
        + f"⏱️ <b>Duration:</b> {duration_text(song.get('duration'))}\n"
        + "▶️ <b>Status:</b> Playing\n"
        + "👤 <b>Requested By:</b> "
        + requester_link(song.get("requester_id"), song.get("requester"))
        + "\n━━━━━━━━━━━━━━━━━━\n"
        + f"📋 <b>Queue:</b> {len(queues.get(song.get('chat_id'), []))} song(s)"
    )


def queue_text(chat_id):
    current = current_songs.get(chat_id)
    queue = queues.get(chat_id, deque())

    text = bot_header() + "📋 <b>MUSIC QUEUE</b>\n\n"

    if current:
        text += (
            "▶️ <b>NOW PLAYING</b>\n"
            f"🎶 {safe_text(current.get('title'))}\n"
            f"⏱️ Duration: {duration_text(current.get('duration'))}\n"
            "👤 Requested By: "
            + requester_link(current.get("requester_id"), current.get("requester"))
            + "\n\n"
        )

    if queue:
        text += "📌 <b>UP NEXT</b>\n"
        for number, song in enumerate(list(queue)[:20], start=1):
            text += (
                f"\n<b>{number}.</b> {safe_text(song.get('title'))}\n"
                f"⏱️ {duration_text(song.get('duration'))}\n"
                "👤 "
                + requester_link(song.get("requester_id"), song.get("requester"))
                + "\n"
            )
        if len(queue) > 20:
            text += f"\nऔर {len(queue) - 20} गाने बाकी हैं।"
    elif not current:
        text += "📭 Queue खाली है।"

    text += f"\n━━━━━━━━━━━━━━━━━━\n🎧 <b>आने वाले गाने:</b> {len(queue)}"
    return text


def music_keyboard(chat_id):
    loop_label = "🔁 Loop: ON" if chat_id in loop_enabled else "🔁 Loop: OFF"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("⏭️ Skip", callback_data=f"music:skip:{chat_id}"),
            InlineKeyboardButton("⏹️ Stop", callback_data=f"music:stop:{chat_id}"),
        ],
        [
            InlineKeyboardButton("📋 Queue", callback_data=f"music:queue:{chat_id}"),
            InlineKeyboardButton("🔄 Refresh", callback_data=f"music:refresh:{chat_id}"),
        ],
        [
            InlineKeyboardButton(loop_label, callback_data=f"music:loop:{chat_id}"),
            InlineKeyboardButton("🔚 End", callback_data=f"music:end:{chat_id}"),
        ],
    ])


# ==========================================================
# ADMIN PERMISSIONS
# ==========================================================

async def is_group_admin(chat_id, user_id):
    if not chat_id or not user_id or int(chat_id) > 0:
        return False
    try:
        member = await bot.get_chat_member(int(chat_id), int(user_id))
        status = str(getattr(member, "status", "")).lower()
        return any(word in status for word in ("administrator", "owner", "creator"))
    except Exception as error:
        print(f"ADMIN CHECK FAILED: {type(error).__name__}: {error}")
        return False


def admin_only(func):
    @wraps(func)
    async def wrapper(client, message, *args, **kwargs):
        person = getattr(message, "from_user", None)
        if not person or not await is_group_admin(message.chat.id, person.id):
            await message.reply_text("⛔ यह command केवल Group Admin चला सकते हैं।")
            return
        return await func(client, message, *args, **kwargs)
    return wrapper


async def answer_callback(callback, text, alert=False):
    try:
        await callback.answer(text, show_alert=alert)
    except Exception:
        pass


# ==========================================================
# YOUTUBE SEARCH + AUDIO EXTRACTION
# ==========================================================

def search_youtube(query):
    if not YOUTUBE_API_KEY:
        raise ValueError("YOUTUBE_API_KEY .env में नहीं मिली।")

    response = http.get(
        "https://www.googleapis.com/youtube/v3/search",
        params={
            "part": "snippet",
            "q": query,
            "type": "video",
            "maxResults": 1,
            "key": YOUTUBE_API_KEY,
        },
        timeout=(5, 12),
    )
    response.raise_for_status()

    items = response.json().get("items", [])
    if not items:
        return None

    item = items[0]
    return {
        "title": item["snippet"]["title"],
        "url": "https://www.youtube.com/watch?v=" + item["id"]["videoId"],
    }


def extract_audio_info(video_url):
    """Extract only when a song is about to play. No preload and no audio cache."""
    options = {
        "format": "bestaudio[acodec!=none]/bestaudio/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 15,
        "retries": 1,
        "extractor_retries": 1,
        "fragment_retries": 1,
        "cachedir": False,
    }

    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(video_url, download=False)
        if not info or not info.get("url"):
            raise ValueError("YouTube से Audio URL नहीं मिला।")

        return {
            "audio_url": info["url"],
            "duration": info.get("duration"),
            "title": info.get("title"),
        }


# ==========================================================
# PLAYBACK ENGINE
# ==========================================================

async def play_next(chat_id):
    if chat_id in playback_starting:
        return False

    playback_starting.add(chat_id)
    generation = chat_generation[chat_id]

    try:
        while queues.get(chat_id):
            if chat_generation[chat_id] != generation:
                return False

            song = queues[chat_id].popleft()

            try:
                print(f"Extracting song: {song.get('title')} | Chat={chat_id}")
                extracted = await asyncio.to_thread(
                    extract_audio_info, song["url"]
                )

                if chat_generation[chat_id] != generation:
                    return False

                song["duration"] = extracted.get("duration")
                # Keep the title returned by YouTube search for stable display.
                audio = MediaStream(
                    extracted["audio_url"],
                    AudioQuality.HIGH,
                )

                await calls.play(
                    chat_id,
                    audio,
                    config=GroupCallConfig(auto_start=True),
                )

                if chat_generation[chat_id] != generation:
                    return False

                song["chat_id"] = chat_id
                current_songs[chat_id] = song
                stream_started_at[chat_id] = time.monotonic()

                try:
                    await bot.send_message(
                        chat_id,
                        now_playing_text(song),
                        reply_markup=music_keyboard(chat_id),
                        disable_web_page_preview=True,
                    )
                except Exception as send_error:
                    print(f"Now Playing message error: {send_error}")

                print(
                    f"PLAYING: {song.get('title')} | "
                    f"Duration={duration_text(song.get('duration'))} | "
                    f"Chat={chat_id}"
                )
                return True

            except asyncio.CancelledError:
                raise
            except Exception as error:
                print(
                    f"SONG PLAY ERROR | Chat={chat_id} | "
                    f"{type(error).__name__}: {error}"
                )
                traceback.print_exc()

                if chat_generation[chat_id] != generation:
                    return False

                # Do not retry the same extraction repeatedly; move to next song.
                try:
                    await bot.send_message(
                        chat_id,
                        bot_header()
                        + f"❌ <b>{safe_text(song.get('title'))}</b> नहीं चल पाया। "
                        + "अगले गाने की कोशिश कर रहा हूँ।",
                    )
                except Exception:
                    pass

        current_songs.pop(chat_id, None)
        return False

    finally:
        playback_starting.discard(chat_id)


async def stream_ended_handler(_, update: StreamEnded):
    chat_id = update.chat_id

    if chat_id in skip_in_progress or chat_id in stop_in_progress:
        return

    started_at = stream_started_at.get(chat_id, 0)
    # Ignore delayed StreamEnded updates from the stream just replaced.
    if started_at and time.monotonic() - started_at < 2.0:
        return

    old_song = current_songs.pop(chat_id, None)
    stream_started_at.pop(chat_id, None)

    if old_song and chat_id in loop_enabled:
        queues[chat_id].appendleft(old_song)

    if queues.get(chat_id):
        await play_next(chat_id)
    else:
        try:
            await bot.send_message(chat_id, bot_header() + "✅ Queue समाप्त हो गई।")
        except Exception:
            pass


# ==========================================================
# MUSIC ACTIONS
# ==========================================================

async def skip_action(chat_id):
    if chat_id in skip_in_progress:
        return False, "Skip पहले से चल रहा है।"
    if chat_id not in current_songs:
        return False, "अभी कोई गाना नहीं चल रहा है।"

    skip_in_progress.add(chat_id)
    try:
        old_song = current_songs.pop(chat_id, None)
        stream_started_at.pop(chat_id, None)

        if queues.get(chat_id):
            # calls.play replaces the existing stream; Assistant remains in VC.
            success = await play_next(chat_id)
            if success:
                return True, "⏭️ अगला गाना शुरू हो गया है।"
            if old_song:
                current_songs.pop(chat_id, None)
            return False, "अगला गाना शुरू नहीं हो पाया।"

        try:
            await calls.pause_stream(chat_id)
        except Exception as error:
            print(f"Skip empty queue pause warning: {error}")

        return True, "📭 Queue खाली है।"
    finally:
        skip_in_progress.discard(chat_id)


async def stop_action(chat_id):
    if chat_id in stop_in_progress:
        return False, "Stop पहले से चल रहा है।"

    stop_in_progress.add(chat_id)
    try:
        chat_generation[chat_id] += 1
        queues[chat_id].clear()
        current_songs.pop(chat_id, None)
        stream_started_at.pop(chat_id, None)
        loop_enabled.discard(chat_id)

        try:
            await calls.pause_stream(chat_id)
        except Exception as error:
            print(f"Stop pause warning: {error}")

        return True, "⏹️ गाना बंद और Queue खाली कर दी गई है। Assistant VC में रहेगा।"
    finally:
        stop_in_progress.discard(chat_id)


async def end_action(chat_id):
    """End music session and disconnect Assistant; group voice chat itself stays active."""
    chat_generation[chat_id] += 1
    queues[chat_id].clear()
    current_songs.pop(chat_id, None)
    stream_started_at.pop(chat_id, None)
    loop_enabled.discard(chat_id)

    try:
        await calls.leave_call(chat_id)
    except Exception as error:
        print(f"Assistant leave warning: {error}")

    return True, "🔚 Music Session समाप्त। Assistant Voice Chat से निकल गया है।"


async def loop_action(chat_id):
    if chat_id in loop_enabled:
        loop_enabled.discard(chat_id)
        return True, "🔁 Loop बंद कर दिया गया।"
    loop_enabled.add(chat_id)
    return True, "🔁 Loop चालू कर दिया गया।"


# ==========================================================
# COMMANDS
# ==========================================================

async def start_command(client, message):
    await message.reply_text(
        bot_header()
        + "नमस्ते! 🎧 मैं Music चलाने के लिए तैयार हूँ।\n\n"
        + "<b>Commands</b>\n"
        + "/play गाने का नाम - सभी Members\n"
        + "/queue - Admin\n"
        + "/skip - Admin\n"
        + "/stop - Admin\n"
        + "/end - Admin\n"
        + "/loop - Admin\n"
        + "/restart - Owner\n"
        + "/help - Commands की जानकारी",
        disable_web_page_preview=True,
    )


async def help_command(client, message):
    await start_command(client, message)


async def play_command(client, message):
    if len(message.command) < 2:
        await message.reply_text(bot_header() + "उदाहरण: /play Kesariya")
        return

    query = " ".join(message.command[1:])
    requester = requester_name(message)
    requester_id = message.from_user.id if message.from_user else None

    status = await message.reply_text(bot_header() + "🔎 गाना खोज रहा हूँ...")

    try:
        result = await asyncio.to_thread(search_youtube, query)
        if not result:
            await status.edit_text(bot_header() + "❌ कोई गाना नहीं मिला।")
            return

        chat_id = message.chat.id
        song = {
            "title": result["title"],
            "url": result["url"],
            "requester": requester,
            "requester_id": requester_id,
            "duration": None,
            "chat_id": chat_id,
        }
        queues[chat_id].append(song)
        position = len(queues[chat_id])

        if chat_id in current_songs or chat_id in playback_starting:
            await status.edit_text(
                bot_header()
                + "✅ <b>Queue में जोड़ दिया गया।</b>\n\n"
                + f"🎶 {safe_text(song['title'])}\n"
                + f"👤 Requested By: {requester_link(requester_id, requester)}\n"
                + f"🔢 Queue Position: {position}",
                reply_markup=music_keyboard(chat_id),
                disable_web_page_preview=True,
            )
            return

        await status.edit_text(bot_header() + "⚡ गाना तैयार किया जा रहा है...")
        success = await play_next(chat_id)

        if success:
            try:
                await status.delete()
            except Exception:
                pass
        else:
            await status.edit_text(
                bot_header()
                + "⚠️ गाना अभी शुरू नहीं हो पाया। अगर Voice Chat चालू नहीं है, "
                + "तो Group में पहले Voice Chat शुरू करें। Queue में बाकी गाने रहेंगे।",
                reply_markup=music_keyboard(chat_id),
            )

    except Exception as error:
        print(f"PLAY COMMAND ERROR: {type(error).__name__}: {error}")
        traceback.print_exc()
        try:
            await status.edit_text(
                bot_header()
                + "❌ गाना खोजने या चलाने में समस्या हुई। "
                + "YOUTUBE_API_KEY और yt-dlp लॉग जाँचें।"
            )
        except Exception:
            pass


@admin_only
async def queue_command(client, message):
    chat_id = message.chat.id
    await message.reply_text(
        queue_text(chat_id),
        reply_markup=music_keyboard(chat_id),
        disable_web_page_preview=True,
    )


@admin_only
async def skip_command(client, message):
    ok, result = await skip_action(message.chat.id)
    await message.reply_text(bot_header() + result)


@admin_only
async def stop_command(client, message):
    ok, result = await stop_action(message.chat.id)
    await message.reply_text(bot_header() + result)


@admin_only
async def end_command(client, message):
    ok, result = await end_action(message.chat.id)
    await message.reply_text(bot_header() + result)


@admin_only
async def loop_command(client, message):
    ok, result = await loop_action(message.chat.id)
    await message.reply_text(
        bot_header() + result,
        reply_markup=music_keyboard(message.chat.id),
    )


async def restart_command(client, message):
    if (
        not message.from_user
        or not OWNER_ID_TEXT.isdigit()
        or str(message.from_user.id) != OWNER_ID_TEXT
    ):
        await message.reply_text("⛔ यह command केवल Bot Owner चला सकता है।")
        return

    if not SILLYDEV_API_KEY or not SILLYDEV_SERVER_ID:
        await message.reply_text(
            "❌ .env में SILLYDEV_API_KEY और SILLYDEV_SERVER_ID सेट करें।"
        )
        return

    status = await message.reply_text("🔄 SNATANI MUSIC BOT Restart हो रहा है...")

    def request_restart():
        return requests.post(
            f"{SILLYDEV_API_URL}/servers/{SILLYDEV_SERVER_ID}/power",
            headers={
                "Authorization": f"Bearer {SILLYDEV_API_KEY}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            json={"signal": "restart"},
            timeout=15,
        )

    try:
        response = await asyncio.to_thread(request_restart)
        if response.status_code in (200, 202, 204):
            print("SillyDev restart request accepted.")
        else:
            await status.edit_text(
                f"❌ Restart request असफल। HTTP {response.status_code}"
            )
    except requests.RequestException as error:
        print(f"Restart request error: {error}")
        await status.edit_text("❌ Restart request भेजने में समस्या हुई।")


# ==========================================================
# INLINE BUTTONS - ADMIN ONLY
# ==========================================================

async def music_callback(client, callback):
    parts = (callback.data or "").split(":")
    if len(parts) != 3:
        await answer_callback(callback, "Invalid Button", True)
        return

    _, action, chat_id_text = parts
    try:
        chat_id = int(chat_id_text)
    except ValueError:
        await answer_callback(callback, "Invalid Chat", True)
        return

    if not callback.message or callback.message.chat.id != chat_id:
        await answer_callback(callback, "यह बटन दूसरे Group का है।", True)
        return

    user_id = getattr(getattr(callback, "from_user", None), "id", None)
    if not await is_group_admin(chat_id, user_id):
        await answer_callback(callback, "⛔ केवल Group Admin इस्तेमाल कर सकते हैं।", True)
        return

    try:
        if action == "skip":
            ok, result = await skip_action(chat_id)
        elif action == "stop":
            ok, result = await stop_action(chat_id)
        elif action == "end":
            ok, result = await end_action(chat_id)
        elif action == "loop":
            ok, result = await loop_action(chat_id)
        elif action in ("queue", "refresh"):
            await callback.message.edit_text(
                queue_text(chat_id),
                reply_markup=music_keyboard(chat_id),
                disable_web_page_preview=True,
            )
            await answer_callback(callback, "Queue Updated")
            return
        else:
            await answer_callback(callback, "Unknown Button", True)
            return

        await answer_callback(callback, result)

        if action in ("stop", "end"):
            await callback.message.edit_text(
                bot_header() + result,
                reply_markup=None,
            )
        elif action == "skip" and chat_id in current_songs:
            await callback.message.edit_text(
                now_playing_text(current_songs[chat_id]),
                reply_markup=music_keyboard(chat_id),
            )
        else:
            await callback.message.edit_text(
                queue_text(chat_id),
                reply_markup=music_keyboard(chat_id),
                disable_web_page_preview=True,
            )

    except Exception as error:
        print(f"CALLBACK ERROR: {type(error).__name__}: {error}")
        traceback.print_exc()
        await answer_callback(callback, "❌ Action पूरा नहीं हुआ।", True)


# ==========================================================
# TELEGRAM COMMAND MENU
# ==========================================================

async def register_bot_commands():
    commands = [
        BotCommand("start", "Start Snatani Music Bot"),
        BotCommand("play", "Play a YouTube song"),
        BotCommand("queue", "Show music queue (Admin)"),
        BotCommand("skip", "Play next song (Admin)"),
        BotCommand("stop", "Stop music and clear queue (Admin)"),
        BotCommand("end", "End music session (Admin)"),
        BotCommand("loop", "Toggle song loop (Admin)"),
        BotCommand("restart", "Restart bot server (Owner)"),
        BotCommand("help", "Show commands"),
    ]
    await bot.set_bot_commands(commands, scope=BotCommandScopeDefault())
    await bot.set_bot_commands(commands, scope=BotCommandScopeAllGroupChats())


# ==========================================================
# MAIN
# ==========================================================

async def main():
    global bot, user, calls, USER_SESSION_ID

    print(f"{BOT_TITLE} Starting...")

    bot = Client(
        "SnataniMusicBot",
        api_id=API_ID,
        api_hash=API_HASH,
        bot_token=BOT_TOKEN,
    )
    user = Client(
        "UserSession",
        api_id=API_ID,
        api_hash=API_HASH,
    )
    calls = PyTgCalls(user)

    try:
        await bot.start()
        print("Bot Started")
        await register_bot_commands()

        await user.start()
        me = await user.get_me()
        USER_SESSION_ID = me.id
        if me.is_bot:
            raise RuntimeError("UserSession में Normal User Account की session string चाहिए।")

        print(f"UserSession Started: {me.first_name}")

        await calls.start()
        calls.on_update(call_filters.stream_end())(stream_ended_handler)

        handlers = [
            ("start", start_command),
            ("help", help_command),
            ("play", play_command),
            ("queue", queue_command),
            ("skip", skip_command),
            ("stop", stop_command),
            ("end", end_command),
            ("loop", loop_command),
            ("restart", restart_command),
        ]
        for command, function in handlers:
            bot.add_handler(
                MessageHandler(function, filters.command(command))
            )
            print(f"/{command} registered")

        bot.add_handler(
            CallbackQueryHandler(music_callback, filters.regex(r"^music:"))
        )

        print("SNATANI MUSIC BOT ONLINE")
        print(POWERED_BY)
        print("Public /play | Admin music controls | Multi-group queue")
        print("Preload, service notifications and extra background handlers are disabled.")

        await asyncio.Event().wait()

    finally:
        print("Snatani Music Bot shutting down...")

        for chat_id in list(current_songs):
            try:
                await calls.leave_call(chat_id)
            except Exception:
                pass

        current_songs.clear()
        queues.clear()
        loop_enabled.clear()
        playback_starting.clear()
        skip_in_progress.clear()
        stop_in_progress.clear()
        chat_generation.clear()
        stream_started_at.clear()

        try:
            if calls:
                await calls.stop()
        except Exception:
            traceback.print_exc()

        try:
            if user and user.is_connected:
                await user.stop()
        except Exception:
            traceback.print_exc()

        try:
            if bot and bot.is_connected:
                await bot.stop()
        except Exception:
            traceback.print_exc()

        try:
            http.close()
        except Exception:
            pass

        bot = None
        user = None
        calls = None


async def run_forever():
    delay = 10
    while True:
        try:
            await main()
        except Exception as error:
            print(f"BOT CRASH: {type(error).__name__}: {error}")
            traceback.print_exc()

        print(f"Bot {delay} सेकंड बाद फिर शुरू होगा...")
        await asyncio.sleep(delay)
        delay = min(delay * 2, 60)


if __name__ == "__main__":
    try:
        asyncio.run(run_forever())
    except KeyboardInterrupt:
        print("Bot manually stopped.")

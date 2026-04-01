import os
import asyncio
import tempfile
import re
import sqlite3
import urllib.request
from datetime import datetime
import yt_dlp
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    CallbackQueryHandler, ContextTypes, filters
)

# ─── КОНФИГ ───────────────────────────────────────────────────────────────────
BOT_TOKEN = "YOUR_BOT_TOKEN_HERE"   # ← вставь токен от @BotFather
ADMIN_IDS  = [123456789]             # ← вставь свой Telegram user_id (число)
MAX_FILE_MB = 50
DB_PATH     = "bot_logs.db"
# ──────────────────────────────────────────────────────────────────────────────


# ─── БАЗА ДАННЫХ ──────────────────────────────────────────────────────────────

def db_init():
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS downloads (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id       INTEGER NOT NULL,
            username      TEXT,
            full_name     TEXT,
            platform      TEXT NOT NULL,
            url           TEXT NOT NULL,
            quality       TEXT,
            media_type    TEXT,
            downloaded_at TEXT NOT NULL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id    INTEGER PRIMARY KEY,
            username   TEXT,
            full_name  TEXT,
            first_seen TEXT NOT NULL,
            last_seen  TEXT NOT NULL,
            dl_count   INTEGER DEFAULT 0
        )
    """)
    con.commit()
    con.close()


def db_log(user_id, username, full_name, platform, url, quality, media_type):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.execute("SELECT user_id FROM users WHERE user_id=?", (user_id,))
    if cur.fetchone():
        cur.execute(
            "UPDATE users SET username=?, full_name=?, last_seen=?, dl_count=dl_count+1 WHERE user_id=?",
            (username, full_name, now, user_id)
        )
    else:
        cur.execute(
            "INSERT INTO users (user_id, username, full_name, first_seen, last_seen, dl_count) VALUES (?,?,?,?,?,1)",
            (user_id, username, full_name, now, now)
        )
    cur.execute(
        "INSERT INTO downloads (user_id,username,full_name,platform,url,quality,media_type,downloaded_at) VALUES (?,?,?,?,?,?,?,?)",
        (user_id, username, full_name, platform, url, quality, media_type, now)
    )
    con.commit()
    con.close()


def db_stats():
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.execute("SELECT COUNT(*) FROM users")
    total_users = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM downloads")
    total_dl = cur.fetchone()[0]
    cur.execute("SELECT platform, COUNT(*) FROM downloads GROUP BY platform")
    by_platform = cur.fetchall()
    cur.execute("SELECT full_name,username,dl_count,last_seen FROM users ORDER BY dl_count DESC LIMIT 10")
    top_users = cur.fetchall()
    con.close()
    return total_users, total_dl, by_platform, top_users


def db_recent_downloads(limit=15):
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.execute(
        "SELECT full_name,username,platform,url,quality,downloaded_at FROM downloads ORDER BY id DESC LIMIT ?",
        (limit,)
    )
    rows = cur.fetchall()
    con.close()
    return rows


def db_all_users():
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.execute("SELECT user_id,full_name,username,first_seen,last_seen,dl_count FROM users ORDER BY dl_count DESC")
    rows = cur.fetchall()
    con.close()
    return rows


# ─── UTILS ────────────────────────────────────────────────────────────────────

def is_youtube_url(url): return bool(re.search(r"(youtube\.com|youtu\.be)", url))
def is_tiktok_url(url):  return bool(re.search(r"(tiktok\.com|vm\.tiktok\.com)", url))

def get_user_info(update: Update):
    u = update.effective_user
    if not u:
        return 0, "", "Unknown"
    return u.id, (u.username or ""), (u.full_name or "").strip()

def is_admin(update: Update):
    u = update.effective_user
    return bool(u and u.id in ADMIN_IDS)


# ─── ПОЛУЧЕНИЕ ФОРМАТОВ ───────────────────────────────────────────────────────

def _get_qualities_sync(url: str, platform: str) -> list:
    ydl_opts = {"quiet": True, "no_warnings": True, "skip_download": True}
    if platform == "tiktok":
        ydl_opts["extractor_args"] = {"tiktok": {"webpage_download": ["1"]}}
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    if platform == "tiktok":
        images = info.get("images") or []
        photo_fmts = [f for f in (info.get("formats") or []) if f.get("ext") in ("jpg","jpeg","png","webp") and f.get("url")]
        if images or photo_fmts:
            photos = images if images else photo_fmts
            return [{"type":"photos","label":"📸 Фото-карусель","format_id":"photos","photos":photos}]

    formats = info.get("formats") or []
    seen, qualities = set(), []
    lmap = {2160:"4K (2160p)",1440:"2K (1440p)",1080:"1080p",720:"720p",480:"480p",360:"360p",240:"240p",144:"144p"}
    for f in reversed(formats):
        h = f.get("height")
        if not h or f.get("vcodec") == "none":
            continue
        if h not in seen:
            seen.add(h)
            qualities.append({"type":"video","label":f"🎬 {lmap.get(h,str(h)+'p')}","height":h,
                               "format_id":f"bestvideo[height<={h}]+bestaudio/best[height<={h}]"})
    qualities.sort(key=lambda x: x.get("height", 0), reverse=True)
    return qualities


def _download_sync(url: str, fmt: str, out_dir: str, platform: str, photos_meta: list) -> list:
    files = []
    common = {"outtmpl": os.path.join(out_dir,"%(title).50s.%(ext)s"),
              "quiet":True,"no_warnings":True,"noplaylist":True}
    if platform == "tiktok":
        common["extractor_args"] = {"tiktok":{"webpage_download":["1"]}}

    if fmt == "photos":
        for i, item in enumerate(photos_meta):
            img_url = item.get("url") if isinstance(item, dict) else None
            if not img_url:
                continue
            path = os.path.join(out_dir, f"photo_{i+1:03d}.jpg")
            try:
                req = urllib.request.Request(img_url, headers={"User-Agent":"Mozilla/5.0"})
                with urllib.request.urlopen(req) as r, open(path,"wb") as o:
                    o.write(r.read())
                files.append(path)
            except Exception:
                pass
        if not files:
            with yt_dlp.YoutubeDL({**common,"format":"best"}) as ydl:
                ydl.download([url])
            for f in sorted(os.listdir(out_dir)):
                fp = os.path.join(out_dir, f)
                if os.path.isfile(fp):
                    files.append(fp)
        return files

    video_opts = {**common, "format": fmt, "merge_output_format":"mp4",
                  "postprocessors":[{"key":"FFmpegVideoConvertor","preferedformat":"mp4"}]}
    if platform == "tiktok":
        video_opts["format"] = "download_addr-0/best[format_id*=download]/bestvideo+bestaudio/best"
    with yt_dlp.YoutubeDL(video_opts) as ydl:
        ydl.download([url])
    for f in os.listdir(out_dir):
        fp = os.path.join(out_dir, f)
        if os.path.isfile(fp) and f.endswith(".mp4"):
            files.append(fp)
    return files


# ─── КОМАНДЫ ПОЛЬЗОВАТЕЛЯ ─────────────────────────────────────────────────────

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    keyboard = [[
        InlineKeyboardButton("▶️ YouTube", callback_data="platform_youtube"),
        InlineKeyboardButton("🎵 TikTok",  callback_data="platform_tiktok"),
    ]]
    await update.message.reply_text(
        "👋 Привет! Выбери платформу для скачивания:",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


# ─── АДМИН КОМАНДЫ ────────────────────────────────────────────────────────────

async def admin_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("❌ Нет доступа."); return
    await update.message.reply_text(
        "🛠 *Админ-панель*\n\n"
        "/stats — общая статистика\n"
        "/users — все пользователи\n"
        "/recent — последние 15 скачиваний",
        parse_mode="Markdown"
    )

async def admin_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("❌ Нет доступа."); return
    tu, td, bp, top = db_stats()
    p_str   = "\n".join(f"  • {p}: {c}" for p,c in bp) or "  нет данных"
    top_str = "\n".join(f"  {i+1}. {fn or 'N/A'} (@{un or '—'}) — {cnt} | {ls}"
                        for i,(fn,un,cnt,ls) in enumerate(top)) or "  нет данных"
    await update.message.reply_text(
        f"📊 *Статистика*\n\n👥 Пользователей: *{tu}*\n⬇️ Скачиваний: *{td}*\n\n"
        f"*По платформам:*\n{p_str}\n\n*Топ пользователей:*\n{top_str}",
        parse_mode="Markdown"
    )

async def admin_users(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("❌ Нет доступа."); return
    rows = db_all_users()
    if not rows:
        await update.message.reply_text("Пользователей ещё нет."); return
    lines = [f"• {fn or 'N/A'} (@{un or '—'}) | ID: {uid} | скач: {cnt} | с {fs[:10]}"
             for uid,fn,un,fs,ls,cnt in rows]
    text = "👥 *Все пользователи:*\n\n" + "\n".join(lines)
    for chunk in [text[i:i+4000] for i in range(0,len(text),4000)]:
        await update.message.reply_text(chunk, parse_mode="Markdown")

async def admin_recent(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("❌ Нет доступа."); return
    rows = db_recent_downloads()
    if not rows:
        await update.message.reply_text("Скачиваний ещё нет."); return
    lines = []
    for fn,un,platform,url,quality,dt in rows:
        su = url[:45]+"..." if len(url)>45 else url
        lines.append(f"[{dt}] {fn or 'N/A'} | {platform} | {quality or '?'}\n  {su}")
    text = "📥 *Последние скачивания:*\n\n" + "\n\n".join(lines)
    for chunk in [text[i:i+4000] for i in range(0,len(text),4000)]:
        await update.message.reply_text(chunk, parse_mode="Markdown")


# ─── FLOW ─────────────────────────────────────────────────────────────────────

async def platform_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    platform = query.data.replace("platform_", "")
    context.user_data["platform"] = platform
    emoji = "▶️" if platform == "youtube" else "🎵"
    await query.edit_message_text(
        f"{emoji} Платформа: *{platform.capitalize()}*\n\nОтправь ссылку на видео 👇",
        parse_mode="Markdown"
    )


async def handle_url(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = update.message.text.strip()
    platform = context.user_data.get("platform")

    if not platform:
        if is_youtube_url(url):   platform = "youtube"
        elif is_tiktok_url(url):  platform = "tiktok"
        else:
            await update.message.reply_text("❗ Сначала выбери платформу — /start"); return

    if platform == "youtube" and not is_youtube_url(url):
        await update.message.reply_text("❌ Это не YouTube-ссылка."); return
    if platform == "tiktok" and not is_tiktok_url(url):
        await update.message.reply_text("❌ Это не TikTok-ссылка."); return

    context.user_data["url"] = url
    context.user_data["platform"] = platform
    msg = await update.message.reply_text("⏳ Получаю доступные форматы...")

    try:
        loop = asyncio.get_event_loop()
        qualities = await loop.run_in_executor(None, _get_qualities_sync, url, platform)
    except Exception as e:
        await msg.edit_text(f"❌ Ошибка:\n`{e}`", parse_mode="Markdown"); return

    if not qualities:
        await msg.edit_text("❌ Не найдено доступных форматов."); return

    context.user_data["qualities"] = qualities

    # ── Фото-карусель ──
    if qualities[0]["format_id"] == "photos":
        photos = qualities[0].get("photos", [])
        count  = len(photos)
        context.user_data["photos_meta"]    = photos
        context.user_data["selected_photos"] = set(range(count))

        keyboard = _build_photo_keyboard(count, set(range(count)))
        await msg.edit_text(
            f"📸 *Фото-карусель TikTok* — найдено {count} фото\n\n"
            f"⚠️ *Внимание:* будут скачаны все выбранные фотографии из этого поста. "
            f"Нажми на номер фото чтобы снять/добавить выбор:",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode="Markdown"
        )
        return

    # ── Видео ──
    keyboard = [[InlineKeyboardButton(q["label"], callback_data=f"quality_{i}")]
                for i, q in enumerate(qualities)]
    await msg.edit_text("🎚 Выбери качество:", reply_markup=InlineKeyboardMarkup(keyboard))


def _build_photo_keyboard(count: int, selected: set) -> list:
    keyboard = []
    row = []
    for i in range(count):
        mark = "✅" if i in selected else "❌"
        row.append(InlineKeyboardButton(f"{mark}#{i+1}", callback_data=f"photo_toggle_{i}"))
        if len(row) == 4:
            keyboard.append(row); row = []
    if row:
        keyboard.append(row)
    sel = len(selected)
    keyboard.append([InlineKeyboardButton(f"📥 Скачать все ({count})", callback_data="photo_all")])
    keyboard.append([InlineKeyboardButton(f"⬇️ Скачать выбранные ({sel})", callback_data="photo_selected")])
    return keyboard


async def photo_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    idx      = int(query.data.replace("photo_toggle_", ""))
    selected: set = context.user_data.get("selected_photos", set())
    photos   = context.user_data.get("photos_meta", [])
    count    = len(photos)

    if idx in selected: selected.discard(idx)
    else:               selected.add(idx)
    context.user_data["selected_photos"] = selected

    keyboard = _build_photo_keyboard(count, selected)
    await query.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup(keyboard))


async def photo_download(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    photos_meta = context.user_data.get("photos_meta", [])
    selected: set = context.user_data.get("selected_photos", set())

    if query.data == "photo_all":
        to_download = list(range(len(photos_meta)))
        label = f"все {len(to_download)} фото"
    else:
        if not selected:
            await query.answer("⚠️ Не выбрано ни одного фото!", show_alert=True); return
        to_download = sorted(selected)
        label = f"{len(to_download)} фото"

    await query.edit_message_text(f"⬇️ Скачиваю {label}...")

    filtered_meta = [photos_meta[i] for i in to_download]
    url           = context.user_data.get("url")
    platform      = context.user_data.get("platform", "tiktok")
    user_id, username, full_name = get_user_info(update)

    with tempfile.TemporaryDirectory() as tmpdir:
        try:
            loop  = asyncio.get_event_loop()
            files = await loop.run_in_executor(None, _download_sync, url, "photos", tmpdir, platform, filtered_meta)
        except Exception as e:
            await query.message.reply_text(f"❌ Ошибка:\n`{e}`", parse_mode="Markdown"); return

        db_log(user_id, username, full_name, platform, url, f"photos ({len(to_download)})", "photos")

        await query.message.reply_text(f"📤 Отправляю {len(files)} фото...")
        for fpath in files:
            sz = os.path.getsize(fpath) / (1024*1024)
            if sz > MAX_FILE_MB:
                await context.bot.send_message(query.message.chat_id, f"⚠️ Файл слишком большой ({sz:.1f} МБ)"); continue
            with open(fpath,"rb") as f:
                if fpath.lower().endswith((".jpg",".jpeg",".png",".webp")):
                    await context.bot.send_photo(query.message.chat_id, photo=f)
                else:
                    await context.bot.send_document(query.message.chat_id, document=f)

    await query.message.reply_text("✅ Готово! Отправь новую ссылку или нажми /start")


async def quality_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    idx       = int(query.data.replace("quality_", ""))
    qualities = context.user_data.get("qualities", [])
    if idx >= len(qualities):
        await query.edit_message_text("❌ Ошибка. Попробуй /start"); return

    chosen   = qualities[idx]
    url      = context.user_data.get("url")
    platform = context.user_data.get("platform", "youtube")
    user_id, username, full_name = get_user_info(update)

    await query.edit_message_text(f"⬇️ Скачиваю {chosen['label']}...")

    with tempfile.TemporaryDirectory() as tmpdir:
        try:
            loop  = asyncio.get_event_loop()
            files = await loop.run_in_executor(None, _download_sync, url, chosen["format_id"], tmpdir, platform, [])
        except Exception as e:
            await query.message.reply_text(f"❌ Ошибка:\n`{e}`", parse_mode="Markdown"); return

        db_log(user_id, username, full_name, platform, url, chosen["label"], "video")

        if not files:
            await query.message.reply_text("❌ Файлы не найдены."); return

        await query.message.reply_text("📤 Отправляю видео...")
        for fpath in files:
            sz = os.path.getsize(fpath) / (1024*1024)
            if sz > MAX_FILE_MB:
                await context.bot.send_message(query.message.chat_id, f"⚠️ Файл слишком большой ({sz:.1f} МБ). Попробуй качество пониже."); continue
            with open(fpath,"rb") as f:
                await context.bot.send_video(query.message.chat_id, video=f, supports_streaming=True, filename=os.path.basename(fpath))

    await query.message.reply_text("✅ Готово! Отправь новую ссылку или нажми /start")


async def handle_non_url(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get("platform"):
        await update.message.reply_text("🔗 Жду ссылку на видео.")
    else:
        await update.message.reply_text("Нажми /start чтобы начать.")


# ─── MAIN ─────────────────────────────────────────────────────────────────────

def main():
    db_init()
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start",  start))
    app.add_handler(CommandHandler("admin",  admin_help))
    app.add_handler(CommandHandler("stats",  admin_stats))
    app.add_handler(CommandHandler("users",  admin_users))
    app.add_handler(CommandHandler("recent", admin_recent))

    app.add_handler(CallbackQueryHandler(platform_chosen, pattern=r"^platform_"))
    app.add_handler(CallbackQueryHandler(quality_chosen,  pattern=r"^quality_"))
    app.add_handler(CallbackQueryHandler(photo_toggle,    pattern=r"^photo_toggle_"))
    app.add_handler(CallbackQueryHandler(photo_download,  pattern=r"^photo_(all|selected)$"))

    app.add_handler(MessageHandler(filters.TEXT & filters.Regex(r"^https?://"), handle_url))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_non_url))

    print("🤖 Бот запущен...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()

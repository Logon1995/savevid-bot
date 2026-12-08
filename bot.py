"""
Telegram-бот «Скачать видео».
Принимает ссылку (Instagram, TikTok, YouTube, X/Twitter, Facebook, VK,
открытые посты Telegram и др.), скачивает через yt-dlp и присылает файл.

Работает через webhook: сервер может «спать», и первое же сообщение
от Telegram его будит (на бесплатном Render — примерно до 1 минуты).
"""
import asyncio
import glob
import logging
import os
import re
import shutil
import tempfile

from aiohttp import ClientSession, FormData, web
import yt_dlp

BOT_TOKEN = os.environ["BOT_TOKEN"]
# Публичный адрес сервиса, например https://savevid.onrender.com
# На Render подставляется автоматически из RENDER_EXTERNAL_URL.
PUBLIC_URL = os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL", "")
# Секрет в пути webhook, чтобы чужие не слали запросы
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "hook")
# Необязательно: cookies.txt (формат Netscape) для Instagram и др. — содержимое файла
COOKIES_TEXT = os.environ.get("COOKIES_TEXT", "")
PORT = int(os.environ.get("PORT", "10000"))

API = f"https://api.telegram.org/bot{BOT_TOKEN}"
MAX_UPLOAD = 49 * 1024 * 1024  # лимит Bot API на отправку файла — 50 МБ

URL_RE = re.compile(r"https?://\S+")
log = logging.getLogger("bot")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

COOKIE_FILE = None
if COOKIES_TEXT.strip():
    COOKIE_FILE = os.path.join(tempfile.gettempdir(), "cookies.txt")
    with open(COOKIE_FILE, "w") as f:
        f.write(COOKIES_TEXT)


async def tg(session: ClientSession, method: str, **params):
    async with session.post(f"{API}/{method}", json=params) as r:
        return await r.json()


def download(url: str, folder: str) -> list[str]:
    opts = {
        "outtmpl": os.path.join(folder, "%(title).60s_%(id)s.%(ext)s"),
        # лучшее качество, которое влезает в 50 МБ, со звуком в mp4
        "format": "bv*[filesize<45M]+ba/b[filesize<49M]/bv*+ba/b",
        "merge_output_format": "mp4",
        "noplaylist": False,
        "playlistend": 10,  # карусели Instagram — до 10 файлов
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": True,
    }
    if COOKIE_FILE:
        opts["cookiefile"] = COOKIE_FILE
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])
    files = sorted(glob.glob(os.path.join(folder, "*")))
    return [f for f in files if not f.endswith((".part", ".ytdl", ".json"))]


async def send_file(session: ClientSession, chat_id: int, path: str):
    size = os.path.getsize(path)
    name = os.path.basename(path)
    if size > MAX_UPLOAD:
        await tg(session, "sendMessage", chat_id=chat_id,
                 text=f"Файл {name} больше 50 МБ ({size // 1048576} МБ) — Telegram не даёт боту его отправить.")
        return
    ext = name.rsplit(".", 1)[-1].lower()
    if ext in ("mp4", "mov", "webm", "mkv"):
        method, field = "sendVideo", "video"
    elif ext in ("jpg", "jpeg", "png", "webp"):
        method, field = "sendPhoto", "photo"
    elif ext in ("mp3", "m4a", "ogg", "opus"):
        method, field = "sendAudio", "audio"
    else:
        method, field = "sendDocument", "document"
    form = FormData()
    form.add_field("chat_id", str(chat_id))
    if method == "sendVideo":
        form.add_field("supports_streaming", "true")
    with open(path, "rb") as fh:
        form.add_field(field, fh, filename=name)
        async with session.post(f"{API}/{method}", data=form) as r:
            res = await r.json()
    if not res.get("ok"):
        # если, например, фото слишком большое — шлём как документ
        form = FormData()
        form.add_field("chat_id", str(chat_id))
        with open(path, "rb") as fh:
            form.add_field("document", fh, filename=name)
            async with session.post(f"{API}/sendDocument", data=form) as r:
                await r.json()


async def handle_message(app: web.Application, msg: dict):
    session: ClientSession = app["session"]
    chat_id = msg["chat"]["id"]
    text = msg.get("text") or msg.get("caption") or ""

    if text.startswith("/start") or text.startswith("/help"):
        await tg(session, "sendMessage", chat_id=chat_id, text=(
            "Пришлите ссылку — я скачаю видео или фото.\n"
            "Поддерживаются Instagram, TikTok, YouTube, X/Twitter, Facebook, VK, "
            "открытые посты Telegram и многие другие сайты.\n"
            "Если я долго не отвечаю — я просыпаюсь, подождите до минуты."))
        return

    m = URL_RE.search(text)
    if not m:
        await tg(session, "sendMessage", chat_id=chat_id, text="Пришлите ссылку на видео.")
        return
    url = m.group(0)

    status = await tg(session, "sendMessage", chat_id=chat_id, text="⏳ Скачиваю…")
    folder = tempfile.mkdtemp(prefix="dl_")
    try:
        files = await asyncio.to_thread(download, url, folder)
        if not files:
            raise RuntimeError("ничего не найдено по ссылке")
        for f in files:
            await send_file(session, chat_id, f)
        await tg(session, "deleteMessage", chat_id=chat_id,
                 message_id=status["result"]["message_id"])
    except Exception as e:  # noqa: BLE001
        log.exception("download failed: %s", url)
        err = str(e)
        hint = ""
        if "instagram" in url and ("login" in err.lower() or "cookies" in err.lower() or "rate" in err.lower()):
            hint = "\nInstagram требует вход — добавьте COOKIES_TEXT в настройках сервера."
        await tg(session, "editMessageText", chat_id=chat_id,
                 message_id=status["result"]["message_id"],
                 text=f"❌ Не удалось скачать.\n{err[:300]}{hint}")
    finally:
        shutil.rmtree(folder, ignore_errors=True)


async def webhook(request: web.Request):
    if request.match_info.get("secret") != WEBHOOK_SECRET:
        return web.Response(status=403)
    update = await request.json()
    msg = update.get("message") or update.get("channel_post")
    if msg:
        # отвечаем Telegram сразу, качаем в фоне
        task = asyncio.create_task(handle_message(request.app, msg))
        request.app["tasks"].add(task)
        task.add_done_callback(request.app["tasks"].discard)
    return web.Response(text="ok")


async def health(_request):
    return web.Response(text="ok")


async def on_startup(app: web.Application):
    app["session"] = ClientSession()
    app["tasks"] = set()
    if PUBLIC_URL:
        url = f"{PUBLIC_URL.rstrip('/')}/webhook/{WEBHOOK_SECRET}"
        res = await tg(app["session"], "setWebhook", url=url,
                       allowed_updates=["message", "channel_post"],
                       drop_pending_updates=False)
        log.info("setWebhook -> %s", res)
    else:
        log.warning("PUBLIC_URL не задан — webhook не установлен")


async def on_cleanup(app: web.Application):
    await app["session"].close()


def main():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_post("/webhook/{secret}", webhook)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    web.run_app(app, host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    main()

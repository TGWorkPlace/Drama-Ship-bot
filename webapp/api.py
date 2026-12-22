import asyncio, hashlib, hmac, json, logging, re, time
from collections import OrderedDict, defaultdict, deque
from os import environ
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl

from aiohttp import web
from pyrogram.errors import PeerIdInvalid, UserIsBlocked, InputUserDeactivated

from info import BOT_TOKEN, URL, MULTIPLE_DB, DELETE_TIME, LOG_CHANNEL
from Script import script
from utils import temp, get_size, get_time
from Lucia.Bot import SilentX
from database.ia_filterdb import Media, Media2, get_file_details, normalize_query
from database.users_chats_db import db
from file_sender import send_file, needs_join, _schedule, _delete_later

logger = logging.getLogger(__name__)
routes = web.RouteTableDef()

WEBAPP_URL = environ.get("WEBAPP_URL") or URL.rstrip("/") + "/webapp"
MAX_AGE = int(environ.get("WEBAPP_AUTH_MAX_AGE", "86400"))
PAGE = 20
HTML = Path(__file__).with_name("index.html")

_tokens = OrderedDict()        # opaque id -> (user_id, file_id)
_hits = defaultdict(deque)     # (user_id, action) -> timestamps
_busy = set()
_recent = {}                   # (user_id, file_id) -> last delivery time


def validate_init_data(init_data):
    """Return the Telegram user dict if initData is genuine and fresh, else None."""
    try:
        data = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
        received = data.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected.encode(), received.encode()):
            return None
        if not -60 <= time.time() - int(data["auth_date"]) <= MAX_AGE:
            return None
        user = json.loads(data["user"])
        user["id"] = int(user["id"])
        return user
    except (KeyError, ValueError, TypeError):
        return None


def fail(code, status, **extra):
    return web.json_response({"ok": False, "error": code, **extra}, status=status)


def authenticate(request, action, limit):
    scheme, _, init_data = request.headers.get("Authorization", "").partition(" ")
    user = validate_init_data(init_data) if scheme == "tma" else None
    if not user:
        return None, fail("auth", 401)
    if user["id"] in temp.BANNED_USERS:
        return None, fail("banned", 403)
    now, hits = time.monotonic(), _hits[(user["id"], action)]
    while hits and now - hits[0] > 60:
        hits.popleft()
    if len(hits) >= limit:
        return None, fail("rate", 429)
    hits.append(now)
    return user, None


def make_token(user_id, file_id):
    token = hmac.new(BOT_TOKEN.encode(), f"{user_id}:{file_id}".encode(), hashlib.sha256).hexdigest()[:32]
    _tokens[token] = (user_id, file_id)
    _tokens.move_to_end(token)
    while len(_tokens) > 50000:
        _tokens.popitem(last=False)
    return token


@routes.get("/webapp")
@routes.get("/webapp/")
async def page(request):
    return web.FileResponse(HTML, headers={"Cache-Control": "no-cache"})


@routes.post("/api/auth")
async def auth(request):
    user, error = authenticate(request, "auth", 20)
    if error:
        return error
    keys = ("id", "first_name", "last_name", "username", "photo_url")
    return web.json_response({"ok": True, "user": {k: user.get(k) for k in keys}})


@routes.get("/api/search")
async def search(request):
    user, error = authenticate(request, "search", 40)
    if error:
        return error
    query = request.query.get("q", "").strip()[:64]
    try:
        offset = min(max(int(request.query.get("offset", 0)), 0), 200)
    except ValueError:
        offset = 0
    if len(query) < 2:
        return web.json_response({"ok": True, "results": [], "next": None})

    # Partial, case-insensitive match: every word must appear in the file name.
    conditions = []
    for word in query.split()[:8]:
        variants = {word, normalize_query(word) or word}
        pattern = "|".join(re.escape(v) for v in variants)
        conditions.append({"file_name": re.compile(pattern, re.IGNORECASE)})
    need = offset + PAGE + 1
    try:
        models = [Media, Media2] if MULTIPLE_DB else [Media]
        batches = await asyncio.gather(*(
            m.find({"$and": conditions}).sort("$natural", -1).limit(need).to_list(length=need)
            for m in models))
    except Exception:
        logger.exception("Web app search failed")
        return fail("server", 500)
    files = [f for batch in batches for f in batch]
    results = [{"id": make_token(user["id"], f.file_id), "name": f.file_name,
                "size": get_size(f.file_size)} for f in files[offset:offset + PAGE]]
    more = len(files) > offset + PAGE and offset + PAGE <= 200
    return web.json_response({"ok": True, "results": results, "next": offset + PAGE if more else None})


@routes.post("/api/get-file")
async def get_file(request):
    user, error = authenticate(request, "get", 10)
    if error:
        return error
    uid = user["id"]
    try:
        owner, file_id = _tokens[(await request.json())["id"]]
    except (KeyError, TypeError, ValueError):
        return fail("expired", 404)
    if owner != uid:
        return fail("expired", 404)

    key = (uid, file_id)
    if key in _busy:
        return fail("busy", 409)
    if time.monotonic() - _recent.get(key, -100) < 10:
        return web.json_response({"ok": True})
    _busy.add(key)
    bot_link = f"https://t.me/{temp.U_NAME}?start=webapp"
    try:
        if await needs_join(SilentX, SimpleNamespace(from_user=SimpleNamespace(id=uid)), uid):
            return fail("join", 403, link=bot_link)
        details = await get_file_details(file_id)
        if not details:
            return fail("missing", 404)
        message = await send_file(SilentX, uid, uid, details[0])
        if not message:
            return fail("send", 502)
    except (PeerIdInvalid, UserIsBlocked, InputUserDeactivated):
        return fail("start", 403, link=bot_link)
    except Exception:
        logger.exception("Web app delivery to %s failed", uid)
        return fail("send", 502)
    else:
        _recent[key] = time.monotonic()
        _schedule(after_send(user, message))
        return web.json_response({"ok": True})
    finally:
        _busy.discard(key)


async def after_send(user, message):
    """Same bookkeeping and auto-delete as the bot's button delivery."""
    uid, name = user["id"], user.get("first_name", "User")
    try:
        if not await db.is_user_exist(uid):
            await db.add_user(uid, name)
            await SilentX.send_message(LOG_CHANNEL, script.LOG_TEXT_P.format(uid, name.replace("<", "")))
    except Exception as e:
        logger.error("Saving user failed: %s", e)
    try:
        notice = await message.reply_text(
            f"<b>♻️ This file will auto delete after {get_time(DELETE_TIME)}.\n\nPlease forward it somewhere else.</b>",
            quote=True)
        await _delete_later([message], notice, "<b>Your file has been deleted.</b>")
    except Exception as e:
        logger.error("Auto delete setup failed: %s", e)

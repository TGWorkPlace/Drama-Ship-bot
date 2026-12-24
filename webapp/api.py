import asyncio, hashlib, hmac, json, logging, re, time
from collections import OrderedDict, defaultdict, deque
from os import environ
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl

from aiohttp import web
from pyrogram.errors import PeerIdInvalid, UserIsBlocked, InputUserDeactivated

from info import BOT_TOKEN, URL, MULTIPLE_DB, DELETE_TIME, LOG_CHANNEL, LANGUAGES, QUALITIES, SEASONS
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
HTML = Path(__file__).with_name("index.html")
SDK = Path(__file__).with_name("telegram-web-app.js")
# Same lists as the auto filter buttons (info.py), without the blank spacer entries
FILTERS = {"quality": [q.lower() for q in QUALITIES if q],
           "language": [l.lower() for l in LANGUAGES if l],
           "season": [s.lower() for s in SEASONS if s]}
PAGE_SIZE = 30                 # results per search request; keeps memory flat
BULK_LIMIT = 10                # files per request; the page sends larger selections in batches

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


@routes.get("/webapp/telegram-web-app.js")
async def sdk(request):
    return web.FileResponse(SDK, headers={"Cache-Control": "public, max-age=3600"})


@routes.post("/api/auth")
async def auth(request):
    user, error = authenticate(request, "auth", 20)
    if error:
        return error
    keys = ("id", "first_name", "last_name", "username", "photo_url")
    return web.json_response({"ok": True, "user": {k: user.get(k) for k in keys},
                              "filters": FILTERS})


def filter_pattern(kind, value):
    if kind == "season":  # s01 also matches S01E04, S1 and "Season 1"
        term = rf"(?:s|season[\s._-]*)0?{int(value[1:])}(?![0-9])"
    else:
        term = re.escape(value) + r"(?![a-z0-9])"
    return re.compile(r"(?<![a-z0-9])" + term, re.IGNORECASE)


@routes.get("/api/search")
async def search(request):
    user, error = authenticate(request, "search", 40)
    if error:
        return error
    query = request.query.get("q", "").strip()[:64]
    if len(query) < 2:
        return web.json_response({"ok": True, "results": []})

    # Partial, case-insensitive match: every word must appear in the file name.
    conditions = []
    for word in query.split()[:8]:
        variants = {word, normalize_query(word) or word}
        pattern = "|".join(re.escape(v) for v in variants)
        conditions.append({"file_name": re.compile(pattern, re.IGNORECASE)})
    for kind, allowed in FILTERS.items():
        value = request.query.get(kind, "").lower()
        if value in allowed:
            conditions.append({"file_name": filter_pattern(kind, value)})
    try:
        models = [Media, Media2] if MULTIPLE_DB else [Media]
        # offset is "n" per database, e.g. "30,0"
        offsets = [max(int(x), 0) for x in request.query.get("offset", "0,0").split(",")] + [0]
        files, more = [], False
        for n, model in enumerate(models):
            room = PAGE_SIZE - len(files)
            cursor = model.find({"$and": conditions}).sort("$natural", -1).skip(offsets[n]).limit(room + 1)
            batch = await cursor.to_list(length=room + 1)  # one extra shows if there is more
            files += batch[:room]
            offsets[n] += len(batch[:room])
            more = more or len(batch) > room
    except ValueError:
        return fail("invalid", 400)
    except Exception:
        logger.exception("Web app search failed")
        return fail("server", 500)
    results = [{"id": make_token(user["id"], f.file_id), "name": f.file_name,
                "size": get_size(f.file_size)} for f in files]
    return web.json_response({"ok": True, "results": results,
                              "next": ",".join(map(str, offsets[:2])) if more else ""})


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


async def find_files(file_ids):
    """Fetch many files with one query per database, keyed by file_id."""
    models = [Media2, Media] if MULTIPLE_DB else [Media]  # primary wins, as in get_file_details
    batches = await asyncio.gather(*(
        m.find({"file_id": {"$in": file_ids}}).to_list(length=None) for m in models))
    return {f.file_id: f for batch in batches for f in batch}


@routes.post("/api/send-selected")
async def send_selected(request):
    user, error = authenticate(request, "bulk", 30)
    if error:
        return error
    uid = user["id"]
    try:
        ids = (await request.json())["ids"]
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            return fail("invalid", 400)
    except (KeyError, TypeError, ValueError):
        return fail("invalid", 400)
    ids = list(dict.fromkeys(ids))  # drop duplicates, keep order
    if not 1 <= len(ids) <= BULK_LIMIT:
        return fail("invalid", 400)

    lock = (uid, "bulk")
    if lock in _busy:
        return fail("busy", 409)
    _busy.add(lock)
    bot_link = f"https://t.me/{temp.U_NAME}?start=webapp"
    sent, failed, expired, messages = [], [], [], []
    try:
        if await needs_join(SilentX, SimpleNamespace(from_user=SimpleNamespace(id=uid)), uid):
            return fail("join", 403, link=bot_link)
        # Only ids issued to this user by /api/search resolve to a file.
        wanted = {}
        for i in ids:
            owner, file_id = _tokens.get(i, (None, None))
            if owner == uid:
                wanted[i] = file_id
            else:
                expired.append(i)
        found = await find_files(list(wanted.values())) if wanted else {}

        for i, file_id in wanted.items():
            key = (uid, file_id)
            if file_id not in found or key in _busy:
                failed.append(i)
                continue
            if time.monotonic() - _recent.get(key, -100) < 10:
                sent.append(i)  # delivered moments ago; don't send it twice
                continue
            _busy.add(key)
            try:
                message = await send_file(SilentX, uid, uid, found[file_id])
                if message:
                    messages.append(message)
                    sent.append(i)
                    _recent[key] = time.monotonic()
                else:
                    failed.append(i)
            except (PeerIdInvalid, UserIsBlocked, InputUserDeactivated):
                if not sent:
                    return fail("start", 403, link=bot_link)
                failed.extend(x for x in wanted if x not in sent and x not in failed)
                break
            except Exception:
                logger.exception("Bulk delivery of one file to %s failed", uid)
                failed.append(i)
            finally:
                _busy.discard(key)
            await asyncio.sleep(1)  # Telegram allows about one message per second per chat
        return web.json_response({"ok": True, "sent": sent, "failed": failed, "expired": expired})
    except Exception:
        logger.exception("Bulk delivery to %s failed", uid)
        return fail("server", 500)
    finally:
        _busy.discard(lock)
        if messages:
            _schedule(after_send(user, *messages))


async def after_send(user, *messages):
    """Same bookkeeping and auto-delete as the bot's button delivery."""
    uid, name = user["id"], user.get("first_name", "User")
    try:
        if not await db.is_user_exist(uid):
            await db.add_user(uid, name)
            await SilentX.send_message(LOG_CHANNEL, script.LOG_TEXT_P.format(uid, name.replace("<", "")))
    except Exception as e:
        logger.error("Saving user failed: %s", e)
    try:
        one = len(messages) == 1
        notice = await messages[-1].reply_text(
            f"<b>♻️ {'This file' if one else 'These files'} will auto delete after {get_time(DELETE_TIME)}.\n\nPlease forward {'it' if one else 'them'} somewhere else.</b>",
            quote=True)
        await _delete_later(list(messages), notice,
                            f"<b>Your {'file has' if one else 'files have'} been deleted.</b>")
    except Exception as e:
        logger.error("Auto delete setup failed: %s", e)

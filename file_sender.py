import asyncio
import logging

from pyrogram.errors import FloodWait
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from info import *
from Script import script
from utils import temp, get_settings, get_size, get_time, is_subscribed, is_req_subscribed
from database.users_chats_db import db
from database.ia_filterdb import get_file_details

logger = logging.getLogger(__name__)
_delete_tasks = set()


async def needs_join(client, query, grp_id):
    """True if the user still has to join a force-sub channel."""
    try:
        settings = await get_settings(int(grp_id))
        channels = list(settings.get('fsub_id', [])) + list(AUTH_CHANNEL) + list(AUTH_REQ_CHANNEL)
        for chnl in dict.fromkeys(channels):
            if chnl in AUTH_REQ_CHANNEL:
                joined = await is_req_subscribed(client, query, chnl)
            else:
                joined = await is_subscribed(client, query.from_user.id, chnl)
            if not joined:
                return True
        return False
    except Exception as e:
        logger.error(f"Force-sub check failed: {e}")
        return True  # let the /start flow handle it


def _clean_title(file_name):
    return ' '.join(x for x in file_name.split() if not x.startswith(('[', '@', 'www.')))


async def send_file(client, user_id, grp_id, file):
    settings = await get_settings(int(grp_id))
    title = _clean_title(file.file_name)
    caption = file.caption
    template = settings.get('caption', CUSTOM_FILE_CAPTION)
    if template:
        try:
            caption = template.format(file_name=title, file_size=get_size(file.file_size), file_caption=caption or '')
        except Exception as e:
            logger.exception(e)
    kwargs = dict(
        chat_id=user_id,
        file_id=file.file_id,
        caption=title if caption is None else caption,
        protect_content=settings.get('file_secure', PROTECT_CONTENT),
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('𝖴𝗉𝖽𝖺𝗍𝖾 𝖢𝗁𝖺𝗇𝗇𝖾𝗅', url=UPDATE_CHANNEL_LNK)]])
    )
    try:
        return await client.send_cached_media(**kwargs)
    except FloodWait as e:
        await asyncio.sleep(e.value)
        return await client.send_cached_media(**kwargs)


def _schedule(coro):
    task = asyncio.create_task(coro)
    _delete_tasks.add(task)
    task.add_done_callback(_delete_tasks.discard)


async def _delete_later(messages, notice, text):
    await asyncio.sleep(DELETE_TIME)
    for msg in messages:
        try:
            await msg.delete()
        except Exception as e:
            logger.error(f"Auto delete failed: {e}")
    try:
        await notice.edit_text(text)
    except Exception as e:
        logger.error(f"Auto delete notice failed: {e}")


async def deliver_from_button(client, query, file_ids, fallback_url):
    """Send files to the clicker's PM; open the bot via deep link if that isn't possible."""
    user = query.from_user
    if user.id in temp.BANNED_USERS:
        return await query.answer("🚫 ʏᴏᴜ ᴀʀᴇ ʙᴀɴɴᴇᴅ", show_alert=True)
    grp_id = query.message.chat.id
    if await needs_join(client, query, grp_id):
        return await query.answer(url=fallback_url)

    files = []
    for file_id in file_ids:
        details = await get_file_details(file_id)
        if details:
            files.append(details[0])
    if not files:
        return await query.answer("ɴᴏ ꜱᴜᴄʜ ꜰɪʟᴇ ᴇxɪꜱᴛꜱ !", show_alert=True)

    # The first send tells us whether the bot is allowed to message this user.
    try:
        sent = [await send_file(client, user.id, grp_id, files[0])]
    except Exception as e:
        logger.info(f"Direct send to {user.id} failed: {e}")
        return await query.answer(url=fallback_url)

    try:
        await query.answer("✅ ꜱᴇɴᴛ ᴛᴏ ʏᴏᴜʀ ᴘᴍ")
    except Exception as e:
        logger.info(f"Callback answer failed: {e}")

    try:
        if not await db.is_user_exist(user.id):
            await db.add_user(user.id, user.first_name)
            await client.send_message(LOG_CHANNEL, script.LOG_TEXT_P.format(user.id, user.mention))
    except Exception as e:
        logger.error(f"Saving user failed: {e}")

    for file in files[1:]:
        try:
            sent.append(await send_file(client, user.id, grp_id, file))
        except Exception as e:
            logger.error(f"Send failed for {user.id}: {e}")

    notice = await sent[-1].reply_text(
        f"<b>♻️ ᴛʜɪꜱ ꜰɪʟᴇ ᴡɪʟʟ ᴀᴜᴛᴏ ᴅᴇʟᴇᴛᴇ ᴀꜰᴛᴇʀ {get_time(DELETE_TIME)}\n\nᴘʟᴇᴀꜱᴇ ꜰᴏʀᴡᴀʀᴅ ɪᴛ ꜱᴏᴍᴇᴡʜᴇʀᴇ ᴇʟꜱᴇ.</b>",
        quote=True
    )
    _schedule(_delete_later(sent, notice, "<b>ʏᴏᴜʀ ᴠɪᴅᴇᴏ / ꜰɪʟᴇ ɪꜱ ꜱᴜᴄᴄᴇꜱꜱꜰᴜʟʟʏ ᴅᴇʟᴇᴛᴇᴅ !!</b>"))

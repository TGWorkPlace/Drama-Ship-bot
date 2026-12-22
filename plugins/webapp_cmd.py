from pyrogram import Client, filters
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from info import AUTH_CHANNEL, AUTH_REQ_CHANNEL
from utils import temp, get_settings, is_subscribed, is_req_subscribed
from database.users_chats_db import db
from webapp.api import WEBAPP_URL


@Client.on_message(filters.private & filters.incoming & filters.command(["start", "webapp"]), group=-1)
async def open_webapp(client, message):
    command = message.command
    if command[0].lower() == "start" and command[1:] != ["webapp"]:
        return  # every other /start is handled by commands.py
    user = message.from_user
    if user.id in temp.BANNED_USERS:
        return
    if not await db.is_user_exist(user.id):
        await db.add_user(user.id, user.first_name)

    settings = await get_settings(user.id)
    buttons = []
    for chat in dict.fromkeys(list(settings.get("fsub_id", [])) + AUTH_CHANNEL + AUTH_REQ_CHANNEL):
        request = chat in AUTH_REQ_CHANNEL
        joined = (await is_req_subscribed(client, message, chat) if request
                  else await is_subscribed(client, user.id, chat))
        if not joined:
            link = await client.create_chat_invite_link(chat, creates_join_request=request)
            buttons.append([InlineKeyboardButton("Join channel", url=link.invite_link)])

    text = ("Join the channel(s) below, then open File Search." if buttons
            else "You're all set. Open File Search to get your files.")
    buttons.append([InlineKeyboardButton("🔎 Open File Search", web_app=WebAppInfo(url=WEBAPP_URL))])
    await message.reply_text(text, reply_markup=InlineKeyboardMarkup(buttons))
    message.stop_propagation()

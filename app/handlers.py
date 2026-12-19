import html
import json
import logging

from aiogram import Bot, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (BufferedInputFile, BusinessConnection, CallbackQuery,
                           BusinessMessagesDeleted, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message, WebAppInfo)
from sqlalchemy import func, select

from . import db, texts
from .config import MAX_MEDIA_BYTES, WEBAPP_URL

log = logging.getLogger("keeper")
router = Router()


def esc(s: str | None) -> str:
    return html.escape(s or "")


def app_keyboard() -> InlineKeyboardMarkup | None:
    if not WEBAPP_URL:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🗂  Открыть архив", web_app=WebAppInfo(url=WEBAPP_URL))
    ]])


# ───────────────────────── личный чат с ботом ─────────────────────────

@router.message(CommandStart())
async def cmd_start(m: Message, bot: Bot):
    me = await bot.me()
    await m.answer(texts.START.format(username=me.username), reply_markup=app_keyboard())


@router.message(Command("help"))
async def cmd_help(m: Message):
    await m.answer(texts.HELP, reply_markup=app_keyboard())


@router.message(Command("app"))
async def cmd_app(m: Message):
    await m.answer("<b>🗂 Ваш архив</b>\nУдалённое, изменённое и медиа — в одном месте.",
                   reply_markup=app_keyboard())


@router.message(Command("status"))
async def cmd_status(m: Message, bot: Bot):
    uid = m.from_user.id
    me = await bot.me()
    if not await db.has_connection(uid):
        await m.answer(texts.NOT_CONNECTED.format(username=me.username))
        return
    async with db.Session() as s:
        base = select(func.count()).select_from(db.Message).where(db.Message.owner_id == uid)
        total = await s.scalar(base)
        deleted = await s.scalar(base.where(db.Message.deleted.is_(True), db.Message.outgoing.is_(False)))
        edited = await s.scalar(base.where(db.Message.edited.is_(True)))
    await m.answer(texts.STATUS.format(state="активно 🟢", total=total, deleted=deleted, edited=edited),
                   reply_markup=app_keyboard())


# ───────────────────────── бизнес-подключение ─────────────────────────

@router.business_connection()
async def on_connection(bc: BusinessConnection, bot: Bot):
    await db.upsert_connection(bc.id, bc.user.id, bc.user_chat_id, bool(bc.is_enabled))
    try:
        await bot.send_message(
            bc.user_chat_id,
            texts.CONNECTED if bc.is_enabled else texts.DISCONNECTED,
            reply_markup=app_keyboard())
    except Exception:
        log.exception("cannot notify owner about connection")


async def resolve_connection(bot: Bot, cid: str) -> db.Connection | None:
    conn = await db.get_connection(cid)
    if conn:
        return conn
    try:  # база могла быть очищена — восстановим подключение у Telegram
        bc = await bot.get_business_connection(cid)
        await db.upsert_connection(bc.id, bc.user.id, bc.user_chat_id, bool(bc.is_enabled))
        return await db.get_connection(cid)
    except Exception:
        log.warning("unknown business connection %s", cid)
        return None


# ───────────────────────── разбор сообщения ─────────────────────────

def extract_media(m: Message):
    """-> (type, file_id, size, file_name, mime) | None"""
    if m.photo:
        p = m.photo[-1]
        return "photo", p.file_id, p.file_size, None, "image/jpeg"
    if m.video:
        v = m.video
        return "video", v.file_id, v.file_size, v.file_name, v.mime_type or "video/mp4"
    if m.video_note:
        v = m.video_note
        return "video_note", v.file_id, v.file_size, None, "video/mp4"
    if m.voice:
        v = m.voice
        return "voice", v.file_id, v.file_size, None, v.mime_type or "audio/ogg"
    if m.audio:
        a = m.audio
        return "audio", a.file_id, a.file_size, a.file_name, a.mime_type or "audio/mpeg"
    if m.animation:
        a = m.animation
        return "animation", a.file_id, a.file_size, a.file_name, a.mime_type or "video/mp4"
    if m.sticker:
        st = m.sticker
        mime = "application/x-tgsticker" if st.is_animated else ("video/webm" if st.is_video else "image/webp")
        return "sticker", st.file_id, st.file_size, None, mime
    if m.document:
        d = m.document
        return "document", d.file_id, d.file_size, d.file_name, d.mime_type or "application/octet-stream"
    return None


def describe_other(m: Message) -> str | None:
    if m.location:
        return "📍 Геолокация"
    if m.venue:
        return f"📍 {m.venue.title}"
    if m.contact:
        return f"👤 Контакт: {m.contact.first_name} {m.contact.phone_number}"
    if m.poll:
        return f"📊 Опрос: {m.poll.question}"
    if m.dice:
        return f"🎲 {m.dice.emoji} {m.dice.value}"
    return None


async def download(bot: Bot, file_id: str, size: int | None) -> bytes | None:
    if size and size > MAX_MEDIA_BYTES:
        return None
    try:
        buf = await bot.download(file_id)
        return buf.read() if buf else None
    except Exception as e:
        log.info("download failed: %s", e)
        return None


async def store(bot: Bot, m: Message) -> db.Message | None:
    conn = await resolve_connection(bot, m.business_connection_id)
    if not conn or not conn.is_enabled:
        return None
    owner = conn.user_id
    settings = await db.get_settings(owner)

    chat = m.chat
    title = chat.full_name if chat.type == "private" else (chat.title or "")
    await db.upsert_chat(owner, chat.id, title, chat.username)

    sender = m.from_user
    text = m.text or m.caption or ""
    media = extract_media(m)
    mtype = file_id = fname = mime = size = None
    blob = None
    ttl = False
    if media:
        mtype, file_id, size, fname, mime = media
        if settings.save_media:
            blob = await download(m.bot or bot, file_id, size)
    else:
        other = describe_other(m)
        if other and not text:
            text = other
        elif not text and not other:
            mtype, ttl = "hidden", True

    data = dict(
        owner_id=owner, connection_id=m.business_connection_id, chat_id=chat.id,
        message_id=m.message_id, from_id=sender.id if sender else None,
        from_name=sender.full_name if sender else title,
        outgoing=bool(sender and sender.id == owner),
        text=text, media_type=mtype, file_id=file_id, file_name=fname, mime=mime,
        file_size=size, ttl=ttl, date=db.to_naive_utc(m.date),
    )
    return await db.save_message(data, blob)


# ───────────────────────── события бизнес-чатов ─────────────────────────

@router.business_message()
async def on_business_message(m: Message, bot: Bot):
    try:
        await store(bot, m)
    except Exception:
        log.exception("store failed")


@router.edited_business_message()
async def on_edited(m: Message, bot: Bot):
    try:
        conn = await resolve_connection(bot, m.business_connection_id)
        if not conn:
            return
        new_text = m.text or m.caption or ""
        row, old = await db.apply_edit(m.business_connection_id, m.chat.id, m.message_id, new_text)
        if row is None:
            await store(bot, m)
            return
        if old == new_text or row.outgoing:
            return
        if not (await db.get_settings(conn.user_id)).notify_edited:
            return
        await bot.send_message(
            conn.user_chat_id,
            f"<b>✏️ Сообщение изменено</b>\n"
            f"👤 {esc(row.from_name)}\n\n"
            f"<b>Было</b>\n<blockquote>{esc(old) or '—'}</blockquote>\n"
            f"<b>Стало</b>\n<blockquote>{esc(new_text) or '—'}</blockquote>",
            reply_markup=app_keyboard())
    except Exception:
        log.exception("edit handler failed")


SENDERS = {
    "photo": ("send_photo", "photo"),
    "video": ("send_video", "video"),
    "video_note": ("send_video_note", "video_note"),
    "voice": ("send_voice", "voice"),
    "audio": ("send_audio", "audio"),
    "animation": ("send_animation", "animation"),
    "document": ("send_document", "document"),
    "sticker": ("send_sticker", "sticker"),
}


def deleted_caption(row: db.Message) -> str:
    when = row.date.strftime("%d.%m %H:%M")
    body = f"\n\n<blockquote>{esc(row.text[:700])}</blockquote>" if row.text else ""
    if row.ttl:
        body = "\n\n<i>Telegram не передал содержимое — вероятно, это исчезающее медиа.</i>"
    return f"<b>🗑 Сообщение удалено</b>\n👤 {esc(row.from_name)} · {when}{body}"


async def push_deleted(bot: Bot, chat_id: int, row: db.Message):
    cap = deleted_caption(row)
    sender = SENDERS.get(row.media_type or "")
    if sender:
        method, arg = sender
        blob = await db.get_blob(row.id) if row.has_blob else None
        src = BufferedInputFile(blob, filename=row.file_name or f"{row.media_type}") if blob else row.file_id
        try:
            if row.media_type in ("sticker", "video_note"):
                await getattr(bot, method)(chat_id, **{arg: src})
                await bot.send_message(chat_id, cap, reply_markup=app_keyboard())
            else:
                await getattr(bot, method)(chat_id, **{arg: src}, caption=cap[:1024])
            return
        except Exception as e:
            log.info("media resend failed: %s", e)
    await bot.send_message(chat_id, cap, reply_markup=app_keyboard())


@router.deleted_business_messages()
async def on_deleted(ev: BusinessMessagesDeleted, bot: Bot):
    try:
        conn = await resolve_connection(bot, ev.business_connection_id)
        if not conn:
            return
        rows = await db.mark_deleted(ev.business_connection_id, ev.chat.id, list(ev.message_ids))
        if not rows or not (await db.get_settings(conn.user_id)).notify_deleted:
            return
        incoming = [r for r in rows if not r.outgoing]
        for r in incoming[:8]:
            await push_deleted(bot, conn.user_chat_id, r)
        if len(incoming) > 8:
            await bot.send_message(
                conn.user_chat_id,
                f"…и ещё <b>{len(incoming) - 8}</b> удалённых — они в архиве.",
                reply_markup=app_keyboard())
    except Exception:
        log.exception("delete handler failed")

import hashlib
import hmac
import json
import time
from datetime import datetime
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import and_, case, func, select

from . import db
from .bot import bot
from .config import BOT_TOKEN

router = APIRouter(prefix="/api")

VISUAL = ["photo", "video", "video_note", "animation"]


# ───────────── проверка initData мини-приложения ─────────────

def validate_init_data(init_data: str, max_age: int = 86400) -> dict:
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
        received = parsed.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, received):
            raise ValueError("bad hash")
        if time.time() - int(parsed.get("auth_date", "0")) > max_age:
            raise ValueError("expired")
        return json.loads(parsed["user"])
    except Exception:
        raise HTTPException(401, "invalid init data")


def current_user(request: Request) -> dict:
    init = request.headers.get("x-init-data") or request.query_params.get("auth", "")
    if not init:
        raise HTTPException(401, "open from Telegram")
    return validate_init_data(init)


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat() + "Z" if dt else None


def dump(m: db.Message, titles: dict[int, str]) -> dict:
    return {
        "id": m.id, "chat_id": m.chat_id, "chat": titles.get(m.chat_id, ""),
        "from_name": m.from_name, "outgoing": m.outgoing, "text": m.text,
        "media_type": m.media_type, "file_name": m.file_name, "mime": m.mime,
        "size": m.file_size, "has_media": bool(m.has_blob or m.file_id),
        "ttl": m.ttl, "deleted": m.deleted, "deleted_at": iso(m.deleted_at),
        "edited": m.edited, "history": json.loads(m.history or "[]"),
        "date": iso(m.date),
    }


# ───────────── эндпоинты ─────────────

@router.get("/me")
async def me(user: dict = Depends(current_user)):
    uid = user["id"]
    async with db.Session() as s:
        M = db.Message
        base = select(func.count()).select_from(M).where(M.owner_id == uid)
        stats = {
            "total": await s.scalar(base),
            "deleted": await s.scalar(base.where(M.deleted.is_(True), M.outgoing.is_(False))),
            "edited": await s.scalar(base.where(M.edited.is_(True))),
            "media": await s.scalar(base.where(M.media_type.in_(VISUAL))),
            "hidden": await s.scalar(base.where(M.ttl.is_(True))),
            "chats": await s.scalar(select(func.count()).select_from(db.Chat).where(db.Chat.owner_id == uid)),
        }
    st = await db.get_settings(uid)
    return {
        "user": {"id": uid, "name": user.get("first_name", "")},
        "connected": await db.has_connection(uid),
        "stats": stats,
        "settings": {"notify_deleted": st.notify_deleted, "notify_edited": st.notify_edited,
                     "save_media": st.save_media},
    }


@router.get("/chats")
async def chats(user: dict = Depends(current_user)):
    uid = user["id"]
    M = db.Message
    async with db.Session() as s:
        rows = (await s.execute(
            select(
                M.chat_id, func.count(), func.max(M.id),
                func.sum(case((and_(M.deleted.is_(True), M.outgoing.is_(False)), 1), else_=0)),
            ).where(M.owner_id == uid).group_by(M.chat_id))).all()
        titles = {c.chat_id: c for c in (await s.scalars(select(db.Chat).where(db.Chat.owner_id == uid))).all()}
        last_ids = [r[2] for r in rows]
        last = {m.id: m for m in (await s.scalars(select(M).where(M.id.in_(last_ids)))).all()} if last_ids else {}
    out = []
    for chat_id, total, last_id, deleted in rows:
        c = titles.get(chat_id)
        lm = last.get(last_id)
        preview = ""
        if lm:
            preview = lm.text or {"photo": "Фото", "video": "Видео", "voice": "Голосовое",
                                  "video_note": "Кружок", "sticker": "Стикер", "document": "Файл",
                                  "audio": "Аудио", "animation": "GIF", "hidden": "Скрытое сообщение"
                                  }.get(lm.media_type or "", "")
        out.append({
            "chat_id": chat_id, "title": (c.title if c else "") or "Без названия",
            "username": c.username if c else None, "total": total, "deleted": int(deleted or 0),
            "preview": preview[:90], "last_date": iso(lm.date) if lm else None,
            "last_id": last_id,
        })
    out.sort(key=lambda x: x["last_id"], reverse=True)
    return out


@router.get("/messages")
async def messages(chat_id: int | None = None, filter: str = "all", q: str = "",
                   before: int | None = None, limit: int = 40,
                   user: dict = Depends(current_user)):
    uid = user["id"]
    M = db.Message
    limit = max(1, min(limit, 100))
    cond = [M.owner_id == uid]
    if chat_id is not None:
        cond.append(M.chat_id == chat_id)
    if filter == "deleted":
        cond.append(M.deleted.is_(True))
    elif filter == "edited":
        cond.append(M.edited.is_(True))
    elif filter == "media":
        cond.append(M.media_type.in_(VISUAL))
    elif filter == "hidden":
        cond.append(M.ttl.is_(True))
    if q.strip():
        cond.append(M.text.ilike(f"%{q.strip()}%"))
    if before:
        cond.append(M.id < before)
    async with db.Session() as s:
        rows = (await s.scalars(select(M).where(*cond).order_by(M.id.desc()).limit(limit))).all()
        ids = {r.chat_id for r in rows}
        titles = {}
        if ids:
            for c in (await s.scalars(select(db.Chat).where(db.Chat.owner_id == uid, db.Chat.chat_id.in_(ids)))).all():
                titles[c.chat_id] = c.title
    return {"items": [dump(r, titles) for r in rows],
            "next": rows[-1].id if len(rows) == limit else None}


@router.get("/media/{pk}")
async def media(pk: int, request: Request, user: dict = Depends(current_user)):
    async with db.Session() as s:
        row = await s.get(db.Message, pk)
    if not row or row.owner_id != user["id"]:
        raise HTTPException(404)
    data = await db.get_blob(pk) if row.has_blob else None
    if data is None and row.file_id:
        try:
            buf = await bot.download(row.file_id)
            data = buf.read() if buf else None
        except Exception:
            data = None
    if data is None:
        raise HTTPException(404, "media unavailable")

    mime = row.mime or "application/octet-stream"
    total = len(data)
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, max-age=86400"}
    rng = request.headers.get("range")
    if rng and rng.startswith("bytes="):
        try:
            a, _, b = rng[6:].partition("-")
            start = int(a) if a else 0
            end = int(b) if b else total - 1
            end = min(end, total - 1)
            headers["Content-Range"] = f"bytes {start}-{end}/{total}"
            return Response(data[start:end + 1], status_code=206, media_type=mime, headers=headers)
        except ValueError:
            pass
    if row.file_name:
        headers["Content-Disposition"] = f'inline; filename="{row.file_name.encode("ascii", "ignore").decode() or "file"}"'
    return Response(data, media_type=mime, headers=headers)


@router.post("/settings")
async def settings(request: Request, user: dict = Depends(current_user)):
    body = await request.json()
    st = await db.update_settings(user["id"], **{k: v for k, v in body.items() if isinstance(v, bool)})
    return {"notify_deleted": st.notify_deleted, "notify_edited": st.notify_edited, "save_media": st.save_media}


@router.delete("/archive")
async def wipe(user: dict = Depends(current_user)):
    await db.wipe_user(user["id"])
    return {"ok": True}

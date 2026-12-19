import json
from datetime import datetime, timezone

from sqlalchemy import (BigInteger, Boolean, DateTime, Index, Integer, LargeBinary,
                        String, Text, UniqueConstraint, delete, func, select)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .config import DATABASE_URL

engine = create_async_engine(DATABASE_URL, pool_pre_ping=True)
Session = async_sessionmaker(engine, expire_on_commit=False)


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_naive_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return utcnow()
    if dt.tzinfo:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


class Base(DeclarativeBase):
    pass


class Connection(Base):
    __tablename__ = "connections"
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    user_chat_id: Mapped[int] = mapped_column(BigInteger)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Setting(Base):
    __tablename__ = "settings"
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    notify_deleted: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_edited: Mapped[bool] = mapped_column(Boolean, default=True)
    save_media: Mapped[bool] = mapped_column(Boolean, default=True)


class Chat(Base):
    __tablename__ = "chats"
    __table_args__ = (UniqueConstraint("owner_id", "chat_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    title: Mapped[str] = mapped_column(String(256), default="")
    username: Mapped[str | None] = mapped_column(String(128), nullable=True)


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("connection_id", "chat_id", "message_id"),
        Index("ix_msg_owner_chat", "owner_id", "chat_id", "id"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True)
    connection_id: Mapped[str] = mapped_column(String(128))
    chat_id: Mapped[int] = mapped_column(BigInteger)
    message_id: Mapped[int] = mapped_column(BigInteger)
    from_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    from_name: Mapped[str] = mapped_column(String(256), default="")
    outgoing: Mapped[bool] = mapped_column(Boolean, default=False)
    text: Mapped[str] = mapped_column(Text, default="")
    media_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    file_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    file_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    mime: Mapped[str | None] = mapped_column(String(128), nullable=True)
    file_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    has_blob: Mapped[bool] = mapped_column(Boolean, default=False)
    ttl: Mapped[bool] = mapped_column(Boolean, default=False)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    edited: Mapped[bool] = mapped_column(Boolean, default=False)
    history: Mapped[str] = mapped_column(Text, default="[]")
    date: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Media(Base):
    __tablename__ = "media"
    message_pk: Mapped[int] = mapped_column(Integer, primary_key=True)
    data: Mapped[bytes] = mapped_column(LargeBinary)


async def init() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


# ---------- connections / settings ----------

async def upsert_connection(cid: str, user_id: int, user_chat_id: int, is_enabled: bool) -> None:
    async with Session() as s:
        row = await s.get(Connection, cid)
        if row:
            row.user_id, row.user_chat_id, row.is_enabled = user_id, user_chat_id, is_enabled
        else:
            s.add(Connection(id=cid, user_id=user_id, user_chat_id=user_chat_id, is_enabled=is_enabled))
        if not await s.get(Setting, user_id):
            s.add(Setting(user_id=user_id))
        await s.commit()


async def get_connection(cid: str) -> Connection | None:
    async with Session() as s:
        return await s.get(Connection, cid)


async def has_connection(user_id: int) -> bool:
    async with Session() as s:
        q = select(func.count()).select_from(Connection).where(
            Connection.user_id == user_id, Connection.is_enabled.is_(True))
        return (await s.scalar(q)) > 0


async def get_settings(user_id: int) -> Setting:
    async with Session() as s:
        row = await s.get(Setting, user_id)
        if not row:
            row = Setting(user_id=user_id)
            s.add(row)
            await s.commit()
        return row


async def update_settings(user_id: int, **kw) -> Setting:
    async with Session() as s:
        row = await s.get(Setting, user_id)
        if not row:
            row = Setting(user_id=user_id)
            s.add(row)
        for k, v in kw.items():
            if k in ("notify_deleted", "notify_edited", "save_media") and isinstance(v, bool):
                setattr(row, k, v)
        await s.commit()
        return row


# ---------- messages ----------

async def upsert_chat(owner_id: int, chat_id: int, title: str, username: str | None) -> None:
    async with Session() as s:
        row = await s.scalar(select(Chat).where(Chat.owner_id == owner_id, Chat.chat_id == chat_id))
        if row:
            row.title, row.username = title or row.title, username
        else:
            s.add(Chat(owner_id=owner_id, chat_id=chat_id, title=title, username=username))
        await s.commit()


async def save_message(data: dict, blob: bytes | None) -> Message:
    async with Session() as s:
        row = await s.scalar(select(Message).where(
            Message.connection_id == data["connection_id"],
            Message.chat_id == data["chat_id"],
            Message.message_id == data["message_id"]))
        if row:
            for k, v in data.items():
                setattr(row, k, v)
        else:
            row = Message(**data)
            s.add(row)
        await s.flush()
        if blob:
            row.has_blob = True
            m = await s.get(Media, row.id)
            if m:
                m.data = blob
            else:
                s.add(Media(message_pk=row.id, data=blob))
        await s.commit()
        return row


async def find_message(connection_id: str, chat_id: int, message_id: int) -> Message | None:
    async with Session() as s:
        return await s.scalar(select(Message).where(
            Message.connection_id == connection_id,
            Message.chat_id == chat_id,
            Message.message_id == message_id))


async def apply_edit(connection_id: str, chat_id: int, message_id: int, new_text: str) -> tuple[Message | None, str]:
    async with Session() as s:
        row = await s.scalar(select(Message).where(
            Message.connection_id == connection_id,
            Message.chat_id == chat_id,
            Message.message_id == message_id))
        if not row:
            return None, ""
        old = row.text
        if old != new_text:
            hist = json.loads(row.history or "[]")
            hist.append({"text": old, "at": utcnow().isoformat() + "Z"})
            row.history = json.dumps(hist, ensure_ascii=False)
            row.text = new_text
            row.edited = True
        await s.commit()
        return row, old


async def mark_deleted(connection_id: str, chat_id: int, ids: list[int]) -> list[Message]:
    async with Session() as s:
        rows = (await s.scalars(select(Message).where(
            Message.connection_id == connection_id,
            Message.chat_id == chat_id,
            Message.message_id.in_(ids)))).all()
        now = utcnow()
        for r in rows:
            r.deleted, r.deleted_at = True, now
        await s.commit()
        return list(rows)


async def get_blob(pk: int) -> bytes | None:
    async with Session() as s:
        m = await s.get(Media, pk)
        return m.data if m else None


async def wipe_user(owner_id: int) -> None:
    async with Session() as s:
        ids = select(Message.id).where(Message.owner_id == owner_id)
        await s.execute(delete(Media).where(Media.message_pk.in_(ids)))
        await s.execute(delete(Message).where(Message.owner_id == owner_id))
        await s.execute(delete(Chat).where(Chat.owner_id == owner_id))
        await s.commit()

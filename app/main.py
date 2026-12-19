import logging
from contextlib import asynccontextmanager
from pathlib import Path

from aiogram import Dispatcher
from aiogram.types import (BotCommand, MenuButtonWebApp, Update, WebAppInfo)
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from . import db
from .api import router as api_router
from .bot import bot
from .config import BASE_URL, WEBAPP_URL, WEBHOOK_SECRET
from .handlers import router as bot_router

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("keeper")

dp = Dispatcher()
dp.include_router(bot_router)

ALLOWED = ["message", "callback_query", "business_connection", "business_message",
           "edited_business_message", "deleted_business_messages"]

WEBAPP_DIR = Path(__file__).resolve().parent.parent / "webapp"


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.init()
    if BASE_URL:
        await bot.set_webhook(f"{BASE_URL}/webhook", secret_token=WEBHOOK_SECRET,
                              allowed_updates=ALLOWED, drop_pending_updates=False)
        await bot.set_my_commands([
            BotCommand(command="app", description="Открыть архив"),
            BotCommand(command="status", description="Состояние подключения"),
            BotCommand(command="start", description="Как подключить бота"),
            BotCommand(command="help", description="Справка"),
        ])
        await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
            text="Архив", web_app=WebAppInfo(url=WEBAPP_URL)))
        await bot.set_my_short_description("Память ваших чатов: удалённые сообщения, правки и медиа.")
        await bot.set_my_description(
            "🛡 Keeper — бизнес-бот, который сохраняет удалённые и изменённые сообщения "
            "и медиа из ваших чатов.\n\nПодключите его в Настройки → Telegram для бизнеса → Чат-боты.")
        log.info("webhook set: %s/webhook", BASE_URL)
    else:
        log.warning("BASE_URL не задан — вебхук не установлен")
    yield
    await bot.session.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
app.include_router(api_router)


@app.post("/webhook")
async def webhook(request: Request):
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        raise HTTPException(403)
    update = Update.model_validate(await request.json(), context={"bot": bot})
    try:
        await dp.feed_update(bot, update)
    except Exception:
        log.exception("update failed")
    return JSONResponse({"ok": True})


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/")
async def root():
    return {"service": "keeper", "status": "running"}


@app.get("/app")
async def webapp():
    return FileResponse(WEBAPP_DIR / "index.html", headers={"Cache-Control": "no-cache"})

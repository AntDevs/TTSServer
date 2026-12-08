import os

# Оффлайн-режим Hugging Face: переменные читаются при импорте transformers/huggingface_hub,
# поэтому выставляем их ДО любых импортов, которые тянут transformers
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("HF_HUB_OFFLINE", "1")

import logging
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import RedirectResponse
from app.core.config import config, BASE_DIR
from app.api.tts_routes import tts_router
from app.api.stt_routes import stt_router
from app.api.dialog_routes import dialog_router
from app.api.device_routes import device_router
from app.services import llm


# Правило 1: Уникальный логгер для модуля
logger = logging.getLogger("TTS_Main")


def _warmup():
    """Первый вызов Whisper/MMS на GPU занимает 6-9 с (инициализация CUDA ядер), qwen грузится ~1 мин.
    Прогреваем все заранее, чтобы первый гость не ждал."""
    try:
        from app.services.tts import generate_audio_bytes
        from app.services.stt import transcribe_pcm16
        generate_audio_bytes("Проверка связи.", "ru")
        transcribe_pcm16(b"\x00\x00" * 16000)
        logger.info("Прогрев STT/TTS завершен")
    except Exception as e:
        logger.warning(f"Прогрев STT/TTS не удался: {e}")
    llm.warmup()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(f"Запуск веб-сервера Uvicorn на {config.HOST}:{config.PORT}...")
    # Прогрев в фоне: сервер уже отвечает, пока модели разогреваются
    threading.Thread(target=_warmup, name="warmup", daemon=True).start()
    yield
    logger.info("Остановка сервера")


logger.info("[ENTER] main.py configuration | params: none")
try:
    # Инициализация приложения
    app = FastAPI(title="Offline Intelligence Door TTS Server", lifespan=lifespan)

    # Разрешаем локальные CORS-запросы
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # 1. Монтируем папку frontend для раздачи CSS, JS и панелей
    frontend_path = os.path.join(BASE_DIR, "frontend")
    if os.path.exists(frontend_path):
        app.mount("/frontend", StaticFiles(directory=frontend_path), name="frontend")
        logger.info(f"Монтирование статики из: {frontend_path}")

        @app.get("/", include_in_schema=False)
        async def root():
            return RedirectResponse(url="/frontend/main.html")
    else:
        logger.warning(f"Папка frontend не найдена по пути: {frontend_path}")

    # TTS (синтез и отправка на динамик двери)
    app.include_router(tts_router)
    # STT (прослушивание гостя)
    app.include_router(stt_router)
    # Голосовой диалог: ESP32 -> STT -> LLM -> TTS -> ESP32
    app.include_router(dialog_router)
    # ESP32 - центр диалога: поток микрофона -> текст, прокси LLM, текст -> WAV
    app.include_router(device_router)

    logger.info("[EXIT] main.py configuration | return: FastAPI app configured")

except Exception as e:
    logger.error(f"[EXIT ERROR] main.py configuration | error: {e}")
    raise e

if __name__ == "__main__":
    import uvicorn
    # Uvicorn требует строковое название модуля для режима reload
    if config.RELOAD:
        uvicorn.run(config.APP_MODULE, host=config.HOST, port=config.PORT, reload=config.RELOAD, log_level=config.LOG_LEVEL_STR.lower())
    else:
        uvicorn.run(app, host=config.HOST, port=config.PORT, reload=config.RELOAD, log_level=config.LOG_LEVEL_STR.lower())

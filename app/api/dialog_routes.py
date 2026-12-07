"""API голосового диалога у двери (ESP32 -> STT -> LLM -> TTS -> ESP32)."""
import base64
import logging
from typing import Optional

from fastapi import APIRouter, Request, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from app.services import esp32, llm
from app.services.dialog import dialog_manager

logger = logging.getLogger("Dialog_Route")
dialog_router = APIRouter(prefix="/dialog", tags=["dialog"])


class StartRequest(BaseModel):
    esp32_url: Optional[str] = None


class AskRequest(BaseModel):
    text: str
    lang: Optional[str] = None     # пусто = по алфавиту вопроса
    play: bool = True              # проиграть ответ на динамике ESP32
    return_audio: bool = False     # вернуть WAV в base64 (для браузера)
    esp32_url: Optional[str] = None


@dialog_router.post("/start")
async def start_dialog(request: Request, from_device: bool = False, body: Optional[StartRequest] = None):
    """Запуск диалога. ESP32 (радар) вызывает /dialog/start?from_device=1 - тогда ее адрес берется из запроса.
    Из панели или curl можно передать {"esp32_url": "http://192.168.0.50"}, иначе адрес из config.ini."""
    url = body.esp32_url if body and body.esp32_url else None
    source = "api"
    if from_device and request.client:
        url = f"http://{request.client.host}"
        source = "esp32"
    result = dialog_manager.start(url, source)
    logger.info(f"/dialog/start | source={source} url={url} -> started={result['started']}")
    return result


@dialog_router.post("/stop")
async def stop_dialog():
    return dialog_manager.stop()


@dialog_router.get("/status")
async def dialog_status():
    return dialog_manager.status()


@dialog_router.post("/ask")
async def ask(req: AskRequest):
    """Проверка части цепочки без микрофона: текст -> qwen -> TTS -> (динамик ESP32)"""
    if not req.text.strip():
        raise HTTPException(status_code=400, detail="Пустой текст")
    try:
        result, wav = await run_in_threadpool(dialog_manager.ask, req.text, req.lang, req.play, req.esp32_url)
    except Exception as e:
        logger.exception("/dialog/ask")
        raise HTTPException(status_code=502, detail=str(e))
    if req.return_audio:
        result["audio_wav_base64"] = base64.b64encode(wav).decode()
    return result


@dialog_router.get("/health")
async def health():
    """Проверка зависимостей: Ollama и ESP32"""
    def check():
        res = {"llm": llm.health(), "esp32": {"url": esp32.get_base_url()}}
        try:
            res["esp32"].update({"ok": True, "player": esp32.player_state()})
        except Exception as e:
            res["esp32"].update({"ok": False, "error": str(e)})
        return res
    return await run_in_threadpool(check)

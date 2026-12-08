"""API для ESP32 - центра голосового диалога.

ESP32 сама ведет разговор и по очереди обращается к сервисам:
  POST /device/stt  - поток с микрофона (PCM 16 бит / 16 кГц / моно, chunked) -> текст гостя.
                      Конец фразы находит сервер (VAD) и сразу отвечает, ESP32 прекращает передачу.
  POST /device/llm  - прозрачный прокси к Ollama /api/chat: запрос (промпт, история, лимит токенов)
                      собирает ESP32. Нужен, потому что Ollama слушает только 127.0.0.1.
  POST /device/tts  - текст ответа -> WAV для динамика. Здесь же ответ очищается для озвучки.
"""
import logging
import time
from typing import Optional

import requests
from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from pydantic import BaseModel
from starlette.requests import ClientDisconnect

from app.core.config import config
from app.services import llm
from app.services.esp32 import _save_debug
from app.services.stt import SUPPORTED_LANGS, is_garbage, is_hallucination, transcribe_pcm16
from app.services.tts import detect_text_language, generate_audio_bytes, tts_pipes
from app.services.vad import EnergyVAD

logger = logging.getLogger("Device_Route")
device_router = APIRouter(prefix="/device", tags=["device"])

SAMPLE_RATE = 16000


@device_router.post("/stt")
async def device_stt(request: Request, no_speech_sec: float = 10.0, max_sec: float = 15.0,
                     noise: float = 0.0, lang: str = ""):
    """Слушает поток до конца фразы. Ответ: {"text", "lang", "reason", ...}.
    reason: end_of_speech | max_length | no_speech | stream_end | filtered.
    no_speech_sec - сколько ждать начала речи (задает ESP32), max_sec - предел длины фразы,
    noise - фон (RMS), измеренный ESP32 до приветствия или взятый из прошлого ответа (noise_rms),
    lang - язык разговора (прошлая реплика гостя или язык приветствия). Если Whisper "узнал"
    неподдерживаемый язык (русская фраза как польская) и текст похож на речь, а не на шум,
    фраза распознается заново на этом языке."""
    vad = EnergyVAD(SAMPLE_RATE, config.VAD_THRESHOLD, config.VAD_NOISE_FACTOR,
                    config.VAD_START_MS, config.VAD_END_SILENCE_MS, config.VAD_PREROLL_MS,
                    noise_hint=noise if noise > 0 else None)
    no_speech_ms = no_speech_sec * 1000
    max_bytes = int(max_sec * SAMPLE_RATE * 2)
    raw = bytearray()
    reason = "stream_end"
    t0 = time.monotonic()
    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            if config.DIALOG_DEBUG_DIR:
                raw.extend(chunk)
            if vad.feed(chunk):
                reason = "end_of_speech"
                break
            if not vad.started and vad.heard_ms >= no_speech_ms:
                reason = "no_speech"
                break
            if vad.started and len(vad.speech) >= max_bytes:
                reason = "max_length"
                break
    except ClientDisconnect:
        reason = "stream_end"
    listen_s = round(time.monotonic() - t0, 2)

    result = {"text": "", "lang": "", "reason": reason, "listen_s": listen_s,
              "speech_s": round(len(vad.speech) / (SAMPLE_RATE * 2), 2), **vad.stats()}
    if config.DIALOG_DEBUG_DIR and raw:
        result["debug_wav"] = await run_in_threadpool(_save_debug, bytes(raw))

    if vad.started:
        t1 = time.monotonic()
        stt = await run_in_threadpool(transcribe_pcm16, bytes(vad.speech))
        text, detected = stt["text"].strip(), stt["language"]
        # Повтор только для похожего на речь текста: на шуме ("ლლლლ") принудительный язык
        # дает правдоподобные галлюцинации вроде "Слышишь?"
        if detected not in SUPPORTED_LANGS and lang in SUPPORTED_LANGS and not is_garbage(text):
            logger.info(f"/device/stt | язык {detected} ({text!r}) не поддерживается, повтор на {lang}")
            result["heard_as"] = f"{detected}: {text}"
            stt = await run_in_threadpool(transcribe_pcm16, bytes(vad.speech), SAMPLE_RATE, None, lang)
            text, detected = stt["text"].strip(), stt["language"]
        result["stt_s"] = round(time.monotonic() - t1, 2)
        if is_hallucination(text, detected):
            result.update({"reason": "filtered", "heard": text})
        else:
            result.update({"text": text, "lang": detected if detected in SUPPORTED_LANGS else ""})
    elif reason == "stream_end":
        result["reason"] = "no_speech"
    logger.info(f"/device/stt | {result}")
    return result


@device_router.post("/llm")
async def device_llm(request: Request):
    """Прокси к Ollama /api/chat без изменений: тело и ответ - формат Ollama"""
    body = await request.body()

    def forward():
        return requests.post(f"{config.OLLAMA_URL}/api/chat", data=body,
                             headers={"Content-Type": "application/json"}, timeout=(5, config.LLM_TIMEOUT))
    t0 = time.monotonic()
    try:
        r = await run_in_threadpool(forward)
    except requests.RequestException as e:
        logger.error(f"/device/llm | Ollama недоступна: {e}")
        raise HTTPException(status_code=502, detail=f"Ollama недоступна: {e}")
    logger.info(f"/device/llm | HTTP {r.status_code}, {len(body)} -> {len(r.content)} байт, {time.monotonic() - t0:.2f} c")
    return Response(content=r.content, status_code=r.status_code, media_type="application/json")


class TtsRequest(BaseModel):
    text: str
    lang: Optional[str] = None      # язык гостя (подсказка), язык ответа определяется по алфавиту
    truncated: bool = False         # LLM уперлась в лимит токенов ESP32: недосказанное предложение отрезать


@device_router.post("/tts")
async def device_tts(req: TtsRequest):
    """Текст -> WAV 16 кГц моно. Перед синтезом убираются markdown, эмодзи и рассуждения модели"""
    text = llm.clean_reply(req.text)
    if req.truncated:
        cut = max(text.rfind(c) for c in ".!?…")
        if cut > 0:
            text = text[:cut + 1]
    if not text:
        raise HTTPException(status_code=400, detail="Пустой текст после очистки")
    hint = req.lang if req.lang in tts_pipes else "ru"
    lang = detect_text_language(text, default=hint)
    if lang not in tts_pipes:
        lang = "ru"
    t0 = time.monotonic()
    try:
        wav, _ = await run_in_threadpool(generate_audio_bytes, text, lang)
    except Exception as e:
        logger.exception("/device/tts")
        raise HTTPException(status_code=500, detail=str(e))
    tts_s = round(time.monotonic() - t0, 2)
    audio_s = round((len(wav) - 44) / (SAMPLE_RATE * 2), 2)
    logger.info(f"/device/tts | lang={lang} {len(text)} симв. -> {audio_s} c звука за {tts_s} c")
    return Response(content=wav, media_type="audio/wav",
                    headers={"X-TTS-Seconds": str(tts_s), "X-Audio-Seconds": str(audio_s), "X-Lang": lang})

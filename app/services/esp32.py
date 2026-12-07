"""Клиент ESP32 (прошивка Esp32MicCam).

Маршруты прошивки, которые использует сервер:
  GET  /mic/start?sec=N[&gain=G][&save=0]  -> chunked поток PCM 16 бит / 16 кГц / моно
  GET  /mic/stop                            -> остановить запись
  POST /api/stream_play (multipart, WAV 16 кГц моно, канонный 44-байтный заголовок)
  GET  /spk/ctl[?cmd=stop|pause|resume]     -> состояние проигрывателя (JSON)
"""
import logging
import threading
import time
from typing import Callable, Optional, Tuple

import requests

from app.core.config import config, base_url
from app.services.vad import EnergyVAD

logger = logging.getLogger("ESP32_Service")

SAMPLE_RATE = 16000

# Глобальный флаг для отмены TTS
is_speaking_cancelled = False

# Текущий адрес ESP32: из конфига, но может смениться во время работы
# (например, когда диалог запускает сама ESP32 и сервер узнает ее IP из запроса)
_base_lock = threading.Lock()
_base = config.ESP32_URL


def get_base_url() -> str:
    with _base_lock:
        return _base


def set_base_url(url: str) -> str:
    global _base
    url = base_url(url)
    if url:
        with _base_lock:
            if url != _base:
                logger.info(f"Адрес ESP32 изменен: {_base} -> {url}")
            _base = url
    return get_base_url()


def _url(path: str, base: Optional[str] = None) -> str:
    return (base or get_base_url()) + path


# ===================================================================
# Динамик
# ===================================================================
def play_wav(wav_bytes: bytes, base: Optional[str] = None) -> dict:
    """Отправляет WAV на динамик (/api/stream_play). ESP32 начинает играть во время приема.
    Возвращает состояние проигрывателя из ответа."""
    logger.info(f"[ENTER] play_wav | bytes={len(wav_bytes)} base={base or get_base_url()}")
    files = {"audioFile": ("tts.wav", wav_bytes, "audio/wav")}
    r = requests.post(_url("/api/stream_play", base), files=files, timeout=(3, 60))
    r.raise_for_status()
    try:
        state = r.json()
    except ValueError:
        state = {"raw": r.text[:200]}
    logger.info(f"[EXIT] play_wav | status={r.status_code} player={state}")
    return state


def player_state(base: Optional[str] = None) -> dict:
    r = requests.get(_url("/spk/ctl", base), timeout=(2, 3))
    r.raise_for_status()
    return r.json()


def wait_playback_done(duration_s: float, base: Optional[str] = None,
                       should_stop: Optional[Callable[[], bool]] = None) -> bool:
    """Ждет, пока ESP32 доиграет звук. True - доиграл, False - таймаут или отмена."""
    deadline = time.monotonic() + duration_s + 8.0
    time.sleep(min(0.3, duration_s))
    while time.monotonic() < deadline:
        if should_stop and should_stop():
            return False
        try:
            st = player_state(base)
            if st.get("state") != "playing" and not st.get("loading"):
                return True
        except Exception as e:
            logger.warning(f"wait_playback_done | не удалось прочитать состояние: {e}")
        time.sleep(0.25)
    logger.warning("wait_playback_done | таймаут ожидания конца воспроизведения")
    return False


def send_audio_to_esp32(audio_bytes, base: Optional[str] = None):
    """Отправка готового WAV на ESP32 у двери (используется /speak в фоне)"""
    bytes_len = len(audio_bytes) if audio_bytes else 0
    logger.info(f"[ENTER] send_audio_to_esp32 | params: audio_bytes len={bytes_len}")
    try:
        state = play_wav(audio_bytes, base)
        logger.info(f"[EXIT] send_audio_to_esp32 | return: {state}")
        return state
    except Exception as e:
        # Фоновая задача: ошибку только логируем, клиенту уже ответили
        logger.error(f"[EXIT ERROR] send_audio_to_esp32 | Не удалось отправить звук на дверной динамик: {e}")
        return None


def stop_speaker_hardware(base: Optional[str] = None) -> str:
    """Мгновенная остановка дверного динамика"""
    logger.info("[ENTER] stop_speaker_hardware | params: none")
    global is_speaking_cancelled
    try:
        is_speaking_cancelled = True
        response = requests.get(_url("/spk/ctl?cmd=stop", base), timeout=1.5)
        result_msg = f"Speaker stopped, status: {response.status_code}"
        logger.info(f"[EXIT] stop_speaker_hardware | return: '{result_msg}'")
        return result_msg
    except Exception as e:
        logger.error(f"[EXIT ERROR] stop_speaker_hardware | error: {e}")
        return f"Failed to stop: {e}"


# ===================================================================
# Микрофон
# ===================================================================
def stop_mic(base: Optional[str] = None):
    try:
        requests.get(_url("/mic/stop", base), timeout=2)
    except Exception as e:
        logger.warning(f"stop_mic | {e}")


def _open_mic(base: Optional[str], max_sec: int, gain: str, should_stop) -> requests.Response:
    """Открывает поток микрофона. Пока ESP32 сохраняет прошлую запись во флеш, она отвечает 409 - ждем."""
    params = f"?sec={max_sec}&save=0"
    if gain:
        params += f"&gain={gain}"
    deadline = time.monotonic() + 8.0
    while True:
        r = requests.get(_url("/mic/start" + params, base), stream=True, timeout=(3, 3))
        if r.status_code != 409:
            r.raise_for_status()
            return r
        r.close()
        if time.monotonic() > deadline or (should_stop and should_stop()):
            raise RuntimeError("ESP32: микрофон занят (409)")
        time.sleep(0.3)


def _save_debug(pcm: bytes) -> str:
    """Сырой поток микрофона за ход -> WAV для разбора порогов VAD"""
    import os
    import wave
    os.makedirs(config.DIALOG_DEBUG_DIR, exist_ok=True)
    path = os.path.join(config.DIALOG_DEBUG_DIR, time.strftime("listen_%H%M%S.wav"))
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)
    return path


def record_utterance(base: Optional[str] = None,
                     should_stop: Optional[Callable[[], bool]] = None) -> Tuple[Optional[bytes], dict]:
    """Слушает микрофон ESP32 до конца фразы гостя.
    Возвращает (PCM 16 бит / 16 кГц / моно, статистика) или (None, статистика), если речи не было."""
    base = base or get_base_url()
    max_sec = max(1, min(60, config.DIALOG_RECORD_MAX_SEC + int(config.DIALOG_NO_SPEECH_SEC) + 1))
    vad = EnergyVAD(SAMPLE_RATE, config.VAD_THRESHOLD, config.VAD_NOISE_FACTOR,
                    config.VAD_START_MS, config.VAD_END_SILENCE_MS, config.VAD_PREROLL_MS)
    logger.info(f"[ENTER] record_utterance | base={base} max_sec={max_sec}")
    reason = "stream_end"
    t_open = time.monotonic()
    resp = _open_mic(base, max_sec, config.DIALOG_MIC_GAIN, should_stop)
    # Таймер "нет речи" считаем от открытия потока: ожидание 409 (старая прошивка пишет mic.wav) не в счет
    t0 = time.monotonic()
    raw = bytearray()
    try:
        for chunk in resp.iter_content(chunk_size=1024):
            if not chunk:
                continue
            if config.DIALOG_DEBUG_DIR:
                raw.extend(chunk)
            if vad.feed(chunk):
                reason = "end_of_speech"
                break
            elapsed = time.monotonic() - t0
            if should_stop and should_stop():
                reason = "cancelled"
                break
            if not vad.started and elapsed > config.DIALOG_NO_SPEECH_SEC:
                reason = "no_speech"
                break
            if vad.started and len(vad.speech) >= config.DIALOG_RECORD_MAX_SEC * SAMPLE_RATE * 2:
                reason = "max_length"
                break
    except requests.exceptions.RequestException as e:
        reason = f"stream_error: {e}"
        logger.warning(f"record_utterance | поток прерван: {e}")
    finally:
        # Сначала просим ESP32 остановить запись, потом закрываем соединение
        stop_mic(base)
        resp.close()

    stats = vad.stats()
    stats.update({"reason": reason, "record_s": round(time.monotonic() - t0, 2),
                  "wait_mic_s": round(t0 - t_open, 2)})
    if config.DIALOG_DEBUG_DIR and raw:
        stats["debug_wav"] = _save_debug(raw)
    logger.info(f"[EXIT] record_utterance | {stats}")
    if not vad.started or reason == "cancelled":
        return None, stats
    return bytes(vad.speech), stats

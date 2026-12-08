import io
import os
import re
import tempfile
import threading
import torch
import torchaudio
import numpy as np
import logging
from typing import Dict, Any, Optional
from pydub import AudioSegment
from transformers import pipeline

import app.services.esp32 as esp32
from app.core.config import config

# Правило 1: Уникальный логгер для модуля
logger = logging.getLogger("STT_Service")

# Пайплайн на GPU не потокобезопасен: одна транскрибация за раз
_stt_lock = threading.Lock()

LANG_MAP = {"russian": "ru", "english": "en", "hebrew": "he"}

# Типичные "галлюцинации" Whisper на тишине и шуме
_HALLUCINATIONS = (
    "продолжение следует", "субтитр", "спасибо за просмотр", "подписывайтесь",
    "редактор", "dimatorzok", "thank you for watching", "thanks for watching",
    "please subscribe", "amara.org",
)


SUPPORTED_LANGS = ("ru", "en", "he")


def is_garbage(text: str) -> bool:
    """Шум, принятый Whisper за речь, независимо от языка: пусто, повтор одного символа ("ლლლლ"),
    подписи к звукам как в субтитрах ("УДАР", "СПОКОЙНАЯ МУЗЫКА", "[музыка]"), типовые фразы"""
    raw = (text or "").strip()
    t = raw.lower()
    letters = re.sub(r"[\W\d_]+", "", t)
    if len(letters) < 2:
        return True
    if max(letters.count(c) for c in set(letters)) > 0.5 * len(letters) and len(letters) > 6:
        return True
    raw_letters = re.sub(r"[\W\d_]+", "", raw)
    if len(raw_letters) >= 3 and raw_letters.isupper():
        return True
    if re.fullmatch(r"[\[(*].*[\])*]\W*", raw):
        return True
    if t.strip(" .!?") in ("you", "bye", "ok"):
        return True
    return any(h in t for h in _HALLUCINATIONS)


def is_hallucination(text: str, lang: Optional[str] = None) -> bool:
    """is_garbage или чужой язык: на шуме Whisper "узнает" случайные языки (nynorsk, georgian...)"""
    if lang and lang not in SUPPORTED_LANGS:
        return True
    return is_garbage(text)


def init_stt_model():
    """Инициализация модели Whisper при старте сервера"""
    logger.info("[ENTER] init_stt_model | params: none")
    try:
        device = 0 if torch.cuda.is_available() else -1
        pipe = pipeline(
            "automatic-speech-recognition",
            model=config.STT_MODEL,  # Динамическая загрузка из конфигурации
            device=device
        )
        logger.info("[EXIT] init_stt_model | return: Whisper model loaded successfully")
        return pipe
    except Exception as e:
        logger.error(f"[EXIT ERROR] init_stt_model | error: {e}")
        return None

# Загружаем модель один раз при импорте сервиса
logger.info("[ENTER] module stt.py | params: load stt_pipe")
try:
    stt_pipe = init_stt_model()
    logger.info("[EXIT] module stt.py | return: stt_pipe initialized")
except Exception as e:
    logger.error(f"[EXIT ERROR] module stt.py | error: {e}")
    stt_pipe = None


def _gen_kwargs(task: Optional[str], language: Optional[str] = None) -> Dict[str, Any]:
    gen_kwargs = config.STT_GENERATE_KWARGS.copy()
    if language:
        gen_kwargs["language"] = language
    if task:
        gen_kwargs["task"] = task
    elif "task" not in gen_kwargs:
        gen_kwargs["task"] = "transcribe"
    # Без лимита галлюцинация на шуме ("ლლლლ...") генерируется до упора: ~9 с вместо 0.5 с
    gen_kwargs.setdefault("max_new_tokens", 128)
    return gen_kwargs


def _run_whisper(audio_np: np.ndarray, sample_rate: int, task: Optional[str],
                 language: Optional[str] = None) -> Dict[str, Any]:
    """Общий шаг распознавания: float32 моно -> {text, language, task_used}"""
    if not stt_pipe:
        raise RuntimeError("STT Pipeline was not initialized properly.")
    gen_kwargs = _gen_kwargs(task, language)
    with _stt_lock:
        result = stt_pipe(
            {"raw": audio_np.astype(np.float32), "sampling_rate": sample_rate},
            return_language=True,
            generate_kwargs=gen_kwargs
        )
    recognized_text = result.get("text", "").strip()

    # Извлечение языка (поддержка как прямого ключа, так и формата с chunks)
    raw_language = result.get("language")
    if not raw_language and "chunks" in result and len(result["chunks"]) > 0:
        raw_language = result["chunks"][0].get("language", "auto")
    if not raw_language:
        raw_language = "auto"
    detected_lang = language or LANG_MAP.get(str(raw_language).lower(), raw_language)

    # Гость договорил, снимаем флаг отмены через глобальную переменную в ESP32-модуле
    if hasattr(esp32, 'is_speaking_cancelled'):
        esp32.is_speaking_cancelled = False

    return {
        "text": recognized_text,
        "language": detected_lang,
        "task_used": gen_kwargs.get("task", "transcribe")
    }


def transcribe_pcm16(pcm: bytes, sample_rate: int = 16000, task: Optional[str] = None,
                     language: Optional[str] = None) -> Dict[str, Any]:
    """Распознавание сырого PCM 16 бит / моно (поток микрофона ESP32) без временных файлов.
    language - принудительный язык (ru/en/he), иначе Whisper определяет его сам"""
    logger.info(f"[ENTER] transcribe_pcm16 | bytes={len(pcm)}, sr={sample_rate}, language={language}")
    audio_np = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    # Тихий микрофон (малое усиление ESP32): поднимаем пик до ~0.9, Whisper устойчивее на нормальном уровне
    peak = float(np.abs(audio_np).max()) if audio_np.size else 0.0
    if 0 < peak < 0.5:
        audio_np = audio_np * (0.9 / peak)
    response_data = _run_whisper(audio_np, sample_rate, task, language)
    logger.info(f"[EXIT] transcribe_pcm16 | return: {response_data}")
    return response_data


def transcribe_audio(audio_bytes: bytes, task: Optional[str] = None) -> Dict[str, Any]:
    """Распознавание текста и языка из аудиофайла любого формата (через ffmpeg)"""
    logger.info(f"[ENTER] transcribe_audio | params: audio_bytes_length={len(audio_bytes)}, task={task}")

    tmp_in_path = None
    try:
        # Сохраняем байты на диск с расширением .ogg для корректного парсинга ffmpeg
        with tempfile.NamedTemporaryFile(delete=False, suffix=".ogg") as tmp_in:
            tmp_in.write(audio_bytes)
            tmp_in_path = tmp_in.name

        try:
            audio_segment = AudioSegment.from_file(tmp_in_path)
            audio_segment = audio_segment.set_frame_rate(16000).set_channels(1)
            wav_buffer = io.BytesIO()
            audio_segment.export(wav_buffer, format="wav")
            wav_buffer.seek(0)
        except Exception as conv_e:
            logger.error(f"[ERROR] transcribe_audio | Audio format conversion failed: {conv_e}")
            raise ValueError(f"Ошибка конвертации аудиофайла: {conv_e}")

        # torchaudio читает стандартизированный WAV из памяти
        waveform, sample_rate = torchaudio.load(wav_buffer)
        response_data = _run_whisper(waveform.squeeze().numpy(), sample_rate, task)

        logger.info(f"[EXIT] transcribe_audio | return: {response_data}")
        return response_data

    except Exception as e:
        logger.error(f"[EXIT ERROR] transcribe_audio | error: {e}")
        raise e
    finally:
        # Всегда очищаем файловую систему
        if tmp_in_path and os.path.exists(tmp_in_path):
            try:
                os.remove(tmp_in_path)
            except Exception as cleanup_e:
                logger.error(f"[EXIT ERROR] transcribe_audio cleanup | error: {cleanup_e}")

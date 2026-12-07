import io
import re
import threading
import wave
import torch
import torchaudio
import numpy as np
import logging
from transformers import pipeline
from transformers.tokenization_utils_base import BatchEncoding
from app.core.config import config

# Правило 1: Уникальный логгер для модуля
logger = logging.getLogger("TTS_Service")

# Исправленный патч: не меняет dtype для индексов токенов (input_ids), оставляя их Long/Int[cite: 17]
old_batch_encoding_to = BatchEncoding.to
def patched_batch_encoding_to(self, device=None, *, non_blocking=False, dtype=None, **kwargs):
    logger.debug(f"[ENTER] patched_batch_encoding_to | params: device={device}, dtype={dtype}")
    try:
        if dtype is not None:
            for k, v in self.items():
                if hasattr(v, "to"):
                    # Индексы токенов должны оставаться целочисленными (Long/Int), иначе ломается embedding слой[cite: 17]
                    if k in ("input_ids", "token_type_ids") or (isinstance(v, torch.Tensor) and not torch.is_floating_point(v)):
                        if device is not None:
                            self[k] = v.to(device=device, non_blocking=non_blocking)
                    else:
                        if device is not None:
                            self[k] = v.to(device=device, dtype=dtype, non_blocking=non_blocking)
                        else:
                            self[k] = v.to(dtype=dtype)
            logger.debug(f"[EXIT] patched_batch_encoding_to | return: self (patched safely)")
            return self
        if device is not None:
            res = old_batch_encoding_to(self, device, non_blocking=non_blocking, **kwargs)
            logger.debug(f"[EXIT] patched_batch_encoding_to | return: old_batch_encoding_to result")
            return res
        logger.debug(f"[EXIT] patched_batch_encoding_to | return: self")
        return self
    except Exception as e:
        logger.error(f"[EXIT ERROR] patched_batch_encoding_to | error: {e}")
        raise e

BatchEncoding.to = patched_batch_encoding_to

# Оффлайн-режим Hugging Face включается в app/main.py ДО импорта transformers:
# здесь, после импорта, переменные окружения уже не действуют

# 1. Проверка доступности и выполнения ядер на видеокарте GTX 1060 (CUDA)[cite: 17]
if not torch.cuda.is_available():
    logger.critical("CUDA недоступна! Вычисления на процессоре вызовут задержку.")
    raise SystemError("CUDA недоступна! Вычисления на процессоре вызовут задержку.")

device = -1
try:
    # Проверка возможности выполнения Cuda-ядер на GPU[cite: 17]
    test_tensor = torch.zeros(1, device="cuda")
    _ = test_tensor + 1
    device = 0
    logger.info(f"Запуск Meta MMS на видеокарте: {torch.cuda.get_device_name(0)}")
except Exception as e:
    logger.warning(f"CUDA ядра недоступны для текущей версии PyTorch ({e}). Переключение на CPU (-1).")
    device = -1

# 2. Загрузка языковых моделей Meta MMS из локального кэша[cite: 17]
tts_pipes = {}

try:
    logger.info(f"Загрузка модели для русского ({config.MODEL_RU})...")
    tts_pipes['ru'] = pipeline("text-to-speech", model=config.MODEL_RU, device=device)
    
    logger.info(f"Загрузка модели для английского ({config.MODEL_EN})...")
    tts_pipes['en'] = pipeline("text-to-speech", model=config.MODEL_EN, device=device)
    
    logger.info(f"Загрузка модели для иврита ({config.MODEL_HE})...")
    tts_pipes['he'] = pipeline("text-to-speech", model=config.MODEL_HE, device=device)
    
    logger.info("Все языковые модели Meta MMS (RU, EN, HE) успешно загружены!")
except Exception as e:
    logger.exception(f"Ошибка загрузки моделей. Убедитесь, что они были скачаны ранее: {e}")

def resolve_language(speaker_id: str) -> str:
    """Определяет нужный язык на основе ID диктора/языка из фронтенда"""
    logger.info(f"[ENTER] resolve_language | params: speaker_id='{speaker_id}'")
    try:
        speaker_id_lower = speaker_id.lower()
        if speaker_id_lower in ["hebrew", "he", "he_il", "heb"]:
            result = "he"
        elif speaker_id_lower in ["english", "en", "en_us", "en_gb", "eng"]:
            result = "en"
        else:
            result = "ru" # По умолчанию русский[cite: 17]
        logger.info(f"[EXIT] resolve_language | return: '{result}'")
        return result
    except Exception as e:
        logger.error(f"[EXIT ERROR] resolve_language | error: {e}")
        raise e

TARGET_SR = 16000            # ESP32 играет только PCM 16 бит / 16 кГц / моно
_tts_lock = threading.Lock()  # пайплайны на GPU не потокобезопасны
_SENTENCE_RE = re.compile(r"(?<=[.!?…])\s+")
MAX_CHUNK_CHARS = 200


def detect_text_language(text: str, default: str = "ru") -> str:
    """Язык ответа по алфавиту: иврит / кириллица / латиница"""
    he = len(re.findall(r"[\u0590-\u05FF]", text))
    ru = len(re.findall(r"[А-Яа-яЁё]", text))
    en = len(re.findall(r"[A-Za-z]", text))
    best = max((he, "he"), (ru, "ru"), (en, "en"))
    return best[1] if best[0] > 0 else default


def split_text(text: str):
    """Длинный текст режем по предложениям: VITS стабильнее на коротких кусках"""
    parts, cur = [], ""
    for sent in _SENTENCE_RE.split(text.strip()):
        if cur and len(cur) + len(sent) + 1 > MAX_CHUNK_CHARS:
            parts.append(cur)
            cur = sent
        else:
            cur = f"{cur} {sent}".strip()
    if cur:
        parts.append(cur)
    return parts or [text]


def pcm16_to_wav(pcm: bytes, sample_rate: int = TARGET_SR) -> bytes:
    """WAV с каноническим 44-байтным заголовком (его отрезает прошивка ESP32)"""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return buf.getvalue()


def _synthesize(pipe, text: str, lang: str) -> np.ndarray:
    output = pipe(text)
    audio = np.asarray(output["audio"], dtype=np.float32).squeeze()
    sr = int(output["sampling_rate"])
    if sr != TARGET_SR and audio.size:
        audio = torchaudio.functional.resample(torch.from_numpy(audio), sr, TARGET_SR).numpy()
    return audio


def generate_audio_bytes(text: str, lang: str):
    """Генерирует WAV (PCM 16 бит / 16 кГц / моно) в памяти с помощью Meta MMS"""
    logger.info(f"[ENTER] generate_audio_bytes | params: text_len={len(text)}, lang='{lang}'")
    try:
        pipe = tts_pipes.get(lang)
        if not pipe:
            logger.error(f"Модель для языка '{lang}' не инициализирована.")
            raise ValueError(f"Модель для языка '{lang}' не инициализирована.")

        logger.debug(f"Генерация | Язык: {lang} | Текст: '{text}'")
        pause = np.zeros(int(TARGET_SR * 0.15), dtype=np.float32)
        pieces = []
        with _tts_lock:
            for part in split_text(text):
                audio = _synthesize(pipe, part, lang)
                if audio.size:
                    pieces += [audio, pause]
        audio_data = np.concatenate(pieces) if pieces else np.zeros(0, dtype=np.float32)

        # ПРОВЕРКА НА ТИШИНУ
        if audio_data.size == 0 or np.all(audio_data == 0):
            logger.warning(f"Модель {lang} сгенерировала тишину. Возможно, текст содержит недопустимые для языка символы.")
            raise ValueError(f"Модель {lang} сгенерировала тишину. Возможно, текст содержит недопустимые для языка символы.")

        # Нормализация и перевод в 16-bit PCM WAV
        audio_int16 = np.clip(audio_data * 32767.0, -32768.0, 32767.0).astype(np.int16)
        result_bytes = pcm16_to_wav(audio_int16.tobytes(), TARGET_SR)
        logger.info(f"[EXIT] generate_audio_bytes | return: (audio_bytes len={len(result_bytes)}, "
                    f"duration={audio_int16.size / TARGET_SR:.1f} s, sampling_rate={TARGET_SR})")
        return result_bytes, TARGET_SR
    except Exception as e:
        logger.error(f"[EXIT ERROR] generate_audio_bytes | error: {e}")
        raise e

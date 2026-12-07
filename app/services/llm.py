"""Клиент Ollama (по умолчанию qwen3.5:4b) для ответов гостю у двери."""
import logging
import re
import time
from typing import List, Dict

import requests

from app.core.config import config

logger = logging.getLogger("LLM_Service")

LANG_NAMES = {"ru": "русском", "en": "английском", "he": "иврите"}

_THINK_RE = re.compile(r"<think>.*?</think>", re.S | re.I)
# Эмодзи и прочие символы, которые TTS не прочитает
_EMOJI_RE = re.compile("[\U0001F000-\U0001FFFF☀-➿️‍]")
_MD_RE = re.compile(r"[*_#`>|~\[\]]+")


def clean_reply(text: str) -> str:
    """Убирает рассуждения, markdown и эмодзи, чтобы TTS читал только текст."""
    text = _THINK_RE.sub(" ", text or "")
    text = re.sub(r"^\s*[-•]\s+", "", text, flags=re.M)   # маркеры списков
    text = re.sub(r"^\s*\d+[.)]\s+", "", text, flags=re.M)  # нумерация списков
    text = _MD_RE.sub(" ", text)
    text = _EMOJI_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def build_messages(history: List[Dict[str, str]], user_text: str, lang: str) -> List[Dict[str, str]]:
    system = config.LLM_SYSTEM_PROMPT
    if lang in LANG_NAMES:
        system += f" Гость говорит на {LANG_NAMES[lang]} языке, отвечай на {LANG_NAMES[lang]}."
    else:
        system += " Отвечай на языке гостя, если это русский, английский или иврит, иначе по-русски."
    keep = max(0, config.LLM_HISTORY_TURNS) * 2
    msgs = [{"role": "system", "content": system}]
    msgs += history[-keep:] if keep else []
    msgs.append({"role": "user", "content": user_text})
    return msgs


def chat(messages: List[Dict[str, str]]) -> Dict:
    """Один запрос к Ollama /api/chat. Возвращает {'text', 'seconds', 'tokens'}."""
    payload = {
        "model": config.LLM_MODEL,
        "messages": messages,
        "stream": False,
        "think": config.LLM_THINK,
        "keep_alive": config.LLM_KEEP_ALIVE,
        "options": {
            "num_predict": config.LLM_MAX_TOKENS,
            "temperature": config.LLM_TEMPERATURE,
            "num_ctx": config.LLM_CONTEXT,
        },
    }
    t0 = time.monotonic()
    r = requests.post(f"{config.OLLAMA_URL}/api/chat", json=payload, timeout=(5, config.LLM_TIMEOUT))
    if r.status_code != 200:
        raise RuntimeError(f"Ollama HTTP {r.status_code}: {r.text[:300]}")
    data = r.json()
    raw = (data.get("message") or {}).get("content", "")
    text = clean_reply(raw)
    if data.get("done_reason") == "length":
        # Ответ обрезан лимитом токенов: оставляем только законченные предложения
        cut = max(text.rfind(c) for c in ".!?…")
        if cut > 0:
            text = text[:cut + 1]
    result = {"text": text, "seconds": round(time.monotonic() - t0, 2), "tokens": data.get("eval_count")}
    logger.info(f"LLM | {result['seconds']} c, {result['tokens']} токенов, done_reason={data.get('done_reason')}")
    return result


def warmup() -> bool:
    """Загружает модель в память заранее, чтобы первый гость не ждал ~1 мин холодного старта."""
    try:
        t0 = time.monotonic()
        r = requests.post(f"{config.OLLAMA_URL}/api/chat", timeout=(5, 300), json={
            "model": config.LLM_MODEL, "messages": [], "keep_alive": config.LLM_KEEP_ALIVE,
            "options": {"num_ctx": config.LLM_CONTEXT}})
        ok = r.status_code == 200
        logger.info(f"LLM warmup | {config.LLM_MODEL} at {config.OLLAMA_URL}: HTTP {r.status_code}, {time.monotonic() - t0:.1f} c")
        return ok
    except Exception as e:
        logger.error(f"LLM warmup | Ollama недоступна ({config.OLLAMA_URL}): {e}")
        return False


def health() -> Dict:
    try:
        r = requests.get(f"{config.OLLAMA_URL}/api/ps", timeout=3)
        loaded = [m.get("name") for m in r.json().get("models", [])]
        return {"ok": True, "url": config.OLLAMA_URL, "model": config.LLM_MODEL, "loaded": config.LLM_MODEL in loaded}
    except Exception as e:
        return {"ok": False, "url": config.OLLAMA_URL, "model": config.LLM_MODEL, "error": str(e)}

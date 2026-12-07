"""Оркестратор голосового диалога у двери.

Один ход диалога:
  ESP32 микрофон (/mic/start, поток PCM) -> VAD (конец фразы) -> Whisper (текст + язык)
  -> Ollama qwen (ответ) -> MMS TTS (WAV 16 кГц) -> ESP32 динамик (/api/stream_play)
  -> ждем конца воспроизведения -> снова слушаем.

Диалог идет в отдельном потоке, чтобы не блокировать FastAPI. Одновременно идет только один диалог.
"""
import logging
import threading
import time
from collections import deque
from typing import Optional, List, Dict

from app.core.config import config
from app.services import esp32, llm
from app.services.stt import transcribe_pcm16, is_hallucination
from app.services.tts import generate_audio_bytes, detect_text_language, tts_pipes

logger = logging.getLogger("Dialog")

SUPPORTED_TTS = ("ru", "en", "he")


def _wav_duration(wav: bytes) -> float:
    return max(0, len(wav) - 44) / (esp32.SAMPLE_RATE * 2)


def text_to_speech(text: str, lang_hint: str = "ru"):
    """Текст -> (wav, язык TTS, секунды синтеза). Язык берем по алфавиту ответа."""
    lang = detect_text_language(text, default=lang_hint if lang_hint in SUPPORTED_TTS else "ru")
    if lang not in tts_pipes:
        lang = "ru"
    t0 = time.monotonic()
    wav, _ = generate_audio_bytes(text, lang)
    return wav, lang, round(time.monotonic() - t0, 2)


class DialogManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self.state = "idle"
        self.esp32_url = esp32.get_base_url()
        self.session_id = 0
        self.source = ""
        self.started_at: Optional[float] = None
        self.ended_reason = ""
        self.last_error = ""
        self.history: List[Dict[str, str]] = []   # для LLM: role/content
        self.log = deque(maxlen=200)               # для панели: реплики, тайминги, VAD

    # ---------------------------------------------------------------- API
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, esp32_url: Optional[str] = None, source: str = "api") -> Dict:
        with self._lock:
            if self.is_running():
                return {"started": False, "reason": "already_running", **self.status()}
            if esp32_url:
                esp32.set_base_url(esp32_url)
            self.esp32_url = esp32.get_base_url()
            self._stop.clear()
            self.session_id += 1
            self.source = source
            self.started_at = time.time()
            self.ended_reason = ""
            self.last_error = ""
            self.history = []
            self._event("system", f"Диалог #{self.session_id} начат ({source}), ESP32 {self.esp32_url}")
            self._thread = threading.Thread(target=self._run, name=f"dialog-{self.session_id}", daemon=True)
            self._thread.start()
            return {"started": True, **self.status()}

    def stop(self) -> Dict:
        if self.is_running():
            self._stop.set()
            self._set_state("stopping")
            # Прерываем текущую речь динамика, запись микрофона остановит цикл
            threading.Thread(target=esp32.stop_speaker_hardware, args=(self.esp32_url,), daemon=True).start()
        return self.status()

    def status(self) -> Dict:
        return {
            "running": self.is_running(),
            "state": self.state,
            "session": self.session_id,
            "source": self.source,
            "esp32_url": self.esp32_url,
            "ended_reason": self.ended_reason,
            "last_error": self.last_error,
            "log": list(self.log),
        }

    def ask(self, text: str, lang: Optional[str] = None, play: bool = True, esp32_url: Optional[str] = None):
        """Текстовый вопрос без микрофона: LLM -> TTS -> (динамик). Возвращает (результат, wav)."""
        if esp32_url:
            esp32.set_base_url(esp32_url)  # запоминаем адрес и для /speak, /listen
        lang = lang or detect_text_language(text)
        msgs = llm.build_messages([], text, lang)
        ans = llm.chat(msgs)
        wav, tts_lang, tts_s = text_to_speech(ans["text"], lang)
        result = {"question": text, "reply": ans["text"], "reply_lang": tts_lang,
                  "llm_s": ans["seconds"], "tts_s": tts_s, "audio_s": round(_wav_duration(wav), 2)}
        if play:
            t0 = time.monotonic()
            esp32.play_wav(wav)
            result["send_s"] = round(time.monotonic() - t0, 2)
        return result, wav

    # ---------------------------------------------------------------- internals
    def _event(self, kind: str, text: str, **extra):
        item = {"t": time.strftime("%H:%M:%S"), "kind": kind, "text": text, **extra}
        self.log.append(item)
        logger.info(f"[{kind}] {text} {extra if extra else ''}")

    def _set_state(self, state: str):
        self.state = state

    def _stopped(self) -> bool:
        return self._stop.is_set()

    def _say(self, text: str, lang_hint: str) -> Dict:
        """Синтез и воспроизведение с ожиданием конца. Возвращает тайминги."""
        self._set_state("speaking")
        wav, lang, tts_s = text_to_speech(text, lang_hint)
        dur = _wav_duration(wav)
        t0 = time.monotonic()
        esp32.play_wav(wav, self.esp32_url)
        esp32.wait_playback_done(dur, self.esp32_url, self._stopped)
        # Небольшая пауза, чтобы хвост динамика не попал в микрофон
        time.sleep(0.3)
        return {"lang": lang, "tts_s": tts_s, "audio_s": round(dur, 2), "play_s": round(time.monotonic() - t0, 2)}

    def _run(self):
        empty = 0
        try:
            if config.DIALOG_GREETING and not self._stopped():
                t = self._say(config.DIALOG_GREETING, "ru")
                self._event("assistant", config.DIALOG_GREETING, **t)

            for turn in range(1, config.DIALOG_MAX_TURNS + 1):
                if self._stopped():
                    break
                # 1. Слушаем гостя
                self._set_state("listening")
                pcm, vad = esp32.record_utterance(self.esp32_url, self._stopped)
                if self._stopped():
                    break
                if pcm is None:
                    empty += 1
                    self._event("vad", "Речь не услышана", **vad)
                    if empty >= config.DIALOG_MAX_EMPTY:
                        self.ended_reason = "no_speech"
                        break
                    continue

                # 2. Речь -> текст
                self._set_state("transcribing")
                t0 = time.monotonic()
                stt = transcribe_pcm16(pcm, esp32.SAMPLE_RATE)
                stt_s = round(time.monotonic() - t0, 2)
                text, lang = stt["text"], stt["language"]
                if is_hallucination(text, lang):
                    empty += 1
                    self._event("vad", f"Пустое распознавание: '{text}'", stt_s=stt_s, **vad)
                    if empty >= config.DIALOG_MAX_EMPTY:
                        self.ended_reason = "no_speech"
                        break
                    continue
                empty = 0
                self._event("guest", text, lang=lang, stt_s=stt_s, speech_s=round(len(pcm) / 32000, 2),
                            noise_rms=vad["noise_rms"], peak_rms=vad["peak_rms"])

                # 3. Ответ модели
                self._set_state("thinking")
                ans = llm.chat(llm.build_messages(self.history, text, lang))
                reply = ans["text"] or "Извините, я не расслышал. Повторите, пожалуйста."
                self.history += [{"role": "user", "content": text}, {"role": "assistant", "content": reply}]
                if self._stopped():
                    break

                # 4. Ответ -> речь -> динамик
                t = self._say(reply, lang)
                self._event("assistant", reply, llm_s=ans["seconds"], **t)
            else:
                self.ended_reason = "max_turns"

            if self._stopped():
                self.ended_reason = "stopped"
        except Exception as e:
            logger.exception("Ошибка диалога")
            self.last_error = str(e)
            self.ended_reason = "error"
            self._event("error", str(e))
        finally:
            self._set_state("idle")
            self._event("system", f"Диалог #{self.session_id} завершен: {self.ended_reason or 'done'}")


dialog_manager = DialogManager()

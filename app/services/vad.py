"""Энергетический детектор речи (VAD) для потока PCM 16 бит / моно.

Не зависит от усиления микрофона: порог считается от фона, а фон - по самим данным.
- Первые SKIP_MS после открытия микрофона - переходный процесс PDM фильтра, их не анализируем.
- Фон = 20-й процентиль RMS кадров за последние 1.5 с. Пока фраза не началась, оценка
  следует за ним в обе стороны. Во время фразы фон может вырасти только до минимума
  за окно (паузы между словами есть всегда, поэтому речь в фон не попадает).
- Порог речи = max(threshold, фон * noise_factor). threshold - нижняя граница для тихих
  микрофонов (при усилении x1), при большом усилении работает только часть от фона.
- Решения принимаются по энергии за 60 мс, чтобы одиночные всплески шума не рвали тишину.
Фраза начинается, когда громкого звука накопилось start_ms, и заканчивается после
end_silence_ms тишины. Перед началом речи сохраняется preroll_ms.
"""
import collections
import numpy as np

FRAME_MS = 20
SKIP_MS = 160          # переходный процесс микрофона после включения
MIN_NOISE_MS = 200     # сколько фона нужно увидеть до поиска речи
WINDOW_MS = 1500       # окно оценки фона
SMOOTH_FRAMES = 3      # 60 мс для решения "речь / тишина"
NOISE_PERCENTILE = 20


class EnergyVAD:
    def __init__(self, sample_rate=16000, threshold=70.0, noise_factor=2.5,
                 start_ms=300, end_silence_ms=900, preroll_ms=300, noise_hint=None):
        """noise_hint - фон, измеренный ESP32 заранее (перед приветствием или на прошлой реплике).
        Без него фон оценивается по началу потока, и если гость заговорил сразу, речь станет фоном"""
        self.sr = sample_rate
        self.frame_bytes = sample_rate * FRAME_MS // 1000 * 2
        self.threshold = float(threshold)
        self.noise_factor = float(noise_factor)
        self.start_frames = max(1, start_ms // FRAME_MS)
        self.end_frames = max(1, end_silence_ms // FRAME_MS)
        self.skip_frames = SKIP_MS // FRAME_MS
        self.min_noise_frames = MIN_NOISE_MS // FRAME_MS
        # Предзапись считается от первого громкого кадра, а старт наступает через start_ms
        self.preroll = collections.deque(maxlen=max(1, (preroll_ms + start_ms) // FRAME_MS))
        self.noise_hint = float(noise_hint) if noise_hint and noise_hint > 0 else None

        self._pending = b""
        self.noise = self.noise_hint  # оценка RMS фона
        self._window = collections.deque(maxlen=WINDOW_MS // FRAME_MS)
        self._smooth = collections.deque(maxlen=SMOOTH_FRAMES)
        self.voiced_run = 0        # счетчик громких кадров до старта (с затуханием)
        self.silence_run = 0       # тишина подряд после старта
        self.started = False
        self.start_ms = None
        self.ended = False
        self.speech = bytearray()  # фраза: preroll + речь + хвост тишины
        self.frames_total = 0
        self.peak_rms = 0.0

    @property
    def current_threshold(self) -> float:
        if self.noise is None:
            return float("inf")
        return max(self.threshold, self.noise * self.noise_factor)

    @property
    def heard_ms(self) -> int:
        return self.frames_total * FRAME_MS

    def feed(self, data: bytes) -> bool:
        """Добавляет байты потока. Возвращает True, когда фраза закончилась."""
        if self.ended:
            return True
        buf = self._pending + data
        n = len(buf) - len(buf) % self.frame_bytes
        self._pending = buf[n:]
        for off in range(0, n, self.frame_bytes):
            if self._frame(buf[off:off + self.frame_bytes]):
                self.ended = True
                return True
        return False

    def _update_noise(self):
        p = float(np.percentile(self._window, NOISE_PERCENTILE))
        if self.noise_hint is not None and len(self._window) < self._window.maxlen:
            # Пока окно не заполнено, в нем может быть одна речь: выше подсказки фон не поднимаем
            p = min(p, self.noise_hint)
        if not self.started or self.noise is None:
            self.noise = p
        elif p < self.noise:
            self.noise = p  # во время фразы вниз - свободно
        else:
            # вверх - не выше минимума за окно: так речь не становится "фоном"
            self.noise = min(p, max(self.noise, min(self._window)))

    def _frame(self, frame: bytes) -> bool:
        self.frames_total += 1
        x = np.frombuffer(frame, dtype=np.int16).astype(np.float32)
        rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0

        if self.frames_total <= self.skip_frames:
            return False
        self.peak_rms = max(self.peak_rms, rms)
        self._window.append(rms)
        self._smooth.append(rms * rms)
        if len(self._window) >= self.min_noise_frames:
            self._update_noise()
        energy = float(np.sqrt(np.mean(self._smooth)))
        voiced = energy >= self.current_threshold

        if not self.started:
            self.preroll.append(frame)
            if self.noise is None:
                return False
            self.voiced_run = self.voiced_run + 1 if voiced else max(0, self.voiced_run - 1)
            if self.voiced_run >= self.start_frames:
                self.started = True
                self.start_ms = self.heard_ms
                self.speech.extend(b"".join(self.preroll))
                self.preroll.clear()
            return False

        self.speech.extend(frame)
        self.silence_run = 0 if voiced else self.silence_run + 1
        return self.silence_run >= self.end_frames

    def stats(self) -> dict:
        return {
            "noise_rms": round(self.noise or 0.0, 1),
            "peak_rms": round(self.peak_rms, 1),
            "threshold": round(min(self.current_threshold, 1e9), 1),
            "heard_ms": self.heard_ms,
            "speech_ms": len(self.speech) * 1000 // (self.sr * 2),
            "started": self.started,
        }

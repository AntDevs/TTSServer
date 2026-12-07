"""Энергетический детектор речи (VAD) для потока PCM 16 бит / моно.

Порог речи адаптивный: max(threshold, шум * noise_factor), где шум оценивается
по тихим кадрам. Фраза начинается, когда громкого звука накопилось start_ms,
и заканчивается после end_silence_ms тишины. Перед началом речи сохраняется
preroll_ms, чтобы не обрезать первый слог.
"""
import collections
import numpy as np

FRAME_MS = 20
CALIB_FRAMES = 5  # 100 мс тишины в начале для оценки шума


class EnergyVAD:
    def __init__(self, sample_rate=16000, threshold=300.0, noise_factor=2.5,
                 start_ms=200, end_silence_ms=900, preroll_ms=300):
        self.sr = sample_rate
        self.frame_bytes = sample_rate * FRAME_MS // 1000 * 2
        self.threshold = float(threshold)
        self.noise_factor = float(noise_factor)
        self.start_frames = max(1, start_ms // FRAME_MS)
        self.end_frames = max(1, end_silence_ms // FRAME_MS)
        self.preroll = collections.deque(maxlen=max(1, preroll_ms // FRAME_MS))

        self._pending = b""
        self.noise = None          # оценка RMS шума
        self._calib = []
        self._window = collections.deque(maxlen=1500 // FRAME_MS)
        self.voiced_run = 0        # счетчик громких кадров до старта (с затуханием)
        self.silence_run = 0       # тишина подряд после старта
        self.started = False
        self.ended = False
        self.speech = bytearray()  # фраза: preroll + речь + хвост тишины
        self.frames_total = 0
        self.peak_rms = 0.0

    @property
    def current_threshold(self) -> float:
        if self.noise is None:
            return self.threshold
        return max(self.threshold, self.noise * self.noise_factor)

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

    def _frame(self, frame: bytes) -> bool:
        self.frames_total += 1
        x = np.frombuffer(frame, dtype=np.int16).astype(np.float32)
        rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
        self.peak_rms = max(self.peak_rms, rms)

        # Первые CALIB_FRAMES кадров - калибровка шума (медиана), речь здесь не ищем.
        # Иначе при шуме громче Threshold каждый кадр считался бы речью и фраза не заканчивалась
        if self.frames_total <= CALIB_FRAMES:
            self._calib.append(rms)
            self._window.append(rms)
            # Ограничение сверху: если гость заговорил сразу, речь не должна стать "шумом"
            self.noise = min(float(np.median(self._calib)), 0.5 * self.threshold)
            if not self.started:
                self.preroll.append(frame)
            return False

        self._window.append(rms)
        if not self.started and len(self._window) == self._window.maxlen:
            # Минимум за 1.5 с: у речи есть паузы между словами, у постоянного шума (вентилятор) нет.
            # Если даже минимум выше оценки, это фон - поднимаем оценку до него
            floor = min(self._window)
            if floor > self.noise:
                self.noise = floor

        voiced = rms >= self.current_threshold
        if not voiced:
            # Шум отслеживаем по тихим кадрам: быстро вниз, медленно вверх
            if rms < self.noise:
                self.noise = 0.8 * self.noise + 0.2 * rms
            else:
                self.noise = 0.97 * self.noise + 0.03 * rms

        if not self.started:
            self.preroll.append(frame)
            self.voiced_run = self.voiced_run + 1 if voiced else max(0, self.voiced_run - 1)
            if self.voiced_run >= self.start_frames:
                self.started = True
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
            "threshold": round(self.current_threshold, 1),
            "heard_ms": self.frames_total * FRAME_MS,
            "speech_ms": len(self.speech) * 1000 // (self.sr * 2),
            "started": self.started,
        }

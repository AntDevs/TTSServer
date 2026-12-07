#!/usr/bin/env python3
"""Симулятор ESP32 (прошивка Esp32MicCam) для проверки голосового диалога без железа.

Реализует те же маршруты, что и прошивка:
  GET  /mic/start?sec=N[&save=0]  chunked PCM 16 бит / 16 кГц / моно в реальном времени
  GET  /mic/stop
  POST /api/stream_play           multipart WAV (проверяет 44-байтный заголовок и формат)
  GET  /spk/ctl[?cmd=stop]        состояние проигрывателя
  GET  /api/status

"Голос гостя": WAV-файлы из аргументов, по одному на каждый /mic/start, потом тишина.
Принятые ответы сохраняются в --out.

  python3 tools/esp32_sim.py --port 8081 --out /tmp/esp32_out guest1.wav guest2.wav
"""
import argparse
import json
import os
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import numpy as np

SR = 16000
CHUNK = 1024  # как в прошивке: 1024 байта = 32 мс


class State:
    def __init__(self, phrases, out_dir):
        self.phrases = list(phrases)
        self.out_dir = out_dir
        self.lock = threading.Lock()
        self.recording = False
        self.mic_session = -1
        self.mic_calls = 0
        self.play_until = 0.0
        self.play_name = ""
        self.received = 0
        self.log = []

    def note(self, msg):
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        self.log.append(line)
        print("[SIM]", line, flush=True)


def load_pcm(path):
    with wave.open(path) as w:
        assert w.getframerate() == SR and w.getnchannels() == 1 and w.getsampwidth() == 2, path
        return w.readframes(w.getnframes())


def noise(sec, rng, sd=40):
    return rng.normal(0, sd, int(SR * sec)).astype(np.int16).tobytes()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    st: State = None

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _player(self):
        playing = time.monotonic() < self.st.play_until
        return {"state": "playing" if playing else "idle", "src": "stream" if self.st.play_name else "none",
                "name": self.st.play_name, "loading": False}

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/mic/start":
            return self.mic_start(q)
        if u.path == "/mic/stop":
            self.st.recording = False
            self.st.note("GET /mic/stop")
            return self._json({"ok": True})
        if u.path == "/spk/ctl":
            if q.get("cmd", [""])[0] == "stop":
                self.st.play_until = 0
                self.st.note("GET /spk/ctl?cmd=stop")
            return self._json(self._player())
        if u.path == "/api/status":
            return self._json({"sim": True, "mic": {"recording": self.st.recording}, "spk": {"player": self._player()}})
        self._json({"error": "not found"}, 404)

    def mic_start(self, q):
        st = self.st
        if st.recording:
            return self._json({"error": "busy"}, 409)
        sec = int(q.get("sec", ["10"])[0])
        with st.lock:
            idx = st.mic_calls
            st.mic_calls += 1
        rng = np.random.default_rng(idx)
        speech = load_pcm(st.phrases[idx]) if idx < len(st.phrases) else b""
        stream = noise(0.7, rng) + speech + noise(max(0.0, sec - 0.7 - len(speech) / (SR * 2)), rng)
        st.note(f"GET /mic/start?{'&'.join(f'{k}={v[0]}' for k, v in q.items())} -> фраза #{idx + 1}: "
                f"{os.path.basename(st.phrases[idx]) if speech else 'тишина'}")
        st.recording = True
        st.mic_session = idx  # как micTaskHandle в прошивке: старый поток не трогает новую запись
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        t0 = time.monotonic()
        sent = 0
        try:
            for off in range(0, len(stream), CHUNK):
                if not st.recording or st.mic_session != idx:
                    break
                part = stream[off:off + CHUNK]
                self.wfile.write(f"{len(part):x}\r\n".encode() + part + b"\r\n")
                self.wfile.flush()
                sent += len(part)
                # реальное время, как у микрофона
                delay = t0 + sent / (SR * 2) - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
            self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError):
            pass
        if st.mic_session == idx:
            st.recording = False
        st.note(f"mic stream end: отдано {sent / (SR * 2):.2f} с")
        self.close_connection = True

    def do_POST(self):
        u = urlparse(self.path)
        if u.path != "/api/stream_play":
            return self._json({"error": "not found"}, 404)
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype:
            self.st.note(f"POST /api/stream_play: НЕ multipart ({ctype}) - прошивка такое не примет")
            return self._json({"error": "need multipart"}, 400)
        boundary = ctype.split("boundary=")[1].strip('"').encode()
        part = body.split(b"--" + boundary)[1]
        head, data = part.split(b"\r\n\r\n", 1)
        data = data.rsplit(b"\r\n", 1)[0]
        ok_hdr = data[:4] == b"RIFF" and data[36:40] == b"data"
        rate = int.from_bytes(data[24:28], "little")
        ch = int.from_bytes(data[22:24], "little")
        bits = int.from_bytes(data[34:36], "little")
        pcm_len = len(data) - 44
        dur = pcm_len / (SR * 2)
        st = self.st
        st.received += 1
        name = os.path.join(st.out_dir, f"reply{st.received}.wav")
        with open(name, "wb") as f:
            f.write(data)
        st.note(f"POST /api/stream_play: {len(data)} байт, header44={'OK' if ok_hdr else 'BAD'}, "
                f"{rate} Гц {ch}к {bits}бит, {dur:.2f} с -> {name}")
        st.play_name = "tts.wav"
        st.play_until = time.monotonic() + dur
        self._json(self._player())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8081)
    ap.add_argument("--out", default="/tmp/esp32_sim_out")
    ap.add_argument("phrases", nargs="*")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    Handler.st = State(a.phrases, a.out)
    srv = ThreadingHTTPServer(("0.0.0.0", a.port), Handler)
    print(f"[SIM] ESP32 simulator on :{a.port}, phrases={a.phrases}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()

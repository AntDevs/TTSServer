import configparser
import logging
import os
import json

# Уникальный логгер для модуля конфигурации
logger = logging.getLogger("TTS_Config")

# Вычисляем путь к корню проекта
BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CONFIG_PATH = os.environ.get("TTS_CONFIG_PATH", os.path.join(BASE_DIR, "config.ini"))


def base_url(url: str) -> str:
    """http://192.168.0.50/play -> http://192.168.0.50 (схема + хост + порт, без пути)"""
    url = (url or "").strip().rstrip("/")
    if not url:
        return ""
    if "://" not in url:
        url = "http://" + url
    scheme, rest = url.split("://", 1)
    return f"{scheme}://{rest.split('/', 1)[0]}"


class ProjectConfig:
    """Объект конфигурации проекта. Считывает настройки из файла .ini.
    ESP32_URL и OLLAMA_URL можно переопределить переменными окружения (удобно для Docker)."""
    def __init__(self, config_file=CONFIG_PATH):
        logger.info(f"[ENTER] ProjectConfig.__init__ | params: config_file='{config_file}'")
        try:
            # interpolation=None: в системном промпте могут встречаться знаки %
            self.parser = configparser.ConfigParser(interpolation=None)
            self.parser.read(config_file, encoding="utf-8")
            p = self.parser

            # Server
            self.LOG_LEVEL_STR = p.get("Server", "LogLevel", fallback="INFO").upper()
            self.HOST = p.get("Server", "Host", fallback="0.0.0.0")
            self.PORT = p.getint("Server", "Port", fallback=8000)
            self.RELOAD = p.getboolean("Server", "Reload", fallback=False)
            self.APP_MODULE = p.get("Server", "AppModule", fallback="app.main:app")

            # Device: базовый адрес ESP32 (http://IP). Старый ключ ESP32_Speaker_URL тоже понимаем
            esp32 = os.environ.get("ESP32_URL") or p.get("Device", "ESP32_URL", fallback="") \
                or p.get("Device", "ESP32_Speaker_URL", fallback="http://esp32-door-cam.local")
            self.ESP32_URL = base_url(esp32)
            # Для совместимости со старым кодом
            self.ESP32_SPEAKER_URL = self.ESP32_URL + "/api/stream_play"

            # Models
            self.TTS_RUSSIAN = p.get("Models", "TTS_Russian", fallback="facebook/mms-tts-rus")
            self.TTS_ENGLISH = p.get("Models", "TTS_English", fallback="facebook/mms-tts-eng")
            self.TTS_HEBREW = p.get("Models", "TTS_Hebrew", fallback="facebook/mms-tts-heb")
            # Старые алиасы для совместимости с сервисом TTS
            self.MODEL_RU = self.TTS_RUSSIAN
            self.MODEL_EN = self.TTS_ENGLISH
            self.MODEL_HE = self.TTS_HEBREW

            self.STT_MODEL = p.get("Models", "STT_Model", fallback="openai/whisper-small")
            try:
                kwargs_str = p.get("Models", "STT_Generate_Kwargs", fallback='{"task": "transcribe"}')
                self.STT_GENERATE_KWARGS = json.loads(kwargs_str)
            except Exception as json_e:
                logger.error(f"[ERROR] ProjectConfig.__init__ | Failed to parse STT_Generate_Kwargs, using default: {json_e}")
                self.STT_GENERATE_KWARGS = {"task": "transcribe"}

            # LLM (Ollama)
            self.OLLAMA_URL = base_url(os.environ.get("OLLAMA_URL") or p.get("LLM", "Ollama_URL", fallback="http://localhost:11434"))
            self.LLM_MODEL = p.get("LLM", "Model", fallback="qwen3.5:4b")
            self.LLM_SYSTEM_PROMPT = p.get("LLM", "System_Prompt", fallback=(
                "Ты вежливый голосовой ассистент умной входной двери. Ты говоришь с человеком, "
                "который стоит снаружи у двери. Ты не можешь открыть дверь, не приглашаешь войти "
                "и не сообщаешь, дома ли хозяева. Твоя задача: узнать, кто пришел и зачем, и принять "
                "сообщение для хозяев. Не выдумывай факты о доме и хозяевах. Отвечай коротко: одно-два предложения. "
                "Не используй markdown, списки, эмодзи и спецсимволы. Числа пиши словами."))
            self.LLM_MAX_TOKENS = p.getint("LLM", "Max_Tokens", fallback=150)
            self.LLM_TEMPERATURE = p.getfloat("LLM", "Temperature", fallback=0.6)
            self.LLM_CONTEXT = p.getint("LLM", "Context_Size", fallback=2048)
            self.LLM_KEEP_ALIVE = p.get("LLM", "Keep_Alive", fallback="60m")
            self.LLM_HISTORY_TURNS = p.getint("LLM", "History_Turns", fallback=6)
            self.LLM_TIMEOUT = p.getfloat("LLM", "Timeout_Sec", fallback=180.0)
            self.LLM_THINK = p.getboolean("LLM", "Think", fallback=False)

            # Dialog (оркестратор ESP32 -> STT -> LLM -> TTS -> ESP32)
            self.DIALOG_GREETING = p.get("Dialog", "Greeting", fallback="Здравствуйте! Чем могу помочь?").strip()
            self.DIALOG_MAX_TURNS = p.getint("Dialog", "Max_Turns", fallback=10)
            self.DIALOG_MAX_EMPTY = p.getint("Dialog", "Max_Empty_Turns", fallback=2)
            self.DIALOG_RECORD_MAX_SEC = p.getint("Dialog", "Record_Max_Sec", fallback=15)
            self.DIALOG_NO_SPEECH_SEC = p.getfloat("Dialog", "No_Speech_Timeout_Sec", fallback=7.0)
            self.DIALOG_MIC_GAIN = p.get("Dialog", "Mic_Gain", fallback="").strip()
            # Папка для сырых записей микрофона каждого хода (пусто = не сохранять)
            self.DIALOG_DEBUG_DIR = p.get("Dialog", "Debug_Save_Dir", fallback="").strip()

            # VAD (определение начала и конца фразы по громкости)
            self.VAD_THRESHOLD = p.getfloat("VAD", "Threshold", fallback=300.0)
            self.VAD_NOISE_FACTOR = p.getfloat("VAD", "Noise_Factor", fallback=2.5)
            self.VAD_START_MS = p.getint("VAD", "Start_Ms", fallback=200)
            self.VAD_END_SILENCE_MS = p.getint("VAD", "End_Silence_Ms", fallback=900)
            self.VAD_PREROLL_MS = p.getint("VAD", "Preroll_Ms", fallback=300)

            # Utils
            self.NUMERIC_LOG_LEVEL = getattr(logging, self.LOG_LEVEL_STR, logging.INFO)
            logger.info(f"[EXIT] ProjectConfig.__init__ | return: config loaded (esp32={self.ESP32_URL}, ollama={self.OLLAMA_URL}, llm={self.LLM_MODEL})")
        except Exception as e:
            logger.error(f"[EXIT ERROR] ProjectConfig.__init__ | error: {e}")
            raise e


# Создаем глобальный объект конфигурации (синглтон)
config = ProjectConfig()

# Настройка встроенного логгера Python происходит здесь
logging.basicConfig(
    level=config.NUMERIC_LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    force=True
)

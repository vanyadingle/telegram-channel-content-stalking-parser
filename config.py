import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"

if ENV_FILE.exists():
    with open(ENV_FILE, "r", encoding="utf-8") as _f:
        for _line in _f:
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _k, _v = _line.split("=", 1)
                os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
MAX_CHANNELS = int(os.getenv("MAX_CHANNELS", "8"))
WELCOME_TEXT = os.getenv("WELCOME_TEXT", "Выберите действие:").replace("\\n", "\n")
DATA_FILE = BASE_DIR / "data.json"

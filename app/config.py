import os
from pathlib import Path

MIB = 1024 * 1024
LIMITS = {
    category: int(os.getenv(f"CONVERTER_{category.upper()}_LIMIT_MB", str(default))) * MIB
    for category, default in {
        "image": 25,
        "document": 50,
        "video": 500,
        "audio": 100,
        "archive": 200,
        "other": 50,
    }.items()
}
DATA_DIR = Path(os.getenv("CONVERTER_DATA_DIR", "data")).resolve()
TTL = int(os.getenv("CONVERTER_TTL_SECONDS", "3600"))
WORKERS = max(1, int(os.getenv("CONVERTER_WORKERS", "2")))
MAX_FILES = int(os.getenv("CONVERTER_MAX_FILES", "50"))
DISK_LIMIT = int(os.getenv("CONVERTER_DISK_LIMIT_MB", "2048")) * MIB
TIMEOUT = int(os.getenv("CONVERTER_TIMEOUT_SECONDS", "300"))
ORIGINS = os.getenv("CONVERTER_CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173").split(",")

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
MCP_TOKEN = os.getenv("CONVERTER_MCP_TOKEN", "")
PUBLIC_BASE_URL = os.getenv("CONVERTER_PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
MCP_ALLOWED_HOSTS = os.getenv(
    "CONVERTER_MCP_ALLOWED_HOSTS", "127.0.0.1:*,localhost:*,[::1]:*"
).split(",")
MCP_ALLOWED_ORIGINS = os.getenv(
    "CONVERTER_MCP_ALLOWED_ORIGINS", "http://127.0.0.1:*,http://localhost:*,http://[::1]:*"
).split(",")
ORIGINS = os.getenv("CONVERTER_CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173").split(",")

# Exact hostnames/IPs permitted for private URL imports (no wildcards).
URL_IMPORT_ALLOWED_HOSTS = [
    host.strip() for host in os.getenv("CONVERTER_URL_IMPORT_ALLOWED_HOSTS", "").split(",")
    if host.strip()
]
URL_IMPORT_TIMEOUT_SECONDS = max(1, min(600, int(os.getenv("CONVERTER_URL_IMPORT_TIMEOUT_SECONDS", "120"))))

"""Configuração lida de variáveis de ambiente (ou arquivo .env)."""
from __future__ import annotations

import os
from pathlib import Path


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv(Path(__file__).resolve().parent.parent / ".env")


def _bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "sim", "yes", "on"}


class Settings:
    azure_client_id: str = os.getenv("AZURE_CLIENT_ID", "")
    azure_client_secret: str = os.getenv("AZURE_CLIENT_SECRET", "")
    azure_tenant_id: str = os.getenv("AZURE_TENANT_ID", "") or "common"
    azure_redirect_uri: str = os.getenv("AZURE_REDIRECT_URI", "http://localhost:8000/auth/callback")
    allowed_email_domains: list[str] = [
        d.strip().lower().lstrip("@")
        for d in os.getenv("ALLOWED_EMAIL_DOMAINS", "").split(",")
        if d.strip()
    ]
    secret_key: str = os.getenv("SECRET_KEY", "dev-insecure-secret-key")
    dev_login: bool = _bool("DEV_LOGIN", False)

    max_workers: int = max(1, int(os.getenv("MAX_WORKERS", "4")))
    max_pendentes_por_usuario: int = int(os.getenv("MAX_PENDENTES_POR_USUARIO", "2000"))
    max_file_mb: int = int(os.getenv("MAX_FILE_MB", "25"))

    data_dir: Path = Path(os.getenv("DATA_DIR", "./data")).resolve()
    database_url: str = os.getenv("DATABASE_URL", "")

    @property
    def microsoft_configured(self) -> bool:
        return bool(self.azure_client_id and self.azure_client_secret)

    @property
    def upload_dir(self) -> Path:
        return self.data_dir / "uploads"


settings = Settings()
settings.data_dir.mkdir(parents=True, exist_ok=True)
settings.upload_dir.mkdir(parents=True, exist_ok=True)
if not settings.database_url:
    settings.database_url = f"sqlite:///{settings.data_dir / 'extrator.db'}"

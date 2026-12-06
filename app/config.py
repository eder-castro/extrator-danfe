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


def _lista(name: str) -> list[str]:
    return [x.strip().lower().lstrip("@") for x in os.getenv(name, "").replace(";", ",").split(",") if x.strip()]


class Settings:
    # Endereço público do sistema (ex.: https://notas.129-146-10-20.sslip.io)
    public_url: str = os.getenv("PUBLIC_URL", "http://localhost:8000").rstrip("/")

    # ---- Microsoft (contas pessoais / Família ou corporativas) ----
    azure_client_id: str = os.getenv("AZURE_CLIENT_ID", "")
    azure_client_secret: str = os.getenv("AZURE_CLIENT_SECRET", "")
    # "consumers" = só contas pessoais (Outlook/Hotmail/Família); "common" = pessoais + empresas
    azure_tenant_id: str = os.getenv("AZURE_TENANT_ID", "") or "consumers"

    # ---- Google ----
    google_client_id: str = os.getenv("GOOGLE_CLIENT_ID", "")
    google_client_secret: str = os.getenv("GOOGLE_CLIENT_SECRET", "")

    # ---- Quem pode entrar ----
    allowed_emails: list[str] = _lista("ALLOWED_EMAILS")
    allowed_email_domains: list[str] = _lista("ALLOWED_EMAIL_DOMAINS")
    admin_emails: list[str] = _lista("ADMIN_EMAILS")

    secret_key: str = os.getenv("SECRET_KEY", "dev-insecure-secret-key")
    dev_login: bool = _bool("DEV_LOGIN", False)

    # ---- OneDrive ----
    onedrive_pasta_notas: str = os.getenv("ONEDRIVE_PASTA_NOTAS", "Rede Lotus/Notas").strip("/")
    onedrive_planilha: str = os.getenv("ONEDRIVE_PLANILHA", "Rede Lotus/Planilha de Notas.xlsx").strip("/")
    # Notas arrastadas na tela também são copiadas para esta subpasta de Notas
    onedrive_pasta_envios: str = os.getenv("ONEDRIVE_PASTA_ENVIOS", "Enviadas pelo app").strip("/")
    onedrive_copiar_envios: bool = _bool("ONEDRIVE_COPIAR_ENVIOS", True)
    # Leitura automática da pasta a cada N minutos (0 = só quando alguém clicar)
    sync_auto_minutos: int = int(os.getenv("SYNC_AUTO_MINUTOS", "0"))

    # ---- Concorrência ----
    max_workers: int = max(1, int(os.getenv("MAX_WORKERS", "4")))
    max_pendentes_por_usuario: int = int(os.getenv("MAX_PENDENTES_POR_USUARIO", "5000"))
    max_file_mb: int = int(os.getenv("MAX_FILE_MB", "25"))

    # Aba "Controle (#NFs#)": vencimento estimado quando a nota não traz duplicatas
    # (emissão + N dias; sábado/domingo passa para segunda) e sigla da empresa (coluna Emp)
    # pelo CNPJ do destinatário, no formato "CNPJ=SIGLA, CNPJ=SIGLA"
    vencimento_dias: int = int(os.getenv("VENCIMENTO_DIAS", "28"))
    empresas: dict = {
        "".join(c for c in k if c.isdigit()): v.strip()
        for k, _, v in (p.partition("=") for p in os.getenv("EMPRESAS", "").split(","))
        if v.strip()
    }

    data_dir: Path = Path(os.getenv("DATA_DIR", "./data")).resolve()
    database_url: str = os.getenv("DATABASE_URL", "")

    @property
    def azure_redirect_uri(self) -> str:
        return os.getenv("AZURE_REDIRECT_URI", "") or f"{self.public_url}/auth/callback"

    @property
    def google_redirect_uri(self) -> str:
        return os.getenv("GOOGLE_REDIRECT_URI", "") or f"{self.public_url}/auth/google/callback"

    @property
    def microsoft_configured(self) -> bool:
        return bool(self.azure_client_id and self.azure_client_secret)

    @property
    def google_configured(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)

    @property
    def upload_dir(self) -> Path:
        return self.data_dir / "uploads"

    def email_permitido(self, email: str) -> bool:
        email = email.lower().strip()
        if email in self.allowed_emails or email in self.admin_emails:
            return True
        return email.rsplit("@", 1)[-1] in self.allowed_email_domains

    def eh_admin(self, email: str) -> bool:
        return email.lower().strip() in self.admin_emails


settings = Settings()
settings.data_dir.mkdir(parents=True, exist_ok=True)
settings.upload_dir.mkdir(parents=True, exist_ok=True)
if not settings.database_url:
    settings.database_url = f"sqlite:///{settings.data_dir / 'extrator.db'}"

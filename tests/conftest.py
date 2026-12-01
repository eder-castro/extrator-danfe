import os
import sys
import tempfile
from pathlib import Path

# Configuração isolada ANTES de importar o app
_tmp = tempfile.mkdtemp(prefix="extrator-teste-")
os.environ["DATA_DIR"] = _tmp
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp}/teste.db"
os.environ["DEV_LOGIN"] = "true"
os.environ["MAX_WORKERS"] = "4"
os.environ["AZURE_CLIENT_ID"] = ""
os.environ["AZURE_CLIENT_SECRET"] = ""
os.environ["ADMIN_EMAILS"] = "admin@empresa.com"
os.environ["PLANILHA_INTERVALO"] = "3600"  # nos testes o ciclo é chamado manualmente
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

#!/usr/bin/env bash
# Cópia de segurança do banco (segura mesmo com o sistema em uso). Mantém 14 dias.
# Agende com:  (crontab -l; echo "0 3 * * * /opt/extrator/deploy/backup.sh") | crontab -
set -euo pipefail
cd /opt/extrator
DESTINO=/opt/extrator-backups
mkdir -p "$DESTINO"
ARQ="extrator-$(date +%F).db"
sudo docker compose -f docker-compose.prod.yml exec -T extrator python -c \
  "import sqlite3; s=sqlite3.connect('/data/extrator.db'); d=sqlite3.connect('/data/$ARQ'); s.backup(d); d.close()"
sudo docker compose -f docker-compose.prod.yml cp "extrator:/data/$ARQ" "$DESTINO/$ARQ"
sudo docker compose -f docker-compose.prod.yml exec -T extrator rm -f "/data/$ARQ"
find "$DESTINO" -name 'extrator-*.db' -mtime +14 -delete
echo "Backup salvo em $DESTINO/$ARQ"

#!/usr/bin/env bash
# Baixa a versão nova do código e reinicia o app (os dados são mantidos).
set -euo pipefail
cd /opt/extrator
git pull --ff-only
sudo docker compose -f docker-compose.prod.yml up -d --build
sudo docker image prune -f >/dev/null
echo "Atualizado."

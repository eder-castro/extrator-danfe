#!/usr/bin/env bash
# Instala o Extrator de Notas numa VM Ubuntu nova (Oracle Cloud ou Google Cloud).
# Uso:  bash instalar.sh https://github.com/eder-castro/extrator-danfe.git [dominio]
set -euo pipefail

REPO_URL="${1:?Uso: bash instalar.sh <url-do-repositorio> [dominio]}"
DOMINIO="${2:-}"
PASTA=/opt/extrator

echo "==> Instalando Docker (se necessário)"
if ! command -v docker >/dev/null; then
  curl -fsSL https://get.docker.com | sudo sh
  sudo usermod -aG docker "$USER"
fi

echo "==> Liberando portas 80 e 443 no firewall do sistema"
# As imagens Ubuntu da Oracle vêm com iptables bloqueando tudo, exceto SSH.
if sudo iptables -L INPUT -n 2>/dev/null | grep -q REJECT; then
  for p in 80 443; do
    sudo iptables -C INPUT -p tcp --dport "$p" -j ACCEPT 2>/dev/null \
      || sudo iptables -I INPUT 1 -p tcp --dport "$p" -j ACCEPT
  done
  if command -v netfilter-persistent >/dev/null; then sudo netfilter-persistent save; fi
fi

echo "==> Baixando o código"
sudo mkdir -p "$PASTA" && sudo chown "$USER" "$PASTA"
if [ -d "$PASTA/.git" ]; then git -C "$PASTA" pull --ff-only; else git clone "$REPO_URL" "$PASTA"; fi
cd "$PASTA"

if [ -z "$DOMINIO" ]; then
  IP="$(curl -fsS https://checkip.amazonaws.com | tr -d '[:space:]')"
  DOMINIO="notas.${IP//./-}.sslip.io"   # domínio gratuito que aponta para o IP da VM
fi

if [ ! -f .env ]; then
  echo "==> Criando .env"
  cp .env.example .env
  SEGREDO="$(openssl rand -base64 48 | tr -d '\n/+=')"
  sed -i "s|^SECRET_KEY=.*|SECRET_KEY=$SEGREDO|" .env
  sed -i "s|^PUBLIC_URL=.*|PUBLIC_URL=https://$DOMINIO|" .env
  sed -i "s|^DEV_LOGIN=.*|DEV_LOGIN=false|" .env
  echo "DOMINIO=$DOMINIO" >> .env
fi

echo
echo "================================================================"
echo " Endereço do sistema:  https://$DOMINIO"
echo " URIs de redirecionamento para cadastrar:"
echo "     Microsoft (Azure): https://$DOMINIO/auth/callback"
echo "     Google:            https://$DOMINIO/auth/google/callback"
echo
echo " Próximos passos:"
echo "   1. nano $PASTA/.env   -> preencha ADMIN_EMAILS, ALLOWED_EMAILS,"
echo "      AZURE_CLIENT_ID/SECRET e GOOGLE_CLIENT_ID/SECRET"
echo "   2. cd $PASTA && sudo docker compose -f docker-compose.prod.yml up -d --build"
echo "================================================================"

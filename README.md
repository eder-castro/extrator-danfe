# 📄 Extrator de Notas Fiscais

Web app para extrair dados de **notas fiscais de materiais (NF-e)** para uma **planilha Excel**.
O usuário arrasta arquivos **XML**, **PDF (DANFE)**, **.zip** ou **pastas inteiras** e baixa a planilha pronta.

- Login com **conta Microsoft** (Entra ID / Azure AD / Office 365)
- Interface simples, em português, feita para quem não é da área de TI
- **Controle de concorrência**: vários usuários ao mesmo tempo, sem duplicar notas
- Planilha com as abas **Notas**, **Itens**, **Duplicatas (cobrança)** e **Ocorrências**

![Tela do sistema](docs/tela.png)

## O que é extraído

| Origem | Confiabilidade | Dados |
|---|---|---|
| **XML** (recomendado) | 100% | Tudo: emitente, destinatário, totais e impostos, cada item (código, descrição, NCM, CFOP, unidade, quantidade, valores, ICMS/IPI/PIS/COFINS, pedido), transporte, parcelas, protocolo |
| **PDF (DANFE)** | Melhor esforço | Chave de acesso (validada), número, série, CNPJ e nome do emitente, destinatário, datas, natureza, totais, protocolo e a tabela de itens |

- Se a mesma nota chegar primeiro em PDF e depois em XML, os dados do XML **substituem** os do PDF automaticamente.
- Um PDF com **várias DANFEs** gera várias notas.
- **Não funciona com PDF escaneado** (imagem sem texto): o sistema avisa e pede o XML.
- Eventos (cancelamento, carta de correção), CT-e, NFS-e etc. são ignorados, com aviso.

## Controle de concorrência

| Camada | O que garante |
|---|---|
| Pool limitado de workers (`MAX_WORKERS`) | O servidor nunca lê mais que N arquivos ao mesmo tempo |
| Fila justa por usuário (round-robin) | Quem envia 5 notas não espera quem enviou 3.000 |
| Reserva atômica (`UPDATE … WHERE status='pendente'`) | Cada arquivo é processado uma única vez, mesmo depois de o servidor reiniciar |
| Chave de acesso `UNIQUE` no banco | Duas pessoas enviando a mesma nota ao mesmo tempo → só uma gravação; a outra aparece como "Já existia (importada por Fulano em dd/mm)" |
| Optimistic lock (`versao`) | A troca PDF→XML não sobrescreve uma alteração feita no meio do caminho |
| Limite de pendências por usuário (`MAX_PENDENTES_POR_USUARIO`) + backoff no navegador | Ninguém entope a fila; o navegador espera e continua sozinho |
| Upload em pacotes (20 arquivos, 3 em paralelo) | Pastas com milhares de arquivos sem travar o navegador |

Os arquivos que estavam na fila quando o servidor caiu são retomados quando ele volta.

## Rodar localmente (teste rápido, sem Microsoft)

```bash
python3 -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env          # edite e coloque DEV_LOGIN=true
uvicorn app.main:app --reload
```

Abra http://localhost:8000. Para ter arquivos de exemplo: `python -m tests.gerar_amostras` (são criados em `tests/amostras/`).

Testes automatizados: `pytest`

## Configurar o login com conta Microsoft

1. Entre em **https://entra.microsoft.com** → **Aplicativos** → **Registros de aplicativo** → **Novo registro**.
2. Nome: `Extrator de Notas`. Tipos de conta: **"Somente contas deste diretório organizacional"** (só a sua empresa).
3. URI de redirecionamento: plataforma **Web**, valor `https://SEU-DOMINIO/auth/callback`
   (para testar local: `http://localhost:8000/auth/callback`).
4. Copie **ID do aplicativo (cliente)** → `AZURE_CLIENT_ID` e **ID do diretório (locatário)** → `AZURE_TENANT_ID`.
5. **Certificados e segredos** → **Novo segredo do cliente** → copie o **Valor** → `AZURE_CLIENT_SECRET`.
6. No `.env`: `AZURE_REDIRECT_URI` igual ao do passo 3, um `SECRET_KEY` aleatório
   (`python -c "import secrets;print(secrets.token_urlsafe(48))"`) e `DEV_LOGIN=false`.
7. Opcional: `ALLOWED_EMAIL_DOMAINS=suaempresa.com.br` para aceitar só e-mails da empresa.

Nenhuma permissão extra de API é necessária (só o login: `openid`, `profile`).

## Colocar no ar (Docker)

```bash
cp .env.example .env    # preencha
docker compose up -d --build
```

Os dados (banco SQLite) ficam no volume `dados`. Coloque um proxy com HTTPS na frente
(Caddy, Nginx, Azure App Service, Cloudflare Tunnel…). O login Microsoft exige HTTPS
fora do `localhost`.

Para mais de uma instância do servidor, use PostgreSQL em `DATABASE_URL`
(e adicione `psycopg[binary]` ao `requirements.txt`). A chave única e o optimistic lock
continuam garantindo a consistência entre instâncias.

## Estrutura

```
app/
  main.py          rotas da API e upload (inclui .zip)
  auth.py          login Microsoft (MSAL) + CSRF
  processing.py    fila justa, workers e gravação com controle de concorrência
  excel.py         geração da planilha
  db.py            modelos (SQLAlchemy)
  parsers/
    nfe_xml.py     leitor de XML da NF-e/NFC-e (protegido contra XXE)
    danfe_pdf.py   leitor de DANFE em PDF
  static/          interface (HTML/CSS/JS puro)
tests/             testes + gerador de notas fictícias
```

## Quem vê o quê

- **Meus envios**: cada pessoa vê só os próprios envios.
- **Planilha por período**: inclui todas as notas da empresa, enviadas por qualquer pessoa.

# 📄 Extrator de Notas Fiscais

Web app para extrair dados de **notas fiscais de materiais (NF-e)** para uma **planilha Excel**.

- Lê as notas (**XML** e **PDF/DANFE**) de uma **pasta do OneDrive** (`Rede Lotus/Notas`) e mantém
  **uma única planilha** no OneDrive sempre atualizada (`Rede Lotus/Planilha de Notas.xlsx`)
- Também aceita arrastar arquivos, **.zip** ou **pastas inteiras** do computador
- Login com **conta Google** ou **conta Microsoft** (pessoal/Família), só para e-mails liberados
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

## OneDrive: como funciona

1. O **administrador** (e-mail em `ADMIN_EMAILS`) clica em **Conectar OneDrive** e entra com a conta
   Microsoft que tem acesso à pasta `Rede Lotus`. Pode ser a dona da pasta ou alguém com quem ela foi
   compartilhada. Nesse caso, a pessoa precisa abrir a pasta no OneDrive e clicar em
   **"Adicionar a Meus arquivos"**.
2. Qualquer usuário clica em **Ler notas novas**. O sistema lê a pasta `Notas` e as subpastas, e
   processa **só os arquivos novos ou alterados**.
3. Ao terminar, a **Planilha de Notas.xlsx** é regerada com **todas** as notas e substituída no
   OneDrive. Leituras grandes geram uma única atualização, e não uma por arquivo.

| Situação | Comportamento |
|---|---|
| Duas pessoas clicam em "Ler notas novas" ao mesmo tempo | Só uma leitura roda; a outra é avisada de quem já iniciou |
| Planilha aberta/bloqueada no OneDrive | Tenta de novo a cada minuto; a tela mostra o aviso |
| Falha ao baixar um arquivo | Ele volta a ser lido na próxima leitura |
| Notas arrastadas na tela | São lidas e também guardadas em `Notas/Enviadas pelo app/AAAA-MM/`, sem serem reprocessadas depois |
| Microsoft pede para esperar (limite de uso) | Espera o tempo indicado e tenta de novo, automaticamente |
| Leitura automática | `SYNC_AUTO_MINUTOS=60` lê a pasta a cada hora, mesmo sem ninguém no sistema |

> **Não edite a Planilha de Notas.xlsx**: ela é substituída inteira a cada atualização. Para análises,
> use outra planilha que busque os dados dela (Excel → Dados → Obter Dados).
> O acesso ao OneDrive fica guardado **criptografado** no banco, com chave derivada do `SECRET_KEY`.

## Rodar localmente (teste rápido, sem Google/Microsoft)

```bash
python3 -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env          # edite e coloque DEV_LOGIN=true
uvicorn app.main:app --reload
```

Abra http://localhost:8000. Para ter arquivos de exemplo: `python -m tests.gerar_amostras` (são criados em `tests/amostras/`).

Testes automatizados: `pytest`

## Quem pode entrar

Como as contas são pessoais (Gmail, Outlook, Família), o acesso é liberado **por e-mail**:

```
ADMIN_EMAILS=dono@outlook.com
ALLOWED_EMAILS=fulana@gmail.com, ciclano@hotmail.com
```

Sem nenhum e-mail configurado, **ninguém entra**. Remover um e-mail da lista derruba a sessão dele
na hora. Depois de editar o `.env`, reinicie: `/opt/extrator/deploy/atualizar.sh`.

## Configurar o login Microsoft (e o acesso ao OneDrive)

1. Entre em **https://portal.azure.com** com a sua conta Microsoft pessoal → **Microsoft Entra ID** →
   **Registros de aplicativo** → **Novo registro**. Se pedir para criar um diretório, siga o assistente; é gratuito.
2. Nome: `Extrator de Notas`. Tipos de conta: **"Somente contas pessoais da Microsoft"**.
3. URI de redirecionamento: plataforma **Web**, valor `https://SEU-ENDERECO/auth/callback`
   (para testar local: `http://localhost:8000/auth/callback`).
4. Copie o **ID do aplicativo (cliente)** → `AZURE_CLIENT_ID`. Use `AZURE_TENANT_ID=consumers`.
5. **Certificados e segredos** → **Novo segredo do cliente**, validade de 24 meses → copie o **Valor** → `AZURE_CLIENT_SECRET`.
   Anote na agenda: quando o segredo vencer, crie outro e troque no `.env`.
6. **Permissões de API** → **Adicionar** → Microsoft Graph → **Permissões delegadas** → marque
   `Files.ReadWrite` e `offline_access`.

## Configurar o login Google

1. Entre em **https://console.cloud.google.com** → crie um projeto (ex.: `extrator-notas`).
2. **APIs e serviços** → **Tela de permissão OAuth**: tipo **Externo**, preencha o nome do app e o seu e-mail.
   Escopos: apenas `openid`, `email` e `profile`, que não exigem verificação do Google.
   Depois, clique em **Publicar app**. Enquanto estiver em "Teste", só os e-mails cadastrados como
   testadores conseguem entrar.
3. **Credenciais** → **Criar credenciais** → **ID do cliente OAuth** → tipo **Aplicativo da Web**.
   URI de redirecionamento autorizado: `https://SEU-ENDERECO/auth/google/callback`.
4. Copie o **ID do cliente** → `GOOGLE_CLIENT_ID` e a **Chave secreta** → `GOOGLE_CLIENT_SECRET`.

O Google serve **só para o login**. O acesso ao OneDrive é sempre pela conta Microsoft que o administrador conectou.

## Colocar no ar

Passo a passo para **Oracle Cloud (grátis)** ou **Google Cloud** em [DEPLOY.md](DEPLOY.md):
VM + Docker + HTTPS automático (Caddy), com scripts de instalação, atualização e backup.

Para mais de uma instância do servidor, use PostgreSQL em `DATABASE_URL`
(e adicione `psycopg[binary]` ao `requirements.txt`). A chave única e o optimistic lock
continuam garantindo a consistência entre instâncias.

## Estrutura

```
app/
  main.py          rotas da API e upload (inclui .zip)
  auth.py          login Google (OIDC) e Microsoft (MSAL), lista de e-mails, CSRF
  onedrive.py      acesso ao OneDrive (Microsoft Graph), token criptografado
  sincronizacao.py leitura da pasta do OneDrive (só arquivos novos/alterados)
  planilha.py      planilha única no OneDrive, atualizada em segundo plano
  processing.py    fila justa, workers e gravação com controle de concorrência
  excel.py         geração da planilha
  db.py            modelos (SQLAlchemy)
  parsers/
    nfe_xml.py     leitor de XML da NF-e/NFC-e (protegido contra XXE)
    danfe_pdf.py   leitor de DANFE em PDF
  static/          interface (HTML/CSS/JS puro)
tests/             testes + gerador de notas fictícias + OneDrive simulado
```

## Quem vê o quê

- **Meus envios**: cada pessoa vê só os próprios envios.
- **Planilha por período**: inclui todas as notas da empresa, enviadas por qualquer pessoa.

# Colocar o sistema no ar

O sistema roda em **uma máquina virtual (VM) Linux com Docker**. O [Caddy](https://caddyserver.com)
cuida do **HTTPS automático**, que é obrigatório para o login Microsoft.

| | Oracle Cloud (recomendado) | Google Cloud |
|---|---|---|
| Máquina | VM ARM Ampere A1: 2 CPUs / 12 GB RAM (o limite grátis vai até 4 CPUs / 24 GB) | e2-micro: 2 vCPUs compartilhadas / 1 GB RAM |
| Custo | **Grátis para sempre** (Always Free) | Grátis só nas regiões us-west1, us-central1 e us-east1; fora delas é pago |
| Desempenho | Folgado, mesmo com milhares de notas | Apertado; use `MAX_WORKERS=2` |

> **Por que não Cloud Run / serverless?** O app processa a fila em segundo plano e guarda o banco
> em disco. O Cloud Run desliga a instância quando ninguém está usando e apaga o disco. Para usar
> lá, seria preciso Cloud SQL (PostgreSQL) e instância sempre ligada, uns US$ 15–30/mês.

---

## Opção A — Oracle Cloud (Always Free)

### 1. Criar a VM
1. Console da Oracle → **Compute → Instances → Create instance**.
2. **Image**: *Canonical Ubuntu 24.04*. **Shape**: *Ampere → VM.Standard.A1.Flex*, com 2 OCPUs e 12 GB.
   (Se aparecer "Out of capacity", tente outro *Availability Domain* ou tente de novo mais tarde.
   Isso é comum na camada grátis.)
3. Em **Add SSH keys**, baixe a chave privada (ou cole a sua chave pública).
4. Clique em **Create** e anote o **Public IP address**.

### 2. Abrir as portas 80 e 443 na rede da Oracle
Na página da instância, clique na **Subnet** → **Security Lists** → *Default Security List* → **Add Ingress Rules**:
- Source CIDR `0.0.0.0/0`, IP Protocol **TCP**, Destination port **80**
- Repita para a porta **443**

(O firewall interno do Ubuntu é liberado pelo script de instalação.)

### 3. Instalar
```bash
ssh -i chave-privada.key ubuntu@IP_DA_VM
curl -fsSLO https://raw.githubusercontent.com/eder-castro/extrator-danfe/main/deploy/instalar.sh
bash instalar.sh https://github.com/eder-castro/extrator-danfe.git
```
O script instala o Docker, libera o firewall, baixa o código e cria o `.env`. No fim, ele mostra
o **endereço do sistema**, algo como `https://notas.129-146-10-20.sslip.io`.
O [sslip.io](https://sslip.io) é um domínio gratuito que aponta para o IP da VM. Se você tiver um
domínio próprio, aponte um registro DNS tipo A para o IP e passe o domínio como 2º argumento:
`bash instalar.sh <url> notas.suaempresa.com.br`.

> **Repositório privado?** No `git clone`, o GitHub vai pedir usuário e senha. Use como senha um
> *Personal access token* (GitHub → Settings → Developer settings → Fine-grained tokens), com
> permissão de leitura **só nesse repositório**. Como o `instalar.sh` está no repositório privado,
> baixe-o com: `curl -fsSLO -H "Authorization: token SEU_TOKEN" https://raw.githubusercontent.com/...`

### 4. Login (Microsoft e Google) e OneDrive
Siga as seções "Configurar o login Microsoft" e "Configurar o login Google" do [README](README.md),
usando as URIs de redirecionamento que o script mostrou. Depois:
```bash
nano /opt/extrator/.env      # ADMIN_EMAILS, ALLOWED_EMAILS, AZURE_* e GOOGLE_*
cd /opt/extrator && sudo docker compose -f docker-compose.prod.yml up -d --build
```
Na primeira vez, o Caddy leva cerca de 1 minuto para emitir o certificado HTTPS.

Por fim, entre no sistema com o e-mail de administrador e clique em **Conectar OneDrive**.

---

## Opção B — Google Cloud (e2-micro)

1. Console → **Compute Engine → VM instances → Create instance**.
   - Região **us-central1**, us-west1 ou us-east1 (as únicas grátis), máquina **e2-micro**.
   - Disco de inicialização: **Ubuntu 24.04 LTS**, 30 GB *standard persistent disk*.
   - Em Firewall, marque **Allow HTTP traffic** e **Allow HTTPS traffic**.
2. Em **VPC network → IP addresses**, troque o IP externo da VM para **Static**. Assim ele não muda
   quando a VM reiniciar.
3. Clique em **SSH** na lista de VMs e rode o mesmo comando do passo 3 da Oracle.
4. Com só 1 GB de RAM, crie uma memória de troca (swap) e reduza os workers:
   ```bash
   sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
   echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
   sed -i 's/^MAX_WORKERS=.*/MAX_WORKERS=2/' /opt/extrator/.env
   ```
5. Continue no passo 4 da Oracle (login e OneDrive).

---

## Dia a dia

| Tarefa | Comando (na VM) |
|---|---|
| Atualizar para a versão nova do código | `/opt/extrator/deploy/atualizar.sh` |
| Ver os logs | `cd /opt/extrator && sudo docker compose -f docker-compose.prod.yml logs -f extrator` |
| Backup agora | `/opt/extrator/deploy/backup.sh` |
| Backup automático diário às 3h | `(crontab -l 2>/dev/null; echo "0 3 * * * /opt/extrator/deploy/backup.sh") \| crontab -` |

Os backups ficam em `/opt/extrator-backups`, ou seja, na própria VM. Para ter uma cópia fora dela,
copie de vez em quando para o seu computador:
`scp -i chave.key ubuntu@IP:/opt/extrator-backups/*.db .`

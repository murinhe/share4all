# Share4All

Ferramenta de compartilhamento no Telegram combinando **MTProto (sua conta pessoal)** + **Bot de painel interativo no grupo** + **perfis persistidos em SQLite**.

### Como funciona

- **Bot no grupo de controle (`TELEGRAM_BOT_TOKEN`):** fornece o painel com **botões interativos** (`/menu`) para escolher o perfil ativo, alternar opções por perfil, navegar pelos chats da sua conta e executar comandos diretamente no grupo — restrito exclusivamente ao dono da conta pessoal.
- **Conta pessoal via MTProto (`TELEGRAM_API_ID` / `TELEGRAM_API_HASH`):** monitora o grupo remetente e executa o **encaminhamento real** das mensagens/álbuns para todos os destinatários do perfil ativo, suportando:
  - **Perfis privados** (sem `@username`, por ID ou contato)
  - **Perfis públicos** (`@username` ou ID)
  - **Grupos básicos** (privados ou públicos)
  - **Supergrupos e canais** (privados ou públicos, por ID, link `t.me/c/...` ou convite `t.me/+...`)
  - **Mensagens Salvas** (`me`)
- **Banco SQLite leve (`data/share4all.db`):** guarda o grupo remetente, todos os perfis, os destinatários de cada perfil e as opções individuais de cada perfil (`ignore_links`, `ignore_bots`, `drop_author`, `only_own_messages`, `confirm_before_forward`, `delay`, `max_flood_wait_seconds`). O `.env` guarda apenas credenciais e sessão do Telethon.
- **Reação em mensagem de bot no grupo de controle:** ao reagir (ex.: 👍) a uma mensagem ou álbum enviado por outro bot no grupo de controle (por exemplo, um bot de download com `ignore_links` e `ignore_bots` ativados), o Share4All reencaminha essa mensagem no próprio grupo **sem a tag de encaminhamento e sem a legenda da mídia** (`drop_author=True`, `drop_media_captions=True`) e a submete ao fluxo normal do perfil ativo (podendo enviar direto, pedir confirmação ou ignorar conforme as opções do perfil).

---

## Pré-requisitos

- Python **3.11+** e [`uv`](https://docs.astral.sh/uv/)
- Credenciais MTProto (`api_id` e `api_hash`) obtidas em [https://my.telegram.org/apps](https://my.telegram.org/apps)
- Um bot criado no [@BotFather](https://t.me/BotFather) (`/newbot`) para obter `TELEGRAM_BOT_TOKEN` — **adicione este bot ao seu grupo de envio de links**

---

## Configuração Rápida

### 1. Instale as dependências

```bash
uv sync
```

### 2. Crie e configure o `.env`

```bash
cp .env.example .env
```

Preencha no `.env`:
- `TELEGRAM_API_ID` e `TELEGRAM_API_HASH` (sua conta pessoal)
- `TELEGRAM_BOT_TOKEN` (token do bot criado no `@BotFather`)
- *(Opcional)* `TELEGRAM_PHONE`, `TELEGRAM_SESSION_STRING` e demais parâmetros de sessão do Telethon

### 3. Inicie o Share4All

```bash
uv run share4all run
```

Na primeira execução, o Telethon solicitará o código de login (e 2FA, se habilitada) da sua conta pessoal.

### 4. Configure tudo direto dentro do grupo do Telegram

1. Adicione o seu bot ao grupo onde você cola os links.
2. Envie **`/setgroup`** dentro desse grupo para defini-lo como grupo de controle/remetente no SQLite.
3. Crie perfis com **`/newprofile Amigos`**, **`/newprofile Tech`**, etc.
4. Envie **`/menu`** — o bot exibe o painel com botões para:
   - **Trocar o perfil ativo** com 1 clique (todo link colado no grupo vai automaticamente para o perfil selecionado)
   - **Chats da conta**: navegar nos seus perfis privados, grupos e supergrupos e adicionar/remover com 1 clique (sem precisar copiar IDs)
   - **Destinos (N)**: visualizar e remover destinatários do perfil ativo
   - **Opções**: ligar/desligar `ignore_links` (ignora totalmente mensagens que contenham links em qualquer posição), `ignore_bots` (ignora mensagens enviadas por outros bots no grupo), `drop_author`, `only_own`, `confirm` (exibe botões **✓ Enviar / ✕ Cancelar** para permitir editar a mensagem antes do envio) e ajustar `delay` **por perfil**
   - **Validar**: testar a resolução MTProto do remetente e de todos os destinos do perfil ativo
   - **⏸ Pausar / ▶ Retomar**: pausar envios temporariamente

---

## Comandos dentro do Grupo

| Comando | Descrição |
| :--- | :--- |
| `/menu` ou `/profiles` | Abre o painel interativo com botões dos perfis |
| `/newprofile <nome>` | Cria um novo perfil no SQLite |
| `/delprofile <nome>` | Remove um perfil e seus destinos |
| `/use <nome>` ou `/use off` | Ativa um perfil ou pausa envios |
| `/add <id/@user/link ...>` | Adiciona destino(s) ao perfil ativo (ou `/add -p <perfil> ...`) |
| `/remove <id/@user ...>` | Remove destino(s) do perfil ativo (ou `/remove -p <perfil> ...`) |
| `/targets [perfil]` | Lista destinos com botões de remoção |
| `/chats [-p perfil] [busca]` | Lista chats da conta pessoal com botões para adicionar/remover |
| `/config [-p perfil] [chave valor]` | Abre botões de opções ou altera `ignore_links`, `ignore_bots`, `drop_author`, `only_own`, `confirm`, `delay`, `max_flood` |
| `/check [perfil]` | Valida remetente e destinos via MTProto |
| `/status` | Mostra estado atual e estatísticas de entregas da sessão |
| `/pause` / `/resume` | Pausa ou retoma encaminhamentos |
| `/setgroup` | Define o grupo atual como grupo remetente/controle |
| `/help` | Lista todos os comandos |

> **Nota sobre o modo de privacidade do bot:** como o bot só precisa receber `/comandos` e cliques em botões (enquanto sua conta pessoal lê os links normais), **não é necessário desativar o Group Privacy no @BotFather**.

---

## Comandos da CLI (Terminal)

```bash
uv run share4all run [--no-startup-panel] [--env .env]
uv run share4all login [--export-string] [--env .env]
uv run share4all set-source <ID_OU_LINK>
uv run share4all check [--profile NOME]
uv run share4all list-chats [--search TEXTO] [--limit N]

# Gerenciamento de perfis no SQLite via terminal:
uv run share4all profile list
uv run share4all profile create <NOME>
uv run share4all profile delete <NOME>
uv run share4all profile use <NOME|off>
uv run share4all profile add <NOME> <DEST1> [DEST2 ...]
uv run share4all profile remove <NOME> <DEST1> [DEST2 ...]
uv run share4all profile config <NOME> [--ignore-links true|false] [--ignore-bots true|false] [--drop-author true|false] [--only-own true|false] [--confirm true|false] [--delay 0.5] [--max-flood 60]
```

---

## Variáveis do `.env`

| Variável | Obrigatória | Padrão | Descrição |
| :--- | :---: | :---: | :--- |
| `TELEGRAM_API_ID` | Sim | — | `api_id` em `my.telegram.org` |
| `TELEGRAM_API_HASH` | Sim | — | `api_hash` em `my.telegram.org` |
| `TELEGRAM_BOT_TOKEN` | Sim (`run`) | — | Token do bot no `@BotFather` para o painel de botões no grupo |
| `TELEGRAM_PHONE` | Não | — | Telefone E.164 (`+55...`) para agilizar o primeiro login |
| `DATABASE_PATH` | Não | `data/share4all.db` | Caminho do banco SQLite de perfis e destinos |
| `TELEGRAM_SESSION_PATH` | Não | `sessions/share4all` | Caminho base da sessão SQLite da conta pessoal |
| `TELEGRAM_BOT_SESSION_PATH` | Não | `sessions/share4all_bot` | Caminho base da sessão SQLite do bot |
| `TELEGRAM_SESSION_STRING` | Não | — | `StringSession` da conta pessoal (tem prioridade sobre o arquivo `.session`) |
| `TELEGRAM_DEVICE_MODEL` | Não | `Share4All` | Nome do dispositivo nas Sessões Ativas do Telegram |
| `TELEGRAM_SYSTEM_VERSION` | Não | `MTProto` | Versão do sistema nas Sessões Ativas |
| `TELEGRAM_APP_VERSION` | Não | `0.2.0` | Versão do app nas Sessões Ativas |
| `TELEGRAM_LANG_CODE` | Não | `pt` | Idioma do cliente Telethon |
| `TELEGRAM_SYSTEM_LANG_CODE` | Não | `pt-BR` | Idioma do sistema no cliente Telethon |
| `TELEGRAM_TIMEOUT` | Não | `10` | Timeout de conexão MTProto (1–300s) |
| `TELEGRAM_REQUEST_RETRIES` | Não | `5` | Tentativas automáticas por RPC (0–50) |
| `TELEGRAM_CONNECTION_RETRIES` | Não | `5` | Tentativas de conexão/reconexão (0–50) |
| `TELEGRAM_RETRY_DELAY` | Não | `1` | Espera entre reconexões (0–60s) |
| `TELEGRAM_AUTO_RECONNECT` | Não | `true` | Reconexão automática |
| `TELEGRAM_SEQUENTIAL_UPDATES` | Não | `false` | Updates estritamente sequenciais no Telethon |
| `TELEGRAM_FLOOD_SLEEP_THRESHOLD` | Não | `60` | Limite (0–3600s) de espera automática interna do Telethon |
| `TELEGRAM_USE_IPV6` | Não | `false` | Usar IPv6 na conexão MTProto |
| `TELEGRAM_CATCH_UP` | Não | `false` | Recuperar updates perdidos ao reconectar |
| `TELEGRAM_ENTITY_CACHE_LIMIT` | Não | `5000` | Limite em memória do cache de entidades (100–500000) |
| `LOG_LEVEL` | Não | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` ou `CRITICAL` |

---

## Segurança

- **Acesso restrito no grupo:** o bot valida `sender_id == dono_da_conta` em todos os comandos e cliques de botão; outros membros do grupo não podem alterar perfis nem listar seus chats privados.
- **Anti-loop:** mensagens enviadas pelo bot e comandos iniciados com `/` nunca são encaminhados; o grupo remetente nunca pode ser adicionado como destino de nenhum perfil.
- **Segredos e dados locais:** `.env`, `sessions/*.session` e `data/*.db` são ignorados no `.gitignore` e criados com permissões `0700` / `0600`.

---

## Desenvolvimento e Testes

```bash
uv run pytest
uv run ruff check .
uv run mypy src tests
```

# Share4All

Ferramenta prática e simples de compartilhamento no Telegram via **MTProto** usando diretamente a sua própria conta pessoal do Telegram (sem bot próprio).

Sempre que um link (ou mensagem, conforme configuração) for enviado no grupo remetente definido em `SOURCE_CHAT` no `.env`, o **Share4All** encaminha automaticamente a mensagem (incluindo álbuns/mídias) para todos os destinatários configurados em `TARGET_CHATS` — suportando:

- **Perfis privados** (usuários sem `@username`, via ID numérico ou telefone nos contatos)
- **Perfis públicos** (`@username` ou ID)
- **Grupos básicos** (privados ou públicos)
- **Supergrupos e canais** (privados ou públicos, por ID `-100...`, `@username`, link de convite `t.me/+...` ou link privado `t.me/c/...`)
- **Mensagens Salvas** (`me`)

Por padrão, o encaminhamento utiliza `DROP_AUTHOR=true` (oculta o remetente original, enviando sem o cabeçalho *"Encaminhada de..."*) e `ONLY_LINKS=true` (encaminha apenas mensagens com links/URLs, incluindo hiperlinks ocultos, previews de links e botões URL). Tudo configurável via `.env`.

---

## Pré-requisitos

- Python **3.11+** e [`uv`](https://docs.astral.sh/uv/)
- Credenciais MTProto (`api_id` e `api_hash`) da sua conta Telegram:
  1. Acesse [https://my.telegram.org/apps](https://my.telegram.org/apps)
  2. Faça login com seu número do Telegram
  3. Crie um app em **API development tools** e copie o **App api_id** e o **App api_hash**

---

## Instalação e Configuração Rápida

### 1. Instale as dependências

```bash
uv sync
```

### 2. Crie e configure o `.env`

```bash
cp .env.example .env
```

Preencha `TELEGRAM_API_ID` e `TELEGRAM_API_HASH` (e opcionalmente `TELEGRAM_PHONE`) no `.env`, além das opções de sessão do Telethon se quiser personalizá-las.

### 3. Faça login na sua conta e descubra os IDs dos destinatários

```bash
uv run share4all list-chats
```

Na primeira execução, o Telegram solicitará seu número (caso não esteja no `.env`), o código de verificação enviado ao seu app Telegram e, se habilitada, sua senha de verificação em duas etapas (2FA).

Se preferir usar `StringSession` diretamente no `.env` (`TELEGRAM_SESSION_STRING`) em vez de arquivo `.session` em disco:

```bash
uv run share4all login --export-string
```

O comando `list-chats` listará todos os seus **perfis privados, grupos, supergrupos e canais** com o ID pronto para copiar no `.env`:

```text
TIPO                 PRIVACIDADE  ID                 USERNAME        NOME
Perfil               Privado      123456789          -               João Silva
Grupo                Privado      -987654321         -               Família
Supergrupo           Privado      -1001111111111     -               Links Origem
Supergrupo           Público      -1002222222222     @meu_grupo      Comunidade Tech
```

Você também pode filtrar a busca:

```bash
uv run share4all list-chats --search "Família"
```

### 4. Configure os destinatários no `.env`

```dotenv
SOURCE_CHAT=-1001111111111
TARGET_CHATS=123456789,-987654321,-1002222222222,@amigo
```

Formatos aceitos em `TARGET_CHATS` (um ou vários separados por vírgula):

| Tipo | Exemplo |
| :--- | :--- |
| Perfil privado (ID) | `123456789` |
| Perfil privado (contato por telefone) | `+5511999999999` |
| Grupo básico (privado/público) | `-987654321` |
| Supergrupo / Canal (privado/público) | `-1001234567890` |
| Link de mensagem de supergrupo privado | `https://t.me/c/1234567890/42` |
| Link de convite (já sendo membro) | `https://t.me/+AbCdEfGhIjKlMnOp` |
| Username público | `@usuario_ou_grupo` ou `https://t.me/usuario_ou_grupo` |
| Suas Mensagens Salvas | `me` |

> **Nota sobre perfis/grupos privados:** como o MTProto exige o `access_hash` das entidades privadas, o Share4All aquece automaticamente o cache local de diálogos e contatos da sua conta ao iniciar. Para perfis privados sem `@username`, basta que já exista uma conversa aberta ou que o número esteja nos seus contatos do Telegram; para grupos/supergrupos privados, sua conta precisa já ser membro.

### 5. Valide a configuração (opcional)

```bash
uv run share4all check
```

Verifica a sessão do Telethon, confirma a resolução do remetente e de todos os destinatários no Telegram e garante que não há loop entre remetente e destinatários.

### 6. Inicie o compartilhamento

```bash
uv run share4all run
```

(Ou simplesmente `uv run share4all`.) Pressione `Ctrl+C` para encerrar com segurança.

---

## Variáveis do `.env`

### Credenciais e Sessão Telethon

| Variável | Obrigatória | Padrão | Descrição |
| :--- | :---: | :---: | :--- |
| `TELEGRAM_API_ID` | Sim | — | `api_id` obtido em `my.telegram.org` |
| `TELEGRAM_API_HASH` | Sim | — | `api_hash` obtido em `my.telegram.org` |
| `TELEGRAM_PHONE` | Não | — | Telefone E.164 (`+55...`) para agilizar o primeiro login |
| `TELEGRAM_SESSION_PATH` | Não | `sessions/share4all` | Caminho base do arquivo SQLite `.session` |
| `TELEGRAM_SESSION_STRING` | Não | — | `StringSession` do Telethon (se preenchida, tem prioridade sobre o arquivo `.session`) |
| `TELEGRAM_DEVICE_MODEL` | Não | `Share4All` | Nome do dispositivo exibido nas Sessões Ativas do Telegram |
| `TELEGRAM_SYSTEM_VERSION` | Não | `MTProto` | Versão do sistema exibida nas Sessões Ativas |
| `TELEGRAM_APP_VERSION` | Não | `0.1.0` | Versão do app exibida nas Sessões Ativas |
| `TELEGRAM_LANG_CODE` | Não | `pt` | Idioma do cliente Telethon |
| `TELEGRAM_SYSTEM_LANG_CODE` | Não | `pt-BR` | Idioma do sistema no cliente Telethon |
| `TELEGRAM_TIMEOUT` | Não | `10` | Timeout de conexão MTProto (1–300s) |
| `TELEGRAM_REQUEST_RETRIES` | Não | `5` | Tentativas automáticas por requisição RPC (0–50) |
| `TELEGRAM_CONNECTION_RETRIES` | Não | `5` | Tentativas de conexão/reconexão MTProto (0–50) |
| `TELEGRAM_RETRY_DELAY` | Não | `1` | Espera entre tentativas de reconexão (0–60s) |
| `TELEGRAM_AUTO_RECONNECT` | Não | `true` | Reconecta automaticamente se a conexão cair |
| `TELEGRAM_SEQUENTIAL_UPDATES` | Não | `false` | Processamento estritamente sequencial de updates no Telethon |
| `TELEGRAM_FLOOD_SLEEP_THRESHOLD` | Não | `60` | Limite (0–3600s) de espera automática de FloodWait interno do Telethon |
| `TELEGRAM_USE_IPV6` | Não | `false` | Usar IPv6 na conexão MTProto |
| `TELEGRAM_CATCH_UP` | Não | `false` | Recuperar updates perdidos enquanto offline ao reconectar |
| `TELEGRAM_ENTITY_CACHE_LIMIT` | Não | `5000` | Limite em memória do cache de entidades do Telethon (100–500000) |

### Roteamento e Compartilhamento

| Variável | Obrigatória | Padrão | Descrição |
| :--- | :---: | :---: | :--- |
| `SOURCE_CHAT` | Sim* | — | ID único do grupo remetente (rejeita múltiplos valores) |
| `TARGET_CHATS` | Sim* | — | Destinatário(s) separados por vírgula (`TARGET_CHAT` também é aceito) |
| `ONLY_LINKS` | Não | `true` | `true`: encaminha apenas mensagens com links; `false`: encaminha todas |
| `DROP_AUTHOR` | Não | `true` | `true`: oculta remetente original; `false`: mantém *"Encaminhada de..."* |
| `ONLY_OWN_MESSAGES` | Não | `false` | `true`: encaminha só mensagens enviadas pela sua conta; `false`: de qualquer membro no remetente |
| `FORWARD_DELAY_SECONDS` | Não | `0.5` | Intervalo (0–300s) entre destinatários para evitar limites de spam (`FloodWait`) |
| `MAX_FLOOD_WAIT_SECONDS` | Não | `60` | Espera máxima automática (0–3600s) em caso de `FloodWaitError` |
| `LOG_LEVEL` | Não | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` ou `CRITICAL` |

*\*Obrigatórias para `run` e `check`; dispensadas em `login` e `list-chats`.*

---

## Comandos da CLI

```bash
uv run share4all run [--env .env]                         # Inicia o monitoramento e encaminhamento
uv run share4all check [--env .env]                       # Valida .env e testa resolução de todos os chats
uv run share4all list-chats [--search TEXTO] [--limit N]  # Lista perfis, grupos e supergrupos com IDs
uv run share4all login [--export-string] [--env .env]     # Faz o login interativo (e opcionalmente exporta StringSession)
```

---

## Segurança e Boas Práticas

- **Nunca versione `.env` nem `sessions/*.session`** (já protegidos no `.gitignore`). Tanto o arquivo `.session` quanto `TELEGRAM_SESSION_STRING` equivalem ao acesso total da sua conta Telegram; o Share4All cria a pasta de sessão com permissão `0700` e o arquivo com `0600`.
- **Prevenção de loops:** o Share4All bloqueia na inicialização se o grupo remetente aparecer na lista de destinatários.
- **Conteúdo protegido (`noforwards`):** chats com proteção contra encaminhamento bloqueiam `forward_messages` no servidor do Telegram; o Share4All registra o aviso sem derrubar o serviço nem impedir outros envios.

---

## Desenvolvimento e Testes

```bash
uv run pytest
uv run ruff check .
uv run mypy src tests
```

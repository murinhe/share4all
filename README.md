<div align="center">

<picture>
  <img src="docs/assets/banner.svg" alt="Share4All — Encaminhamento inteligente no Telegram via MTProto, Bot de Painel e SQLite" width="100%" />
</picture>

<br />

[![Python](https://img.shields.io/badge/Python-3.11%2B-0284C7?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Telethon](https://img.shields.io/badge/Telethon-MTProto-0EA5E9?style=for-the-badge&logo=telegram&logoColor=white)](https://docs.telethon.dev/)
[![SQLite](https://img.shields.io/badge/SQLite-Perfis%20Locais-6366F1?style=for-the-badge&logo=sqlite&logoColor=white)](https://www.sqlite.org/)
[![Tests](https://img.shields.io/badge/Pytest-153%20passed-10B981?style=for-the-badge&logo=pytest&logoColor=white)](#estrutura-e-desenvolvimento)
[![Mypy](https://img.shields.io/badge/mypy-strict-1E293B?style=for-the-badge&logo=python&logoColor=38BDF8)](#estrutura-e-desenvolvimento)

<br />

[Por que existe](#por-que-existe) ·
[Como funciona](#como-funciona) ·
[Interface](#interface-no-telegram) ·
[Começar em 4 passos](#começar-em-4-passos) ·
[Comandos](#painel-opções-e-comandos) ·
[Configuração](#variáveis-de-ambiente-env) ·
[Transparência](#segurança-e-transparência)

</div>

<p align="center">
  <img src="docs/assets/divider.svg" alt="" width="100%" />
</p>

## Por que existe

Se você envia vídeos, fotos, álbuns ou links para vários grupos e contatos diferentes no Telegram, ficar encaminhando um por um cansa rápido — e bots comuns da Bot API **não conseguem** encaminhar para conversas privadas nem para grupos onde o bot não foi adicionado.

O **Share4All** resolve isso de forma direta, sem servidor web, sem banco externo e sem mágica escondida:

- 🔵 **Sua conta pessoal (MTProto / Telethon)** monitora um **grupo de controle** e faz o encaminhamento real para qualquer destino que sua conta alcança — inclusive **perfis privados sem `@username`**, grupos fechados, supergrupos, canais e **Mensagens Salvas** (`me`).
- 🟣 **Seu bot de painel (`@BotFather`)** mora dentro desse mesmo grupo e cuida só da interface: trocar perfis com 1 toque, navegar nos seus chats, alternar filtros e confirmar envios.
- 🟢 **Um arquivo SQLite local (`data/share4all.db`)** guarda perfis, destinos e opções — seu `.env` fica enxuto só com credenciais e sessão.

---

## Como funciona

<p align="center">
  <img src="docs/assets/workflow.svg" alt="Arquitetura do Share4All: Grupo de Controle conectado ao Bot de Painel, Conta MTProto, SQLite e Destinos" width="100%" />
</p>

<table>
  <tr>
    <td width="50%" valign="top">
      <strong>🔵 Perfis independentes com 1 toque</strong><br />
      Crie perfis como <code>Amigos</code>, <code>Tech</code> ou <code>Trabalho</code> e alterne no <code>/menu</code>. Cada perfil tem seus próprios destinos, filtros e intervalo de envio.
    </td>
    <td width="50%" valign="top">
      <strong>🟡 Fluxo com bots de download + reação</strong><br />
      Ligue <code>Ignorar links</code> + <code>Ignorar bots</code> e cole links para seu bot de download baixar. Reaja 👍 na mídia que quiser: o Share4All clona a mídia (ou álbum) <strong>sem autor e sem legenda</strong> e passa pelo fluxo normal.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <strong>🟣 Confirmação com tempo para editar</strong><br />
      Com <code>Confirmar</code> ativo, cada post aguarda <code>✓ Enviar</code> ou <code>✕ Cancelar</code>. Você pode editar legenda/texto antes de confirmar — e o filtro de links revalida após a edição.
    </td>
    <td width="50%" valign="top">
      <strong>🟢 Pensado para rodar de verdade</strong><br />
      Intervalo global entre envios (<code>delay</code>), retry automático para <code>FloodWait</code> e <code>SlowModeWait</code>, acompanhamento automático de migração grupo básico → supergrupo e deduplicação de eventos.
    </td>
  </tr>
</table>

<p align="center">
  <img src="docs/assets/divider.svg" alt="" width="100%" />
</p>

## Interface no Telegram

Sem paredão de texto e sem precisar decorar comandos: o painel `/menu`, a grade compacta de `/config` e o cartão de confirmação foram pensados para leitura rápida no celular e no desktop.

<p align="center">
  <img src="docs/assets/panel-preview.svg" alt="Prévia real da interface do bot Share4All no Telegram: Painel /menu, Opções /config e Confirmação" width="100%" />
</p>

> [!TIP]
> **Seletor visual de chats:** toque em **Chats da conta** (ou envie `/chats <busca>`) para ver seus perfis privados, grupos, supergrupos e canais com indicadores `🟢` / `⚪` e adicionar ou remover com 1 toque — sem copiar IDs manualmente.

<p align="center">
  <img src="docs/assets/divider.svg" alt="" width="100%" />
</p>

## Começar em 4 passos

### Pré-requisitos
- **Python 3.11+** e [`uv`](https://docs.astral.sh/uv/)
- `api_id` e `api_hash` da sua conta em [my.telegram.org/apps](https://my.telegram.org/apps)
- Um bot criado no [@BotFather](https://t.me/BotFather) (`/newbot`) para obter `TELEGRAM_BOT_TOKEN`

### 1. Instale as dependências

```bash
uv sync
```

### 2. Crie o `.env`

```bash
cp .env.example .env
```

Preencha apenas o essencial:

```env
TELEGRAM_API_ID=12345678
TELEGRAM_API_HASH=0123456789abcdef0123456789abcdef
TELEGRAM_BOT_TOKEN=123456789:AAExampleBotTokenFromBotFatherHere
```

### 3. Inicie o Share4All

```bash
uv run share4all run
```

Na primeira execução, o Telethon solicitará o código de login (e senha 2FA, se habilitada) da sua conta pessoal para gravar a sessão local.

### 4. Configure direto no grupo

1. Crie um grupo privado no Telegram e adicione o seu bot nele.
2. Envie **`/setgroup`** lá dentro para registrá-lo como grupo de controle.
3. Crie um perfil com **`/newprofile Amigos`**.
4. Envie **`/menu`** — escolha destinos em **Chats da conta**, ligue suas **Opções** e comece a compartilhar.

> [!NOTE]
> **Group Privacy no @BotFather:** você **não** precisa desativar o modo de privacidade do bot. Ele só recebe `/comandos` e cliques nos botões; quem lê mensagens normais e reações do grupo é a sua conta MTProto.

<p align="center">
  <img src="docs/assets/divider.svg" alt="" width="100%" />
</p>

## Painel, Opções e Comandos

### Opções por perfil (`/config` ou botão **Opções**)

| Opção | Chave `/config` | Padrão | Comportamento |
| :--- | :--- | :---: | :--- |
| **Ignorar links** | `ignore_links` | `⚪ Off` | Ignora qualquer mensagem ou álbum com link (início, meio ou fim). |
| **Ignorar bots** | `ignore_bots` | `⚪ Off` | Ignora mensagens enviadas por outros bots no grupo de controle. |
| **Ocultar autor** | `drop_author` | `🟢 On` | Encaminha sem a tag *"Encaminhada de..."*. |
| **Só minhas** | `only_own` | `⚪ Off` | Encaminha apenas mensagens enviadas pela sua própria conta. |
| **Confirmar** | `confirm` | `⚪ Off` | Exibe `✓ Enviar / ✕ Cancelar` antes de enviar, permitindo editar antes. |
| **Delay** | `delay` | `0.5s` | Pausa mínima global (`0`–`300`s) entre cada entrega, inclusive entre posts seguidos. |
| **FloodWait máx.** | `max_flood` | `60s` | Espera máxima para retry automático em `FloodWaitError` / `SlowModeWaitError`. |

### Comandos no grupo

| Comando | Ação |
| :--- | :--- |
| `/menu` · `/profiles` | Abre o painel principal com seletor de perfis e ações |
| `/newprofile <nome>` | Cria um perfil no SQLite |
| `/delprofile <nome>` | Remove um perfil e seus destinos |
| `/use <nome>` · `/use off` | Ativa um perfil ou pausa encaminhamentos |
| `/chats [-p perfil] [busca]` | Lista chats da sua conta para adicionar/remover com 1 toque |
| `/add [-p perfil] <id/@user/link ...>` | Adiciona destino(s) ao perfil |
| `/remove [-p perfil] <id/@user ...>` | Remove destino(s) do perfil |
| `/targets [perfil]` | Lista destinos paginados com botão de remoção |
| `/config [-p perfil] [chave valor]` | Abre toggles inline ou altera uma opção diretamente |
| `/check [perfil]` | Valida origem e todos os destinos ao vivo via MTProto |
| `/status` | Mostra estado atual, perfil ativo e contadores da sessão |
| `/pause` · `/resume` | Pausa ou retoma encaminhamentos |
| `/setgroup` | Define o grupo atual como grupo de controle |
| `/help` | Lista resumida de comandos |

### CLI no terminal

```bash
# Runtime e sessão
uv run share4all run [--no-startup-panel] [--env .env]
uv run share4all login [--export-string] [--env .env]
uv run share4all set-source <ID_OU_LINK>
uv run share4all check [--profile NOME]
uv run share4all list-chats [--search TEXTO] [--limit N]

# Perfis e destinos via terminal
uv run share4all profile list
uv run share4all profile create <NOME>
uv run share4all profile delete <NOME>
uv run share4all profile use <NOME|off>
uv run share4all profile add <NOME> <DEST1> [DEST2 ...]
uv run share4all profile remove <NOME> <DEST1> [DEST2 ...]
uv run share4all profile config <NOME> \
  [--ignore-links true|false] [--ignore-bots true|false] \
  [--drop-author true|false] [--only-own true|false] \
  [--confirm true|false] [--delay 0.5] [--max-flood 60]
```

<p align="center">
  <img src="docs/assets/divider.svg" alt="" width="100%" />
</p>

## Variáveis de ambiente (`.env`)

| Variável | Obrigatória | Padrão | Descrição |
| :--- | :---: | :---: | :--- |
| `TELEGRAM_API_ID` | Sim | — | `api_id` obtido em `my.telegram.org` |
| `TELEGRAM_API_HASH` | Sim | — | `api_hash` obtido em `my.telegram.org` |
| `TELEGRAM_BOT_TOKEN` | Sim (`run`) | — | Token do bot criado no `@BotFather` |
| `TELEGRAM_PHONE` | Não | — | Telefone E.164 (`+55...`) para agilizar o primeiro login |
| `DATABASE_PATH` | Não | `data/share4all.db` | Caminho do banco SQLite local |
| `TELEGRAM_SESSION_STRING` | Não | — | `StringSession` da conta pessoal (tem prioridade sobre o arquivo `.session`) |
| `LOG_LEVEL` | Não | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` ou `CRITICAL` |

<details>
<summary><strong>⚙️ Parâmetros avançados de sessão e conexão do Telethon (17 opções)</strong></summary>

<br />

| Variável | Padrão | Descrição |
| :--- | :---: | :--- |
| `TELEGRAM_SESSION_PATH` | `sessions/share4all` | Caminho base da sessão SQLite da conta pessoal |
| `TELEGRAM_BOT_SESSION_PATH` | `sessions/share4all_bot` | Caminho base da sessão SQLite do bot |
| `TELEGRAM_DEVICE_MODEL` | `Share4All` | Nome do dispositivo exibido em *Sessões Ativas* |
| `TELEGRAM_SYSTEM_VERSION` | `MTProto` | Versão do sistema exibida em *Sessões Ativas* |
| `TELEGRAM_APP_VERSION` | `0.2.0` | Versão do app exibida em *Sessões Ativas* |
| `TELEGRAM_LANG_CODE` | `pt` | Idioma do cliente Telethon |
| `TELEGRAM_SYSTEM_LANG_CODE` | `pt-BR` | Idioma do sistema no cliente Telethon |
| `TELEGRAM_TIMEOUT` | `10` | Timeout de conexão MTProto (`1`–`300`s) |
| `TELEGRAM_REQUEST_RETRIES` | `5` | Tentativas automáticas por RPC (`0`–`50`) |
| `TELEGRAM_CONNECTION_RETRIES` | `5` | Tentativas de conexão/reconexão (`0`–`50`) |
| `TELEGRAM_RETRY_DELAY` | `1` | Espera entre reconexões (`0`–`60`s) |
| `TELEGRAM_AUTO_RECONNECT` | `true` | Reconexão automática |
| `TELEGRAM_SEQUENTIAL_UPDATES` | `false` | Processamento estritamente sequencial de updates |
| `TELEGRAM_FLOOD_SLEEP_THRESHOLD` | `60` | Limite (`0`–`3600`s) de espera automática interna do Telethon |
| `TELEGRAM_USE_IPV6` | `false` | Usar IPv6 na conexão MTProto |
| `TELEGRAM_CATCH_UP` | `false` | Recuperar updates perdidos ao reconectar |
| `TELEGRAM_ENTITY_CACHE_LIMIT` | `5000` | Limite em memória do cache de entidades (`100`–`500000`) |

</details>

<p align="center">
  <img src="docs/assets/divider.svg" alt="" width="100%" />
</p>

## Segurança e transparência

> [!IMPORTANT]
> **Controle estrito de dono único:** todos os comandos e cliques de botão exigem `sender_id == dono_da_conta`. Outros membros ou bots no grupo de controle não conseguem alterar perfis nem listar seus chats privados.

- **Anti-loop e isolamento:** comandos `/`, mensagens do próprio bot e comandos direcionados a outros bots (`/cmd@OutroBot`) são ignorados; o grupo de controle nunca pode ser destino de nenhum perfil (inclusive após migração de grupo).
- **Segredos e dados fora do Git:** `.env`, `sessions/` e `data/` ficam no `.gitignore` e são gravados com permissões `0700` / `0600`. Títulos dinâmicos e erros são escapados para evitar corrupção ou injeção de links em Markdown.

> [!WARNING]
> **Limitações honestas (vale saber antes de usar):**
> - **Conta pessoal via MTProto:** respeite os limites do Telegram — configure um `delay` saudável (`1s`–`5s`) em perfis com vários destinos para evitar `FloodWait`.
> - **Proteção `noforwards`:** se o chat de origem restringir encaminhamento, o próprio Telegram bloqueia o envio (`/check` sinaliza isso).
> - **Uso pessoal / self-hosted:** roda como processo único leve com SQLite local — sem painel web, sem banco externo e sem multi-usuário.

<p align="center">
  <img src="docs/assets/divider.svg" alt="" width="100%" />
</p>

## Estrutura e desenvolvimento

```text
share4all/
├── docs/assets/          # SVGs da documentação (banner, arquitetura, prévia do bot)
├── src/share4all/
│   ├── cli.py            # Entrypoint CLI, boot dos clientes e gestão offline
│   ├── bot_panel.py      # Comandos no grupo, painel inline e confirmação
│   ├── forwarder.py      # Motor MTProto, pacing, reações e deduplicação
│   ├── peers.py          # Resolução de peers, cache aquecido e migração de grupos
│   ├── storage.py        # SQLite (perfis, destinos, opções e migrações de schema)
│   ├── links.py          # Detecção pura de links (entidades, previews, botões e texto)
│   ├── client.py         # Sessões Telethon (arquivo SQLite ou StringSession)
│   ├── config.py         # Validação de .env e parsing de destinos
│   └── logging_setup.py  # Logs padronizados
└── tests/                # 153 testes unitários e de regressão
```

```bash
uv run pytest           # Suíte completa de testes
uv run ruff check .     # Lint e estilo
uv run mypy src tests   # Tipagem estrita
```

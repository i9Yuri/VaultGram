# Arquitetura do VaultGram

Estado de verificação: **[V]** verificado em execução neste ambiente, **[D]** documentado pelo TDLib/Telegram e ainda não executado com a conta real (ver PROJECT_CONTEXT.md).

## 1. Integração TDLib
- Wheel PyPI `tdjson` 1.8.72 (TDLib 1.8.72, layer 236), com `libtdjson` embutida, Linux x86_64 manylinux, Python 3.14 **[V]**. Alternativa mantida: `python-telegram` 2.0.0 (instala a mesma base) **[V]**, mas é um wrapper assíncrono maior. Decisão: usar `tdjson` direto (JSON via `td_send`/`td_receive`/`td_execute`, todos em `bytes`), sem dependências extras.
- Alternativa descartada: compilar TDLib (cmake existe, mas custa tempo sem ganho).
- Limite por arquivo: 2000 MiB (2.097.152.000 B) conta comum, 4000 MiB Premium **[D]**. Volumes de 2.000.000.000 B cabem com folga.

## 2. Identidade de mensagens e estado de upload [D, a confirmar no PoC]
- `sendMessage` devolve a mensagem com **ID temporário** e `sending_state = messageSendingStatePending`. O ID só é definitivo após `updateMessageSendSucceeded(message, old_message_id)`; `updateMessageSendFailed` traz o erro. IDs temporários **nunca** são persistidos como referência.
- Identidade persistente de um volume: `(chat_id, message_id)` final. Complementos: `file.remote.id` (reuso/download pelo mesmo cliente) e `remote.unique_id` (estável, não baixa). `remote.is_uploading_completed` confirma upload.
- Pendente vs concluído: o banco local grava o volume como `uploading` antes de `sendMessage`, guarda o ID temporário só em memória, e passa a `uploaded` apenas ao receber `Succeeded` e gravar o ID final. Após crash com volume `uploading`: buscar no chat a legenda com `upload_uuid`+`idx` (`searchChatMessages`, filtro documento). Achou: marcar `uploaded`; não achou: reenviar o volume.
- Recuperar referência: `getMessage(chat_id, message_id)` → `messageDocument.document.document` → `downloadFile(file_id, synchronous=true)`.
- Legenda de cada volume (até 1024 caracteres): `VG1 {"v":1,"u":<upload_uuid>,"i":<idx>,"n":<total>,"h":<sha256 do volume>}`. É imutável: nunca depende de nome nem pasta, o que permite renomear e mover sem retransmitir.

## 3. Camadas e contratos

```
UI (PySide6) ──► VaultService (fachada do core) ──► Transport (Protocol)
                      │  ▲ eventos (Qt signals via adaptador)      └─ TdlibTransport (tdjson) / FakeTransport (testes)
                      ▼
                Catalog (SQLite) · TransferEngine · RecoveryService · ManifestCodec
```
Threads: loop de recepção TDLib em thread própria; core em worker thread; UI na thread principal, conectada por signals. O core não importa Qt.

```python
class Transport(Protocol):                      # único ponto que conhece o TDLib
    def start(self) -> None: ...
    def auth_state(self) -> AuthState: ...      # WAIT_PHONE|WAIT_CODE|WAIT_PASSWORD|READY|...
    def submit_phone(self, phone: str) -> None: ...
    def submit_code(self, code: str) -> None: ...
    def submit_password(self, pw: str) -> None: ...
    def resolve_chat(self, spec: ChatSpec) -> ChatId: ...       # saved|id|picker explícito
    def send_document(self, chat: ChatId, path: Path, caption: str,
                      on_progress: Callable[[int, int], None]) -> MessageRef: ...  # só retorna após Succeeded
    def download(self, ref: MessageRef, dest: Path,
                 on_progress: Callable[[int, int], None]) -> None: ...  # retomável (offset)
    def find_by_caption(self, chat: ChatId, token: str) -> list[MessageRef]: ...
    def iter_documents(self, chat: ChatId, from_id: int = 0) -> Iterator[RemoteDoc]: ...  # varredura de 1 chat escolhido
    def send_text_json(self, chat: ChatId, payload: bytes, name: str) -> MessageRef: ...   # snapshot/ops do catálogo
    def delete_messages(self, chat: ChatId, ids: list[int]) -> None: ...
    def cancel(self, ref_or_token) -> None: ...
@dataclass(frozen=True) class MessageRef: chat_id: int; message_id: int; unique_id: str

class Catalog:                                  # SQLite, sem rede
    def create_folder/rename/move/trash/restore/set_favorite(...) -> None   # cada mutação grava um op no journal
    def search(self, text: str) -> list[Node]; def recents(self, n: int) -> list[Node]
class TransferEngine:                           # filas persistentes
    def enqueue_upload(self, local: Path, parent: NodeId) -> TransferId
    def enqueue_download(self, node: NodeId, dest: Path) -> TransferId
    def pause/resume/cancel(self, tid: TransferId) -> None
class RecoveryService:
    def rebuild(self, catalog_chat: ChatId, data_chats: list[ChatId]) -> RecoveryReport

class VaultService:  # o que a UI enxerga; retorna dados simples e emite eventos
    events: EventBus  # TransferProgress, TransferStateChanged, CatalogChanged, AuthRequired(kind), Error(code, msg)
```
Erros do transporte: `AuthError`, `FloodWait(seconds)`, `NetworkError`, `RemoteNotFound`, `FileTooBig`; o engine aplica backoff e só marca `failed` após N tentativas.

## 4. Esquema SQLite (`~/.local/share/vaultgram/vault.db`, WAL, `PRAGMA foreign_keys=ON`)
```sql
CREATE TABLE node(                -- pastas e arquivos
  id TEXT PRIMARY KEY,            -- uuid4 hex, imutável, igual ao upload_uuid do arquivo
  parent_id TEXT REFERENCES node(id), -- NULL = raiz
  kind TEXT NOT NULL CHECK(kind IN('folder','file')),
  name TEXT NOT NULL, size INTEGER, sha256 TEXT, mime TEXT,
  state TEXT NOT NULL DEFAULT 'ready' CHECK(state IN('uploading','ready','broken','imported')),
  favorite INTEGER NOT NULL DEFAULT 0,
  trashed_at INTEGER,             -- NULL = ativo; lixeira guarda parent original
  trashed_parent_id TEXT,
  created_at INTEGER NOT NULL, modified_at INTEGER NOT NULL, opened_at INTEGER,
  UNIQUE(parent_id, name, trashed_at));
CREATE TABLE volume(
  node_id TEXT NOT NULL REFERENCES node(id) ON DELETE CASCADE,
  idx INTEGER NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL,
  chat_id INTEGER, message_id INTEGER, unique_id TEXT,   -- NULL até Succeeded
  state TEXT NOT NULL CHECK(state IN('pending','uploading','uploaded','verified')),
  PRIMARY KEY(node_id, idx));
CREATE TABLE transfer(
  id INTEGER PRIMARY KEY, node_id TEXT NOT NULL REFERENCES node(id) ON DELETE CASCADE,
  direction TEXT NOT NULL CHECK(direction IN('up','down')),
  state TEXT NOT NULL CHECK(state IN('queued','running','paused','failed','done','cancelled')),
  local_path TEXT NOT NULL, volume_idx INTEGER, bytes_done INTEGER NOT NULL DEFAULT 0,
  attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, next_retry_at INTEGER, updated_at INTEGER NOT NULL);
CREATE TABLE journal(             -- operações do catálogo, espelhadas no remoto
  seq INTEGER PRIMARY KEY, op TEXT NOT NULL, payload TEXT NOT NULL,  -- JSON
  ts INTEGER NOT NULL, remote_message_id INTEGER);  -- NULL = ainda não publicado
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);  -- schema_version, catalog_chat_id, data_chat_id
CREATE VIRTUAL TABLE node_fts USING fts5(name, content='node', content_rowid='rowid');
CREATE INDEX node_parent ON node(parent_id); CREATE INDEX node_fav ON node(favorite) WHERE favorite=1;
```
Retomada: ao iniciar, `transfer.running` volta a `queued`; volumes `uploading` passam pela checagem por legenda (seção 2). Download escreve em `.part` com offset e verifica SHA-256 por volume e total antes de renomear.

## 5. Catálogo remoto e manifestos
Chat de catálogo dedicado (privado, escolhido pelo usuário; padrão: um canal privado novo criado por ele) separado dos chats de dados.
- **Manifesto de arquivo** (`manifest.<node_id>.json`, documento no catálogo, publicado depois de todos os volumes):
```json
{"v":1,"type":"file","id":"<uuid>","name":"video.mkv","parent":"<uuid|null>","size":5000000123,
 "sha256":"<total>","mime":"video/x-matroska","created":1797290565,"volume_size":2000000000,
 "volumes":[{"i":0,"size":2000000000,"sha256":"...","chat":-100123,"msg":4567,"uid":"AgAD..."}]}
```
- **Journal de operações** (`ops.<seq_inicial>-<seq_final>.jsonl`): `mkdir`, `rename`, `move`, `trash`, `restore`, `favorite`, `delete`, `import`. Renomear/mover = nova linha de op; nenhum volume é tocado.
- **Snapshot** (`snapshot.<seq>.json.gz`): estado completo de `node`, gerado a cada N ops ou ao fechar. Mensagem de catálogo mais recente é fixada (pin) como ponteiro.
- Importação de arquivos existentes: registra `node(state='imported')` + `volume` apontando para `(chat_id, message_id)` original, sem copiar nem editar a mensagem de origem (hash só ao primeiro download, pois baixar tudo para indexar é caro).

## 6. Recuperação após perda do banco local
1. Login e escolha do chat de catálogo (única leitura de histórico, sob confirmação).
2. Ler o snapshot mais recente (pin ou busca `snapshot.*`), depois aplicar ops posteriores em ordem de `seq`.
3. Se não houver snapshot: reconstruir a partir dos manifestos `manifest.*` + ops.
4. Se o catálogo foi perdido: varrer **apenas** os chats de dados escolhidos por legendas `VG1`, agrupar por `u`, verificar contagem `n` e criar nós em pasta `Recuperados/` com nome genérico (nome e árvore originais só existem no catálogo).
5. Volumes ausentes ⇒ `node.state='broken'` com relatório; nada é apagado automaticamente.
Hashes por volume permitem validar sem baixar o resto; SHA-256 total valida a remontagem.

## 7. Decisões e riscos
- Divisão em volumes por cópia temporária de `volume_size` (sem compressão) em disco local; para economizar espaço, um volume por vez (upload→apagar cópia).
- Chat de teste = canal privado dedicado (`~/.config/vaultgram/test_chat.json`); sem listagem de chats. Escrita restrita por `Policy` (ver `docs/SECURITY.md`).
- Risco: o Telegram pode aplicar FLOOD_WAIT e limites de velocidade; tratar como `FloodWait` com backoff, sem tentar contornar.
- Risco: apagar o catálogo no Telegram é irrecuperável; a lixeira local não apaga mensagens até esvaziamento explícito.

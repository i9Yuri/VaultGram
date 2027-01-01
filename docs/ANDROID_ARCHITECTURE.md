# Arquitetura do Núcleo Android e Contrato de Interoperabilidade (Etapas 32–34)

> **Status:** especificação aprovada para execução em 01/01/2027 (Etapa 32.1). Nenhum código Kotlin nem JDK/Android SDK foi adicionado ainda. Até a verificação de P1 e P2 com conta real na Etapa 35, `mode="single"` permanece padrão e a exclusão física segue desabilitada (D1–D7).

Referências do núcleo Python: [SYNC_PROTOCOL.md](SYNC_PROTOCOL.md), [CORE_API.md](CORE_API.md), [SECURITY.md](SECURITY.md) e [ARCHITECTURE.md](ARCHITECTURE.md).

## 1. Decisão de stack

| Componente | Escolha | Motivo técnico |
|---|---|---|
| Linguagem e UI | **Kotlin + Jetpack Compose (Material 3)** | Integração nativa com lifecycle Android, SAF, `WorkManager`, `ForegroundService`, acessibilidade e tema VaultGram Navy (Etapa 33). |
| Catálogo local | **SQLite com FTS5 (`unicode61`)** | Mesmas 13 migrações, WAL, `foreign_keys=ON`, `synchronous=FULL` e triggers sem `ON DELETE CASCADE` (correção A4). |
| Transporte | **TDLib oficial 1.8.72 via JNI (`libtdjson.so`)** | Mesmo commit oficial do desktop (`13dc0eb1222c037858df722cb0141ec436bb23b2`). ABI prioritária: `arm64-v8a`. |
| Build e testes | **Gradle multi-módulo** | `:core` é Kotlin/JVM puro (testável com JDK portátil, sem Android SDK). Build e assinatura do APK ficam no GitHub Actions (Etapa 34). |

### Por que descartar port forçado de Python

Portes Python em Android (Chaquopy, BeeWare/Briefcase, Kivy ou CPython embutido) foram descartados pelos seguintes trade-offs:

- **Tamanho do APK:** +60 a +120 MB apenas de runtime CPython e bibliotecas nativas duplicadas.
- **Orçamento de RAM e CPU:** overhead de dois runtimes (ART + CPython), GIL e cópias extras em buffers JNI/Python — crítico em dispositivos móveis e em hosts de desenvolvimento de 8 GB RAM.
- **Ciclo de vida frágil:** acoplar CPython + `libtdjson.so` sob morte de processo/Doze complica shutdown seguro, locks e retomada.
- **Integração de plataforma:** acesso inferior a SAF/Scoped Storage, `ForegroundService`, `WorkManager`, `AndroidKeyStore` e UI nativa/acessibilidade.

## 2. Estrutura modular Gradle (`android/`)

```text
:app (Jetpack Compose — VaultGram Navy, Etapa 33; APK/assinatura CI, Etapa 34)
   │
   ▼
:core (Kotlin/JVM puro — zero dependência de Android SDK)
   ├── Codec canônico JSON, Unicode name_key/split/colisão, derive(...)
   ├── Legendas VG1 (volume, copy, manifest, ops, snapshot, storage, ev, ckpt, fence)
   ├── Manifesto v1 (encode/decode/validação) e cálculo de partição de volumes + SHA-256
   ├── Contrato de catálogo SQLite FTS5 (migrações 1–13) e busca por prefixo
   ├── Fila inteligente (smart/fifo, faixa expressa, preempção cooperativa)
   ├── Motor determinístico sync v2 (FoldState, dobra, projeção outbox, checkpoints, fence)
   ├── Máquinas de estado de importação Telegram e provisionamento de produção
   └── VaultError, contratos públicos e Policy base deny-by-default
   │
   ▼
:platform / :transport (Android library — Etapa 32.4)
   ├── Ponte JNI para libtdjson.so 1.8.72 (arm64-v8a), leitor único @extra, log level 0
   ├── VaultChannelPolicy (deny-by-default por canal, paridade com poc/policy.py e tdlib.py)
   ├── Cofre de segredos via AndroidKeyStore (AES/GCM/NoPadding)
   ├── Streaming SAF / Scoped Storage para arquivos >2 GB sem OOM
   ├── WorkManager + ForegroundService (dataSync) e retomada após morte de processo/Doze
   ├── Canais e ações de notificação (progresso, pausa, retomada, cancelamento, alertas)
   └── Driver SQLite com FTS5 unicode61 garantido
```

## 3. Contrato estrito de interoperabilidade Desktop ↔ Android

Toda implementação em `:core` DEVE reproduzir byte a byte os vetores de `tests/fixtures/sync_v2_golden_vectors.json` e `tests/fixtures/interop_core_golden_vectors.json`.

### 3.1 Unicode: `name_key`, contagem e truncamento por code points

Armadilhas da JVM/UTF-16 e mitigação obrigatória:

- **UTF-16 vs code points:** `String.length` e `substring` na JVM contam unidades UTF-16 (`Char`), não pontos de código Unicode. Caracteres astrais (ex.: `😀` U+1F600, CJK Ext B `𠀀` U+20000, sequências ZWJ) ocupam 2 `Char`s (par substituto). `:core` DEVE usar `codePointCount`, `offsetByCodePoints` e `codePoints()` para:
  - `MAX_NAME_CODEPOINTS = 255`
  - `MAX_EXTENSION_CODEPOINTS = 16` (regra `split(name)`: `i = lastIndexOf('.')`, extensão se `i > 0 && codePoints(name) - codePointIndex(i) <= 16`)
  - `MAX_LABEL_CODEPOINTS = 64`
  - Truncamento de `collision_candidate_name` (`<stem> (<k>)<ext>`) e `conflict_copy_name` (`<stem> (conflito <device6>)<ext>`).
- **Validação de nome:** rejeitar vazio, apenas espaços, `.`, `..`, `/`, `\`, `\0`, surrogates isolados (`U+D800..U+DFFF`) e mais de 255 code points. Espaços à esquerda/direita e internos significativos são preservados (não fazer `trim()`).
- **`lowercase()` vs `casefold()`:** `String.lowercase(Locale.ROOT)` NÃO equivale ao `str.casefold()` do Python 3.14 (Unicode **16.0.0**). Casos críticos:
  - `ß` (U+00DF) → `"ss"` (`Straße.pdf` == `STRASSE.pdf`)
  - `İ` (U+0130) → `"i\u0307"` independente de locale (`İstanbul.pdf` == `İSTANBUL.pdf` == `I\u0307stanbul.pdf`)
  - `ς` (U+03C2) → `"σ"` e ligaduras como `ﬁ` (U+FB01) → `"fi"`.
  - `:core` DEVE aplicar `Normalizer.Form.NFC` seguido de full Unicode default case folding (C+F) da versão **Unicode 16.0.0** (tabela compacta determinística embutida ou ICU4J fixado na versão correspondente), evitando divergência entre versões de ICU de fabricantes Android.
- **Busca FTS5:** normalizar a consulta em NFC, extrair tokens por regex `[^\W_]+` (Unicode), formatar `"token"*` unidos por `AND` sobre `node_fts USING fts5(name, tokenize='unicode61')`.

### 3.2 JSON canônico (§5.1) e limites inteiros (`Int64` / `2^53`)

- UTF-8 sem BOM; raiz obrigatoriamente objeto JSON.
- Chaves ASCII, sem duplicatas, ordenadas por ponto de código Unicode.
- Separadores `,` e `:` sem espaços.
- Strings literais (`ensure_ascii=False`), escapando apenas `\"`, `\\`, `\b`, `\f`, `\n`, `\r`, `\t` e os demais controles `U+0000..U+001F` como `\u00xx` minúsculo. Surrogates isolados são proibidos.
- Inteiros estritos no intervalo aberto **`(-2^63, 2^63)`** — tanto `-2^63` (`Long.MIN_VALUE`) quanto `+2^63` DEVEM ser rejeitados (`abs(v) < 2^63`).
- Rejeitar floats, expoentes, `-0`, `NaN`, `Infinity` e chaves não ASCII.
- **Parsers baseados em `Double` são proibidos:** timestamps Unix em nanossegundos e `message_id` da TDLib (`server_id << 20`, `SERVER_ID_UNIT = 1 << 20`) ultrapassam `2^53`.
- `StorageIdentity.chat_id` exige `0 < abs(chat_id) < 2^53` e canal TDLib derivado por `TDLIB_CHANNEL_ID_BASE = -1_000_000_000_000`.
- Limite máximo de qualquer documento de metadados: `MAX_METADATA_BYTES = 16 MiB (16_777_216)`.

### 3.3 `derive(...)` e legendas `VG1` (armadilha de ordem de chaves)

- `derive(tag, op_id, k)`: primeiros 32 caracteres hex minúsculos de `SHA-256("vaultgram:$tag:$opId:$k")`, com `tag` ASCII sem `:`, `op_id` 32 hex minúsculos e `k >= 0` decimal.
- **Nuance crítica de fio (byte a byte):**
  - Legenda de **volume** (`src/vaultgram/poc/events.py:build_caption`): usa **ordem de inserção** `VG1 {"v":1,"u":...,"i":...,"n":...,"h":...}` (**NÃO** ordenada alfabeticamente).
  - Demais legendas (`copy`, `manifest`, `ops`, `snapshot`, `storage`, `ev`, `ckpt` e `fence` v1→v2): usam JSON canônico com **chaves ordenadas** (`h`, `i?`, `ns`, `t`, `u`, `v`).
  - `:core` DEVE reproduzir exatamente os dois formatos; qualquer divergência quebra reconciliação (`find`) e verificação (`verify_caption`).
- **Manifestos no fio:** embora `poc/volumes.py:build_manifest` escape ASCII internamente, `Transfers._publish_upload` reencoda via `RemoteStore.publish` com `encode()` (`ensure_ascii=False`, chaves ordenadas). Manifestos publicados no canal e embutidos em `put_file`/`set_content` seguem JSON canônico UTF-8 sem BOM.

### 3.4 Manifestos v1, volumes de até 2.000.000.000 bytes e SHA-256

- `MAX_VOLUME = 2_000_000_000` bytes (2 GB decimais, **não** 2 GiB).
- Contagem padrão: `(size + volume_size - 1) / volume_size` (0 para `size == 0`, embora `split_file` rejeite arquivo vazio no upload).
- Tamanho do volume `i`: `min(volume_size, size - i * volume_size)`.
- Hash por volume e integral: SHA-256 em hexadecimal minúsculo (64 chars).
- Importação de documento avulso do Telegram: `storage = "telegram"`, `sha256 = null`, `volumes.size == 1`, `volumes[0].sha256 = null`, `import_key = SHA-256(canonical({"chat_id":..., "message_id":..., "unique_id":...}))`, `import_ns`, `telegram_date` opcional (`0 < d < 2^31`) e `integrity = "unknown"` até o primeiro download completo verificado (`"recorded"`).

### 3.5 Sync v2 (`state_hash`, `ev`, `ckpt`, `fence`) e banco local

- `state_hash`: SHA-256 do JSON canônico de `{"conflicts","devices","mode","nodes","tombstones","writer"}` (`nodes` ordenados por `id`, `devices` e `tombstones` ordenados por chave, `conflicts` na ordem de aplicação).
- Eventos `ev` (`v:2`), checkpoints `ckpt` (`v:2`) e barreira `sync_v2_fence` (`t:"ops"`, `v:2` no corpo e `v:1` na legenda) seguem exatamente [SYNC_PROTOCOL.md](SYNC_PROTOCOL.md).
- Admissão ordenada por `message_id`, âncora `F <= base < message_id`, deduplicação por `op_id` e `(device, dseq)`, quarentena determinística e nova dobra em `late_arrival`.
- **Outbox e fila:** mutações locais congelam o corpo/legenda na mesma transação SQLite (`dseq` monotônico). Publicação usa marcadores `send:<legenda>` e `flight:<legenda>`; ambiguidade sem prova vira `send_unconfirmed` sem reenvio.
- **Fila inteligente (`queue_mode="smart"`):** ordena por `(priority > 0, -priority, defer_count >= 3, bytes_restantes, id)`. Faixa expressa para itens `<= min(volume_size, 64 MiB)` e `<= 0.5x` do restante em andamento (prioridade TDLib `24`/`28` vs `8`/`16`), preempção cooperativa entre volumes e `MAX_DEFERRALS = 3`.
- **Correção A4:** tabelas `transfer` e `volume` usam triggers de integridade referencial **sem** `ON DELETE CASCADE`, preservando checkpoints e evidência de órfãos diante de tombstones remotos.

### 3.6 Paridade de travas de segurança

- `mode = "single"` padrão até a validação de P1 e P2 com conta real (Etapa 35).
- **Exclusão física (`deleteMessages`), limpeza de órfãos e retenção automática desabilitadas** (D1–D7 de [SYNC_PROTOCOL.md](SYNC_PROTOCOL.md)).
- `Policy` deny-by-default: toda chamada JNI à TDLib passa por `VaultChannelPolicy.check(req)` antes do envio; leitura/escrita restritas ao `chat_id` do perfil; log TDLib em nível `0`.
- Isolamento estrito entre perfis `test` (`desktop-v1`) e `production` (`chat_id`, credenciais, chave TDLib, `tdlib_db`, `tdlib_files` e `vault.db` separados).
- **Hardening AndroidManifest:**
  - `android:allowBackup="false"` e `android:fullBackupContent="false"`
  - `android:dataExtractionRules` restritivo bloqueando backup em nuvem e transferência D2D (evita clonagem de SQLite, duplicação de `device_id` e `device_fork` — ponto A13)
  - `android:usesCleartextTraffic="false"`
  - `FLAG_SECURE` em telas de credenciais, código e senha 2FA.

## 4. Mapeamento Android real

| Subsistema | Implementação alvo | Restrições e garantias |
|---|---|---|
| Segredos e chave TDLib | `AndroidKeyStore` (`AES/GCM/NoPadding`, TEE/StrongBox quando disponível) | `database_encryption_key` (32 bytes aleatórios) e `api_id`/`api_hash` cifrados em `noBackupFilesDir`. Nunca em texto claro, logs ou Git. Chave acessível ao worker em segundo plano após primeiro desbloqueio (sem prompt biométrico obrigatório bloqueando `WorkManager`). |
| Armazenamento >2 GB (SAF) | `ACTION_OPEN_DOCUMENT` / `ACTION_OPEN_DOCUMENT_TREE` com permissões persistidas | Leitura/escrita estritamente em streaming via `ContentResolver` / `ParcelFileDescriptor` em blocos de **1 MiB (`CHUNK = 1 << 20`)**. Uploads materializam no máximo **1 volume temporário por vez** no cache privado (removido após confirmação). Downloads montam em área privada, validam SHA-256 por volume e integral, e só então gravam/fazem `fsync` no destino SAF. Zero buffering integral em RAM (sem OOM). |
| Segundo plano | `ForegroundService` (`foregroundServiceType="dataSync"`) + `WorkManager` | Sobrevive a Doze e morte de processo. Instância única do cliente TDLib com lock exclusivo. Retomada por checkpoints SQLite e reconciliação de `flight:` via `find(caption)` antes de qualquer reenvio. |
| Notificações | Canais `transfers_ongoing` e `transfers_alerts` | Barra determinada/indeterminada alinhada aos estágios do desktop, velocidade/ETA, ações **Pausar**, **Retomar** e **Cancelar**; alertas de conclusão, falha, conflito e quarentena. Tratamento explícito de `POST_NOTIFICATIONS` no Android 13+. |

## 5. Plano fechado de subetapas

- **32.2 — Fundação Gradle e `:core` puro:** estrutura multi-módulo em `android/`, codec canônico JSON, `name_key`/split/colisão Unicode 16.0.0 por code points, `derive`, legendas `VG1`, manifestos v1, partição de volumes/hashes e motor de dobra v2; testes JUnit aprovando 100% de `sync_v2_golden_vectors.json` e `interop_core_golden_vectors.json`.
- **32.3 — `:core` catálogo, fila e sincronização:** schema SQLite FTS5 (migrações 1–13), fila inteligente (`smart`/`fifo`, faixa expressa, preempção), splitter/reassembler em streaming, `RemoteStore` (outbox/checkpoints/fence), `TelegramImport`, `ProductionSetup` e fachada `VaultService` validados contra transporte simulado (I1–I20).
- **32.4 — Camada Android (`:platform` / `:transport`):** bridge JNI TDLib 1.8.72 (`arm64-v8a`), `VaultChannelPolicy`, `AndroidKeyStore`, streaming SAF >2 GB, `WorkManager`/`ForegroundService`, notificações e controlador de auth/onboarding TDLib.
- **33 — Interface Android Navy (`:app`):** telas Jetpack Compose com tokens oficiais de `src/vaultgram/ui/theme.py` (`#080F1C`, `#0E192B`, `#152238`, `#1D304D`, `#27466D`, `#365D8D`, `#7199C6`, `#A3B5CC`, `#EDF2F9`, semânticas `#8294AC`, `#FFC2BB`, `#542934`, `#F3CB86`, `#A6DFC0`).
- **34 — Build e assinatura APK:** compilação e assinatura automatizadas no GitHub Actions.

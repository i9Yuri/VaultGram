# PROJECT_CONTEXT: VaultGram

## Etapa 32 concluída — Núcleo, transporte e plataforma Android (32.4b, 2027-01-01)

Etapa **32 concluída** (`android/:core`, `:transport` e `:platform`): AGP `8.9.2`, Gradle `8.14.9`, Kotlin `2.1.21`, `compileSdk = 35` / `minSdk = 26`, `androidx.work:work-runtime-ktx:2.10.0` e `androidx.core:core-ktx:1.15.0`. `:platform` implementa `AndroidVaultSqlDatabase` (WAL, `foreign_keys=ON`, `splitSqlStatements` A4 e verificação FTS5 `unicode61`), `AndroidKeystoreSecretStore` (`AES/GCM/NoPadding`, `VGS1`, `noBackupFilesDir`, sem prompt biométrico), `AndroidSafStreamProvider` (streaming 1 MiB, permissão persistida), `AndroidBackgroundTransferScheduler`/`TransferWorker` (`FOREGROUND_SERVICE_TYPE_DATA_SYNC`, canais e `POST_NOTIFICATIONS`), `JniTdJsonClient` + `vaultgram_tdjni.cpp` (TDLib 1.8.72 `arm64-v8a` commit `13dc0eb`, compilação C++ reservada à Etapa 34), `ProfileBootstrap` e manifesto/regras anti-clonagem (`allowBackup=false`, A13). 68 testes verdes (`:core` 42, `:transport` 12, `:platform` 14), mantendo `mode='single'` padrão e exclusão física desabilitada. Próximo passo: **Etapa 33 — Interface Android Navy (Jetpack Compose)**.

## Núcleo Android `:core` completo (32.3, 2027-01-01)

Etapa **32.3 concluída** (`android/:core` completo em Kotlin/JVM): SQLite v13 FTS5, streaming 1 MiB, transporte/Sync v2, travas D1–D7, fila inteligente (`TransferService` com `remote_removed` e `put_file` atômico), importação server-side (`TelegramImportService`) e fachada `VaultCoreService`, mantendo `mode='single'` padrão e exclusão física desabilitada. Próximo passo: **32.4 — Camada de plataforma Android (`:platform`/`:transport`)**.

## Arquitetura Android e vetores de interoperabilidade (32.1, 2027-01-01)

Etapa 32.1 concluída ([docs/ANDROID_ARCHITECTURE.md](docs/ANDROID_ARCHITECTURE.md)): definida a stack **Kotlin + Jetpack Compose + SQLite FTS5 + TDLib 1.8.72 JNI (`arm64-v8a`)**, estrutura Gradle (`:core` JVM puro, `:platform`/`:transport`, `:app`), contrato estrito Desktop ↔ Android (code points Unicode 16.0.0, JSON canônico/Int64, legendas `VG1`, manifestos v1, volumes de 2.000.000.000 bytes, `state_hash`, travas D1–D7, `allowBackup=false`) e mapeamento Android (Keystore, SAF >2 GB em streaming, `WorkManager`/`ForegroundService`, notificações). Vetores dourados expandidos em `tests/fixtures/interop_core_golden_vectors.json` e validados por `tests/test_interop_golden_vectors.py` (sem código Kotlin, sem JDK/SDK e sem alterações em `src/`). Próximo passo: **32.2 — Gradle + `:core` codec/dobra + paridade com golden vectors**.

## Sincronização multidispositivo v2 (31.1–31.3, 2027-01-01)

Etapa 31 concluída no núcleo/simulação ([docs/SYNC_PROTOCOL.md](docs/SYNC_PROTOCOL.md)): codec canônico, motor determinístico, transporte/outbox/checkpoints/travas D1–D7, suíte S1–S26 (`tests/test_sync_v2_concurrency.py`), fuzzing determinístico (1.000 agendas) e vetores canônicos Android (`tests/fixtures/sync_v2_golden_vectors.json`), com todas as invariantes I1–I20 verificadas. `mode='single'` permanece por padrão e a exclusão física segue desabilitada até a verificação de P1/P2 em conta real na Etapa 35. Próxima etapa: **32 — Núcleo Android**.

## Encerramento da Etapa 30 (CI e Releases)

O [run de distribuição 50078855929](https://github.com/i9Yuri/VaultGram/actions/runs/50078855929) (commit `db17110`) foi **aprovado em Linux e Windows**, e a pre-release [`v0.0.1`](https://github.com/i9Yuri/VaultGram/releases/tag/v0.0.1) foi publicada em `2026-12-17T15:19:55Z` com os assets `VaultGram-0.0.1-linux-x86_64.AppImage`, `VaultGram-0.0.1-linux-x86_64.AppImage.sha256`, `VaultGram-0.0.1-windows-x64-setup.exe` e `VaultGram-0.0.1-windows-x64-setup.exe.sha256`. A Etapa 30 está **concluída**; o próximo passo é **31.1 — Protocolo e invariantes de sincronização multidispositivo**. A validação manual com conta real continua pendente e a exclusão física segue desabilitada. Consulte [RESUME.md](docs/RESUME.md).

## Visão geral
App desktop pessoal (Nobara/KDE, uso local e privado, não comercial) que usa a conta Telegram do dono como backend de armazenamento, estilo Drive. Stack: Python 3.14, PySide6, TDLib 1.8.72 oficial carregada via `ctypes`, SQLite, pytest, ruff.

## Distribuição pelo GitHub Actions (30, 2026-12-17)

- O workflow consolida a distribuição Linux x86_64 e Windows x64 a partir do checkpoint remoto `80f97b9`. Os jobs usam scripts fixados, testes nativos, perfis temporários e hashes. Apenas o job de publicação escreve em Releases após a aprovação dos dois builds.
- O gatilho manual guarda os artefatos e pode publicar pelo branch padrão. Tags de versão também disparam a distribuição. A versão inicial `v0.0.1` usa o canal de pre-release. [Instalação e limites](docs/DESKTOP.md#distribuição-pelo-github)

## Instalador Windows x64 (29, 2026-12-17)

- Build nativo preparado com PyInstaller `onedir` e Inno Setup por usuário. O aplicativo fica em `%LOCALAPPDATA%/Programs/VaultGram` e mantém sessões, configurações e catálogos no perfil original.
- O script prevê o artefato e o SHA-256 em `dist/`, executa os cinco testes Windows e verifica a TDLib oficial 1.8.72, FTS5, Qt e a inicialização do pacote. A opção de CI cobre instalação, reinstalação e desinstalação com dados sintéticos. O instalador e as verificações nativas são produzidos pelo job Windows da distribuição. [Build e uso](docs/DESKTOP.md#instalador-windows-x64)

## Distribuição Linux autocontida (28, 2026-12-17)

- PyInstaller 6.19.0 `onedir` em AppImage Type 2 x86_64, construído em Ubuntu Base 22.04.5 com snapshot APT fixado. Inclui CPython 3.14.10, SQLite FTS5, PySide6 Essentials 6.12.1 com Qt offscreen, Wayland e X11, TDLib oficial 1.8.72 e o assistente Navy.
- `scripts/build-appimage.sh` gera o artefato e SHA-256 em `dist/`. O layout conserva o carregamento de TDLib em `lib/` e os caminhos de dados do desktop. O AppDir carrega os avisos das dependências e a licença do VaultGram. [Build e uso](docs/DESKTOP.md#appimage-para-linux-x86_64)
- O AppImage foi validado por extração no Nobara/KDE Wayland e em Ubuntu 22.04 limpo com X11 virtual. Confirmados SQLite 3.54.1 com FTS5, TDLib, catálogo com transporte simulado, recursos e abertura do assistente com perfil temporário. A suíte passou com 401 testes e cinco casos Windows pulados. Dois builds com o mesmo cache nativo foram idênticos byte a byte. GNOME e montagem por FUSE continuam pendentes.

## Portabilidade Linux e Windows (27, 2026-12-17)

- O Linux conserva os caminhos da sessão e a integração XDG do desktop. O Windows usa `%LOCALAPPDATA%/VaultGram/{config,data,cache}`, DACL privada, DPAPI por usuário para credenciais e chave TDLib, lock nativo por catálogo e SQLite separado por perfil.
- A TDLib procura uma biblioteca distribuída em `lib/`, aceita override absoluto e mantém o fallback histórico Linux. O carregador Windows restringe a busca de dependências e confere a versão 1.8.72 antes de criar o cliente.
- Downloads Windows vinculam a fila ao diretório NTFS aberto e publicam o arquivo verificado por hard link sem sobrescrita. A fila mantém os checkpoints SHA-256. A identidade da origem usa ID de volume e arquivo e acompanha o ChangeTime. Os manifestos mantêm os timestamps Unix ns e o protocolo remoto v1.
- O desktop usa os diálogos de arquivo e as associações de aplicativos do Qt. No Linux, a suíte passou com 399 testes, incluindo 14 de simulação Windows. Cinco testes nativos Windows ficaram pendentes. Ruff, `git diff --check -- .`, `--check-ui` e a consulta local de versão da TDLib passaram. Android segue como etapa futura. [Desktop e empacotamento](docs/DESKTOP.md#linux-e-windows)

## Assistente de configuração inicial (26, 2026-12-17)

- Na ausência de um perfil configurado, o desktop abre o assistente VaultGram Navy. A preferência de primeira execução só é concluída ao abrir a janela principal de produção. Instalações já configuradas abrem diretamente no perfil escolhido.
- A produção guarda as credenciais em arquivo privado publicado atomicamente. O worker reutiliza a autenticação TDLib com telefone, código conforme o meio de entrega, e-mail e 2FA. Cancelar encerra o cliente preservando a sessão local, sem revogação.
- A criação e a recuperação reutilizam o provisionador persistente. A descoberta depende do link privado ou ID de um canal e de seleção explícita. Criação sem resposta exige reconciliação da marca antes de continuar. A verificação confere SQLite, diretórios, sessão, identidade e acesso ao canal.
- Validação em simulação e offscreen. A validação operacional de produção continua pendente.

## Consolidação do desktop (25.3, 2026-12-17)

- Base publicada: `0c4887d687a1cff5765d0949b59577425056f9a7`. Este checkpoint reúne a integridade de uploads retomados e destinos de download, a manutenção persistente de órfãos em simulação, a importação pelo Telegram sem reupload e a interface VaultGram Navy com acabamento responsivo.
- **361 testes aprovados** com `QT_QPA_PLATFORM=offscreen`. `ruff check`, `ruff format --check`, `git diff --check -- .` e `--check-ui` passaram. O acabamento foi inspecionado com dados simulados em 990 × 640, 1100 × 680, 1366 × 768 e 1920 × 1080.
- O checkpoint foi validado com simulação e stubs, sem usar o Telegram real ou o banco operacional. O desktop mantém a exclusão física desabilitada. A importação e os fluxos de produção ainda aguardam validação operacional em ambiente controlado.

## Estado real (Fase 1.2 concluída, 2026-12-14)
Prova de conceito **100% validada** na conta real, usando `libtdjson.so.1.8.72` oficial compilada do commit `13dc0eb1222c037858df722cb0141ec436bb23b2` (pacote `tdjson` de terceiros desinstalado).

| Item | Status |
|---|---|
| `libtdjson.so.1.8.72` oficial (commit `13dc0eb1222c037858df722cb0141ec436bb23b2`) via `ctypes` | **Verificado** (carregada de `~/.local/share/vaultgram/lib/libtdjson.so.1.8.72`, `tdjson` removido) |
| Login real com 2FA + persistência da sessão após reinício | **Verificado** (3 interações no 1º login; 0 interações ao reiniciar) |
| Canal privado dedicado (`VaultGram Test`) + restrição por `Policy` | **Verificado** (`is_channel=true`, `has_public_username=false`) |
| Upload + confirmação (`pending` → `final`), `remote_id`/`unique_id`, busca `searchChatMessages` | **Verificado** (`id_changed=true`, `uploaded_flag=true`, busca em 1 tentativa) |
| Download por `(chat_id, message_id)`, por `remote_id`, manifesto JSON e multi-volume (6 vols) | **Verificado** (SHA-256 idêntico em todos os fluxos, inclusive após reinício) |
| Benchmark 100 MiB (upload e download em processos separados) | **Verificado** (ver Resultados reais) |
| Suíte unitária e lint | **Verificado** (`pytest`: 59 testes verdes; `ruff check` e `format`: limpos) |

Bug corrigido na validação final: `inputMessageDocument.document` na TDLib 1.8.72 exige `inputDocument` envolvendo `inputFileLocal` (e não `inputFileLocal` direto, que causava `400 InputFile is not specified`). Etapas dependentes em `validate.py` agora usam `StepSkipped` quando falta pré-requisito.

## Núcleo v1 (2026-12-14)
- Implementado o fluxo vertical em `src/vaultgram/core/`: catálogo SQLite migrável, operações em lote, lixeira, busca, fila persistente, SHA-256 por volume e por arquivo, remontagem atômica, journal remoto, snapshots e recuperação. O adaptador real em `src/vaultgram/transport/` reutiliza a sessão e o cliente TDLib existentes.
- Validado com transporte simulado: upload/download multivolume, pausa, perda de resposta, interrupção de worker, recuperação sem o SQLite, divergência de journal, tombstones, integridade e concorrência. A suíte passou com 88 testes, incluindo os 59 da PoC. Ruff check e format aprovados. O teste avulso com origem esparsa de 2.000.000.017 bytes gerou volumes de 2.000.000.000 e 17 bytes, reconstruiu o catálogo em um banco novo e remontou com SHA-256 idêntico (43,70 s e pico de RSS de 27.432 KiB).
- Integração real do núcleo confirmada no terminal do usuário: `VaultGram Test OK | 9747 bytes | 3 revisões | SHA-256 idêntico`.
- Limites atuais: exclusão física remota, recuperação de arquivos sem revisão publicada, compactação e automatização de snapshots e perfil de produção ao fim daquela etapa. A garantia de deduplicação após um envio ambíguo depende de ele aparecer no histórico remoto. Contrato em `docs/CORE_API.md`.
- O núcleo persistente foi registrado no commit `c0ce022`.

## Interface desktop PySide6 (2026-12-14)
- Entrada `.venv/bin/python -m vaultgram` ou `./scripts/run.sh`. A integração ao menu do Plasma é opcional com `./scripts/install-desktop.sh`. Consulte `docs/DESKTOP.md`.
- Navegador em lista e grade, pasta, busca, favoritos, recentes, lixeira e ações em lote. Central de transferências com velocidade, ETA, volumes confirmados e comandos persistentes. Painel de detalhes exibe a integridade conhecida e o SHA-256.
- O controller usa filas separadas para operações SQLite e rede. A sessão continua restrita ao VaultGram Test. A interface usa o namespace remoto `desktop-v1` e guarda preferências e catálogo nas pastas XDG, preservando o perfil TDLib já existente. Catálogo remoto detectado em banco novo exige confirmação antes de alterações locais.
- Validação com transporte simulado: 93 testes, incluindo os 88 anteriores, inspeção de lista e grade em 1366 × 768 e 1920 × 1080, abertura em Wayland, X11 e offscreen com escala 1,5. O instalador foi executado duas vezes no mesmo XDG temporário e o launcher foi validado pelo `desktop-file-validate`. A sessão real da interface precisará ser aberta no terminal do usuário porque o perfil TDLib é somente leitura neste sandbox.
- Limites iniciais da interface: download recursivo de pastas e remoção definitiva estavam indisponíveis. Mudança de concorrência vale na próxima sessão e as chamadas TDLib continuam serializadas.
- O commit da interface ficou pendente. O Git do monorepo está somente leitura no sandbox e recusou criar `.git/index.lock`.

## Timestamps originais (2026-12-15)
- `Node` ganhou `source_created_at` e `source_modified_at` (ns UTC, `None` = desconhecido), separados de `created_at` (adição) e `modified_at` (alteração lógica). Captura única no enfileiramento (`core/fsmeta.py`, birth time via `statx`; `st_ctime` nunca é criação). Migração 4 do SQLite, campos no journal/snapshot e no manifesto (`src_created_ns`, `src_modified_ns`). Registros antigos ficam `None`; nada é retransmitido.
- Download restaura só a modificação (`os.utime`, falha tolerada). O Linux não permite gravar birth time. Lista usa a modificação original (pastas: alteração lógica); detalhes em dois grupos. Detalhes em `docs/CORE_API.md`. Suíte: 143 testes (15 novos em `tests/test_source_times.py`).

## Retomada após reinício e datas lógicas (2026-12-15)
- Causa: a assinatura da origem incluía `st_dev` (e `st_ctime`). No btrfs o `st_dev` muda a cada boot (55 → 53 no caso real), então toda retomada de upload após reiniciar falhava com `source_changed`, saía de "Em andamento" e ia para o Histórico. Nada foi apagado: o registro, o checkpoint e o volume 0 confirmado seguem no SQLite.
- Correção: assinatura = `[ino, size, mtime_ns]`; `same_source` aceita o formato antigo de 5 campos ignorando dev/ctime (transferências pendentes antigas continuam válidas). O conteúdo continua protegido pelo SHA-256 por volume. Falha nova abre a aba Histórico; texto de `source_changed` mais claro.
- `modified_at` só muda em renomear, mover, lixeira e restaurar. Abrir, baixar e favoritar preservam. Registros antigos do journal permanecem como estão.
- Suíte: 149 testes (`tests/test_resume_and_logical_dates.py`).

## Download recursivo de pastas (2026-12-15)
- Implementado `enqueue_tree_download` em `Transfers`/`VaultService`, `download_tree` em `DesktopController` e seleção de pastas/mista em `VaultWindow._download_nodes` usando um único `QFileDialog.getExistingDirectory`.
- Migração 5 adiciona `dest_root` em `transfer`; a fila existente executa cada arquivo com retomada, validação SHA-256 e restauração de `source_modified_at`. Pastas vazias são criadas sem ZIP nem buffering em memória; descendentes selecionados junto à pasta são deduplicados e itens na lixeira são ignorados.
- Segurança: validação de componentes de caminho (`safe_component`), verificação atômica de conflitos antes de criar pastas/enfileirar, bloqueio de symlinks no enfileiramento, execução e publicação (`_check_contained`).
- Suíte: 164 testes (`tests/test_tree_download.py`, 15 novos), `ruff check` e `ruff format --check` limpos.

## Escalonamento inteligente de transferências (2026-12-15)
- Migração 6 adiciona `pause_reason`, `priority` e `defer_count` em `transfer`; bancos v5 com transferências `paused` recebem `pause_reason='user'`.
- Modo padrão `"smart"` (*Fila inteligente*) e alternativo `"fifo"` (*Ordem de chegada*) em `Config`, `VaultService.set_queue_mode` e Configurações da UI (`queue_mode` em `QSettings`).
- Faixa expressa e prioridade nativa na TDLib (19.2): `Td` (`poc/tdlib_poc.py`) multiplexa chamadas concorrentes sobre um único leitor `td_receive` com `watch_file`/`wait_file` por `file_id`, e `TdlibTransport` repassa `priority` (8 para envios/downloads grandes em segundo plano, 16 padrão, 24 faixa expressa, 28 prioridade manual) para `preliminaryUploadFile` e `downloadFile` sem cancelar transmissões parciais. No modo `"smart"`, `Transfers.run_ready` mantém 1 worker expresso sob demanda (`_fast_worker`) para itens pequenos (`<= min(volume_size, 64 MiB)` e `<= 0,5x` do restante em execução) enquanto os workers regulares processam arquivos grandes.
- Fallback seguro: quando a faixa expressa não se aplica (ex.: arquivo multi-volume grande ou prioridade manual sobre outro grande), a preempção cooperativa entre volumes pausa com `pause_reason='auto'`, preserva `checkpoint`/`volume` e retoma sozinha (inclusive após reinício). Proteção anti-inanição após `MAX_DEFERRALS = 3` adiamentos; pausas manuais nunca retomam sozinhas.
- Suíte: 178 testes (`tests/test_smart_queue.py`, 14 testes), `ruff check` e `ruff format --check` limpos.

## Planejamento da exclusão definitiva (2026-12-16)
- `VaultService.plan_purge(node_ids=None)` lê uma visão transacional do SQLite. Aceita arquivos e pastas na lixeira, inclusive descendentes de pastas descartadas. `None` seleciona toda a lixeira e `[]` seleciona nada. O plano imutável informa os IDs deduplicados, contagens de arquivos, pastas e volumes identificáveis, tamanho lógico em bytes, referências compartilhadas, candidatos e impedimentos.
- A deduplicação remota usa canal e ID da mensagem. Cada candidato precisa de manifesto válido e de confirmação local de upload compatível com índice, UID, tamanho e SHA-256. Volumes usados fora da seleção são preservados, inclusive checkpoints sem manifesto. Transferências pendentes ou reexecutáveis, itens incompletos, publicações incertas e referências inválidas ou sem prova bloqueiam o plano. Um impedimento zera os candidatos de todo o lote. A recuperação por snapshot/journal pode trazer arquivos sem confirmação em `volume`. Esses arquivos ficam bloqueados até existir outra prova de propriedade.
- O plano preserva as mensagens de manifesto, journal e snapshot. Leituras de `send:`, `flight:` e `journal.remote_message_id` protegem metadados e detectam incerteza. O planejamento não executa I/O remoto nem altera registros.
- **Execução persistente em simulação (20.2).** A migração 7 guarda a intenção, o tombstone e checkpoints por mensagem. `start_purge` exige confirmação explícita, revalida e reserva um lote. `run_purge` reconcilia o journal, revalida novamente antes do tombstone e verifica a publicação pelo conteúdo e SHA-256. O lote exclui só candidatos confirmados, no canal autorizado. Cada remoção registra incerteza antes da chamada e exige consulta objetiva de ausência para concluir. `purge_status` e `purge_operations` expõem progresso e erros após reinício.
- A reserva impede mutações, a fila normal e expressa e publicações concorrentes no mesmo banco. Metadados de recuperação e volumes compartilhados ficam preservados. Mantém-se o contrato de escritor único por namespace. A interface segue pendente.

## Disponibilidade durante exclusão pendente (23.1, 2026-12-16)
- A confirmação durável do tombstone libera alterações independentes, a fila, sincronização e snapshots. Outro lote, remoção lógica e importação de revisões continuam bloqueados até concluir a exclusão. Na retomada, o executor verifica o tombstone por sua revisão original e exige recibo durável para confirmar a ausência de volumes pela TDLib.

## Integração da exclusão com a TDLib (20.3a, 2026-12-16)
- No perfil privado VaultGram Test, uma sessão com opt-in explícito pode consultar um ID final via `getMessages` e remover só o volume autorizado pelo executor. A política exige identidade exata, confirmação de permissão para todos e `deleteMessages` individual com `revoke=true`. O padrão mantém essa capacidade desabilitada.
- A migração 8 grava o recibo positivo da TDLib por mensagem. Uma ausência isolada depois de tentativa incerta, inclusive após reinício, não confirma a remoção. A TDLib 1.8.72 pode reaplicar a exclusão otimista pelo binlog. Uma nova presença permite revalidar e tentar de novo. Stubs e transporte simulado cobrem a integração. A validação na conta real segue pendente.

## Interface da exclusão definitiva (20.3b, 2026-12-16)
- A Lixeira ganhou ações para seleção e esvaziamento, confirmação irreversível com as contagens do plano e mensagens de impedimento. O controller carrega pendências ao abrir, lê os checkpoints no worker local e reserva, executa e retoma no worker de sessão. Durante uma reserva, a interface bloqueia mutações e comandos da fila e informa o motivo, inclusive fora da Lixeira.
- O desktop continua abrindo a TDLib com a exclusão desabilitada. A interface informa isso e não inicia reservas. O fluxo completo foi exercitado em offscreen com transporte simulado, incluindo retorno perdido e retomada após reabertura.

## Identificação de volumes órfãos (20.4, 2026-12-16)
- `VaultService.plan_orphans()` classifica evidência local em uso, recuperável, descartável ou incerta no canal e namespace do catálogo. Deduplica pelo ID da mensagem no canal e totaliza bytes por classe. Referências sem ID ou com tamanho divergente ficam fora dos totais.
- Descarte exige cancelamento terminal e prefixo de checkpoints íntegro, sem vínculo com manifestos, histórico, retomada ou exclusão pendente. Uma publicação incerta ou evidência incompleta impede promover o volume a descartável. O plano entrega `PurgeVolume` como prova local para futura revalidação. A remoção física de órfãos segue pendente.

## Retenção automática da lixeira (21.1, 2026-12-16)
- A retenção vence após 30 dias completos a partir de `trashed_at` em Unix UTC. Descendentes herdam o prazo da pasta e conservam um prazo próprio posterior. Uma subárvore só entra inteira quando todos os seus itens estiverem vencidos. Ramos elegíveis continuam sendo analisados quando outro ramo estiver impedido.
- O controller verifica na abertura e a cada hora pelo worker existente. A migração 9 marca lotes automáticos para retomar no reinício sem confundi-los com lotes manuais. O prazo é revalidado na reserva e antes do tombstone. A sessão TDLib padrão permanece desabilitada para exclusão e não cria reservas. A contagem regressiva visual e a limpeza de órfãos ficam fora desse fluxo.

## Contagem regressiva da lixeira (21.2, 2026-12-16)
- Lista, grade e detalhes exibem os prazos do núcleo, com tooltip UTC e estados de vencimento, impedimento e exclusão pendente. O controller lê o plano dos itens vencidos no worker local. O polling existente atualiza a apresentação. A interface indica quando a exclusão automática está desabilitada.

## Consolidação das regressões (23.5, 2026-12-16)

**Resultado consolidado:** 348 testes passaram com `QT_QPA_PLATFORM=offscreen` em ambiente isolado. A abertura simulada passou em 1366 × 768. `ruff check`, `ruff format --check` e `git diff --check -- .` passaram. A execução não revelou regressões que exigissem alterações no código.

Limites operacionais atuais:

- A execução real de exclusões segue desabilitada no desktop. Um tombstone sem confirmação bloqueia a fila e as mutações. Depois do tombstone confirmado, volumes sem prova de ausência permanecem pendentes e o trabalho independente pode prosseguir.
- A limpeza de órfãos é manual e executável em simulação. Depende de histórico suficiente, canal dedicado e escritor único. Metadados de outro namespace ou referência inconclusiva impedem a remoção. O perfil de produção ainda aguarda validação operacional controlada.
- Uploads legados com evidência apenas parcial exigem novo enfileiramento. Publicações ambíguas aguardam prova da tentativa. Downloads dependem de descritores, `/proc/self/fd` e hard links no Linux. Windows segue pendente. Um diretório aberto pode ser movido pelo sistema entre verificações.

Validação manual futura, em armazenamento de teste descartável e com dados sintéticos:

- [ ] Exercitar provisionamento e recuperação do catálogo, troca de perfil e isolamento dos caches e catálogos com escritor único.
- [ ] Interromper e retomar upload multivolume após reiniciar em Btrfs. Verificar SHA-256 e referências. Exercitar faixa expressa e cancelamento independente, inclusive com dois downloads do mesmo documento.
- [ ] Em KDE/Wayland, testar downloads individual e recursivo com conflito, substituição do destino, reinicialização, SHA-256 e restauração de `mtime`.
- [ ] Exercer os fluxos não destrutivos de lixeira e inventário em canal privado de teste. Reservar qualquer ensaio de exclusão real para validação futura autorizada em canal descartável. Conferir tombstone, recibo, retomada e preservação de volumes referenciados.

## Importação do Telegram (24, 2026-12-16)

- **Novo → Importar do Telegram** abre uma origem explícita por `@usuário` público ou ID conhecido, com lista paginada, busca, seleção múltipla, pasta virtual e confirmação. A fila do perfil ativo copia os documentos na TDLib e mostra progresso e falhas na central de transferências.
- A migração 12 persiste o plano e a integridade. Cópias, manifestos e journal preservam referências finais ao canal dedicado. Uma legenda por item e os recibos da fila permitem retomar sem repetir uma publicação incerta. O núcleo valida manifestos v1 de conjuntos, copia só os volumes referenciados e preserva seus hashes. O payload dos documentos permanece no Telegram.
- Documentos avulsos mantêm SHA-256 desconhecido até a primeira leitura completa. O catálogo e o journal registram o hash inicial separadamente da verificação em downloads seguintes. A data da mensagem fica separada dos timestamps originais. Proteções do Telegram e bloqueios de exclusão física seguem aplicados.
- Fluxo documentado na TDLib 1.8.72 e exercitado com stubs e transporte simulado. A suíte offscreen passou com 358 testes, incluindo 10 novos. Ruff e `git diff --check -- .` passaram. Origens restritas, documentos sem tamanho confirmado e manifestos legados da PoC ficam fora do fluxo. [Contrato de importação](docs/CORE_API.md#importação-do-telegram)

## Limpeza de volumes órfãos (23.4, 2026-12-16)
- A manutenção em Configurações consulta o inventário local e, em simulação habilitada, pede confirmação explícita. Usa a reserva e os checkpoints do executor existente, sem tombstone. Cada candidato exige nova prova local e verificação dos metadados remotos. Namespace adicional no mesmo canal impede o lote.
- A retomada preserva confirmações incertas e permite operações independentes entre tentativas. Perfis TDLib de teste e produção têm apenas consulta, sem limpeza automática.

## Destinos de download (23.3, 2026-12-16)
- A migração 11 vincula downloads ao diretório pai e ao parcial privado. Criação recursiva, montagem e publicação usam descritores no Linux. A publicação usa o mesmo arquivo já verificado e restaura o `mtime` antes do link. Retomadas preservam o prefixo SHA-256 válido e a fila rejeita substituições detectadas no caminho.

## Integridade de transferências e retomada (23.2, 2026-12-16)
- A migração 10 guarda SHA-256 da origem e hashes por volume antes de publicar. O worker revalida a origem se o `ctime` mudar, compara os bytes preparados com os hashes e preserva referências confirmadas. Envios legados com hashes parciais e sem impressão digital integral exigem novo enfileiramento.
- Com todos os volumes confirmados, o manifesto preparado permite terminar a publicação e gravar o journal mesmo após perder acesso à origem. Falha antiga com a mesma legenda mantém a publicação incerta.
- A TDLib mantém operações em arquivos distintos concorrentes. Downloads do mesmo `file_id` coordenam cancelamento e uso do cache. O histórico preserva autorizações ativas e os downloads usam o cache do perfil aberto.

## Configuração e isolamento de produção (22.1, 2026-12-16)
- `StorageIdentity` centraliza ambiente, canal, namespace e versão do protocolo. O SQLite vincula catálogo, fila, checkpoints e lotes à identidade completa. A tupla legada com três campos é promovida à versão 1 quando coincide com o perfil solicitado.
- `load_storage_profile` preserva `test_chat.json` e os caminhos de teste. Produção usa `production/storage.json` e diretórios próprios para credenciais, chave, sessão, cache e catálogo. A TDLib valida ID e privacidade do canal, independentemente do título. O desktop continua selecionando teste. Exclusão física em produção permanece desabilitada. A integração foi exercitada com stubs, sem criar o canal definitivo.

## Provisionamento e recuperação de produção (22.2, 2026-12-16)
- `ProductionSetup` registra a intenção em `production/setup.db`, vinculada à conta autenticada. A criação grava a marca de reconciliação antes do envio. Retomar uma resposta perdida exige indicar um canal com essa marca e nunca reenvia a criação.
- O gateway TDLib só inspeciona IDs indicados, valida canal privado, proprietário, permissões e ausência de expiração nativa. O marcador remoto `storage` vincula a identidade v1. A descoberta apresenta as identidades válidas para seleção explícita. A recuperação usa o journal e snapshots existentes, prepara o banco separadamente e instala sem sobrescrever. O desktop segue no teste e a exclusão física real permanece bloqueada.

## Armazenamento de produção no desktop (22.3, 2026-12-16)
- Configurações mostra a identidade ativa e integra criação, descoberta por IDs, seleção, recuperação e retomada de `ProductionSetup`. O painel e o controller são reutilizáveis. O worker de sessão executa as operações remotas e o worker local acompanha as fases persistidas. Uma resposta perdida exige reconciliar a marca do canal antes de continuar.
- O controller confirma que a fila e o catálogo permitem encerrar a sessão antes de trocar de perfil. A preferência só muda após validação da sessão de destino. Se ela falhar, o controller tenta reabrir o perfil anterior. Teste e produção preservam seus arquivos e credenciais separados. A exclusão real continua desabilitada. Fluxo validado por simulação.

## Pausa e cancelamento
- A interface desktop foi validada pelo usuário no Nobara/KDE com sessão real. No upload de 19,6 GiB, os controles gravavam o comando no SQLite, mas o worker só o lia depois de retornar do envio síncrono de um volume. O download tinha a mesma limitação.
- O loop da TDLib agora consulta o comando durante a espera. Uploads usam `preliminaryUploadFile` e `cancelPreliminaryUploadFile`; downloads usam `cancelDownloadFile`. A confirmação final de `sendMessage` continua sendo aguardada quando a publicação já começou. Os checkpoints confirmados continuam válidos. A view SQLite `orphan_volume` registra referências ou candidatos de uploads cancelados, sem remover mensagens.
- Os estados Pausando e Cancelando permanecem até que a interrupção seja confirmada. Se a TDLib não confirmar o comando, a tarefa mostra falha de interrupção e a intenção fica persistida para a reabertura da sessão. A suíte passou com 107 testes, incluindo os 93 anteriores. Ruff e o smoke offscreen passaram. A correção ainda precisa de validação real no VaultGram Test após reiniciar a instância atual.

## Recuperação da fila persistente
- A espera pelo ID final de uma publicação podia manter o worker e o lock da TDLib por até uma hora, inclusive após o reenvio de trabalho recuperado. Um volume com todos os bytes transmitidos ainda podia ter zero confirmações.
- O SQLite registra o envio antes da publicação. Na reabertura, a fila reconcilia os trabalhos interrompidos por legenda no VaultGram Test e reaproveita IDs finais confirmados. Ausência no histórico mantém o envio em tentativa posterior e libera os outros trabalhos. A busca e as esperas pela confirmação são limitadas a 20 s por operação. Bancos anteriores preservam o catálogo, a sessão e os volumes confirmados.
- Validação simulada com 110 testes aprovados, incluindo os 107 anteriores. Para validar a recuperação real, feche a instância em execução e reabra com `./scripts/run.sh`. Preserve o SQLite e a sessão existentes.

## Identidade visual VaultGram Navy (25.1)
- A paleta oficial é fixa nos widgets Qt, inclusive em instalações com uma preferência de tema antiga. Os tokens ficam em `src/vaultgram/ui/theme.py`. A especificação de cores para reutilização em outros ambientes está em [Desktop](docs/DESKTOP.md#identidade-visual-vaultgram-navy).

## Acabamento da interface desktop (25.2)
- A barra de arquivos separa ações e visualização quando a largura disponível diminui, inclusive com os detalhes abertos. A central e o painel de transferências preservam espaço para ações e progresso. Nomes longos em seletores, listas e no painel usam dicas com o valor completo.

## Ajustes visuais pontuais
- O estado vazio calcula a altura do texto auxiliar na largura efetiva do layout. Os seletores usam a mesma paleta dos botões e seta vetorial. Os títulos de pasta quebram linha, e os breadcrumbs visíveis só abreviam quando o espaço real é insuficiente.
- Validação de widgets em Wayland com os temas claro e escuro em 990 × 640, 1366 × 768 e 1920 × 1080. Nenhuma sessão do Telegram foi aberta.

## Navegação pelo mouse
- Os botões laterais Voltar e Avançar usam o histórico existente em qualquer área da janela principal. A navegação ocorre na soltura do botão e respeita menus, diálogos e os limites do histórico. Alt+Left e Alt+Right mantêm as mesmas ações.

## Seleção por retângulo
- A lista inicia o retângulo Qt apenas em espaço vazio, inclusive abaixo dos arquivos. A faixa seleciona linhas completas em tempo real e acompanha a rolagem pelas bordas. Ctrl alterna os itens dentro da faixa e Shift acrescenta itens à seleção inicial. Arrastes iniciados sobre uma linha continuam no fluxo nativo da lista.

## Drag-and-drop interno
- `FileModel` expõe `INTERNAL_MIME` (`application/x-vaultgram-nodes`) com `MoveAction` para arraste individual e múltiplo em lista e grade, preservando a seleção por retângulo e o upload externo do Dolphin (`CopyAction`).
- `FileTable`, `FileGrid`, `BreadcrumbButton` e `DropTargetButton` (incluindo "Meu Drive" na barra lateral e no breadcrumb) destacam destinos válidos, exibem feedback contextual, cancelam destaque com `Esc` e bloqueiam movimentos para a própria pasta, arquivos ou destinos sem mudança.
- A movimentação reutiliza `controller.change([Change(..., "move", ...)])` sem retransmissão de volumes; conflitos de nome e ciclos seguem protegidos pelo catálogo SQLite. Validado com transporte simulado em `tests/test_desktop_drag_drop.py` (118 testes aprovados, sem sessão real do Telegram).
- Pós-validação manual: centralizado `EmptyState.note` com `AlignHCenter`, substituído o arraste de linha inteira por pixmap compacto em `startDrag` (`build_drag_pixmap`), e ampliado o `eventFilter` da navegação lateral para `windowHandle()` e `Key_Back`/`Key_Forward` (com diagnóstico opcional `VAULTGRAM_MOUSE_DEBUG=1`).

## Organização da central de transferências
- `TransferPage` (`src/vaultgram/ui/pages.py`) e `TransferModel` (`src/vaultgram/ui/models.py`) agora organizam os 9 estados reais do núcleo em três abas (`QTabBar`): **Em andamento** (padrão, com contagem de itens não finalizados), **Concluídas** (`done`) e **Histórico** (`cancelled`, `failed`).
- A classificação e a contagem atualizam automaticamente a cada `update_progress`, com estados vazios específicos por aba e preservação dos controles de pausa, retomada/`Tentar novamente` e cancelamento.

## Detalhamento real das transferências
- `TransferStatus` (`src/vaultgram/core/contracts.py`) expõe `stage`, `stage_detail` e `stage_determinate` (mantidos em memória por `Transfers` em `src/vaultgram/core/transfers.py`, sem alterar os 9 estados operacionais nem o esquema SQLite).
- O núcleo emite etapas reais observáveis em upload (`preparing`, `preparing_volume`, `confirming_volume`, `uploading_volume`, `publishing_manifest`, `updating_catalog`, `done`) e download (`reading_manifest`, `verifying_checkpoint`, `downloading_volume`, `assembling`, `verifying_sha256`, `finalizing`, `done`).
- A UI exibe percentual real, velocidade e ETA apenas em etapas determinadas; etapas não quantificáveis usam barra indeterminada com texto explicativo.
- Pós-validação (Prompt 16.1): `TransferProgressDelegate` passou a desenhar texto (com 1 casa decimal abaixo de 10% e acima de 99%) separado acima de uma barra limpa (`54 px` de altura), cabeçalho da coluna 4 alterado para `Vol. concl.` com tooltip, resumo superior distingue `em execução` de `aguardando na fila` e `pausadas`, e `DropView.dragEnterEvent` passou a aceitar `INTERNAL_MIME` na entrada da view para que `dragMoveEvent` e `dropEvent` funcionem sobre pastas da listagem em lista e grade.

## Painel inferior expansível de transferências
- `TransferDrawer` (`src/vaultgram/ui/pages.py`) substitui o indicador de transferências do rodapé por uma barra clicável que expande suavemente (200 ms) para cima em até 35% da altura da janela, sem sair da página/pasta atual.
- Exibe somente transferências não finalizadas (atualizadas em-place sem reconstruir widgets), com progresso determinado/indeterminado, controles individuais (`Pausar`, `Retomar`/`Tentar novamente`, `Cancelar`) sincronizados com `TransferPage`, e botão `Ver todas as transferências`. Corrigido `_DrawerRow` (Prompt 17.1) para dar `Expanding` + stretch ao nome do arquivo com elisão responsiva e tooltip completo. Validado com 128 testes aprovados (sem sessão real do Telegram).

## Auditoria de segurança (2026-12-14)
Detalhes e evidências em `docs/SECURITY.md`. Resumo: sessão real ativa (3 interações, depois 0); banco TDLib cifrado; conexão só ao Telegram; nenhum segredo no Git. Corrigido: permissões frouxas (agora 0700/0600 + umask 077), log do TDLib nível 0, descarte de updates de outros chats, remoção do PoC antigo que aceitava qualquer chat, `Policy` no transporte (escrita só no canal permitido; sem apagar/editar). Novo: `validate logout`. Contrato para o próximo agente: toda nova operação do TDLib exige entrada explícita em `policy.py` e teste.

## Bug de autenticação corrigido (2026-12-14)
- Sintoma: `validate login` travava sem saída. Causa raiz: o TDLib não emite nenhum evento (nem `authorizationStateWaitTdlibParameters`) até receber a 1ª requisição; `authenticate()` esperava esse estado antes de enviar algo. Reproduzido com `tdjson` real (receive sem enviar → `None`; após `getOption` → estados chegam).
- Defeito irmão: erros de requisições de login (`PHONE_CODE_INVALID`, `API_ID_INVALID`...) eram descartados em silêncio. Agora são exibidos (só código e mensagem do TDLib) e códigos/senha errados pedem de novo.
- Correção: `Td.__init__` envia `getOption version` para iniciar o cliente; `authenticate()` imprime estados/conexão com flush, usa timeout por estado (60 s) e erra com `AuthError` citando último estado e conexão. `Td` aceita `backend=` para testes (`tests/fake_tdjson.py` imita o TDLib: mudo até a 1ª requisição).
- Prova: sem o kick-start, 5 testes de `tests/test_auth.py` falham; com ele, 22 testes passam. Com o TDLib real e suas credenciais (nada impresso), o programa chegou ao prompt de telefone, sem enviar nada.

## Como executar (no SEU terminal, na pasta `VaultGram`)
```
.venv/bin/python -m vaultgram.poc.validate setup           # api_id (visível) + api_hash (sem eco) -> ~/.config/vaultgram/credentials.json 0600
.venv/bin/python -m vaultgram.poc.validate login           # telefone, código, 2FA; sessão persiste
.venv/bin/python -m vaultgram.poc.validate create-channel  # cria canal privado "VaultGram Test" após você digitar 'sim'
.venv/bin/python -m vaultgram.poc.validate validate        # funcional em 2 processos (reinício real)
.venv/bin/python -m vaultgram.poc.validate bench           # ~100 MiB; upload e download em processos separados
```
Obter credenciais: entre em https://my.telegram.org com seu telefone, "API development tools", crie um app (nome/short name livres, plataforma Desktop). Copie `api_id` e `api_hash` direto para o prompt do `setup`.
`validate`/`bench` só usam o chat em `~/.config/vaultgram/test_chat.json`; não listam nem leem outros chats. Testes: `.venv/bin/pytest -q && .venv/bin/ruff check src tests`.

## Resultados reais
- **Validação funcional (`validate.json`, `all_ok: true`):**
  - Sessão persistida: `0` interações antes e após reinício.
  - Upload único (256 KiB): `1.01 s`, `pending_id=1048577` (`messageSendingStatePending`) → `final_id=2097152`, `uploaded_flag=true`, progresso monotônico (7 eventos).
  - Busca imediata e após reinício: `searchChatMessages` encontrou na 1ª tentativa (`0.46 s` / `0.25 s`).
  - Manifesto JSON: enviado, encontrado via `searchChatMessages` e baixado idêntico antes e após reinício (`1.02 s` / `0.22 s`).
  - Download por `(chat_id, message_id)` (`1.14 s`) e por `remote_id` (`0.0 s`, hit do cache local do TDLib): SHA-256 igual.
  - Multi-volume (1.000.003 B em 6 volumes de 200.000 B + manifesto): upload em `5.56 s`, download + remontagem após reinício em `2.69 s`, SHA-256 igual.
- **Benchmark 100 MiB (`bench.json`, 104.857.600 B, processos separados):**
  - **Upload:** `18.99 s`, média **5.27 MiB/s**, 1602 eventos monotônicos de progresso, RAM baseline `66.3 MiB` → após upload `76.2 MiB` (pico `76.6 MiB`).
  - **Download:** `11.1 s`, média **9.01 MiB/s**, 1601 eventos monotônicos, RAM `72.4 MiB` (pico `73.6 MiB`), `sha256_equal: true`.
  - Limitação observada: `downloadFile` retorna o arquivo no cache `tdlib_files` (cópia adicional para destino final se não mover/limpar).

## Segurança (revisado)
- Segredos e dados ficam fora do repo (`~/.config/vaultgram` 0700, `~/.local/share/vaultgram` 0700, arquivos 0600). `.gitignore` cobre `.venv`, `credentials.json`, `*.key`, `results/`, `poc_work/`, `*.vol`, `*.part`, `.directory`.
- Nenhum arquivo rastreado contém segredos; resultados gravam só contagens, tempos e IDs de mensagem do canal de teste (sem telefone, hash, código ou chave).
- `AGENTS.md` é um arquivo local do projeto. Desde `c0ce022`, o Git rastreia `GEMINI.md` e cinco links em `.agents/rules/`. Todos resolvem nesta máquina e usam caminhos absolutos para fora do checkout. Em outra conta ou máquina, os destinos precisam existir nesses caminhos. Os links e seus destinos foram preservados.
- Isolamento do Git (NÃO executado, aguarda sua autorização). Opção recomendada: `git subtree split --prefix=VaultGram -b vaultgram-only` no monorepo e depois `git clone --branch vaultgram-only ../ ~/Desktop/Yuri/Projects/VaultGram-repo`: preserva o histórico e não altera o pai. Alternativa: `git init` dentro de `VaultGram` + `git rm -r --cached VaultGram` no pai (altera o pai; evitar sem backup).

## Decisões
- `libtdjson.so` oficial (TDLib 1.8.72, commit `13dc0eb1222c037858df722cb0141ec436bb23b2`) via `ctypes` (`tdjson_ctypes.py`), sem pacote `tdjson` de terceiros. Chat de teste = canal privado dedicado; `Policy` deny-by-default no transporte.
- Referência persistente = `(chat_id, message_id)` final; ID temporário nunca é salvo. Legenda imutável `VG1 {...}` por volume; renomear/mover só altera o catálogo.
- Catálogo remoto = snapshot + journal + manifestos em chat dedicado.
- Repo git é o monorepo `../`; `AGENTS.md` local substituiu o symlink do global (o global segue valendo).

## Continuação
1. Abra a interface com a sessão existente do VaultGram Test e valide os diálogos do Plasma e o arrastar e soltar físico no Dolphin.
2. Valide o uso de disco durante a retomada de um arquivo acima de 2 GB no TDLib.
3. Defina o protocolo de exclusão física e a coleta de órfãos com autorização verificável antes de acrescentar qualquer permissão de remoção de mensagens.

## Regras críticas para IAs
Nunca expor/commitar segredos ou sessões; nunca ler chats não escolhidos nem alterar grupos existentes; commitar só caminhos de `VaultGram/`.

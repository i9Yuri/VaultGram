# PROJECT_CONTEXT: VaultGram

## Visão geral
App desktop pessoal (Nobara/KDE, uso local e privado) que usa a conta Telegram do dono como backend de armazenamento, estilo Drive. Stack: Python 3.14, PySide6, TDLib 1.8.72 oficial compilada localmente (`libtdjson.so` via `ctypes`), SQLite, pytest, ruff.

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
- Limites atuais: exclusão física remota, recuperação de arquivos sem revisão publicada, compactação e automatização de snapshots e perfil de produção. A garantia de deduplicação após um envio ambíguo depende de ele aparecer no histórico remoto. Contrato em `docs/CORE_API.md`.
- O núcleo persistente foi registrado no commit `c0ce022`.

## Interface desktop PySide6 (2026-12-14)
- Entrada `.venv/bin/python -m vaultgram` ou `./scripts/run.sh`. A integração ao menu do Plasma é opcional com `./scripts/install-desktop.sh`. Consulte `docs/DESKTOP.md`.
- Navegador em lista e grade, pasta, busca, favoritos, recentes, lixeira e ações em lote. Central de transferências com velocidade, ETA, volumes confirmados e comandos persistentes. Painel de detalhes exibe a integridade conhecida e o SHA-256.
- O controller usa filas separadas para operações SQLite e rede. A sessão continua restrita ao VaultGram Test. A interface usa o namespace remoto `desktop-v1` e guarda preferências e catálogo nas pastas XDG, preservando o perfil TDLib já existente. Catálogo remoto detectado em banco novo exige confirmação antes de alterações locais.
- Validação com transporte simulado: 93 testes, incluindo os 88 anteriores, inspeção de lista e grade em 1366 × 768 e 1920 × 1080, abertura em Wayland, X11 e offscreen com escala 1,5. O instalador foi executado duas vezes no mesmo XDG temporário e o launcher foi validado pelo `desktop-file-validate`. A sessão real da interface precisará ser aberta no terminal do usuário porque o perfil TDLib é somente leitura neste sandbox.
- Limites da interface: download recursivo de pastas e remoção definitiva ficam indisponíveis. Mudança de concorrência vale na próxima sessão e as chamadas TDLib continuam serializadas.
- O commit da interface ficou pendente. O Git do monorepo está somente leitura no sandbox e recusou criar `.git/index.lock`.

## Pausa e cancelamento
- A interface desktop foi validada pelo usuário no Nobara/KDE com sessão real. No upload de 19,6 GiB, os controles gravavam o comando no SQLite, mas o worker só o lia depois de retornar do envio síncrono de um volume. O download tinha a mesma limitação.
- O loop da TDLib agora consulta o comando durante a espera. Uploads usam `preliminaryUploadFile` e `cancelPreliminaryUploadFile`; downloads usam `cancelDownloadFile`. A confirmação final de `sendMessage` continua sendo aguardada quando a publicação já começou. Os checkpoints confirmados continuam válidos. A view SQLite `orphan_volume` registra referências ou candidatos de uploads cancelados, sem remover mensagens.
- Os estados Pausando e Cancelando permanecem até que a interrupção seja confirmada. Se a TDLib não confirmar o comando, a tarefa mostra falha de interrupção e a intenção fica persistida para a reabertura da sessão. A suíte passou com 107 testes, incluindo os 93 anteriores. Ruff e o smoke offscreen passaram. A correção ainda precisa de validação real no VaultGram Test após reiniciar a instância atual.

## Recuperação da fila persistente
- A espera pelo ID final de uma publicação podia manter o worker e o lock da TDLib por até uma hora, inclusive após o reenvio de trabalho recuperado. Um volume com todos os bytes transmitidos ainda podia ter zero confirmações.
- O SQLite registra o envio antes da publicação. Na reabertura, a fila reconcilia os trabalhos interrompidos por legenda no VaultGram Test e reaproveita IDs finais confirmados. Ausência no histórico mantém o envio em tentativa posterior e libera os outros trabalhos. A busca e as esperas pela confirmação são limitadas a 20 s por operação. Bancos anteriores preservam o catálogo, a sessão e os volumes confirmados.
- Validação simulada com 110 testes aprovados, incluindo os 107 anteriores. Para validar a recuperação real, feche a instância em execução e reabra com `./scripts/run.sh`. Preserve o SQLite e a sessão existentes.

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

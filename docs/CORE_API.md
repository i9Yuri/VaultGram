# Contrato interno do núcleo v1

A interface recebe um `VaultService` e converte os tipos de `vaultgram.core.contracts` em modelos e sinais Qt. Os objetos públicos são dataclasses imutáveis com IDs estáveis. `None` representa a raiz. Datas do catálogo são Unix em nanossegundos. `next_retry_at` e `blocked_until` são Unix em segundos.

| Operação | API |
|---|---|
| Sessão | `vaultgram.transport.tdlib.open_test_session(prompt=..., report=...)` abre uma sessão autenticada e retorna um `Transport` dentro de um contexto. `prompt(kind)` recebe `phone`, `code` ou `password` e retorna o valor por um canal privado da interface. Sem callback, a abertura exige a sessão preexistente. `report(str)` recebe estados e erros sanitizados. Ao sair, o cliente fecha e preserva a sessão. |
| Configuração | `VaultService(database, transport, Config(chat_id, namespace, environment, volume_size, concurrency, attempts, queue_mode))`. Cada banco fica vinculado ao ambiente, canal e namespace. Preserve o namespace para reconstrução. O volume máximo é 2.000.000.000 bytes. A fila aceita de um a quatro workers, padrão um, e `queue_mode` `"smart"` (padrão) ou `"fifo"`. O adaptador TDLib serializa chamadas ao cliente. |
| Leitura | `get(id)`, `list(parent_id=None)`, `search(text, limit=100)`, `favorites()`, `recents(limit=50)`, `trash()`. A busca FTS5 usa prefixos de termos, com normalização de acentos pelo SQLite. |
| Mutações | `mkdir(name, parent_id=None)` retorna o ID. `change([Change(id, action, value), ...])` aplica um lote atômico para `rename`, `move`, `trash`, `restore`, `favorite` e `open`. A lixeira preserva a posição original. Restaure a pasta ancestral antes de restaurar um descendente que tenha sido enviado separadamente à lixeira. |
| Remoção do catálogo | `purge(id, confirm=True)` exige um objeto na lixeira, verifica transferências ativas na subárvore e publica um tombstone no próximo `sync()`. A remoção física de mensagens e a coleta de volumes órfãos continuam pendentes. |
| Transferências | `enqueue_upload(path, parent_id=None, name=...)`, `enqueue_directory(path, parent_id=None)`, `enqueue_download(id, dest)`, `enqueue_tree_download(node_ids, dest_dir)`. Diretórios são enfileirados como uma árvore atômica, inclusive pastas vazias. O destino de download exige um diretório pai existente; o download recursivo valida os nomes do catálogo, deduplica descendentes, ignora itens na lixeira e persiste `dest_root`. |
| Execução | `run_ready()` processa os itens elegíveis e tenta sincronizar o journal ao final. O chamador agenda a próxima chamada a partir de `progress()`. `pause(tid)`, `resume(tid)`, `cancel(tid)` e `prioritize(tid)` registram comandos persistentes; `set_queue_mode(mode)` alterna `"smart"` e `"fifo"`. As projeções `pausing` e `cancelling` representam uma solicitação ativa à TDLib. A fila preserva volumes confirmados e registra candidatos a órfãos de uploads cancelados na view `orphan_volume`. |
| Progresso | `transfer(tid)`, `progress()` e `events()`. Progresso inclui bytes confirmados e amostras durante a transferência, velocidade atual e média em bytes por segundo e ETA estimado em segundos. O agregado cobre itens ativos. `events()` drena até 1.024 amostras e transições. Use `progress()` para atualizar a visão completa. |
| Catálogo remoto | `sync()` publica o journal pendente e retorna o número de revisões publicadas. `snapshot()` sincroniza e publica o estado. `recover()` retorna a quantidade de revisões novas aplicadas. Cada sessão verifica a cadeia remota antes da primeira publicação. Em um banco novo destinado a um namespace existente, chame `recover()` antes de escrever. |

Execute sessão, `run_ready()`, enfileiramento de diretórios, `sync()`, `snapshot()` e `recover()` fora da thread gráfica. A fila usa `queued`, `running`, `paused`, `retry`, `failed`, `done` e `cancelled`. `done` confirma o arquivo local ou o manifesto e o registro durável no SQLite. Para confirmar a publicação da organização, aguarde o retorno de `run_ready()` com sincronização ou chame `sync()`. Uma falha de sincronização preserva as revisões pendentes. O adaptador pode projetar mudanças do catálogo lendo os resultados das operações e atualizando seu modelo.

Erros esperados são `VaultError(code, message, retry_after=None)`. Os códigos incluem `name_conflict`, `invalid_state`, `confirmation_required`, `busy`, `source_changed`, `destination_exists`, `destination_busy`, `destination_conflict`, `invalid_destination`, `unsafe_destination`, `remote_missing`, `remote_identity`, `integrity`, `catalog_conflict`, `not_found`, `auth_required`, `forbidden`, `network` e `flood_wait`. Após `FLOOD_WAIT`, o relógio remoto persistido também bloqueia tentativas iniciadas por `resume()`.

## Extensões usadas pelo desktop

- `TransferStatus` inclui o nome atual do nó, `volumes_done`, `total_volumes`, `pause_reason` (`"user"` ou `"auto"`), `priority` e `auto_resumed`. `QueueProgress.pending_changes` conta as revisões locais por publicar.
- Escalonamento (`queue_mode="smart"`): seleciona por `(priority > 0, -priority, defer_count >= 3, bytes_restantes, id)`. Para transferências pequenas (`<= min(volume_size, 64 MiB)` e pelo menos 2× menores que a transferência em andamento) enquanto workers regulares processam arquivos grandes, 1 faixa expressa executa imediatamente em paralelo usando prioridade nativa da TDLib (`24` ou `28` vs `8`) sem cancelar o volume grande em curso. Como fallback para itens maiores ou com a faixa expressa ocupada, a preempção cooperativa ocorre na fronteira segura antes de um volume não confirmado, sem `flight:` pendente, exigindo `bytes_restantes > volume_size` (ou `checkpoint == 0`) e `candidato_restante * 2 <= bytes_restantes` (ou prioridade manual maior). Após 3 adiamentos (`MAX_DEFERRALS`), transferências grandes avançam ao menos um volume antes de novas preempções. Pausas manuais nunca são retomadas automaticamente.
- `file_facts(id)` fornece a quantidade de volumes no manifesto e indica se o banco atual registra um download concluído com verificação.
- `requires_initial_recovery()` consulta a presença de um catálogo remoto em banco novo. A operação permite apresentar a confirmação de recuperação antes da primeira escrita. `run_ready(stop_requested=...)` permite parar de iniciar trabalhos ao fechar a janela.

## Timestamps originais

`Node` separa quatro instantes, todos em Unix nanossegundos UTC: `source_created_at` (criação original), `source_modified_at` (modificação original), `created_at` (adição ao VaultGram) e `modified_at` (última alteração lógica: renomear, mover, lixeira e restauração; abrir, baixar e favoritar preservam `modified_at`). `None` nos dois primeiros significa desconhecido ou indisponível, nunca uma data inventada.

- Captura: `enqueue_upload` lê `st_mtime_ns` e o birth time (via `statx(2)`, `vaultgram.core.fsmeta`) uma única vez, antes do processamento. Retomadas, reenvios e reconciliações não os relêem nem os sobrescrevem. `st_ctime` nunca é usado como criação. Sem suporte do kernel ou do sistema de arquivos, a criação fica `None`.
- Persistência: migração 4 do SQLite (`ALTER TABLE ... ADD COLUMN`, transacional, controlada por `user_version`, sem tocar no journal). Os instantes seguem no registro do journal e no snapshot, e no manifesto (`src_created_ns`, `src_modified_ns`, chaves ignoradas por versões anteriores). Registros antigos sem os campos herdam do manifesto, se houver, e nunca apagam um valor já conhecido. Divergência entre registro e manifesto é falha de integridade. Arquivos enviados antes desta versão ficam com `None` e não são reenviados nem republicados.
- Download: após validar o SHA-256 e antes de publicar o destino, `os.utime` restaura a modificação original, se conhecida. O Linux não oferece API para gravar o birth time, então a criação não é restaurada. Falha ao gravar o timestamp não invalida o download.

## Garantias de armazenamento

- SQLite usa WAL, chaves estrangeiras, índice único por nome normalizado entre irmãos ativos, FTS5 e migrações por `user_version`. Um lock exclusivo protege cada banco local. Use um único escritor por namespace, inclusive entre máquinas. A reconciliação rejeita históricos divergentes.
- Cada volume é preparado em blocos de 1 MiB. O SHA-256 do volume e o do original são apurados na mesma leitura. Uma confirmação grava o ID final e o checkpoint juntos. Uma referência já salva é reutilizada. Se o retorno se perder, a tentativa seguinte procura uma legenda idêntica no canal. A eliminação de duplicatas depende da visibilidade do envio no histórico do Telegram.
- Downloads verificam os hashes dos volumes e do arquivo inteiro. O arquivo parcial fica no diretório do destino. Cada checkpoint é sincronizado no disco e conferido na retomada. O destino final é criado atomicamente com hard link local, com falha segura se já estiver ocupado. Use um filesystem que suporte hard links.
- Manifestos, alterações e snapshots são documentos JSON v1 imutáveis. A legenda vincula o conteúdo por SHA-256. O journal contém as imagens finais dos objetos alterados e encadeia cada revisão ao token anterior. A reconstrução aplica o último snapshot e as revisões seguintes em ordem. Sem snapshot, aplica o journal desde a primeira revisão. A recuperação de metadados não baixa todos os volumes. Falhas de volume são identificadas no download.
- O metadata JSON tem limite de 16 MiB por documento. Snapshots são solicitados pela aplicação. A publicação de snapshots segmentados, compactação do journal, ponteiro fixado e recuperação com o journal remoto ausente seguem pendentes. Arquivos sem uma revisão de criação publicada podem ficar órfãos após perda total do banco.
- A retomada é por volume. O TDLib pode manter cópias em cache. Uma finalização abrupta pode deixar o volume temporário em `/tmp`, além do parcial deliberadamente retido no destino.

## Integração autorizada

No terminal que tem acesso de escrita ao perfil TDLib local, execute na pasta `VaultGram`.

```bash
.venv/bin/python -m vaultgram.transport.smoke --vaultgram-test
```

A integração usa dados sintéticos de 9.747 bytes, três volumes e um namespace remoto aleatório. Publica o catálogo, reconstrói em outro SQLite, baixa e compara SHA-256. O perfil aceita exclusivamente o canal privado `VaultGram Test` já configurado. Os documentos sintéticos permanecem no canal após o teste.

O protocolo de paginação e a confirmação de mensagens provêm do esquema oficial da versão usada pelo projeto. [Esquema da API do TDLib no commit da PoC](https://github.com/tdlib/td/blob/13dc0eb1222c037858df722cb0141ec436bb23b2/td/generate/scheme/td_api.tl)

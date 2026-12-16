# Contrato interno do núcleo v1

A interface recebe um `VaultService` e converte os tipos de `vaultgram.core.contracts` em modelos e sinais Qt. Os objetos públicos são dataclasses imutáveis com IDs estáveis. `None` representa a raiz. Datas do catálogo são Unix em nanossegundos. `next_retry_at` e `blocked_until` são Unix em segundos.

| Operação | API |
|---|---|
| Sessão | `vaultgram.transport.tdlib.open_test_session(prompt=..., report=...)` abre uma sessão autenticada e retorna um `Transport` dentro de um contexto. `prompt(kind)` recebe `phone`, `code` ou `password` e retorna o valor por um canal privado da interface. Sem callback, a abertura exige a sessão preexistente. `report(str)` recebe estados e erros sanitizados. Ao sair, o cliente fecha e preserva a sessão. |
| Configuração | `VaultService(database, transport, Config(chat_id, namespace, environment, volume_size, concurrency, attempts, queue_mode, protocol_version=1))`. Cada banco fica vinculado ao ambiente, canal, namespace e versão do protocolo. Preserve o namespace para reconstrução. O volume máximo é 2.000.000.000 bytes. A fila aceita de um a quatro workers, padrão um, e `queue_mode` `"smart"` (padrão) ou `"fifo"`. O adaptador TDLib serializa chamadas ao cliente. |
| Leitura | `get(id)`, `list(parent_id=None)`, `search(text, limit=100)`, `favorites()`, `recents(limit=50)`, `trash()`. A busca FTS5 usa prefixos de termos, com normalização de acentos pelo SQLite. |
| Mutações | `mkdir(name, parent_id=None)` retorna o ID. `change([Change(id, action, value), ...])` aplica um lote atômico para `rename`, `move`, `trash`, `restore`, `favorite` e `open`. A lixeira preserva a posição original. Restaure a pasta ancestral antes de restaurar um descendente que tenha sido enviado separadamente à lixeira. |
| Remoção do catálogo | `purge(id, confirm=True)` exige um objeto na lixeira, verifica transferências ativas na subárvore e publica um tombstone no próximo `sync()`. Esse fluxo continua sendo apenas o de remoção do catálogo. |
| Exclusão definitiva | `plan_purge(node_ids=None)`, `start_purge(plan, confirm=True)`, `run_purge(job_id)`, `purge_status(job_id)` e `purge_operations()`. A execução física aceita simulação ou uma sessão VaultGram Test com capacidade explícita de exclusão. Por padrão, sessões TDLib ficam bloqueadas. |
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

## Exclusão definitiva

- `plan_purge` é somente leitura. `None` seleciona toda a lixeira e `[]` não seleciona itens. Volumes compartilhados e metadados de recuperação são preservados. Um impedimento bloqueia o lote inteiro.
- `start_purge` grava a seleção original e reserva um único lote por banco. A revalidação recalcula a expansão original e exige nova confirmação se os itens ou as proteções mudarem. Pode retornar `busy`, `purge_pending`, `purge_stale`, `purge_blocked` ou `purge_unsupported`. Enquanto reservado, o lote bloqueia alterações do catálogo, comandos e execução de transferências, sincronização, snapshots e recuperação externa. Consultas continuam disponíveis.
- Execute `run_purge` fora da thread gráfica e repita com o mesmo ID após uma falha recuperável ou reinício. `PurgeStatus.state` segue `reserved`, `tombstone`, `deleting` e `done`. Uma divergência definitiva antes do tombstone pode gerar `rejected` e liberar a reserva. `PurgeStatus` traz IDs afetados, total de volumes candidatos, contagens de ausências confirmadas e de tentativas incertas, além de código e mensagem de erro.
- O tombstone remove os nós do catálogo e é confirmado no canal, com verificação do conteúdo, antes de remover qualquer volume. Cada tentativa tem checkpoint durável. Na retomada o núcleo reconfirma o tombstone e consulta a mensagem exata antes de repetir. `PurgeTransport.get_document` retorna `None` somente para ausência confirmada. Falhas devem chegar como erro. `delete_document` recebe o documento esperado e só atua se a identidade coincidir. O estado `done` exige ausência confirmada de todos os candidatos. Na TDLib, o recibo positivo é persistido separadamente. Se ele se perder e o volume desaparecer apenas da visão da TDLib, o lote permanece incerto mesmo após reiniciar. Uma consulta que ainda encontre o volume permite repetir após revalidar a identidade. O opt-in `allow_purge` de `open_test_session` fica desativado por padrão e não é usado pela aplicação.

## Perfis de armazenamento

`load_storage_profile(config_root, data_root, environment)` resolve um perfil explícito. `test` lê o `test_chat.json` existente e mantém o namespace `desktop-v1` e os caminhos legados. `production` exige `<config_root>/production/storage.json` com os campos `environment` (`"production"`), `chat_id` (ID TDLib de um canal privado distinto do teste), `namespace` (1–40 letras ASCII minúsculas, dígitos, hífens ou sublinhados) e `protocol_version` (`1`). As raízes são fornecidas pelo chamador.

`open_storage_session(profile, catalog_path=..., tdjson_path=...)` valida o catálogo existente antes de abrir a TDLib. O transporte informa `storage_identity`, exigida em produção. O perfil usa `production/credentials.json` e `production/tdlib.key` sob a raiz de configuração, e `production/tdlib_db`, `production/tdlib_files` e `production/vault.db` sob a raiz de dados. Credenciais de ambiente da PoC ficam restritas ao perfil de teste. O núcleo continua aceitando catálogos vinculados pelo formato legado, com atualização local para a identidade v1 ao abrir.

O aplicativo ainda abre o perfil de teste por padrão. O fluxo de produção tem API própria de configuração inicial e ainda não está exposto no desktop. O núcleo e o adaptador mantêm a exclusão física de produção desabilitada.

## Configuração inicial de produção

Abra `open_provisioning_gateway(config_root, data_root, ...)` e use o gateway dentro de `ProductionSetup(config_root, data_root, gateway)`. O gateway usa as credenciais e a sessão isoladas de produção. `create(namespace, title, confirm=True)` grava a intenção antes de pedir à TDLib um canal privado de difusão, sem expiração nativa, e publica o marcador `storage` v1 com a identidade completa.

`discover(chat_ids)` inspeciona somente os canais indicados e devolve candidatos validados e diagnósticos por canal. Passe a identidade escolhida explicitamente para `recover(identity)`. A recuperação usa os snapshots e o journal existentes e só instala o catálogo preparado se o destino estiver livre. Histórico v1 sem marcador exige `storage.json` de produção correspondente, pois o journal legado não diferencia teste de produção.

`status()` e `resume(channel_id=...)` expõem fases, revisão recuperada e código e mensagem de erro. Em `channel_uncertain`, indique o ID do canal que contém `status().channel_marker` na descrição. Essa fase nunca reenvia a criação. Os estados seguintes confirmam o canal, recuperam ou publicam metadados e instalam o catálogo. `local_ready` permite terminar a instalação após interrupção. Um catálogo existente fica preservado. O fluxo usa simulação e stubs nos testes e continua fora da interface.

## Retenção automática da lixeira

- `trash_retention()` informa, por nó pronto na lixeira, `expires_at_ns` (Unix UTC), `remaining_ns` (nunca negativo) e `eligible` (30 dias completos). O prazo efetivo usa a data mais recente entre a própria ida à lixeira e a dos ancestrais ainda descartados. A restauração remove o prazo herdado daquele ancestral. Um nó vencido pode continuar protegido por um descendente mais recente ou por um impedimento do plano.
- `prepare_retention()` reserva um lote vencido com o mesmo planejador da exclusão manual ou devolve a reserva automática já existente. Retorna `None` se a sessão não puder excluir, se já houver lote manual pendente ou se nenhum ramo passar nas verificações. O executor existente usa a origem persistida (`PurgeStatus.automatic`) e revalida o prazo antes do tombstone. Uploads incompletos e órfãos seguem fora desse fluxo.
- O controller verifica assim que a sessão fica disponível e depois em intervalos de uma hora medidos pelo relógio monotônico. A execução já confirmada continua pelos checkpoints. Antes do tombstone, volta do relógio UTC ou mudança no catálogo pode rejeitar o lote. Bloqueios do executor continuam valendo e a verificação não repete tentativas a cada atualização da tela.

## Inventário de volumes órfãos

`plan_orphans()` lê o SQLite em uma transação. Retorna `OrphanPlan` com canal, namespace, diagnósticos e quatro grupos imutáveis. Cada grupo expõe `volumes` e `logical_size` em bytes.

- `used` cobre volumes referenciados por manifestos do catálogo, inclusive na lixeira. `recoverable` protege manifestos publicados, referências do journal, checkpoints reexecutáveis e lotes de exclusão pendentes. O inventário histórico registra evidência de referência. Uma ausência já confirmada pelo executor é omitida, salvo conflito com referências atuais.
- `discardable` exige um upload cancelado de forma terminal, descartado na lixeira, sem manifesto e com prefixo de checkpoints confirmado e coerente. Referências compartilhadas e publicações incertas impedem essa classificação. Uma lacuna no histórico ou referência inválida capaz de ocultar outros vínculos impede o descarte baseado no inventário. Upload sem registro suficiente de cancelamento fica em `uncertain`.
- A deduplicação usa canal e ID da mensagem. Tamanhos conhecidos só entram uma vez no total. Slots sem ID confirmado e tamanhos divergentes não entram na soma. Em conflito de UID, o plano pode informar o ID da mensagem sem fornecer um `MessageRef` confiável.
- Cada descartável traz uma prova local `PurgeVolume`. Antes de remover, o executor futuro precisa reconciliar o journal e as publicações remotas, recalcular a classificação dentro da reserva, proteger novas referências e retomadas concorrentes, verificar que outros namespaces no canal não usam o volume e conferir canal, ID, UID, legenda, tamanho e permissão de exclusão. Checkpoints e respostas incertas exigem reconciliação durável. O inventário não enumera volumes que só existem no Telegram e não autoriza remoções.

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

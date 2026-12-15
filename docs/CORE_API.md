# Contrato interno do núcleo v1

A interface recebe um `VaultService` e converte os tipos de `vaultgram.core.contracts` em modelos e sinais Qt. Os objetos públicos são dataclasses imutáveis com IDs estáveis. `None` representa a raiz. Datas do catálogo são Unix em nanossegundos. `next_retry_at` e `blocked_until` são Unix em segundos.

| Operação | API |
|---|---|
| Sessão | `vaultgram.transport.tdlib.open_test_session(prompt=..., report=...)` abre uma sessão autenticada e retorna um `Transport` dentro de um contexto. `prompt(kind)` recebe `phone`, `code` ou `password` e retorna o valor por um canal privado da interface. Sem callback, a abertura exige a sessão preexistente. `report(str)` recebe estados e erros sanitizados. Ao sair, o cliente fecha e preserva a sessão. |
| Configuração | `VaultService(database, transport, Config(chat_id, namespace, environment, volume_size, concurrency, attempts))`. Cada banco fica vinculado ao ambiente, canal e namespace. Preserve o namespace para reconstrução. O volume máximo é 2.000.000.000 bytes. A fila aceita de um a quatro workers, padrão um. O adaptador TDLib serializa chamadas ao cliente. |
| Leitura | `get(id)`, `list(parent_id=None)`, `search(text, limit=100)`, `favorites()`, `recents(limit=50)`, `trash()`. A busca FTS5 usa prefixos de termos, com normalização de acentos pelo SQLite. |
| Mutações | `mkdir(name, parent_id=None)` retorna o ID. `change([Change(id, action, value), ...])` aplica um lote atômico para `rename`, `move`, `trash`, `restore`, `favorite` e `open`. A lixeira preserva a posição original. Restaure a pasta ancestral antes de restaurar um descendente que tenha sido enviado separadamente à lixeira. |
| Remoção do catálogo | `purge(id, confirm=True)` exige um objeto na lixeira, verifica transferências ativas na subárvore e publica um tombstone no próximo `sync()`. A remoção física de mensagens e a coleta de volumes órfãos continuam pendentes. |
| Transferências | `enqueue_upload(path, parent_id=None, name=...)`, `enqueue_directory(path, parent_id=None)`, `enqueue_download(id, dest)`. Diretórios são enfileirados como uma árvore atômica, inclusive pastas vazias. O destino de download exige um diretório pai existente. |
| Execução | `run_ready()` processa os itens elegíveis e tenta sincronizar o journal ao final. O chamador agenda a próxima chamada a partir de `progress()`. `pause(tid)`, `resume(tid)` e `cancel(tid)` registram comandos persistentes. As projeções `pausing` e `cancelling` representam uma solicitação ativa à TDLib. A fila preserva volumes confirmados e registra candidatos a órfãos de uploads cancelados na view `orphan_volume`. |
| Progresso | `transfer(tid)`, `progress()` e `events()`. Progresso inclui bytes confirmados e amostras durante a transferência, velocidade atual e média em bytes por segundo e ETA estimado em segundos. O agregado cobre itens ativos. `events()` drena até 1.024 amostras e transições. Use `progress()` para atualizar a visão completa. |
| Catálogo remoto | `sync()` publica o journal pendente e retorna o número de revisões publicadas. `snapshot()` sincroniza e publica o estado. `recover()` retorna a quantidade de revisões novas aplicadas. Cada sessão verifica a cadeia remota antes da primeira publicação. Em um banco novo destinado a um namespace existente, chame `recover()` antes de escrever. |

Execute sessão, `run_ready()`, enfileiramento de diretórios, `sync()`, `snapshot()` e `recover()` fora da thread gráfica. A fila usa `queued`, `running`, `paused`, `retry`, `failed`, `done` e `cancelled`. `done` confirma o arquivo local ou o manifesto e o registro durável no SQLite. Para confirmar a publicação da organização, aguarde o retorno de `run_ready()` com sincronização ou chame `sync()`. Uma falha de sincronização preserva as revisões pendentes. O adaptador pode projetar mudanças do catálogo lendo os resultados das operações e atualizando seu modelo.

Erros esperados são `VaultError(code, message, retry_after=None)`. Os códigos incluem `name_conflict`, `invalid_state`, `confirmation_required`, `busy`, `source_changed`, `destination_exists`, `remote_missing`, `remote_identity`, `integrity`, `catalog_conflict`, `not_found`, `auth_required`, `forbidden`, `network` e `flood_wait`. Após `FLOOD_WAIT`, o relógio remoto persistido também bloqueia tentativas iniciadas por `resume()`.

## Extensões usadas pelo desktop

- `TransferStatus` inclui o nome atual do nó e os contadores persistentes `volumes_done` e `total_volumes`. `QueueProgress.pending_changes` conta as revisões locais por publicar.
- `file_facts(id)` fornece a quantidade de volumes no manifesto e indica se o banco atual registra um download concluído com verificação.
- `requires_initial_recovery()` consulta a presença de um catálogo remoto em banco novo. A operação permite apresentar a confirmação de recuperação antes da primeira escrita. `run_ready(stop_requested=...)` permite parar de iniciar trabalhos ao fechar a janela.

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

# Protocolo de sincronização multidispositivo (Etapa 31.1)

> **Status:** especificação proposta em 01/01/2027, aguardando revisão antes da 31.2. Nenhum código implementa este documento ainda. Até o gate da 31.3 (§13), o VaultGram continua com **escritor único por canal e namespace**, e a exclusão física continua desabilitada.

Convenções: DEVE, NÃO DEVE e PODE são normativos. Rótulos: **[V]** verificado no código atual ou com a conta real; **[D]** documentado (Telegram/TDLib) e ainda não executado com a conta real; **[P]** proposto por esta especificação. Todo o texto fora de §1 é [P], salvo indicação.

## 1. Base real do formato v1

O protocolo preserva volumes, manifestos e legendas existentes. Referências: `src/vaultgram/core/remote.py`, `catalog.py`, `transfers.py`, `contracts.py`, `orphans.py`, `provisioning.py` e `src/vaultgram/poc/events.py`.

### 1.1 Legendas e documentos

Toda mensagem do VaultGram é um documento com legenda `VG1 ` seguida de JSON. `parse_caption` aceita apenas objetos com `"v":1`. [V]

| Tipo | Chaves da legenda | Conteúdo | Origem |
|---|---|---|---|
| Volume | `v`, `u` (ID do nó), `i` (índice), `n` (total), `h` (SHA-256 do volume). Sem `t` e sem `ns` | Bytes do volume, até 2.000.000.000 | `build_caption` |
| Cópia importada | `v`, `t="copy"`, `ns`, `u`, `i`, `h` (chave de importação) | Documento copiado pela TDLib | `copy_caption` |
| Manifesto | `v`, `t="manifest"`, `ns`, `u` (ID do nó), `h` (SHA-256 do JSON) | Manifesto v1 | `Transfers._publish_upload` |
| Journal | `v`, `t="ops"`, `ns`, `u="<seq>-<token>"`, `h` | `{"v":1,"seq","prev","token","op","nodes","deleted"}` | `RemoteStore._sync` |
| Snapshot | `v`, `t="snapshot"`, `ns`, `u="<seq>-<token>"`, `h` | `{"v":1,"seq","token","nodes"}`, só nós `ready` | `RemoteStore.snapshot` |
| Marcador | `v`, `t="storage"`, `ns`, `u="identity"`, `h` | `{"v":1,"identity":{environment,chat_id,namespace,protocol_version}}` | `provisioning.py` |

- JSON canônico atual: `encode()` = `json.dumps(ensure_ascii=False, sort_keys=True, separators=(",", ":"))`. O `h` da legenda é o SHA-256 dos bytes UTF-8 do corpo. A leitura confere tamanho até 16 MiB (`MAX_METADATA`), hash e `"v":1`. [V]
- Manifesto v1 (`validate_manifest`): `v=1`, `type="file"`, `id` (32 hex), `size`, `sha256` (ou `null` com `storage:"telegram"`), `volume_size` até `MAX_VOLUME`, `volumes[{i,size,sha256,chat,msg,uid}]` com `chat` igual ao canal e `msg` únicos. Opcionais: `name`, `parent`, `mime`, `created`, `src_created_ns`, `src_modified_ns`, `import_key`, `import_ns`, `telegram_date`. [V]

### 1.2 Journal, snapshot e recuperação

- O journal v1 é **uma cadeia linear**: `seq` consecutivo, `token` UUID4 hex e `prev` igual ao token anterior. Cada revisão carrega a **imagem final** dos nós alterados (`RECORD_FIELDS`) e a lista `deleted` (tombstones). Tipos de `op` gravados hoje: `mkdir`, `mkdir_tree`, `batch`, `upload`, `import`, `record_hash`, `open` e `purge`. [V]
- `recover()` lê todo o histórico, rejeita duas revisões distintas com o mesmo `seq` (`catalog_conflict`), exige continuidade de `seq` e `prev`, aplica o snapshot mais recente apenas em banco vazio e verifica árvore enraizada e pais do tipo pasta. [V]
- `sync()` publica o journal pendente em ordem de `seq` sem reconsultar o topo remoto. `_ensure_reconciled()` executa `recover()` uma vez por sessão. [V]

### 1.3 Idempotência de publicação

`RemoteStore.publish` grava `meta['send:'+legenda]` antes do envio e `meta['flight:'+legenda]` no instante da publicação. Após perda da resposta, `find(legenda)` procura a mensagem. Sem evidência de falha da tentativa exata, a publicação fica em `send_unconfirmed` e **não** é reenviada. Como a legenda deriva do conteúdo, a repetição é reconhecível. [V]

### 1.4 Catálogo local, tombstones e exclusão

- `node` tem índice único parcial `sibling(COALESCE(parent_id,''), name_key) WHERE trashed_at IS NULL`. `name_key = casefold(NFC(nome))`. O nome não pode conter `/`, `\` ou `\0`, nem ser `.` ou `..`, e tem até 255 caracteres. [V]
- `transfer` e `volume` referenciam `node(id)` com `ON DELETE CASCADE`. `_apply` recusa tombstone remoto para nó com transferência ativa e imagem remota sobre nó local `uploading`. [V]
- `purge` do catálogo publica `deleted`. O executor de exclusão física (`purge_execution.py`) exige tombstone confirmado e recibo por mensagem e está desabilitado em produção e, por padrão, nas sessões TDLib. A limpeza de órfãos só executa no transporte simulado e falha de forma segura diante de metadados de outro namespace ou de tipo desconhecido. [V]
- `StorageIdentity(environment, chat_id, namespace, protocol_version=1)` fica em `meta['identity']`. [V]

### 1.5 Consequência

O v1 é seguro com um escritor e **detecta** um segundo escritor sem resolvê-lo: duas revisões com o mesmo `seq` geram `catalog_conflict` e exigem intervenção manual. Imagens completas de nós não preservam a intenção (renomear ou mover), o que impede a fusão determinística. Este protocolo acrescenta eventos de intenção.

## 2. Premissas do Telegram

| ID | Premissa | Rótulo | Tratamento |
|---|---|---|---|
| P1 | Cada mensagem do canal recebe do servidor um `message_id` único no canal. Um ID maior indica aceitação posterior. A TDLib expõe IDs de servidor deslocados (`server_id << 20`), iguais em todos os clientes. | [D] | Chave da ordem total. Verificação obrigatória com a conta real na 31.3. |
| P2 | Um leitor pode ver `m' > m` antes de ver `m` (cache, propagação ou paginação). | [D], assumido possível | Nova dobra a partir da chegada tardia (§8.4). |
| P3 | Não existe envio condicional (CAS), sequência esperada nem lock distribuído confiável. Descrição e mensagem fixada não são atômicas, e a política nega edição. | [D], política [V] | Nenhuma garantia depende de lock. |
| P4 | Um envio pode ser efetivado com resposta perdida. | [V] | `op_id`, legenda determinística e `find` (§8.2). |
| P5 | Podem surgir duplicatas por repetição após ambiguidade ou por reenvio da TDLib após reinício. | [D] | Deduplicação por `op_id` e `(device, dseq)` (§6.2). |
| P6 | Dispositivos podem ficar offline por tempo arbitrário. | — | Fila local (outbox) e reconciliação determinística. |
| P7 | O VaultGram nunca edita nem apaga metadados, mas o titular pode apagar mensagens por outro aplicativo. | Política [V], efeito [D] | Lacunas bloqueiam operações destrutivas. |
| P8 | `FLOOD_WAIT` limita leitura e escrita. | [V] | `flood_until` persistido e leitura incremental (§8.3). |
| P9 | Relógios dos autores não são confiáveis. | — | O relógio nunca ordena eventos. `at` é informativo e determinístico por estar no corpo. |

## 3. Estratégia de concorrência

### 3.1 Alternativas avaliadas

| Estratégia | Avaliação |
|---|---|
| Lock ou lease por mensagem com expiração | Sem CAS, dois dispositivos podem se considerar donos, e a expiração depende de relógio. Rejeitada; no máximo um aviso. |
| Ponteiro de topo por edição de mensagem fixada ou descrição | Edição não condicional e negada pela política. Rejeitada. |
| CRDT puro (OR-Set e movimento de árvore com HLC) | Viável, mas exige relógios híbridos e desfazer/refazer movimentos. O canal já oferece uma ordem total. Rejeitada por complexidade. |
| **Log append-only com ordem total por `message_id` e dobra determinística** | **Escolhida.** Replicação de máquina de estados: cada réplica aplica os mesmos eventos, na mesma ordem e com as mesmas regras, e converge. As pré-condições são avaliadas no ponto de aplicação, não no autor. |

### 3.2 Definições

- **Log canônico** `L(ns)`: eventos `ev` válidos do namespace, confirmados no canal e ordenados por `message_id` crescente. Entre cópias do mesmo `op_id`, vale a de menor `message_id` (§6.2).
- **Estado confirmado** `S(H) = fold(G, eventos de L com message_id ≤ H)`, onde `G` é a gênese (§10) e `fold` é a função pura de §6 e §7.
- **Estado especulativo**, exibido pela UI: `S(topo)` seguido dos eventos locais ainda não confirmados, reaplicados em ordem de `dseq` pelas mesmas regras.
- Cada dispositivo publica seus eventos estritamente em sequência: `dseq = k+1` só é enviado após a confirmação de `k`. A ordem por `message_id` preserva a ordem causal de cada dispositivo.
- Desempate: `message_id` é único no canal, então dois eventos distintos nunca empatam. O único empate possível é o mesmo `op_id` em duas mensagens, resolvido pela menor.

### 3.3 O que é seguro e o que permanece bloqueado

| Classe | Operações | Regime |
|---|---|---|
| Resolvida por regra determinística | `mkdir`, `put_file`, `rename`, `move`, `trash`, `restore`, `favorite`, `open`, `record_hash`, `set_content` | Escrita concorrente liberada **somente após o gate** (§13). |
| Destrutiva no catálogo | `purge` (tombstone) | Evento com uma única operação, revisões esperadas e horizonte estável. Qualquer divergência rejeita o evento inteiro. |
| Destrutiva física | Exclusão de volumes, limpeza de órfãos e retenção automática | **Desabilitadas** (§11). |
| Controle | `fence`, `mode`, `writer` e checkpoints | Exigem escritor único ou horizonte estável. |

## 4. Identidade

| Campo | Definição |
|---|---|
| `ns` | Namespace da `StorageIdentity` (`[a-z0-9_-]{1,40}`). Eventos de outro namespace são ignorados e bloqueiam GC. |
| `device` | UUID4 hex (32) gerado na primeira abertura do catálogo com sync v2 e guardado em `meta['device_id']` no SQLite do perfil (`%LOCALAPPDATA%/VaultGram` ou `~/.local/share/vaultgram`), nunca no Git. Um catálogo restaurado ou copiado DEVE gerar outro `device`. |
| `dseq` | Contador por dispositivo. Começa em 1 e aumenta 1 por evento, na mesma transação da mutação local. |
| `dprev` | `op_id` do evento `dseq-1` do mesmo dispositivo, ou `""` quando `dseq=1`. |
| `op_id` | UUID4 hex (32) e chave de idempotência. É gerado uma vez e nunca regenerado em repetições. |
| `base` | Âncora causal: maior `message_id` do estado confirmado que o autor havia dobrado ao criar o evento. `F ≤ base < message_id` do próprio evento, onde `F` é a barreira de migração (§10). |
| `v` | Versão do corpo do evento: `2`. A legenda continua `VG1` com `"v":1`. |
| `rev`, `content_rev` | Campos do estado: `op_id` do último evento aceito que alterou o nó e do último que definiu seu conteúdo. Nós herdados do v1 usam `""`. |

O evento E é **concorrente** a X quando `X.device ≠ E.device` e `E.base < X.message_id < E.message_id`. Dois eventos com o mesmo `device` e `dseq` e `op_id` distintos formam um **fork de dispositivo**, causado por banco clonado ou erro (§6.2).

## 5. Formato canônico

### 5.1 JSON canônico independente de linguagem

1. UTF-8 sem BOM, com um objeto na raiz.
2. Chaves ASCII, sem duplicatas, ordenadas por ponto de código.
3. Separadores `,` e `:` sem espaços.
4. Strings literais (equivalente a `ensure_ascii=False`), exceto `"` como `\"`, `\` como `\\`, `\b`, `\f`, `\n`, `\r` e `\t` na forma curta e os demais U+0000–U+001F como `\u00xx` em hexadecimal minúsculo. Surrogates isolados são proibidos.
5. Apenas inteiros, sem expoente, zeros à esquerda ou `-0`, no intervalo `(-2^63, 2^63)`. Leitores DEVEM usar inteiros de 64 bits, pois timestamps em ns e `message_id` passam de 2^53.
6. `true`, `false` e `null` literais. O emissor DEVE emitir todos os campos do esquema, inclusive os nulos.
7. SHA-256 em hexadecimal minúsculo.

Essa forma coincide com `encode()` para os valores permitidos. A 31.2 DEVE publicar vetores de teste (golden files) para a implementação Android da Etapa 32.

### 5.2 Legendas novas

- Evento: `VG1 {"h":<sha256 do corpo>,"ns":<ns>,"t":"ev","u":<op_id>,"v":1}`.
- Checkpoint: `VG1 {"h":<sha256 do corpo>,"ns":<ns>,"t":"ckpt","u":"<upto>-<op_id>","v":1}`.
- O leitor DEVE recompor a legenda a partir do corpo e compará-la byte a byte, como `RemoteStore.check`. O corpo tem até 16 MiB.

### 5.3 Envelope do evento

```json
{
  "at": 1767225600000000000,
  "base": 123456789012,
  "device": "3b7a0c0e6f9d4a0f9d1e2c3b4a5f6e7d",
  "dprev": "77aa0c0e6f9d4a0f9d1e2c3b4a5f6e7d",
  "dseq": 42,
  "ns": "desktop-v1",
  "op_id": "9f1c0c0e6f9d4a0f9d1e2c3b4a5f6e7d",
  "ops": [{"name": "Relatório.pdf", "node": "ab120c0e6f9d4a0f9d1e2c3b4a5f6e7d", "op": "rename"}],
  "t": "ev",
  "v": 2
}
```

`at` é o relógio UTC do autor em ns. Ele preenche `created_at`, `modified_at`, `trashed_at` e `opened_at` e nunca ordena eventos. `ops` tem de 1 a 512 itens, aplicados em sequência.

### 5.4 Operações

| `op` | Campos | Efeito nominal |
|---|---|---|
| `hello` | `label` (até 64 caracteres, sem dado pessoal) | Registra o dispositivo. DEVE ser a única operação do evento `dseq=1`. |
| `mkdir` | `node`, `parent` (ID ou `null`), `name` | Cria uma pasta. |
| `put_file` | `node`, `parent`, `name`, `mime`, `manifest` (objeto v1), `integrity` (`known` ou `unknown`), `telegram_message_at` | Cria um arquivo a partir de manifesto já publicado e confirmado. |
| `set_content` | `node`, `expect` (`content_rev` visto), `manifest` | Substitui o conteúdo. Reservado: a UI atual cria nós novos. |
| `rename` | `node`, `name` | Renomeia. |
| `move` | `node`, `parent` | Move. |
| `trash`, `restore` | `node` | Lixeira lógica. |
| `favorite` | `node`, `value` (booleano) | Favorito compartilhado. |
| `open` | `node` | `opened_at = at`. |
| `record_hash` | `node`, `expect`, `sha256` | Registra o SHA-256 de um arquivo importado com `integrity="unknown"`. |
| `purge` | `nodes` (IDs em ordem crescente), `expect` (ID para `rev`) | Tombstone. DEVE ser a única operação do evento. |
| `ack` | — | Declara que o autor dobrou o log até `base`. |
| `writer` | `device` | Transfere o papel de escritor único. |
| `mode` | `value` (`single` ou `multi`) | Muda o regime. `multi` só após o gate. |
| `retire` | `device` | Remove um dispositivo do conjunto exigido nas confirmações destrutivas, por ação explícita do usuário. |
| `abandon_upload` | `node` | O autor declara abandonados os volumes de um upload seu nunca publicado. |

Os tempos de origem (`src_created_ns` e `src_modified_ns`) vêm do manifesto, como na v1.

### 5.5 Esquema JSON (Draft 2020-12)

O esquema valida a estrutura. O manifesto continua sujeito a todas as regras de `validate_manifest` (§1.1), e `purge.expect` DEVE ter exatamente as chaves de `purge.nodes`.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "https://github.com/i9Yuri/VaultGram/docs/sync-event-v2.json",
  "type": "object",
  "additionalProperties": false,
  "required": ["v", "t", "ns", "op_id", "device", "dseq", "dprev", "base", "at", "ops"],
  "properties": {
    "v": {"const": 2},
    "t": {"const": "ev"},
    "ns": {"type": "string", "pattern": "^[a-z0-9_-]{1,40}$"},
    "op_id": {"$ref": "#/$defs/id"},
    "device": {"$ref": "#/$defs/id"},
    "dseq": {"type": "integer", "minimum": 1},
    "dprev": {"oneOf": [{"$ref": "#/$defs/id"}, {"const": ""}]},
    "base": {"type": "integer", "minimum": 1},
    "at": {"type": "integer"},
    "ops": {"type": "array", "minItems": 1, "maxItems": 512, "items": {"$ref": "#/$defs/op"}}
  },
  "$defs": {
    "id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
    "hex": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
    "parent": {"oneOf": [{"$ref": "#/$defs/id"}, {"const": "null"}]},
    "name": {"type": "string", "minLength": 1, "maxLength": 255},
    "manifest": {
      "type": "object",
      "required": ["v", "type", "id", "size", "sha256", "volume_size", "volumes"],
      "properties": {"v": {"const": 1}, "type": {"const": "file"}}
    },
    "op": {
      "oneOf": [
        {"type": "object", "additionalProperties": false, "required": ["op", "label"],
         "properties": {"op": {"const": "hello"}, "label": {"type": "string", "maxLength": 64}}},
        {"type": "object", "additionalProperties": false, "required": ["op", "node", "parent", "name"],
         "properties": {"op": {"const": "mkdir"}, "node": {"$ref": "#/$defs/id"},
                        "parent": {"$ref": "#/$defs/parent"}, "name": {"$ref": "#/$defs/name"}}},
        {"type": "object", "additionalProperties": false,
         "required": ["op", "node", "parent", "name", "mime", "manifest", "integrity", "telegram_message_at"],
         "properties": {"op": {"const": "put_file"}, "node": {"$ref": "#/$defs/id"},
                        "parent": {"$ref": "#/$defs/parent"}, "name": {"$ref": "#/$defs/name"},
                        "mime": {"type": ["string", "null"]}, "manifest": {"$ref": "#/$defs/manifest"},
                        "integrity": {"enum": ["known", "unknown"]},
                        "telegram_message_at": {"type": ["integer", "null"]}}},
        {"type": "object", "additionalProperties": false, "required": ["op", "node", "expect", "manifest"],
         "properties": {"op": {"const": "set_content"}, "node": {"$ref": "#/$defs/id"},
                        "expect": {"type": "string"}, "manifest": {"$ref": "#/$defs/manifest"}}},
        {"type": "object", "additionalProperties": false, "required": ["op", "node", "name"],
         "properties": {"op": {"const": "rename"}, "node": {"$ref": "#/$defs/id"}, "name": {"$ref": "#/$defs/name"}}},
        {"type": "object", "additionalProperties": false, "required": ["op", "node", "parent"],
         "properties": {"op": {"const": "move"}, "node": {"$ref": "#/$defs/id"}, "parent": {"$ref": "#/$defs/parent"}}},
        {"type": "object", "additionalProperties": false, "required": ["op", "node"],
         "properties": {"op": {"enum": ["trash", "restore", "open", "abandon_upload"]}, "node": {"$ref": "#/$defs/id"}}},
        {"type": "object", "additionalProperties": false, "required": ["op", "node", "value"],
         "properties": {"op": {"const": "favorite"}, "node": {"$ref": "#/$defs/id"}, "value": {"type": "boolean"}}},
        {"type": "object", "additionalProperties": false, "required": ["op", "node", "expect", "sha256"],
         "properties": {"op": {"const": "record_hash"}, "node": {"$ref": "#/$defs/id"},
                        "expect": {"type": "string"}, "sha256": {"$ref": "#/$defs/hex"}}},
        {"type": "object", "additionalProperties": false, "required": ["op", "nodes", "expect"],
         "properties": {"op": {"const": "purge"},
                        "nodes": {"type": "array", "minItems": 1, "uniqueItems": true, "items": {"$ref": "#/$defs/id"}},
                        "expect": {"type": "object", "additionalProperties": {"type": "string"}}}},
        {"type": "object", "additionalProperties": false, "required": ["op"],
         "properties": {"op": {"const": "ack"}}},
        {"type": "object", "additionalProperties": false, "required": ["op", "device"],
         "properties": {"op": {"enum": ["writer", "retire"]}, "device": {"$ref": "#/$defs/id"}}},
        {"type": "object", "additionalProperties": false, "required": ["op", "value"],
         "properties": {"op": {"const": "mode"}, "value": {"enum": ["single", "multi"]}}}
      ]
    }
  }
}
```

### 5.6 Derivações determinísticas

- ID derivado: `derive(tag, op_id, k)` = primeiros 32 caracteres do SHA-256 hexadecimal de `"vaultgram:" + tag + ":" + op_id + ":" + k`, com `k` decimal (índice da operação no evento). Compatível com o padrão `[0-9a-f]{32}` dos validadores v1.
- Hash de estado: SHA-256 do JSON canônico de `{"conflicts","devices","mode","nodes","tombstones","writer"}`, com `nodes` ordenados por `id` e campos `id`, `parent_id`, `kind`, `name`, `size`, `sha256`, `mime`, `favorite`, `trashed_at`, `created_at`, `modified_at`, `opened_at`, `source_created_at`, `source_modified_at`, `telegram_message_at`, `integrity`, `manifest` (objeto ou `null`), `rev` e `content_rev`. Tombstones e dispositivos ordenados por ID; conflitos na ordem de aplicação.

## 6. Dobra determinística

### 6.1 Estado

- `nodes`: nós vivos ou na lixeira, com os campos de §5.6.
- `tombstones`: ID removido para `{msg, parent, volumes}`, mantido para sempre.
- `devices`: ID para `{hello_msg, dseq, last_op, ack_base, status}`, com `status` `active`, `quarantined`, `forked` ou `retired`.
- `writer`, `mode` (`single` após a migração), `conflicts` (registros `{msg, index, code, node, detail}`) e o conjunto de `op_id` consumidos.

### 6.2 Admissão, na ordem de `message_id`

1. Legenda `t="ev"` com `ns` do perfil. O corpo DEVE reproduzir a legenda e passar no esquema, e o `ns` do corpo DEVE coincidir. Caso contrário: diagnóstico `invalid_event`, sem efeito no estado.
2. `op_id` já consumido: duplicata ignorada.
3. Dispositivo desconhecido: aceito apenas com `dseq=1`, `dprev=""` e `hello` como única operação. Caso contrário: quarentena `unknown_device`.
4. `dseq ≤ devices[device].dseq`: repetição ignorada. Se o `op_id` registrado para esse `dseq` diferir, conflito `device_fork` e dispositivo `forked`. `dseq > dseq+1` ou `dprev ≠ last_op`: quarentena `device_gap`. Um dispositivo `quarantined` ou `forked` tem todos os eventos seguintes em quarentena até `retire`.
5. `base ≥ message_id` ou `base < F`: `invalid_event`.
6. `mode=single`, `device ≠ writer` e operação fora de `hello`, `ack` e `writer`: quarentena `not_writer`.
7. Operação desconhecida: quarentena `unsupported_op`. Um cliente que não reconhece a operação DEVE parar de escrever e ficar somente leitura.
8. Aplicar as operações em sequência (§7), consumir o `op_id` e atualizar `devices[device]`.

Eventos em quarentena não alteram nós, continuam preservados e listados, e seus manifestos contam como referências protegidas (§11). O conjunto de eventos determina a quarentena, então réplicas com o mesmo conjunto concordam.

### 6.3 Predicados e regras comuns

- `active(n)`: n existe, não é tombstone e n e seus ancestrais têm `trashed_at` nulo.
- `valid_parent(p)`: `p` é `null` ou p é pasta e `active(p)`.
- `rescue(p)`: primeiro ancestral que satisfaz `valid_parent`, subindo por `parent_id` dos nós ou por `tombstones[p].parent`. Raiz se nenhum.
- `place(n)`: se `n.trashed_at` é nulo e outro irmão com `trashed_at` nulo tem o mesmo `name_key`, aplica §7.4 a n.
- Toda operação aceita sobre um nó grava `rev = op_id`. As operações diferentes de `favorite` e `open` também gravam `modified_at = at`, como `ACCESS_ACTIONS` na v1.
- Depois de cada evento, I6, I7 e I8 DEVEM valer. Uma violação indica erro de implementação: a sincronização para e fica somente leitura.

## 7. Regras de conflito

Nenhuma regra descarta conteúdo. Cada desvio da intenção gera um registro em `conflicts`, exibido na UI.

### 7.1 Criação (`mkdir`, `put_file`)

- ID existente ou em tombstone: conflito `id_collision`, e o nó é criado com `derive("collision", op_id, k)`.
- `parent` inválido (ausente, em tombstone, na lixeira ou não pasta): o nó nasce em `rescue(parent)`, conflito `created_relocated`.
- `put_file` valida o manifesto como `validate_manifest` e `validate_file_record`, com `chat` igual ao canal e `import_ns` igual ao namespace. Manifesto inválido: operação rejeitada com `invalid_manifest`. A mensagem `t="manifest"` continua no canal.
- Em seguida, `place(n)`. Um nó novo recebe `content_rev = rev = op_id`.

### 7.2 Substituição concorrente de conteúdo (`set_content`)

- `n.content_rev == expect`: aplica o novo manifesto, `content_rev = op_id`, inclusive com o nó na lixeira.
- `content_rev` divergente (outra substituição venceu antes): cria uma **cópia de conflito** com ID `derive("conflict", op_id, k)`, mesmo pai (ou `rescue`), nome `<stem> (conflito <6 primeiros de device>)<ext>` e o manifesto da operação. Depois, `place`. Conflito `content_conflict`.
- Nó em tombstone: cópia de conflito em `rescue(tombstones[n].parent)`.
- Dois uploads do mesmo nome na mesma pasta criam nós distintos e caem em §7.4.

### 7.3 Renomear e mover

- `rename`: nó em tombstone é ignorado (`target_removed`). Caso contrário grava `name` e executa `place`. A última renomeação na ordem canônica vence.
- `move` é aceito somente se, no ponto de aplicação, o nó existe e não é tombstone, o destino satisfaz `valid_parent` e **o destino não pertence à subárvore do nó, incluindo o próprio nó**. Caso contrário o nó permanece onde está e o conflito `move_rejected` registra o motivo: `cycle`, `dest_missing`, `dest_removed`, `dest_trashed` ou `dest_not_folder`. Aceito o movimento, executa `place`.
- Prova de aciclicidade: G é acíclica (verificada na recuperação v1). Toda operação que muda `parent_id` passa pela verificação de subárvore contra o estado imediatamente anterior, e criações só apontam para pastas existentes. Por indução na ordem canônica, todo estado intermediário é uma floresta enraizada. Movimentos cruzados (A para dentro de B e B para dentro de A) aplicam o primeiro e rejeitam o segundo em todas as réplicas.
- Operações de metadados sobre nó na lixeira são aplicadas e valem na restauração.

### 7.4 Colisão de nome na mesma pasta

O nó posicionado pela operação **posterior** na ordem canônica recebe um nome novo; o anterior mantém o seu. Pastas não são fundidas.

```text
split(nome): i = último índice de "." em nome
             se i > 0 e len(nome) - i ≤ 16: (nome[:i], nome[i:]) senão (nome, "")
candidato(k) = truncar(stem, 255 - len(" (k)") - len(ext)) + " (" + k + ")" + ext, k = 2, 3, ...
```

Comprimentos e truncamento contam pontos de código Unicode. O primeiro candidato cujo `name_key` esteja livre entre os irmãos com `trashed_at` nulo é escolhido. Conflito `name_conflict` com o nome original e o final. A regra vale para criação, renomeação, movimento, restauração e realocação.

### 7.5 Lixeira e tombstone

| Primeiro na ordem canônica | Depois | Resultado |
|---|---|---|
| `trash(n)` | `rename`, `move`, `favorite`, `open`, `set_content`, `record_hash` em n | Aplicados; n continua na lixeira. `move` exige destino válido. |
| `trash(n)` | `trash(n)` | Sem efeito; `trashed_at` mantém o primeiro `at`. |
| `trash(p)` | `mkdir` ou `put_file` em p | Nasce em `rescue(p)`, conflito `created_relocated`. |
| `trash(p)` | `move(x, p)` | Rejeitado, `dest_trashed`. |
| `trash(p)` | `restore(x)` com x filho de p | x restaurado e realocado para `rescue(p)`, conflito `restored_relocated`. |
| `restore(n)` ou qualquer alteração em um nó do lote | `purge` que inclui n | `purge` rejeitado por inteiro, `purge_stale`. |
| Criação ou movimento de um filho para dentro do lote | `purge` | Rejeitado por inteiro, `purge_stale`. |
| `purge(n)` | Qualquer operação em n | Ignorada, `target_removed`. `set_content` gera cópia de conflito em `rescue`. |
| `purge(p)` | Criação em p | Realocada para `rescue(p)`. |
| `purge(p)` | `move(x, p)` | Rejeitado, `dest_removed`. |

O `purge` é aplicado somente se, no ponto de aplicação:

1. todo ID de `nodes` existe e não é tombstone;
2. `expect` tem exatamente as chaves de `nodes` e `expect[id] == rev` para todas;
3. o conjunto é fechado por descendentes: todo nó cujo pai está no conjunto também está;
4. todo ID está na lixeira, por `trashed_at` próprio ou de um ancestral do conjunto.

Efeito: os nós saem de `nodes` e entram em `tombstones` com pai e referências de volumes. Transferências locais não entram na dobra, pois dependem da máquina. Seus efeitos locais estão em §12.

### 7.6 Demais operações

- `favorite` e `open`: a última na ordem canônica vence. `open` usa o `at` do evento.
- `record_hash`: aceito se `integrity="unknown"` e `content_rev == expect`, gravando `sha256` e `integrity="recorded"`. Um segundo `record_hash` com hash diferente gera `hash_conflict` e mantém o primeiro valor, com alerta de possível divergência de conteúdo.
- `writer`, `mode`, `retire` e `ack` atualizam apenas o estado de controle.

## 8. Procedimento de sincronização

### 8.1 Outbox

Cada mutação local grava, em **uma** transação SQLite, a mudança especulativa, o incremento de `dseq` e a linha da outbox `{op_id, dseq, body, caption, state, message_id}`. O corpo é congelado nesse momento, inclusive `base` e `dprev`. A UI só confirma a ação depois do commit.

### 8.2 Publicação

- O publicador envia a linha pendente de menor `dseq` com a semântica de `RemoteStore.publish`: marcadores `send:` e `flight:` pela legenda, `find(legenda)` após ambiguidade e `send_unconfirmed` sem reenvio. Um evento incerto bloqueia os seguintes do mesmo dispositivo.
- Confirmado o envio, a linha recebe o `message_id` e o evento passa ao log confirmado na posição desse ID.
- `put_file` e `set_content` só entram na outbox depois da confirmação do manifesto e de todos os volumes, como na v1.

### 8.3 Leitura

- Varredura completa do histórico ao abrir a sessão e antes de qualquer operação destrutiva ou de controle.
- Varreduras incrementais, do mais novo para o mais antigo, até a marca `W` menos uma sobreposição mínima de 200 mensagens.

### 8.4 Chegada tardia e ordem invertida

Um evento novo com `message_id` menor que o último dobrado provoca nova dobra a partir do checkpoint local mais recente com `upto` menor que esse ID, ou da gênese. Checkpoints locais são materializados a cada 500 eventos. O diagnóstico `late_arrival` torna o horizonte instável. O resultado final depende só do conjunto de eventos, não da ordem de leitura.

### 8.5 Horizonte estável

`H` é estável quando duas varreduras completas, separadas por pelo menos `T_settle` (padrão 120 s), encontraram o mesmo conjunto de eventos com `message_id ≤ H`, sem `invalid_event`, quarentena, lacuna ou fork até `H`. Checkpoints, barreira, `purge` e qualquer avaliação destrutiva exigem horizonte estável.

### 8.6 Falha no meio da sincronização

| Ponto | Recuperação |
|---|---|
| Antes do commit da outbox | A ação não ocorreu e a UI não a confirmou. |
| Após o commit, antes do envio | Reenvio do mesmo corpo e da mesma legenda. |
| Durante o envio (`flight:` gravado) | `find(legenda)`. Sem mensagem e sem prova de falha: `send_unconfirmed` e bloqueio. |
| Envio efetivado sem registro local | `find(legenda)` confirma e grava o `message_id`. |
| Durante a dobra | A dobra e a marca `W` são gravadas na mesma transação; a repetição parte da marca anterior. |
| Durante um checkpoint | Checkpoint é opcional e segue o mesmo fluxo de publicação. |

## 9. Checkpoints v2

- Corpo: `{"v":2,"t":"ckpt","ns","op_id","device","upto":H,"fence":F,"state":{...},"state_hash"}`, com `state` no formato de §5.6.
- O autor só publica com `H` estável, igual ao `message_id` de um evento confirmado.
- O leitor ordena os checkpoints por `upto` decrescente e aceita o primeiro cujo `state_hash` confere com o `state`, cujo `fence` coincide e que concorda com a dobra local quando esta já alcançou `H`. Divergência: `checkpoint_mismatch`, checkpoint ignorado e operações destrutivas bloqueadas. Checkpoints concorrentes com o mesmo `H` são idênticos; com `H` diferentes, vale o maior válido.
- Eventos com `message_id > H` são sempre reaplicados, inclusive os concorrentes publicados durante a montagem do checkpoint e os com `base < H`. A ordem depende do `message_id`, não da base, então nenhum evento posterior é descartado.
- Checkpoints e eventos antigos nunca são apagados. A compactação fica fora desta etapa. Um checkpoint acima de 16 MiB não é publicado, herdando o limite v1.

## 10. Compatibilidade retroativa e migração

### 10.1 Barreira de migração

- Pré-condições: escritor único, journal local sem pendências (`remote_message_id` preenchido), `recover()` com topo remoto igual ao local e horizonte estável.
- A barreira é uma mensagem v1 `t="ops"` com `u="<seq>-<token>"`, `seq` igual ao topo mais um e `prev` igual ao token do topo. O corpo é `{"v":2,"seq","prev","token","op":"sync_v2_fence","device","genesis_hash"}`.
- Clientes v1 falham de forma segura: `_read_metadata` rejeita corpo com `v≠1` (`integrity`) e um `seq` repetido gera `catalog_conflict`. [V por leitura do código; teste obrigatório na 31.2]
- `F` é o `message_id` da barreira válida de menor ID. Outra barreira gera `fence_conflict` e é ignorada; seu autor refaz a gênese.
- `G` é o estado da recuperação v1 até `seq - 1` da barreira, com `rev` e `content_rev` vazios. `genesis_hash` é o hash de §5.6 sobre `G`.
- Mensagens v1 `ops` ou `snapshot` com `message_id > F` ou `seq ≥` o `seq` da barreira ficam em quarentena `legacy_after_fence`. Seus manifestos viram referências protegidas e a UI oferece importação manual. Um fork v1 anterior a `F` mantém o `catalog_conflict` atual.
- O primeiro evento v2 do autor da barreira é `hello`, seguido de `writer` com o próprio `device` e `mode=single`.

### 10.2 Convivência com o formato atual

- Manifestos v1 continuam sendo o formato de conteúdo. `put_file` e `set_content` embutem o objeto do manifesto publicado.
- Legendas de volume, manifesto e cópia permanecem inalteradas.
- Referências compartilhadas: vários manifestos podem apontar para a mesma mensagem, inclusive importações. A contagem usa canal e `message_id`, como em `plan_purge` e `plan_orphans`.
- Uploads em andamento durante a migração continuam pelos checkpoints existentes e, ao terminar, geram `put_file` em vez de revisão v1. Um nó local `uploading` continua fora do estado confirmado até o `put_file` ser aceito.
- `has_catalog` e `recover` v1 ignoram `t="ev"` e `t="ckpt"`. Por isso a barreira é obrigatória.
- `plan_orphans` e o executor de órfãos v1 tratam tipos desconhecidos como impedimento (`invalid_publication_reference` ou `ValueError`). [V]

## 11. Travas de operações destrutivas

- **D1.** A exclusão física (`deleteMessages`) continua desabilitada em produção e por padrão. Com sync v2 ativo, fica desabilitada em todos os ambientes, exceto simulação, até uma decisão explícita posterior à 31.3.
- **D2.** `purge` só é emitido com horizonte estável, como única operação do evento e com `expect` preenchido. A dobra garante a rejeição integral em caso de concorrência (§7.5).
- **D3.** A exclusão física de um volume `M` exige todas as condições: tombstone aceito no estado confirmado e horizonte estável depois dele; `ack` com `base` maior ou igual ao tombstone de todo dispositivo não `retired`; varredura completa sem chegada tardia, quarentena, lacuna, fork, `invalid_event`, `checkpoint_mismatch` ou `fence_conflict`; `M` ausente de qualquer manifesto em nós vivos ou na lixeira, na outbox local, em eventos em quarentena, em mensagens v1 após `F`, em checkpoints e em manifestos publicados no canal; ausência de metadados de outro namespace; ausência de transferência local ativa que use `M`.
- **D4.** A limpeza de volumes nunca referenciados fica proibida em multidispositivo. Legendas de volume não identificam namespace nem dispositivo, e um upload de outro dispositivo ainda sem manifesto parece órfão. A única exceção futura é um `abandon_upload` do autor, somado às condições de D3.
- **D5.** A retenção automática da lixeira fica desabilitada com sync v2 ativo, porque usa relógio local.
- **D6.** Qualquer dúvida bloqueia. Nenhuma resolução automática executa ação destrutiva.
- **D7.** A limpeza do cache local da TDLib (`deleteFile`) não é afetada.

## 12. Efeitos locais

- A aplicação de um tombstone remoto NÃO DEVE apagar linhas de `transfer` ou `volume` por `ON DELETE CASCADE`. O nó fica oculto, e a transferência local termina ou pausa com motivo `remote_removed`. As linhas só são removidas depois da resolução local.
- A UI exibe conflitos, quarentenas e realocações com o nome original e o final.
- A projeção especulativa é recalculada a cada lote confirmado. Uma ação local pode aparecer renomeada ou realocada após a confirmação, sempre com registro visível.

## 13. Escritor único e gate de liberação

- Após a migração, `mode=single`. O escritor é o `device` do último `writer` aceito. Outro dispositivo assume com um evento `writer` confirmado explicitamente pelo usuário. Eventos do escritor anterior posteriores à troca ficam em quarentena `not_writer`, preservados e sem perda.
- `mode=multi` só pode ser publicado quando a 31.3 comprovar **todas** as invariantes I1–I20 com os cenários de §15, inclusive o teste aleatório, e quando P1 e P2 forem verificados com a conta real e registrados como [V] em `PROJECT_CONTEXT.md`.
- Se alguma invariante não for demonstrável, o VaultGram mantém o escritor único documentado e a escrita simultânea permanece bloqueada.

## 14. Matriz de invariantes

| ID | Invariante | Verificação |
|---|---|---|
| I1 | Convergência: réplicas com o mesmo conjunto de eventos até `H` têm o mesmo hash de estado. | S2, S5, S17, aleatório |
| I2 | Independência da ordem de leitura: chegadas tardias produzem o mesmo estado da leitura ordenada. | S5 |
| I3 | Idempotência: repetir `op_id` ou `(device, dseq)` não altera o estado. | S3, S4 |
| I4 | Outbox durável: ação confirmada na UI existe na outbox; repetições usam o mesmo corpo e a mesma legenda. | S3, S19 |
| I5 | Sem perda silenciosa: toda criação ou substituição aceita na outbox termina em nó alcançável (talvez renomeado, realocado ou copiado) ou em conflito registrado. | S10–S16 |
| I6 | Árvore acíclica e enraizada após cada evento. | S6, aleatório |
| I7 | Nomes únicos (`name_key`) entre irmãos fora da lixeira após cada evento. | S10, S11 |
| I8 | Todo pai existe e é pasta. | S7, S8, S15 |
| I9 | Tombstone aplicado só com as pré-condições de §7.5; senão, rejeição integral. | S14 |
| I10 | Um ID removido nunca reaparece. | S14, S8 |
| I11 | Âncora causal válida: `F ≤ base < message_id`; concorrência e forks detectados. | S2, S22 |
| I12 | Checkpoint correto: estado igual a `fold(≤ H)`; eventos acima de `H` sempre aplicados; checkpoint divergente ignorado. | S17, S18 |
| I13 | Compatibilidade: gênese igual à recuperação v1; clientes v1 falham de forma segura após `F`; manifestos v1 intactos. | S20, S21 |
| I14 | Nenhuma exclusão física ou GC sem D1–D6. | S24 |
| I15 | Volume referenciado por qualquer manifesto protegido nunca é candidato. | S24 |
| I16 | Isolamento de namespace: eventos alheios ignorados e GC bloqueado. | S24 |
| I17 | Falha em qualquer ponto de §8.6 não perde nem duplica eventos. | S19 |
| I18 | Eventos remotos não apagam transferências ou checkpoints locais. | S26 |
| I19 | Toda requisição passa pela `Policy`; escrita só no canal autorizado; metadados nunca editados ou apagados. | Testes de política existentes e S24 |
| I20 | Em `mode=single`, eventos de não escritores nunca alteram o estado. | S23 |

## 15. Cenários obrigatórios de teste

Base da 31.2: transporte simulado com canal único, contador global de `message_id`, atraso de visibilidade por cliente, perda de resposta após envio efetivo, duplicação, inversão de ordem de leitura, partição e injeção de falha entre os passos de §8.6, com reabertura do SQLite. Nenhum teste de CI usa rede.

| ID | Cenário | Esperado |
|---|---|---|
| S1 | Dois clientes com edições sequenciais | Mesmo hash. |
| S2 | Partição: A e B fazem 50 operações aleatórias offline e reconectam | Mesmo hash e I5–I8. |
| S3 | Resposta perdida com envio efetivo | `find` confirma; um evento aplicado. |
| S4 | Publicação duplicada do mesmo corpo | Um evento aplicado. |
| S5 | B lê `m=11` antes de `m=10` | Nova dobra e hash igual ao da ordem correta. |
| S6 | A move X para dentro de Y; B move Y para dentro de X | Primeiro aplicado, segundo `cycle`; árvore acíclica. |
| S7 | Movimento para pasta enviada à lixeira em paralelo | `dest_trashed`; nó no lugar original. |
| S8 | Movimento para pasta removida por tombstone | `dest_removed`. |
| S9 | Renomeações concorrentes do mesmo nó | Última na ordem canônica vence. |
| S10 | Dois nós renomeados para o mesmo nome na mesma pasta | Posterior recebe ` (2)`. |
| S11 | Criações simultâneas com o mesmo nome (arquivo/arquivo, pasta/pasta, arquivo/pasta) | Sufixo, sem fusão, SHA-256 intacto. |
| S12 | `set_content` concorrente | Cópia de conflito com ID derivado; os dois manifestos alcançáveis. |
| S13 | Lixeira contra renomeação e contra `set_content` | Ambos aplicados; nó na lixeira. |
| S14 | `purge` contra alteração, restauração ou novo filho no lote | `purge_stale`; nada removido. |
| S15 | Criação em pasta enviada à lixeira em paralelo | Realocação para `rescue`. |
| S16 | Restauração com pai na lixeira | `restored_relocated`. |
| S17 | Checkpoints concorrentes e eventos publicados durante o checkpoint | Nenhum evento perdido; mesmo hash. |
| S18 | Checkpoint com `state_hash` adulterado ou divergente | Ignorado; operações destrutivas bloqueadas. |
| S19 | Falha injetada em cada ponto de §8.6 | Sem perda, sem duplicata, mesmo hash. |
| S20 | Catálogo v1 → barreira → v2; cliente v1 após a barreira; revisão v1 tardia; upload atravessando a migração | Cliente v1 falha com `integrity` ou `catalog_conflict`; revisão tardia em quarentena; upload vira `put_file`. |
| S21 | Duas barreiras concorrentes | Menor `message_id` vence; `fence_conflict`. |
| S22 | Lacuna de dispositivo e banco clonado (mesmo `dseq`) | Quarentena ou `device_fork`; destrutivas bloqueadas. |
| S23 | Escritor único: evento de não escritor e troca de escritor | Quarentena `not_writer`; troca respeitada. |
| S24 | Cada condição de D3 violada isoladamente; volume compartilhado por dois manifestos; metadado de outro namespace | Sempre bloqueado. |
| S25 | Vetores canônicos: JSON, `name_key`, nomes de conflito, IDs derivados e hash de estado | Golden files estáveis para Android. |
| S26 | Tombstone remoto com download local ativo | Transferência preservada, sem cascata. |

A 31.3 acrescenta um teste aleatório com sementes fixas (pelo menos 10.000 agendas, dois ou três clientes e falhas aleatórias), verificando I1–I18 após cada passo, e a verificação manual de P1 e P2 no canal VaultGram Test com a conta real.

## 16. Pontos de atenção no código atual

- **A1.** O journal v1 é uma cadeia linear de imagens completas. Dois escritores hoje produzem `catalog_conflict` e exigem intervenção manual.
- **A2.** `_ensure_reconciled()` roda uma vez por sessão, e `sync()` publica `seq+1` sem reconsultar o topo remoto. Um segundo escritor durante a sessão só é detectado na sessão seguinte, depois do fork já gravado no canal.
- **A3.** `created_at`, `modified_at`, `trashed_at` e `opened_at` vêm de `time.time_ns()` local. A v2 usa o `at` do corpo, determinístico mas sujeito a relógio errado; a retenção herda esse risco.
- **A4.** `transfer` e `volume` usam `ON DELETE CASCADE`. Um tombstone remoto pode apagar checkpoints e evidência de órfãos; a v1 só bloqueia transferências ativas.
- **A5.** Legendas de volume sem namespace e sem dispositivo impedem distinguir um upload remoto em andamento de um órfão (D4).
- **A6.** `documents()` percorre todo o histórico em páginas de 100 via `getChatHistory`. O custo cresce com o canal e pesa no `FLOOD_WAIT`. A leitura incremental troca custo por janela de detecção de chegadas tardias.
- **A7.** Snapshots são limitados a 16 MiB, sem segmentação, e o v1 só os usa em banco vazio.
- **A8.** `name_key` usa NFC e `str.casefold()` do Python, com limite de 255 pontos de código. Android precisa de case folding completo (ICU) e contagem por ponto de código, não por unidade UTF-16.
- **A9.** Timestamps em ns e `message_id` passam de 2^53. Parsers baseados em double são proibidos.
- **A10.** `open` e `favorite` geram revisões (`record(db, "open", ...)` a cada download verificado). O log fica ruidoso em multidispositivo; a 31.2 deve avaliar agregação.
- **A11.** `plan_orphans` trata marcadores `send:` de tipos novos como impedimento. É seguro, mas bloqueia o inventário até a 31.2 reconhecer `ev` e `ckpt`.
- **A12.** A ordem por `message_id` e a visibilidade (P1 e P2) estão documentadas, não verificadas com a conta real.
- **A13.** Copiar o SQLite para outra máquina duplica `device_id` e causa `device_fork`.

## 17. Parâmetros e questões para revisão

| Item | Proposta | Decisão pendente |
|---|---|---|
| `T_settle` | 120 s | Ajustar após medir P2. |
| Sobreposição da leitura incremental | 200 mensagens | Custo contra detecção. |
| Checkpoint local | A cada 500 eventos | Memória contra tempo de nova dobra. |
| Fusão de pastas homônimas | Não fundir; sufixo | Confirmar com o usuário. |
| Favoritos e recentes | Compartilhados | Avaliar recentes por dispositivo. |
| Formato do nome de conflito | `<stem> (conflito <device6>)<ext>` | Confirmar texto. |
| Troca de escritor | Evento `writer` com confirmação explícita | Definir fluxo na UI. |
| Retenção em multidispositivo | Desabilitada (D5) | Reavaliar após a 31.3. |

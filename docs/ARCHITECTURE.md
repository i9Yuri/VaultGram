# Arquitetura do VaultGram

## Transporte

A PoC verificou a TDLib oficial 1.8.72 compilada localmente e carregada por `ctypes`. O núcleo reutiliza o cliente `Td`, a autenticação e a sessão da PoC. O adaptador serializa o acesso ao cliente síncrono. Toda requisição continua passando por `Policy`, com restrições adicionais no perfil VaultGram Test. A integração do adaptador novo ainda depende do teste real descrito no contrato.

O envio guarda apenas a referência final `(chat_id, message_id)` e o ID único do documento. A confirmação precisa indicar o upload concluído. Cada volume leva a legenda imutável `VG1 {"v":1,"u":<id>,"i":<índice>,"n":<quantidade>,"h":<sha256>}`. Um envio confirmado é reconhecível mesmo após perda da resposta. O limite configurado é 2.000.000.000 bytes e os volumes preservam os bytes da origem.

## Camadas

```text
Interface PySide6
       |
       v
VaultService ── Catalog (SQLite)
       ├────── Transfers (fila e checkpoints)
       └────── RemoteStore (manifestos, journal, snapshots)
                    |
                    v
                Transport ── TdlibTransport ou transporte simulado
```

O núcleo depende da stdlib e reaproveita a codificação pura de volumes e legendas. Os contratos públicos estão em [CORE_API.md](CORE_API.md).

## Plataformas

`vaultgram.local` resolve as raízes locais e expõe as operações usadas para catálogo, perfil, segredo e arquivos temporários. `vaultgram.winfs` contém as chamadas nativas Windows. O núcleo continua independente de Qt e TDLib. `core/download_dest.py` mantém a montagem da fila vinculada a descritores POSIX ou handles NTFS.

`tdjson_ctypes.py` carrega a biblioteca oficial por caminho absoluto. A ordem é `VAULTGRAM_TDJSON_PATH`, quando definida, ou `lib` no pacote ou ao lado do executável empacotado. No Linux, ainda há fallback para `~/.local/share/vaultgram/lib/libtdjson.so`. O Windows carrega as dependências da pasta da DLL e de System32 e consulta a versão 1.8.72 de forma síncrona, antes de criar o cliente. [API JSON da TDLib](https://core.telegram.org/tdlib/docs/td__json__client_8h.html) · [Consulta de versão](https://core.telegram.org/tdlib/docs/classtd_1_1td__api_1_1get_option.html)

## Banco e recuperação

- `node` guarda árvore e metadados. Um índice único parcial garante nomes ativos únicos por pasta. A visibilidade de um nó depende dos ancestrais e o FTS5 indexa nomes.
- `transfer` guarda estados, comandos e checkpoints. `volume` guarda o hash do volume pendente e a referência quando confirmada.
- `journal` registra cada mutação e sua confirmação remota. `meta` registra identidade, bloqueio do transporte e tentativas de publicação. A sequência é encadeada por tokens.
- Um manifesto individual é publicado depois dos volumes e antes de confirmar a criação do arquivo no SQLite. O journal e os snapshots carregam os manifestos necessários à reconstrução.
- A recuperação reconcilia o prefixo local com o remoto, valida a continuidade e aplica mudanças e tombstones em uma transação. Renomear, mover e restaurar alteram somente o catálogo.
- O ambiente real atual usa o canal VaultGram Test para dados e catálogo. O namespace separa catálogos dentro do canal. Separação entre canais de dados e catálogo e perfil de produção permanecem no desenho futuro.

## Importação de documentos

O desktop consulta uma origem explícita por meio da fachada. O núcleo persiste a seleção na fila de transferências e pede ao transporte uma cópia nativa por mensagem. A identidade da cópia e as etapas de confirmação sobrevivem ao reinício. Cada referência no novo manifesto aponta para o canal do perfil ativo.

O manifesto de documento avulso registra uma referência e tamanho, com SHA-256 de conteúdo desconhecido. A primeira leitura completa registra o hash no catálogo e no journal. Para conjuntos VaultGram, o leitor existente valida o manifesto, e cada volume faz parte do plano apenas quando está explicitamente referenciado. Os hashes disponíveis continuam a ser verificados no download.

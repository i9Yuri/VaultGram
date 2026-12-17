# Segurança do VaultGram

Auditoria de 2026-12-14, conta pessoal principal. Cada item indica a evidência. Reexecutável: `pytest` (política, permissões, logout) e os comandos citados.

## Resumo
| # | Tema | Resultado |
|---|---|---|
| 1 | Procedência do `tdjson` | **Resolvido**: pacote de terceiros removido; `libtdjson.so.1.8.72` compilada localmente do `tdlib/td` (`13dc0eb1222c037858df722cb0141ec436bb23b2`) via `ctypes` |
| 2 | Comunicação externa | OK: 1 conexão observada, só faixa do Telegram. Fallbacks de DNS do TDLib existem no binário |
| 3 | Vazamento em logs/arquivos | **Corrigido** (log nível 0; sem segredos em disco fora dos 2 arquivos 0600) |
| 4 | Criptografia do banco | OK: cifrado com chave aleatória de 32 bytes. Chave fica no mesmo perfil de usuário |
| 5 | Permissões | **Corrigido** (havia 644/755/750) |
| 6 | Segredos no Git | OK: nenhum nas 3 revisões que tocam VaultGram |
| 7 | Operações de API | Escrita só `sendMessage` e `createNewSupergroupChat`; nada apaga/edita mensagens |
| 8 | Restrição de escrita ao canal | **Corrigido**: política deny-by-default na camada de transporte |
| 9 | Acesso a conversas alheias | **Corrigido** (havia caminho livre); resíduo do TDLib descrito abaixo |
| 10 | Revogação | `validate logout` + procedimento manual (abaixo) |

## 1. Procedência e integridade
- `tdjson 1.8.72`: autor individual ("AYMEN", repositório github.com/AYMENJD/tdjson), licença MIT, **não é o pacote oficial do Telegram**. Sem dependências Python. Sem assinatura/atestado no PyPI.
- Verificado: os 12 arquivos instalados batem com o `RECORD` (0 divergências); o wheel baixado do PyPI bate com o sha256 publicado; 10 de 11 arquivos instalados são idênticos ao wheel (a exceção é o `RECORD`, reescrito pelo instalador).
- A camada Python/C++ própria do pacote é um repasse de 4 funções (`td_create_client_id`, `td_send`, `td_receive`, `td_execute`), código lido (`tdjson.cpp`, 43 linhas): sem rede, sem logs, sem telemetria.
- **Substituição concluída (2026-12-14):** `libtdjson.so.1.8.72` compilada em Release a partir do repositório oficial `https://github.com/tdlib/td.git` no commit `13dc0eb1222c037858df722cb0141ec436bb23b2` via `scripts/build_tdlib.sh` e carregada exclusivamente por `src/vaultgram/poc/tdjson_ctypes.py` (`ctypes`). O pacote `tdjson` de terceiros foi desinstalado do `.venv` e removido de `pyproject.toml`, sem fallback. A sessão existente foi reutilizada com 0 interações.
- `pip-audit`: nenhuma vulnerabilidade conhecida nas dependências instaladas (consulta só envia nomes/versões públicos).

## 2. Comunicação externa
- Observado com a sessão real durante 15 s (`ss -tunp` por PID): **uma** conexão TCP, `149.154.175.51:443`, faixa do Telegram (AS62041).
- Strings do binário indicam mecanismos de fallback do TDLib oficial, usados só se os servidores do Telegram não forem alcançáveis: DNS-over-HTTPS (`dns.google`, `mozilla.cloudflare-dns.com`), Firebase/Google (`reserve-5a846.firebaseio.com`, `firestore.googleapis.com`) para obter endereços, e `software-download.microsoft.com` (domínio de camuflagem TLS). Não observados em execução. Eles revelam seu IP a essas empresas, não conteúdo.
- O código do projeto não importa `urllib`, `requests`, `socket` nem `logging`.
- Fora do projeto: o IDE/agente tem hooks de telemetria que recebem comandos e saídas das ferramentas do agente. Segredos digitados no seu terminal não passam por eles; nunca cole telefone, código, 2FA ou `api_hash` no chat.

## 3. Vazamento de segredos
- Logs do TDLib no nível 1 chegaram a imprimir um ID de usuário (bot) no stderr. Agora o nível é 0 (só erros fatais): login real posterior não imprimiu nada do TDLib.
- O código imprime apenas nomes de estados e códigos de erro do TDLib (teste `test_authenticate_reaches_ready_through_all_prompts` verifica que telefone, código, 2FA e `api_hash` não aparecem na saída).
- Varredura (só booleanos) por `api_hash` e pela chave do banco em `tdlib_db`, `tdlib_files`, `results/` e na árvore do projeto: **nenhuma ocorrência**.
- Resultados de validação contêm apenas contagens, tempos e IDs de mensagens do canal de teste.

## 4. Criptografia do banco
- `database_encryption_key` = 32 bytes aleatórios (`secrets.token_bytes`) em base64, em `~/.config/vaultgram/tdlib.key` (0600).
- `db.sqlite` e `td.binlog` não têm cabeçalho SQLite em claro e não contêm a chave nem o `api_hash` em texto: estão cifrados pelo TDLib, não só protegidos por permissão.
- Limite: a chave está no mesmo usuário Linux. Protege contra cópia isolada do banco (backup, nuvem, outro usuário), não contra malware rodando como você. Para mais proteção, guardar a chave no chaveiro do KDE (fase futura).
- `tdlib_files` guarda em claro apenas os arquivos de teste baixados.

## 5. Permissões (antes → depois)
Antes: `db.sqlite` 644, `tdlib_db`/`tdlib_files` 750, `results`/`poc_work` 755 (diretório pai 0700 já bloqueava outros usuários). Depois: todos diretórios 0700, arquivos 0600 (`harden_permissions`, executado ao abrir e ao fechar o cliente; `umask 077` no processo). Verificado com `find -perm /077`: vazio. A sessão continuou válida (login com 0 interações).

### Windows

O Windows guarda os dados per-user em `%LOCALAPPDATA%/VaultGram`. DACLs protegidas e herdáveis concedem acesso ao SID do usuário e ao SYSTEM. A sessão recusa redirecionamentos e itens com DACL incompatível. DPAPI em escopo do usuário cifra o conteúdo de `credentials.json` e `tdlib.key` antes da gravação. O banco da TDLib continua cifrado com a chave aleatória do próprio perfil. Os arquivos em cache herdam a DACL.

Credenciais DPAPI e sessões locais devem ser recriadas ao migrar de Linux ou de conta Windows. O catálogo remoto pode ser recuperado pelo assistente. A proteção local delimita o acesso de outras contas comuns e mantém o usuário atual e os administradores como parte da fronteira de confiança. [DPAPI](https://learn.microsoft.com/en-us/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata) · [Controle de acesso a arquivos](https://learn.microsoft.com/en-us/windows/win32/fileio/file-security-and-access-rights)

## 6. Git
- `git grep` de `api_hash`, `api_id` e da chave em todas as revisões que tocam `VaultGram`, e na árvore de trabalho: nenhuma ocorrência. Nenhum arquivo rastreado de credenciais, chaves, sessões ou resultados (`.gitignore` cobre).
- Único telefone no histórico: número fictício `+5511999990000` em `tests/test_auth.py`.
- O repositório pai (monorepo) não foi auditado além de `VaultGram`.

## 7. Operações da API
Permitidas pela política (`src/vaultgram/poc/policy.py`): login (`setTdlibParameters`, `setAuthenticationPhoneNumber`, `checkAuthenticationCode/Password`), `close`, `getOption`; leitura restrita ao canal permitido (`getChat`, `getMessage`, `getChatHistory`, `searchChatMessages`); escrita: `sendMessage` (só no canal permitido); `getRemoteFile`, `getSupergroup`; `downloadFile`/`deleteFile` (apaga só a cópia local do cache do TDLib) apenas para arquivos vistos em respostas do canal permitido. Condicionais por flag explícita no comando: `createNewSupergroupChat` (`create-channel`) e `logOut` (`logout`). A política base nega exclusão, edição, encaminhamento e saída de chats. O adaptador de teste aplica a autorização específica descrita abaixo.

## 8 e 9. Restrição ao canal e acesso a outras conversas
- Antes: `--chat-id` e `--pick` (`getChats`) do PoC antigo aceitavam qualquer chat, e o padrão enviava para Mensagens Salvas. O código foi removido.
- Agora: toda requisição passa por `Policy.check` em `Td._send`, antes de `td_send` (testes: 15 operações negadas por padrão, `chat_id` aninhado e `from_chat_id` checados, flags liberam só a operação própria, arquivos só após aparecerem em resposta do canal permitido, nada chega ao TDLib quando negado). IDs de chat vindos de manifestos remotos também são validados.
- Resíduo inerente ao TDLib: com a sessão ativa, o servidor envia updates de **todas** as conversas da conta ao processo, e o TDLib mantém cache local (cifrado) de chats/mensagens recebidos enquanto o cliente roda. O VaultGram descarta esses updates antes de guardá-los em memória (teste) e não os lê nem imprime, mas o cache do TDLib existe enquanto `use_message_database` estiver ativo (necessário para `getChat` após reinício). Mitigação: processos curtos, banco cifrado, permissões 0600.
- A sessão aparece em Dispositivos como "VaultGram PoC".

## 10. Revogar a sessão
1. Pelo app: `.venv/bin/python -m vaultgram.poc.validate logout` (pede "sim"; envia `logOut`, apaga o banco local).
2. Manual (não exige o VaultGram): Telegram → Configurações → Dispositivos → "VaultGram PoC" → Encerrar sessão. Para encerrar todas as outras: "Encerrar todas as outras sessões".
3. Depois: `rm -rf ~/.local/share/vaultgram/tdlib_db ~/.local/share/vaultgram/tdlib_files ~/.config/vaultgram/tdlib.key`.
4. O `api_hash` não dá acesso à conta; se quiser descartá-lo, apague `~/.config/vaultgram/credentials.json`. Se houver suspeita de comprometimento do telefone/2FA, altere a senha 2FA em Privacidade e Segurança.

## Núcleo v1

`VaultChannelPolicy` mantém a negação por padrão e fixa um único canal. A sessão valida o ID do canal e do supergrupo, o tipo canal e a ausência de username público ou conversa vinculada antes das operações do núcleo. O download confere canal, mensagem, ID único, legenda e hashes. O adaptador aceita apenas documentos identificados com `VG1`. O perfil `simulation` usa outro transporte e outra identidade de banco. O contrato de produção exige um canal distinto do teste, sessão e catálogo próprios e identidade idêntica no transporte e no banco. A exclusão física em produção permanece bloqueada.

`purge(confirm=True)` remove do catálogo somente a subárvore identificada na lixeira. O tombstone é reaplicado na reconstrução. A política continua negando edição, criação de canal e revogação de sessão no adaptador do núcleo. A limpeza opcional via `deleteFile` se refere à cópia local recém-baixada e autorizada no cache do TDLib.

O controle de transferências autoriza o upload preliminar apenas para o caminho preparado pela operação, seu cancelamento apenas para o ID retornado e o cancelamento de download apenas para o ID ativo obtido no canal permitido. O cancelamento nunca chama `deleteMessages`.


### Exclusão de volumes no perfil VaultGram Test

O opt-in é exclusivo de uma sessão validada no canal privado configurado. O executor autoriza um volume de cada vez após confirmar o tombstone. A política restringe `getMessages`, `getMessageProperties` e `deleteMessages` às requisições exatas e ao canal autorizado. O adaptador confere a legenda canônica de volume, ID, UID e tamanho, exige permissão de exclusão para todos e envia um único ID com `revoke=true`.

A TDLib 1.8.72 pode remover a mensagem do cache antes do retorno de `deleteMessages` e restaurar o marcador local pelo binlog ao reiniciar. O núcleo guarda o recibo positivo no SQLite separadamente do checkpoint final. 404, updates de cache, falhas de autorização ou comunicação e ausência sem recibo não concluem a remoção, inclusive antes da primeira tentativa local. Depois do tombstone confirmado, um lote incerto pode aguardar nova evidência enquanto os outros itens continuam acessíveis para alterações e transferências. A retomada revalida o tombstone e as referências exatas antes de repetir uma remoção. O opt-in permanece desligado no uso normal. A integração foi validada com stubs.

Base consultada no checkout local do commit `13dc0eb`. [Esquema TDLib](https://github.com/tdlib/td/blob/13dc0eb1222c037858df722cb0141ec436bb23b2/td/generate/scheme/td_api.tl) · [Consulta, cache e replay do binlog](https://github.com/tdlib/td/blob/13dc0eb1222c037858df722cb0141ec436bb23b2/td/telegram/MessagesManager.cpp) · [Resposta de exclusão do servidor](https://github.com/tdlib/td/blob/13dc0eb1222c037858df722cb0141ec436bb23b2/td/telegram/MessageQueryManager.cpp)


## Configuração inicial de produção

A política de provisionamento autoriza a conta autenticada e uma solicitação de criação por sessão, ligada a uma intenção persistida com marca na descrição. A criação não aceita fórum, importação ou temporizador de remoção. A descoberta não enumera os chats da conta. Se a pessoa informar um link privado de mensagem, a política autoriza apenas a resolução da referência exata para carregar o canal na sessão, sem conceder acesso ao arquivo dessa mensagem. Cada acesso usa um único ID indicado, com verificação do canal privado, do papel de proprietário/membro e do temporizador no início da sessão. Recuperação usa acesso somente leitura. O único documento publicável no transporte de configuração é o marcador de identidade `storage` v1.

A TDLib 1.8.72 não expõe uma chave de idempotência para a criação. Após perda da resposta, a configuração exige confirmação pelo ID e pela marca antes de prosseguir. O catálogo é preparado separadamente e instalado com operação sem sobrescrita. As credenciais e a sessão permanecem fora do Git, e `deleteMessages` segue negado. Validação por stubs. [Esquema TDLib](https://github.com/tdlib/td/blob/13dc0eb1222c037858df722cb0141ec436bb23b2/td/generate/scheme/td_api.tl) · [Envio da criação em ChatManager](https://github.com/tdlib/td/blob/13dc0eb1222c037858df722cb0141ec436bb23b2/td/telegram/ChatManager.cpp)

## Limpeza de volumes órfãos

Somente o transporte simulado com consulta objetiva de ausência pode executar a limpeza. A TDLib permanece desabilitada para essa operação em teste e produção. Uma confirmação inconclusiva conserva o checkpoint. O executor verifica referências locais e metadados remotos para cada candidato. Em canais com metadados de outro namespace, o lote fica impedido.

## Importação do Telegram

A seleção explícita autoriza a consulta de documentos somente da origem indicada. A política confere cada requisição de resolução, busca, leitura ou cópia em um escopo pontual. As respostas da origem não ampliam a lista de chats ou arquivos autorizados. A leitura de conteúdo da origem é temporária e limitada ao arquivo de manifesto escolhido, com verificação de tamanho e SHA-256.

A cópia usa `sendMessage` com `inputMessageForwarded` e `messageCopyOptions` para enviar ao canal do perfil ativo. O adaptador consulta as permissões de copiar e encaminhar e respeita a proteção da conversa e da mensagem. O destino, a legenda e a referência da origem são validados. A confirmação exige ID final no canal ativo, legenda esperada, UID e tamanho coincidentes. O procedimento preserva as mensagens de origem e mantém as cópias fora dos candidatos à exclusão física. [Esquema oficial do TDLib 1.8.72](https://github.com/tdlib/td/blob/13dc0eb1222c037858df722cb0141ec436bb23b2/td/generate/scheme/td_api.tl)

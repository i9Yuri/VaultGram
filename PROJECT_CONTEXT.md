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

## Auditoria de segurança (2026-12-14)
Detalhes e evidências em `docs/SECURITY.md`. Resumo: sessão real ativa (3 interações, depois 0); banco TDLib cifrado; conexão só ao Telegram; nenhum segredo no Git. Corrigido: permissões frouxas (agora 0700/0600 + umask 077), log do TDLib nível 0, descarte de updates de outros chats, remoção do PoC antigo que aceitava qualquer chat, `Policy` no transporte (escrita só no canal permitido; sem apagar/editar). Novo: `validate logout`. Risco residual em substituição: `tdjson_ctypes.py` (`ctypes` sobre `libtdjson.so` oficial) e `scripts/build_tdlib.sh` (commit `13dc0eb1222c037858df722cb0141ec436bb23b2`, Release `-j8`) estão prontos e testados (56 testes). Falta instalar `gperf` (`sudo dnf install -y gperf`) e rodar `./scripts/build_tdlib.sh` para validar a biblioteca oficial e remover `tdjson` de `pyproject.toml`. Contrato para o próximo agente: toda nova operação do TDLib exige entrada explícita em `policy.py` e teste.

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
- `AGENTS.md`: arquivo real que declara que `~/.agents/AGENTS.md` continua valendo; o global não foi tocado. `GEMINI.md` segue symlink para `../GEMINI.md` e `.agents/` é config local: ambos não rastreados, não commitados.
- Isolamento do Git (NÃO executado, aguarda sua autorização). Opção recomendada: `git subtree split --prefix=VaultGram -b vaultgram-only` no monorepo e depois `git clone --branch vaultgram-only ../ ~/Desktop/Yuri/Projects/VaultGram-repo`: preserva o histórico e não altera o pai. Alternativa: `git init` dentro de `VaultGram` + `git rm -r --cached VaultGram` no pai (altera o pai; evitar sem backup).

## Decisões
- `libtdjson.so` oficial (TDLib 1.8.72, commit `13dc0eb1222c037858df722cb0141ec436bb23b2`) via `ctypes` (`tdjson_ctypes.py`), sem pacote `tdjson` de terceiros. Chat de teste = canal privado dedicado; `Policy` deny-by-default no transporte.
- Referência persistente = `(chat_id, message_id)` final; ID temporário nunca é salvo. Legenda imutável `VG1 {...}` por volume; renomear/mover só altera o catálogo.
- Catálogo remoto = snapshot + journal + manifestos em chat dedicado.
- Repo git é o monorepo `../`; `AGENTS.md` local substituiu o symlink do global (o global segue valendo).

## Contratos para o próximo agente
`docs/ARCHITECTURE.md` seções 3 a 5 (Transport, Catalog, TransferEngine, RecoveryService, esquema SQLite, manifestos). Código reutilizável já existente: `poc/volumes.py` (split/reassemble/manifesto), `poc/events.py` (legendas `VG1`, envio pendente→final, referência de documento), `poc/metrics.py`, cliente `Td` em `poc/tdlib_poc.py` (vira `TdlibTransport`).

## Critérios de aceitação do núcleo (Fase 2)
1. Todos os passos de `validate` com `ok: true` na conta real (pré-requisito).
2. `Catalog` SQLite conforme esquema, migrável, com journal de operações; renomear/mover não toca em volumes.
3. `TransferEngine` retoma após kill -9 sem duplicar volumes (checagem por legenda).
4. Divisão/remontagem com `FakeTransport`: arquivo > 2 GB sintético (esparso) com hash igual, sem rede nos testes.
5. Erros tipados (`FloodWait`, `NetworkError`...) com backoff; sem contornar limites.
6. `core` sem imports de Qt/`tdjson`; pytest e ruff verdes.

## Próximos passos
1. Você roda os 5 comandos; me avise e eu leio `results/*.json`, corrijo bugs da PoC, registro "Resultados reais" e promovo [D]→[V] em `ARCHITECTURE.md`.
2. Você decide sobre o isolamento do Git.
3. Fase 2 (núcleo) só depois do item 1.

## Regras críticas para IAs
Nunca expor/commitar segredos ou sessões; nunca ler chats não escolhidos nem alterar grupos existentes; commitar só caminhos de `VaultGram/`.

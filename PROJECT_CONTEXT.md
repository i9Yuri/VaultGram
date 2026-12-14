# PROJECT_CONTEXT: VaultGram

## Visão geral
App desktop pessoal (Nobara/KDE, uso local e privado) que usa a conta Telegram do dono como backend de armazenamento, estilo Drive. Stack: Python 3.14, PySide6 6.11, TDLib via wheel `tdjson` 1.8.72, SQLite, pytest, ruff.

## Estado real (Fase 1, 2026-12-14)
| Item | Resultado |
|---|---|
| `tdjson` 1.8.72 (TDLib layer 236) em Python 3.14 / Nobara 44 x86_64 | **Funciona.** Wheel traz `libtdjson`, sem compilar nada |
| PoC até o login | **Verificado.** TDLib inicializa, `setTdlibParameters` aceito, chega a `authorizationStateWaitPhoneNumber` (com api_id fictício, sem enviar dados reais) |
| Login real, 2FA, upload, download, SHA-256, recuperação por busca | **NÃO executado.** Faltam `api_id`/`api_hash` (https://my.telegram.org) e a sua interação (telefone, código, 2FA) |
| Testes | `pytest`: 6 passam (parsers puros de eventos/legendas). `ruff`: limpo |
Bug real achado ao rodar: `tdjson` exige `bytes` em `td_send`/`td_execute` (corrigido).
Limitações: fatos sobre IDs pendentes/finais, `remote.id`, busca por legenda e limites 2000/4000 MiB estão marcados **[D]** em `docs/ARCHITECTURE.md` até o PoC rodar com a conta real.

## Mapa
- `src/vaultgram/poc/events.py`: funções puras (resultado de envio, referência de documento, legenda `VG1`)
- `src/vaultgram/poc/tdlib_poc.py`: PoC interativa (cliente `Td`, login, escolha de chat, upload/download/recuperação)
- `tests/test_poc_events.py` | `docs/ARCHITECTURE.md` (contratos, esquema, manifestos, recuperação) | `docs/ROADMAP.md`

## Como executar
1. Crie `api_id`/`api_hash` em my.telegram.org. Exporte `VAULTGRAM_API_ID` e `VAULTGRAM_API_HASH`, ou grave `~/.config/vaultgram/credentials.json` (`{"api_id":..., "api_hash":"..."}`, chmod 600).
2. `cd VaultGram && .venv/bin/python -m vaultgram.poc.tdlib_poc` (padrão: Mensagens Salvas, 3 MiB aleatórios; `--size-mib N`, `--chat-id ID`, `--pick` lista 30 títulos só se pedido). Pede telefone, código e senha 2FA no terminal sem eco/log. Sai com 0 se SHA-256 igual e recuperação por busca ok.
3. Testes: `.venv/bin/pytest -q`; lint: `.venv/bin/ruff check src tests`.
Dados locais ficam fora do repo: `~/.local/share/vaultgram` (banco TDLib com chave aleatória em `~/.config/vaultgram/tdlib.key`, 0600).

## Decisões
- `tdjson` direto, sem `python-telegram`. Chat de teste padrão = Mensagens Salvas (não lista chats).
- Referência persistente = `(chat_id, message_id)` final; ID temporário nunca é salvo. Legenda imutável `VG1 {...}` por volume; renomear/mover só altera o catálogo.
- Catálogo remoto = snapshot + journal + manifestos em chat dedicado.
- Repo git é o monorepo `../`; `AGENTS.md` local substituiu o symlink do global (o global segue valendo).

## Próximos passos
1. Você roda a PoC (passo 1-2) e me passa só a saída final; então promovo [D]→[V] na arquitetura e anoto os resultados aqui.
2. Fase 2: núcleo (`Catalog`, `FakeTransport`, volumes, `TransferEngine`) com TDD. Ver `docs/ROADMAP.md`.

## Regras críticas para IAs
Nunca expor/commitar segredos ou sessões; nunca ler chats não escolhidos nem alterar grupos existentes; commitar só caminhos de `VaultGram/`.

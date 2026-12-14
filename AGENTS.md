# VaultGram: instruções para agentes (Antigravity e Codex)

As regras globais do usuário (`~/.agents/AGENTS.md`) continuam valendo. Aqui só o específico do projeto.
Contexto e estado real: `PROJECT_CONTEXT.md`. Desenho: `docs/ARCHITECTURE.md`. Plano: `docs/ROADMAP.md`.

## Comandos
- Ambiente: `uv venv --python 3.14 .venv && uv pip install -e . pytest ruff` (já existe `.venv`).
- Testes: `.venv/bin/pytest -q` | Lint: `.venv/bin/ruff check src tests && .venv/bin/ruff format --check src tests`
- PoC (interativa, precisa do usuário): `.venv/bin/python -m vaultgram.poc.validate {setup|login|create-channel|validate|bench|logout}`

## Regras do projeto
- Stack: Python, PySide6, TDLib (wheel `tdjson`), SQLite (stdlib `sqlite3`), pytest, ruff. Sem servidores, Docker ou frameworks extras.
- Camadas: `core` não importa Qt nem TDLib; `transport` é o único que importa `tdjson`; a UI só fala com o fachada do core. Contratos em `docs/ARCHITECTURE.md`.
- Nunca ler chats além do escolhido pelo usuário, nem modificar grupos existentes. Toda requisição ao TDLib passa por `vaultgram.poc.policy.Policy` (nega por padrão; escrita só no canal permitido). Detalhes: `docs/SECURITY.md`.
- Nunca imprimir, logar ou commitar api_hash, telefone, códigos, senha 2FA, chave do banco ou arquivos de sessão. Segredos ficam em `~/.config/vaultgram` e `~/.local/share/vaultgram` (fora do repo).
- TDD; não enfraquecer testes. Testes de CI nunca tocam a rede: use um transporte falso.
- O repo git é o monorepo pai (`../`). Commite apenas caminhos de `VaultGram/` (`git add VaultGram/...`).
- Fatos sobre o Telegram só entram como "verificado" depois de executados com a conta real; caso contrário, rotule "documentado".

# VaultGram

Aplicativo desktop pessoal, local e privado para armazenamento e organização de arquivos utilizando a conta pessoal do Telegram como backend, com experiência inspirada no Google Drive e integração nativa ao KDE Plasma.

## Visão geral

O VaultGram opera integralmente na máquina do usuário, sem servidores intermediários, contêineres ou serviços externos. A interface gráfica em PySide6 comunica-se exclusivamente com o núcleo local em Python, que mantém o catálogo hierárquico em SQLite e publica revisões incrementais e manifestos em um canal privado dedicado do Telegram por meio da biblioteca oficial TDLib.

## Principais capacidades

- **Autenticação local segura:** fluxo completo de login no Telegram com suporte a verificação em duas etapas (2FA) e persistência de sessão cifrada localmente.
- **Divisão e integridade:** fragmentação automática de arquivos acima de 2.000.000.000 bytes em volumes sem compressão, com verificação SHA-256 por volume e por arquivo completo na remontagem atômica.
- **Fila persistente e escalonamento inteligente:** controle de pausa manual/automática, retomada, cancelamento, priorização manual e alternância entre *Fila inteligente* (padrão) e *Ordem de chegada*. Arquivos pequenos utilizam faixa expressa concorrente com prioridade nativa da TDLib sem interromper transferências grandes, com preempção cooperativa entre volumes e proteção anti-inanição.
- **Preservação de timestamps:** captura em UTC da data de criação (birth time via `statx`, quando suportado) e modificação original separadas das datas do VaultGram, com restauração do `mtime` após download íntegro.
- **Catálogo virtual e busca:** pastas hierárquicas, download recursivo de pastas (incluindo subpastas vazias), renomeação e movimentação lógica sem retransmissão de volumes, busca global (SQLite FTS5), favoritos, recentes e lixeira.
- **Catálogo recuperável:** publicação de manifestos, journal de operações e snapshots no canal remoto, permitindo reconstruir as revisões publicadas em caso de perda do banco local.
- **Interface desktop:** visualizações em lista e grade, seleção por retângulo, drag-and-drop interno e envio externo do Dolphin, painel de detalhes e painel inferior expansível de transferências.

## Armazenamento de produção e lixeira

- **Perfis separados.** Em **Configurações → Telegram e catálogo**, é possível criar um canal privado dedicado, descobrir um armazenamento por IDs informados, recuperar um catálogo ou retomar a configuração. Produção usa canal distinto do teste, identidade própria (canal, namespace e versão do protocolo), credenciais, sessão, cache e SQLite separados. A recuperação preserva catálogos locais existentes. A troca de perfil exige sincronização do catálogo e resolução das transferências e exclusões pendentes.
- **Lixeira e retenção.** O prazo de 30 dias em UTC é exibido na lixeira. O executor persistente de exclusão definitiva tem confirmação, tombstone remoto e checkpoints por volume. O desktop mantém a exclusão física desabilitada, inclusive para itens vencidos. Sem recibo de exclusão, a ausência no cache mantém o lote pendente.
- **Volumes órfãos.** O núcleo tem um inventário local somente leitura para identificar volumes em uso, recuperáveis, descartáveis ou incertos. A remoção física de órfãos ainda não foi implementada.

Use **um único escritor por canal e namespace**, inclusive entre dispositivos. A recuperação depende do journal e dos snapshots acessíveis e cobre alterações publicadas. Volumes cujo catálogo ainda não foi publicado podem ficar órfãos após a perda do SQLite local.

A referência de validação desta consolidação é **319 testes aprovados**. Provisionamento, recuperação e troca de perfil de produção, retenção e execução de exclusão foram exercitados com simulação ou stubs. A operação desses fluxos em um armazenamento real de produção ainda precisa de validação.

## Arquitetura

O projeto é dividido em três camadas desacopladas:

- `src/vaultgram/core/`: catálogo SQLite (`WAL`, `PRAGMA foreign_keys=ON`), fila persistente (`Transfers`), divisão/remontagem de volumes, codec de manifestos e serviço de recuperação. Não importa Qt nem TDLib.
- `src/vaultgram/transport/`: adaptador da TDLib (`TdlibTransport`) sobre `libtdjson.so` compilada localmente e carregada via `ctypes` (`src/vaultgram/poc/tdjson_ctypes.py`), sem dependências de pacotes de terceiros para o wrapper TDLib.
- `src/vaultgram/ui/`: interface desktop PySide6 (`VaultWindow`, `DesktopController`, modelos, delegates e páginas).

Detalhes adicionais estão documentados em `docs/ARCHITECTURE.md`, `docs/CORE_API.md`, `docs/DESKTOP.md` e `docs/SECURITY.md`.

## Segurança e privacidade

- **Política deny-by-default:** toda requisição enviada à TDLib passa por `vaultgram.poc.policy.Policy`, restringindo leitura e escrita ao canal privado autorizado e bloqueando acesso ou alteração de outras conversas.
- **Isolamento de credenciais:** `api_id`, `api_hash`, chave do banco TDLib (`0600`) e arquivos de sessão permanecem fora do repositório em `~/.config/vaultgram` e `~/.local/share/vaultgram` (diretórios `0700`, `umask 077`).
- **Criptografia local:** o banco de sessão da TDLib é cifrado com chave aleatória de 32 bytes.

## Requisitos e compilação da TDLib

- Linux x86_64 (desenvolvido e validado no Nobara Linux / KDE Plasma Wayland)
- Python 3.14+, `uv`, `git`, `cmake`, `g++`, `gperf`, `ninja` (ou `make`), headers de OpenSSL e zlib

Compilação da biblioteca oficial TDLib 1.8.72 (commit `13dc0eb1222c037858df722cb0141ec436bb23b2`):

```bash
./scripts/build_tdlib.sh
```

Configuração do ambiente Python e execução:

```bash
uv venv --python 3.14 .venv
uv pip install -e . pytest ruff
./scripts/run.sh
```

Para instalar o atalho no menu de aplicativos do KDE Plasma:

```bash
./scripts/install-desktop.sh
```

## Testes e qualidade

```bash
.venv/bin/pytest -q
.venv/bin/ruff check src tests
.venv/bin/ruff format --check src tests
```

Os testes automatizados utilizam transporte simulado em memória e não realizam conexões reais ao Telegram.

## Licença

Copyright (c) 2026 Yuri Barbosa. Todos os direitos reservados. Consulte o arquivo [LICENSE](LICENSE) para detalhes.

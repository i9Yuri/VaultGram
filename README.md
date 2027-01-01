# VaultGram

Aplicativo desktop pessoal, local e privado para armazenamento e organização de arquivos utilizando a conta pessoal do Telegram como backend, com experiência inspirada no Google Drive e integração com o desktop via Qt.

## Visão geral

O VaultGram opera integralmente na máquina do usuário, sem servidor intermediário próprio ou contêineres. A interface gráfica em PySide6 comunica-se exclusivamente com o núcleo local em Python, que mantém o catálogo hierárquico em SQLite e publica revisões incrementais e manifestos em um canal privado dedicado do Telegram por meio da biblioteca oficial TDLib.

## Principais capacidades

- **Configuração inicial guiada:** o assistente em português cadastra as credenciais da API, abre ou reutiliza a sessão local cifrada e guia a criação ou recuperação de um armazenamento privado. O login aceita verificação por e-mail e em duas etapas. [Primeira execução](docs/DESKTOP.md#primeira-execução)
- **Divisão e integridade:** fragmentação automática de arquivos acima de 2.000.000.000 bytes em volumes sem compressão, com verificação SHA-256 por volume e por arquivo completo na remontagem atômica.
- **Fila persistente e escalonamento inteligente:** controle de pausa manual/automática, retomada, cancelamento, priorização manual e alternância entre *Fila inteligente* (padrão) e *Ordem de chegada*. Arquivos pequenos utilizam faixa expressa concorrente com prioridade nativa da TDLib sem interromper transferências grandes, com preempção cooperativa entre volumes e proteção anti-inanição.
- **Preservação de timestamps:** captura em UTC da data de criação e modificação original separadas das datas do VaultGram. A restauração após download íntegro inclui a modificação no Linux e também a criação no Windows quando conhecida.
- **Catálogo virtual e busca:** pastas hierárquicas, download recursivo de pastas (incluindo subpastas vazias), renomeação e movimentação lógica sem retransmissão de volumes, busca global (SQLite FTS5), favoritos, recentes e lixeira.
- **Importação do Telegram:** em **Novo → Importar do Telegram**, escolha uma origem explícita, busque documentos e copie documentos avulsos ou conjuntos VaultGram com manifesto v1 para o canal dedicado. A fila permite retomar a operação e o conteúdo é copiado dentro do Telegram, sem reupload pelo desktop. Origens restritas, documentos sem tamanho confirmado e manifestos legados da PoC ficam fora desse fluxo.
- **Catálogo recuperável:** publicação de manifestos, journal de operações e snapshots no canal remoto, permitindo reconstruir as revisões publicadas em caso de perda do banco local.
- **Interface desktop:** lista e grade, seleção por retângulo, movimentação por arraste, envio pelo Dolphin, painel de detalhes e painel inferior expansível de transferências. A identidade fixa **VaultGram Navy** usa azul-marinho em superfícies e azul suave para foco e progresso. Em janelas estreitas, os grupos da barra de arquivos passam para duas linhas. [Paleta oficial](docs/DESKTOP.md#identidade-visual-vaultgram-navy)

## Armazenamento de produção e lixeira

- **Perfis separados.** Em **Configurações → Telegram e catálogo**, é possível criar um canal privado dedicado, descobrir um armazenamento por IDs informados, recuperar um catálogo ou retomar a configuração. Produção usa canal distinto do teste, identidade própria (canal, namespace e versão do protocolo), credenciais, sessão, cache e SQLite separados. A recuperação preserva catálogos locais existentes. A troca de perfil exige sincronização do catálogo e resolução das transferências e exclusões pendentes.
- **Lixeira e retenção.** O prazo de 30 dias em UTC é exibido na lixeira. O executor persistente de exclusão definitiva tem confirmação, tombstone remoto e checkpoints por volume. O desktop mantém a exclusão física desabilitada, inclusive para itens vencidos. Sem recibo de exclusão, a ausência no cache mantém o lote pendente.
- **Volumes órfãos.** A manutenção em Configurações mostra o inventário local de volumes em uso, recuperáveis, descartáveis ou incertos. A limpeza manual persistente, com confirmação e retomada, funciona em simulação. Nos perfis TDLib de teste e produção, o inventário é somente leitura.

## Limitações operacionais

- Os arquivos dependem do serviço Telegram. Os canais privados não oferecem criptografia de ponta a ponta nem garantia de backup permanente.
- Use **um único escritor por canal e namespace**, inclusive entre dispositivos. A recuperação depende dos snapshots e do journal acessíveis e cobre alterações publicadas. A perda do SQLite após um envio ainda sem publicação no catálogo pode deixar volumes órfãos.
- Envios legados com evidência parcial de integridade exigem novo enfileiramento. Publicações ambíguas aguardam comprovação da tentativa. A montagem segura publica por hard link usando descritores no Linux e handles NTFS no Windows.
- Importação, provisionamento e troca de perfil de produção, retenção e fluxos de exclusão foram exercitados com transporte simulado ou stubs. A validação operacional desses fluxos com uma conta real continua pendente. A exclusão física permanece desabilitada no desktop.
- A validação atual cobre Linux x86_64. A implementação Windows aguarda testes nativos e empacotamento. Android segue fora desta etapa. [Requisitos por plataforma](docs/DESKTOP.md#linux-e-windows)

## Arquitetura

O projeto é dividido em três camadas desacopladas:

- `src/vaultgram/core/`: catálogo SQLite (`WAL`, `PRAGMA foreign_keys=ON`), fila persistente (`Transfers`), divisão/remontagem de volumes, codec de manifestos e serviço de recuperação. Não importa Qt nem TDLib.
- `src/vaultgram/transport/`: adaptador da TDLib (`TdlibTransport`) sobre `libtdjson.so` ou `tdjson.dll` oficial, carregada via `ctypes` (`src/vaultgram/poc/tdjson_ctypes.py`), sem dependências de pacotes de terceiros para o wrapper TDLib.
- `src/vaultgram/ui/`: interface desktop PySide6 (`VaultWindow`, `DesktopController`, modelos, delegates e páginas).

Detalhes adicionais estão documentados em `docs/ARCHITECTURE.md`, `docs/CORE_API.md`, `docs/DESKTOP.md` e `docs/SECURITY.md`.

## Segurança e privacidade

- **Política deny-by-default:** toda requisição à TDLib passa por `vaultgram.poc.policy.Policy`. A escrita é restrita ao canal autorizado. A importação permite consultar documentos somente na origem escolhida explicitamente e preserva as mensagens de origem.
- **Isolamento de credenciais:** `api_id`, `api_hash`, chave do banco TDLib (`0600`) e arquivos de sessão permanecem fora do repositório em `~/.config/vaultgram` e `~/.local/share/vaultgram` no Linux. O Windows usa `%LOCALAPPDATA%/VaultGram`, DACL privada e DPAPI para credenciais e chave.
- **Criptografia local:** o banco de sessão da TDLib é cifrado com chave aleatória de 32 bytes.

## Estado da distribuição (Etapa 30 concluída)

O [run de distribuição 50078855929](https://github.com/i9Yuri/VaultGram/actions/runs/50078855929) (commit `db17110`) foi **aprovado em Linux e Windows**. A pre-release [`v0.0.1`](https://github.com/i9Yuri/VaultGram/releases/tag/v0.0.1) foi publicada em `2026-12-17T15:19:55Z` com `VaultGram-0.0.1-linux-x86_64.AppImage`, `VaultGram-0.0.1-linux-x86_64.AppImage.sha256`, `VaultGram-0.0.1-windows-x64-setup.exe` e `VaultGram-0.0.1-windows-x64-setup.exe.sha256`. A validação manual com conta real continua pendente e a exclusão física segue desabilitada. Próxima etapa: **31.1 — Protocolo e invariantes de sincronização multidispositivo**. Consulte [RESUME.md](docs/RESUME.md).

## Downloads

Os artefatos e seus SHA-256 ficam no [GitHub Releases](https://github.com/i9Yuri/VaultGram/releases). A versão inicial 0.0.1 é uma pre-release condicionada à aprovação dos builds Linux e Windows. [Instalação e limitações](docs/DESKTOP.md#distribuição-pelo-github)

## AppImage para Linux x86_64

Execute o arquivo `VaultGram-0.0.1-linux-x86_64.AppImage` pelo gerenciador de arquivos após marcá-lo como executável. O pacote inclui Python, SQLite com FTS5, PySide6, plugins Qt e a TDLib oficial 1.8.72. O assistente VaultGram Navy abre quando ainda não existe um perfil configurado.

Para gerar o binário e seu SHA-256 em `dist/`, execute `./scripts/build-appimage.sh`. [Build, requisitos e alternativa sem FUSE](docs/DESKTOP.md#appimage-para-linux-x86_64)

## Instalador Windows x64

O build nativo usa PyInstaller e Inno Setup para gerar `VaultGram-[versão]-windows-x64-setup.exe` e o SHA-256 em `dist/`. O instalador é por usuário e mantém os dados em `%LOCALAPPDATA%/VaultGram`. O workflow de distribuição executa os testes nativos e o ciclo do instalador antes de publicar. [Build e validação Windows](docs/DESKTOP.md#instalador-windows-x64)

## Ambiente de desenvolvimento e compilação da TDLib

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
QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q
.venv/bin/ruff check src tests
.venv/bin/ruff format --check src tests
git diff --check -- .
.venv/bin/python -m vaultgram --check-ui
```

A suíte automatizada usa transporte simulado em memória e stubs da TDLib. O smoke test offscreen abre a interface com uma sessão simulada. [Resultado consolidado](PROJECT_CONTEXT.md#consolidação-do-desktop-253)

## Licença

Copyright (c) 2026 Yuri Barbosa. Todos os direitos reservados. Consulte o arquivo [LICENSE](LICENSE) para detalhes.

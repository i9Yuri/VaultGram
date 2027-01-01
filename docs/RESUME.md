# Retomada do VaultGram

Desenvolvimento retomado com o encerramento documental da Etapa 30. A base técnica validada no CI é `db1711020ab3229f01b5639f9869bed4161fd378`, no `main` de [i9Yuri/VaultGram](https://github.com/i9Yuri/VaultGram), descendente do checkpoint `80f97b9`. O [contexto histórico](../PROJECT_CONTEXT.md) mantém as decisões e evidências anteriores.

## Contexto e arquitetura

- Desktop pessoal para guardar arquivos em canal privado dedicado do Telegram. Python 3.14, PySide6 com identidade VaultGram Navy, TDLib oficial 1.8.72 via ctypes e catálogo SQLite com FTS5. Sem servidor próprio. [Arquitetura](ARCHITECTURE.md)
- A UI usa a fachada do núcleo. O catálogo trata a hierarquia, a busca, a fila e o journal. O transporte aplica política restritiva por canal. O formato remoto usa fragmentos, manifestos, journal e snapshots para reconstrução do catálogo. [Contratos](CORE_API.md)
- Teste e produção têm perfis isolados. Os dados vivem fora da instalação. Linux conserva os caminhos históricos e usa XDG onde aplicável. Windows usa `%LOCALAPPDATA%/VaultGram` com DPAPI, DACL privada e operações locais vinculadas a handles NTFS. [Segurança](SECURITY.md)
- A distribuição usa PyInstaller onedir, AppImage Type 2 em base Ubuntu 22.04 e Inno Setup por usuário no Windows x64. O workflow usa runners padrão, entradas fixadas, caches, SHA-256 e publicação condicionada aos dois jobs.

## Funcionalidades implementadas

- Assistente de credenciais, autenticação e provisionamento ou recuperação explícita do armazenamento.
- Organização de arquivos e pastas, busca FTS5, favoritos, recentes, lixeira com retenção e manutenção simulada de volumes órfãos.
- Fila persistente, priorização, pausa, retomada após reinício, transferências recursivas, verificação SHA-256, preservação de timestamps e publicação local sem sobrescrita.
- Importação server-side de documentos de uma origem explicitamente autorizada. Exclusão física permanece desabilitada.

## Validação e pendências

Na consulta única do [run 50078855929](https://github.com/i9Yuri/VaultGram/actions/runs/50078855929), o Linux havia aprovado 403 testes e pulado os cinco exclusivos do Windows. O [artefato Linux](https://github.com/i9Yuri/VaultGram/actions/runs/50078855929/artifacts/17131140176) passou no SHA-256, TDLib, FTS5, transporte simulado, Qt offscreen/X11 e renderização do assistente. No Prompt 28, o AppImage também foi validado por extração em Nobara/KDE Wayland e Ubuntu 22.04 limpo. GNOME e montagem FUSE seguem sem evidência.

O [run 50078855929](https://github.com/i9Yuri/VaultGram/actions/runs/50078855929) (commit `db17110`) foi **aprovado em Linux e Windows** (`AppImage Linux x86_64`, `Instalador Windows x64` e `Publicar no GitHub Releases`). A pre-release [`v0.0.1`](https://github.com/i9Yuri/VaultGram/releases/tag/v0.0.1) foi publicada em `2026-12-17T15:19:55Z` com os assets:

- `VaultGram-0.0.1-linux-x86_64.AppImage`
- `VaultGram-0.0.1-linux-x86_64.AppImage.sha256`
- `VaultGram-0.0.1-windows-x64-setup.exe`
- `VaultGram-0.0.1-windows-x64-setup.exe.sha256`

A Etapa 30 está **concluída**. O instalador Windows é sem assinatura Authenticode. A validação manual com conta real do Telegram continua pendente e a exclusão física segue desabilitada.

## Como retomar

1. Clone o repositório GitHub em uma pasta separada do monorepo e leia este documento, o contexto e o [guia desktop](DESKTOP.md).
2. A Etapa 31 (31.1, 31.2a–c e 31.3) está concluída no núcleo/simulação: protocolo em [SYNC_PROTOCOL.md](SYNC_PROTOCOL.md), invariantes I1–I20 verificadas (cenários S1–S26, fuzzing determinístico de 1.000 agendas e golden vectors em `tests/fixtures/sync_v2_golden_vectors.json`). A Etapa **32.1** formalizou a arquitetura Android em [ANDROID_ARCHITECTURE.md](ANDROID_ARCHITECTURE.md) e expandiu os vetores de interoperabilidade em `tests/fixtures/interop_core_golden_vectors.json` (`tests/test_interop_golden_vectors.py`). `mode='single'` permanece por padrão e a exclusão física segue desabilitada até a verificação de P1/P2 em conta real na Etapa 35. Preserve as tags existentes.
3. Para desenvolvimento, use Python 3.14 com `uv venv --python 3.14 .venv` e `uv pip install -e . pytest ruff`. Os scripts de distribuição ficam em `scripts/` e o workflow em `.github/workflows/distribution.yml`.
4. Mantenha os testes com perfis temporários e transporte simulado. Preserve a política de acesso por canal, a licença e a separação dos dados pessoais.

## Roadmap restante

- **30** ~~Finalizar CI e Releases~~ (concluída com `v0.0.1`).
- **31** ~~Sincronização multidispositivo~~ (31.1, 31.2a–c e 31.3 concluídas no núcleo/simulação com I1–I20 verificadas; `mode='single'` padrão e exclusão física desabilitada até verificação de P1/P2 em conta real na Etapa 35).
- **32** Núcleo Android — **32.1–32.3 concluídas** (`android/:core` completo em Kotlin/JVM: codec/dobra, SQLite v13 FTS5, Sync v2, `OrphanGuard`, `TransferService`, `TelegramImportService` e fachada `VaultCoreService`); próximo passo: **32.4 — Camada de plataforma Android (`:platform`/`:transport`)**.
- **33** Interface Android Navy.
- **34** Compilação e assinatura do APK.
- **35** Validação consolidada e finalização.

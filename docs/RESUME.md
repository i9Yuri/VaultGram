# Retomada do VaultGram

Desenvolvimento suspenso em 17/12/2026. O ponto de retomada é o commit que introduz este arquivo. Sua base técnica é `db1711020ab3229f01b5639f9869bed4161fd378`, no `main` de [i9Yuri/VaultGram](https://github.com/i9Yuri/VaultGram), descendente do checkpoint `80f97b9`. O [contexto histórico](../PROJECT_CONTEXT.md) mantém as decisões e evidências anteriores.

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

O job Windows corrigido ainda estava em execução. Um run anterior compilou a TDLib, e o seguinte encontrou falhas nos testes nativos de hard link, DACL e UTF-8. As correções estão no `main`. O resultado dos cinco testes após essas correções, do instalador e seu ciclo de instalação, atualização e desinstalação permanecia pendente. Nenhuma pre-release estava publicada na consulta. O run já iniciado pode publicar automaticamente se ambos os jobs passarem. O instalador Windows é sem assinatura Authenticode. Fluxos de produção do Telegram ainda exigem validação operacional controlada.

## Como retomar

1. Clone o repositório GitHub em uma pasta separada do monorepo e leia este documento, o contexto e o [guia desktop](DESKTOP.md).
2. Confira primeiro o run acima e [Releases](https://github.com/i9Yuri/VaultGram/releases). Se o Prompt 30 ainda estiver pendente, examine o primeiro erro confirmado e valide apenas a correção necessária antes de publicar. Preserve as tags existentes.
3. Para desenvolvimento, use Python 3.14 com `uv venv --python 3.14 .venv` e `uv pip install -e . pytest ruff`. Os scripts de distribuição ficam em `scripts/` e o workflow em `.github/workflows/distribution.yml`.
4. Mantenha os testes com perfis temporários e transporte simulado. Preserve a política de acesso por canal, a licença e a separação dos dados pessoais.

## Roadmap restante

- **30** Finalizar CI e Releases, se pendente.
- **31** Sincronização multidispositivo.
- **32** Núcleo Android.
- **33** Interface Android Navy.
- **34** Compilação e assinatura do APK.
- **35** Validação consolidada e finalização.

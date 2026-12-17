## Instalação

- **Linux x86_64:** marque o AppImage como executável no gerenciador de arquivos e abra-o. Em sistemas sem FUSE, execute o arquivo com `--appimage-extract-and-run`.
- **Windows x64:** abra o instalador e siga o assistente. A instalação é por usuário e preserva o perfil nas atualizações e na desinstalação.
- Os arquivos `.sha256` permitem conferir a integridade dos downloads. O assistente do VaultGram guia a primeira configuração do perfil.

## Limitações conhecidas

- O AppImage usa a pilha gráfica do sistema e tem Ubuntu 22.04 (glibc 2.35) como base verificada. A montagem FUSE e o desktop GNOME seguem sem validação.
- O instalador Windows está sem assinatura Authenticode e é destinado a Windows x64 com armazenamento local NTFS.
- A validação automatizada usa dados sintéticos e transporte simulado. A exclusão física segue desabilitada.

Consulte o [guia desktop](https://github.com/i9Yuri/VaultGram/blob/main/docs/DESKTOP.md) e a [licença](https://github.com/i9Yuri/VaultGram/blob/main/LICENSE).

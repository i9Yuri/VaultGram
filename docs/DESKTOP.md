# VaultGram no KDE Plasma

Na pasta VaultGram, execute com o ambiente virtual existente.

```bash
.venv/bin/python -m vaultgram
# Ou
./scripts/run.sh
```

Para adicionar o VaultGram ao menu de aplicativos do Plasma, execute `./scripts/install-desktop.sh`. O instalador registra a entrada e o ícone no diretório XDG do usuário. Pode ser repetido. O atalho usa o checkout atual. Reinstale se mover a pasta.

A janela usa exclusivamente o **VaultGram Test** e abre a sessão TDLib existente. Se a sessão expirar, o painel Configurações mostra o comando de login e oferece Reconectar. O perfil TDLib mantém os caminhos históricos da PoC. A interface usa as pastas XDG de configuração e dados para `desktop.ini` e `desktop/vault-test.db`. O novo catálogo remoto usa o namespace estável `desktop-v1`.

## Operação

- Use **Novo**, `Ctrl+Shift+N` para criar uma pasta, `Ctrl+U` para selecionar arquivos ou arraste arquivos e diretórios do Dolphin sobre a pasta aberta.
- A barra de ações opera sobre a seleção. `F2` renomeia um item, `Delete` envia à lixeira ou restaura na vista Lixeira, `Ctrl+D` alterna favoritos e `Alt+Enter` abre detalhes. Use `Ctrl+F` para a busca, `Alt+←` e `Alt+→` para o histórico e `F5` para recarregar o catálogo local e tentar publicar revisões pendentes.
- Escolha o nome de destino para um arquivo ou uma pasta de destino para vários arquivos selecionados. O núcleo protege destinos existentes e valida SHA-256 antes de publicar o arquivo remontado.
- A **Central de transferências** mostra os estados, a velocidade amostrada, o ETA quando calculável e a quantidade de volumes confirmados. O TDLib serializa chamadas à sessão. A central mostra Pausando ou Cancelando enquanto a interrupção está pendente. O download e o upload preliminar podem ser interrompidos dentro do volume. Se a publicação da mensagem já começou, o aplicativo aguarda o retorno da TDLib. Fechar a janela pede pausa das transferências ativas.
- **Recuperar catálogo remoto** solicita confirmação. Ao detectar um catálogo remoto para um banco novo, o VaultGram oferece a recuperação antes de aceitar alterações locais. O uso de um único escritor por namespace continua valendo.
- A interface deixa a exclusão definitiva indisponível. O núcleo atual aceita downloads de arquivos, inclusive em lote. A seleção de uma pasta oferece navegação e gerenciamento, e o download recursivo de pastas permanece pendente.

## Verificação sem acesso ao Telegram

```bash
./scripts/run.sh --check-ui
QT_SCALE_FACTOR=1.5 ./scripts/run.sh --check-ui
.venv/bin/pytest -q
.venv/bin/ruff check src tests
.venv/bin/ruff format --check src tests
```

A verificação de abertura usa uma sessão simulada. Os testes da interface usam armazenamento temporário, SQLite e transporte em memória. A sessão real da interface deve ser testada no terminal do usuário, com acesso de escrita ao perfil TDLib.

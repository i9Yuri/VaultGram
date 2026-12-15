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
- Escolha o nome de destino para um arquivo ou uma pasta de destino única ao baixar vários arquivos, pastas ou seleções mistas. Pastas recriam a hierarquia (incluindo subpastas vazias), ignoram itens na lixeira e reutilizam a fila existente com validação SHA-256 e proteção contra sobrescrita e links simbólicos.
- A **Central de transferências** mostra os estados (incluindo pausa automática e retomada automática), a velocidade amostrada, o ETA quando calculável e a quantidade de volumes confirmados, além da ação **Priorizar transferência**. Em **Configurações**, é possível alternar o escalonamento entre **Fila inteligente** (padrão) e **Ordem de chegada**. O TDLib serializa chamadas à sessão. A central mostra Pausando ou Cancelando enquanto a interrupção está pendente. O download e o upload preliminar podem ser interrompidos dentro do volume. Se a publicação da mensagem já começou, o aplicativo aguarda o retorno da TDLib. Fechar a janela pede pausa das transferências ativas.
- **Recuperar catálogo remoto** solicita confirmação. Ao detectar um catálogo remoto para um banco novo, o VaultGram oferece a recuperação antes de aceitar alterações locais. O uso de um único escritor por namespace continua valendo.
- A interface deixa a exclusão definitiva indisponível. O núcleo e a interface aceitam downloads individuais, em lote e recursivos de pastas pela mesma fila persistente.

## Verificação sem acesso ao Telegram

```bash
./scripts/run.sh --check-ui
QT_SCALE_FACTOR=1.5 ./scripts/run.sh --check-ui
.venv/bin/pytest -q
.venv/bin/ruff check src tests
.venv/bin/ruff format --check src tests
```

A verificação de abertura usa uma sessão simulada. Os testes da interface usam armazenamento temporário, SQLite e transporte em memória. A sessão real da interface deve ser testada no terminal do usuário, com acesso de escrita ao perfil TDLib.

## Datas

A coluna "Modificado em" mostra a modificação original do arquivo, ou "Desconhecida" para arquivos enviados antes do registro dos timestamps. Pastas usam a última alteração lógica. A ordenação segue o valor exibido (desconhecidas primeiro, em ordem crescente). O painel de detalhes separa "Informações do arquivo original" (Criado em, Modificado em; "Indisponível" ou "Desconhecido" quando não registrados) de "Informações do VaultGram" (Adicionado em, Última alteração, Último acesso). Pastas mostram apenas o segundo grupo.

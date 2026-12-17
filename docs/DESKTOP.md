# VaultGram no KDE Plasma

Na pasta VaultGram, execute com o ambiente virtual existente.

```bash
.venv/bin/python -m vaultgram
# Ou
./scripts/run.sh
```

Para adicionar o VaultGram ao menu de aplicativos do Plasma, execute `./scripts/install-desktop.sh`. O instalador registra a entrada e o ícone no diretório XDG do usuário. Pode ser repetido. O atalho usa o checkout atual. Reinstale se mover a pasta.

O desktop abre inicialmente no **VaultGram Test** e reutiliza a sessão TDLib existente. O perfil de teste conserva os caminhos históricos da PoC, o catálogo `desktop/vault-test.db` e o namespace `desktop-v1`. O perfil escolhido fica em `desktop.ini` depois que a sessão é validada.

## Identidade visual VaultGram Navy

A interface desktop usa a paleta oficial fixa, independentemente da aparência do sistema. **Configurações → Aparência** identifica o tema em uso. Os tokens em `src/vaultgram/ui/theme.py` e os valores abaixo são a referência para o assistente de configuração, instaladores, Windows e Android.

| Cor | Valor | Uso |
|---|---|---|
| Midnight Navy | `#080F1C` | Fundo principal |
| Deep Navy | `#0E192B` | Navegação, barras e rodapé |
| Ocean Navy | `#152238` | Painéis, campos, menus e diálogos |
| Steel Navy | `#1D304D` | Superfícies elevadas, divisores e hover |
| Royal Navy | `#27466D` | Seleções e botões principais |
| Atlantic Blue | `#365D8D` | Pressionamento e realce de interação |
| Soft Blue | `#7199C6` | Ícones ativos, foco e progresso |
| Mist Blue | `#A3B5CC` | Texto secundário e ícones auxiliares |
| Ice White | `#EDF2F9` | Texto principal |

Sucesso usa verde, atenção usa âmbar, erro usa vermelho claro e ações destrutivas usam vermelho claro sobre fundo vinho quando realçadas. A aparência de seletores de arquivos nativos e notificações do Plasma é definida pelo sistema.

Em janelas estreitas, incluindo a dimensão mínima de 990 × 640, os grupos da barra de arquivos podem ocupar duas linhas. Passe o ponteiro sobre nomes, etapas ou resumos abreviados no painel de transferências para ler o texto completo. Os seletores de armazenamento e destino da importação exibem o valor completo em uma dica.

## Armazenamento de produção

- Em **Configurações → Telegram e catálogo**, consulte o ambiente ativo, o canal, o namespace e a versão do protocolo. Produção usa credenciais e sessão próprias. O fluxo requer `production/credentials.json` na raiz de configuração do VaultGram. O desktop solicita telefone, código ou senha de duas etapas se a sessão de produção precisar de autenticação.
- Use **Criar armazenamento…** para definir namespace e título e confirmar a criação. Para recuperar um armazenamento existente, use **Procurar por ID…**, informe os IDs TDLib conhecidos e selecione explicitamente um resultado. A recuperação preserva qualquer catálogo local existente.
- **Retomar configuração…** continua a partir da fase persistida. Se a criação ficar sem confirmação, informe o ID de um canal cuja descrição contenha a marca exibida. O VaultGram verifica a marca antes de continuar e evita reenviar a criação.
- **Usar produção…** e **Usar teste…** fecham a sessão atual e abrem a selecionada em segundo plano. A troca exige que as transferências pendentes e os lotes de exclusão estejam resolvidos e que as alterações locais tenham sido sincronizadas. Se o perfil de destino falhar, o aplicativo tenta reabrir o perfil anterior. Cada ambiente conserva seu próprio catálogo e seus arquivos.

## Manutenção do armazenamento

Em **Configurações → Telegram e catálogo → Verificar volumes órfãos…**, consulte os descartáveis, os bytes conhecidos que a limpeza liberaria, os recuperáveis preservados e os impedimentos. Uma sessão simulada com transporte habilitado pede confirmação explícita. O painel mostra volumes confirmados e confirmações incertas e oferece **Retomar limpeza** após uma interrupção. Teste e produção exibem o inventário local. A manutenção é manual.

## Operação

Em **Novo → Importar do Telegram**, informe o `@usuário` público ou o ID de uma conversa conhecida pela sessão. Abra a origem, busque documentos ou carregue mais resultados e selecione uma ou mais linhas. Escolha a pasta virtual e confirme. A central de **Transferências** mostra a cópia, a confirmação remota e eventuais erros.

Para um conjunto VaultGram, selecione seu manifesto. Documentos com proteção do Telegram e itens sem nome ou tamanho disponível ficam impedidos. Em **Detalhes**, a data da mensagem aparece separada das datas originais. O primeiro download completo de um documento avulso registra o SHA-256. Downloads seguintes verificam esse valor.

- Use **Novo**, `Ctrl+Shift+N` para criar uma pasta, `Ctrl+U` para selecionar arquivos ou arraste arquivos e diretórios do Dolphin sobre a pasta aberta.
- A barra de ações opera sobre a seleção. `F2` renomeia um item, `Delete` envia à lixeira ou restaura na vista Lixeira, `Ctrl+D` alterna favoritos e `Alt+Enter` abre detalhes. Use `Ctrl+F` para a busca, `Alt+←` e `Alt+→` para o histórico e `F5` para recarregar o catálogo local e tentar publicar revisões pendentes.
- Escolha o nome de destino para um arquivo ou uma pasta de destino única ao baixar vários arquivos, pastas ou seleções mistas. Pastas recriam a hierarquia (incluindo subpastas vazias), ignoram itens na lixeira e reutilizam a fila existente com validação SHA-256 e proteção contra sobrescrita e links simbólicos.
- A **Central de transferências** mostra os estados (incluindo pausa automática e retomada automática), a velocidade amostrada, o ETA quando calculável e a quantidade de volumes confirmados, além da ação **Priorizar transferência**. Em **Configurações**, é possível alternar o escalonamento entre **Fila inteligente** (padrão) e **Ordem de chegada**. O TDLib serializa chamadas à sessão. A central mostra Pausando ou Cancelando enquanto a interrupção está pendente. O download e o upload preliminar podem ser interrompidos dentro do volume. Se a publicação da mensagem já começou, o aplicativo aguarda o retorno da TDLib. Fechar a janela pede pausa das transferências ativas.
- **Recuperar catálogo remoto** solicita confirmação. Ao detectar um catálogo remoto para um banco novo, o VaultGram oferece a recuperação antes de aceitar alterações locais. O uso de um único escritor por namespace continua valendo.
- A coluna **Expiração**, a grade e os detalhes da Lixeira mostram quanto falta para o fim do prazo. Passe o ponteiro sobre o prazo para consultar a data e hora em UTC. **Impedido** indica que o item vencido tem proteção ativa ou descendentes ainda no prazo. **Exclusão pendente** indica um lote reservado que ainda aguarda conclusão.
- Na Lixeira, **Excluir definitivamente…** aparece na barra e no menu contextual da seleção. **Esvaziar lixeira…** inclui toda a lixeira. A confirmação informa arquivos, pastas e tamanho lógico, incluindo descendentes. Antes de autorizar, confira a seleção. A exclusão é irreversível.
- Em uma sessão habilitada, o painel mostra volumes confirmados, confirmações incertas e falhas. Use **Retomar exclusão** para continuar um lote interrompido, inclusive após reabrir. Enquanto o tombstone aguarda confirmação remota, alterações do catálogo e transferências ficam bloqueadas. Se a execução parar após confirmar o tombstone, alterações e transferências de outros itens voltam a funcionar. Outra exclusão, recuperação do catálogo e troca de perfil aguardam a conclusão do lote.
- A sessão TDLib aberta pelo desktop mantém a exclusão remota desabilitada. A Lixeira indica esse estado, e as ações destrutivas ficam desabilitadas. A validação deste fluxo foi feita por simulação.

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

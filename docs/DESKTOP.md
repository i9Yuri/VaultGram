# VaultGram desktop

Na pasta VaultGram, execute com o ambiente virtual existente.

```bash
.venv/bin/python -m vaultgram
# Ou
./scripts/run.sh
```

Para adicionar o VaultGram ao menu de aplicativos do Plasma, execute `./scripts/install-desktop.sh`. O instalador registra a entrada e o ícone no diretório XDG do usuário. Pode ser repetido. O atalho usa o checkout atual. Reinstale se mover a pasta.

## Suspensão do desenvolvimento

Checkpoint de suspensão em 17/12/2026. O [run de distribuição](https://github.com/i9Yuri/VaultGram/actions/runs/50078855929) tinha Linux aprovado (403 testes, cinco casos exclusivos do Windows pulados), Windows em execução e nenhuma pre-release publicada na consulta. A publicação automática depende dos dois jobs aprovados. Consulte [RESUME.md](RESUME.md).

## Distribuição pelo GitHub

Baixe o pacote da sua plataforma e o respectivo `.sha256` em [Releases](https://github.com/i9Yuri/VaultGram/releases). O instalador Windows x64 é distribuído sem assinatura Authenticode. No Linux sem FUSE, use o modo de extração descrito abaixo.

O workflow **Distribuição VaultGram** usa runners padrão do GitHub. Uma execução manual guarda os dois pacotes como artefatos. No branch padrão, a opção `publish` cria a tag e publica após os dois jobs passarem. Tags `v<versão>` também disparam a distribuição e devem corresponder ao `pyproject.toml`. A versão `v0.0.1` é publicada como pre-release. As permissões de escrita do workflow ficam restritas ao job de publicação.

## AppImage para Linux x86_64

Marque o arquivo como executável nas propriedades do gerenciador de arquivos e abra-o. Para conferir a integridade, use o arquivo `.sha256` do mesmo build.

```bash
sha256sum -c VaultGram-0.0.1-linux-x86_64.AppImage.sha256
chmod +x VaultGram-0.0.1-linux-x86_64.AppImage
./VaultGram-0.0.1-linux-x86_64.AppImage
```

Em sistemas sem FUSE, use `./VaultGram-0.0.1-linux-x86_64.AppImage --appimage-extract-and-run`. Para extrair uma vez, use `--appimage-extract` e execute `./squashfs-root/AppRun`. A extração exige espaço temporário adicional.

O executável mantém os caminhos usados pela instalação de desenvolvimento. Credenciais, sessões e caches da TDLib ficam sob `~/.config/vaultgram` e `~/.local/share/vaultgram`. Preferências e catálogo de teste continuam nas localizações XDG resolvidas pelo Qt. Substituir o AppImage preserva esses arquivos. A entrada `.desktop` traz o ícone oficial e a versão do build. O registro no menu depende do integrador AppImage instalado no desktop.

### Build local

Em um host Linux x86_64, use Bash, GNU coreutils, tar, findutils, curl com certificados CA, util-linux (`unshare`, `mount`, `flock`) e `desktop-file-validate` (`desktop-file-utils`). O kernel precisa permitir namespaces de usuário, montagem e PID sem privilégios. Use `SSL_CERT_FILE` se o host guardar os certificados de confiança em outro caminho. Reserve alguns GiB para ferramentas, fontes e objetos intermediários. O primeiro build compila a TDLib e baixa dependências da rede. O padrão usa oito jobs e pode ser ajustado com `VAULTGRAM_BUILD_JOBS`.

```bash
./scripts/build-appimage.sh
```

O script monta um ambiente Ubuntu Base 22.04.5 em `dist/.build-appimage/`. O APT verifica a assinatura do snapshot de 16/12/2026. O build verifica os arquivos de entrada e wheels por SHA-256 e usa o PyInstaller 6.19.0 em modo `onedir` com Python 3.14.10, PySide6 Essentials 6.12.1 e TDLib oficial 1.8.72. O appimagetool 1.9.1 combina o AppDir com um runtime AppImage Type 2 fixado. O artefato e seu SHA-256 ficam em `dist/`. Os caminhos e as ferramentas do ambiente de desenvolvimento ficam fora do build.

O executável depende da glibc e do carregador x86_64 do host. O build rejeita símbolos acima da glibc 2.35. A pilha do desktop também vem do host, incluindo GL/EGL e os drivers, Wayland ou X11/XCB, glibc, libgcc e libstdc++ (com `GLIBCXX_3.4.29` ou superior), configuração Fontconfig e fontes. A execução montada exige FUSE e o auxiliar `fusermount` do host. A data do snapshot permite reconstruir a mesma seleção de dependências. Dois builds com os mesmos insumos e o cache nativo de compilação produziram AppImages idênticos byte a byte.

O AppImage foi validado no Nobara 44 com KDE/Wayland e em um Ubuntu 22.04 limpo com X11 virtual. Ambos foram testados por extração. A montagem por FUSE e o GNOME seguem sem validação.

As licenças, avisos e referências aos fontes estão em `usr/share/doc/vaultgram/` dentro da imagem. Para uma publicação, disponibilize os fontes correspondentes dos componentes sujeitos a essa obrigação junto ao binário. Os diagnósticos `--check-package` e `--check-ui` usam perfis temporários e exercitam, respectivamente, a biblioteca e o catálogo com transporte simulado e a renderização do assistente e da janela principal.

## Instalador Windows x64

O setup instala por usuário em `%LOCALAPPDATA%/Programs/VaultGram`, com atalho no menu Iniciar e opção de atalho na área de trabalho. Configurações, sessões, catálogos e caches ficam em `%LOCALAPPDATA%/VaultGram` e são preservados na atualização e desinstalação. O assistente VaultGram Navy abre quando o perfil ainda precisa ser configurado.

O workflow usa PowerShell x64 no runner `windows-2022`, com Visual Studio 2022 e ferramentas C++ v143 14.44. Para reproduzir a etapa no runner, execute na raiz do projeto:

```powershell
pwsh -NoProfile -File ./scripts/build-windows.ps1 -WorkRoot "$env:RUNNER_TEMP/vg29" -VerifyInstaller
```

O script fixa CPython 3.14.10, PyInstaller 6.19.0, PySide6 Essentials 6.12.1, CMake 3.31.10, vcpkg e Inno Setup 6.7.1. Usa a TDLib oficial 1.8.72 com OpenSSL e zlib estáticos, CRT do Qt ao lado do runtime do pacote e licenças incluídas. Em execução local no Windows, omita `-WorkRoot` para usar o cache ignorado em `dist/.build-windows/`. A edição do Visual Studio e o SDK vêm da imagem do runner.

O build exige os cinco testes nativos de `tests/test_platform.py` e exercita a TDLib, SQLite FTS5, o plugin Qt Windows e o assistente no pacote. A opção `-VerifyInstaller` usa um usuário descartável para verificar instalação, reinstalação, atalhos, desinstalação e preservação de dados sintéticos. Após as verificações, coleta-se `dist/VaultGram-*-windows-x64-setup.exe` e o respectivo `.sha256`. O resultado da execução nativa fica registrado no job **Instalador Windows x64** do GitHub Actions.

## Linux e Windows

O atalho `install-desktop.sh` é específico do Linux. No Windows, para desenvolvimento, execute o módulo com o Python do ambiente virtual. Use Windows 10 ou 11 com caminho de perfil e destinos em unidade NTFS local fixa.

```powershell
.venv\Scripts\python.exe -m vaultgram
.venv\Scripts\python.exe -m vaultgram --check-ui
.venv\Scripts\python.exe -c "from vaultgram.poc.tdjson_ctypes import load_backend; load_backend()"
.venv\Scripts\python.exe -m pytest -q tests/test_platform.py
```

- O Linux conserva `~/.config/vaultgram` e `~/.local/share/vaultgram` para a sessão e usa os caminhos XDG do Qt para preferências e catálogo de teste. No Windows, as raízes são `%LOCALAPPDATA%/VaultGram/config`, `data` e `cache`. O assistente mantém teste e produção separados. O cache de arquivos da TDLib fica dentro dos dados do perfil.
- Durante o desenvolvimento, configure `VAULTGRAM_TDJSON_PATH` com o caminho absoluto de `tdjson.dll` 1.8.72. O instalador está preparado para distribuir a DLL oficial em `lib/` ao lado do executável. No Linux, o caminho correspondente contém `libtdjson.so`. Verifique as dependências transitivas dos binários oficiais compilados.
- Downloads Windows rejeitam compartilhamentos de rede, unidades removíveis, sistemas diferentes de NTFS, junctions e outros pontos de nova análise. Nomes reservados, sufixos com ponto ou espaço e streams alternativos são bloqueados. Para um arquivo isolado, escolha outro nome no diálogo. O download recursivo exige nomes compatíveis em toda a seleção.
- Os diálogos de arquivo usam o sistema. Na aba **Concluídas**, o menu de um download abre o arquivo ou a pasta com a associação atual do sistema. A opção abre o caminho local registrado a pedido do usuário.

Os testes automatizados de NTFS, DPAPI, lock, retomada e abertura do Qt marcados para Windows precisam rodar em Windows nativo. Execute também o assistente, os diálogos nativos, a associação de arquivos e a carga da DLL com o conjunto real de dependências antes de distribuir.

## Primeira execução

O assistente abre quando ainda não há um perfil de armazenamento configurado. Quem já usa o VaultGram entra diretamente no aplicativo com o perfil configurado. O perfil de teste conserva os caminhos históricos da PoC, o catálogo `desktop/vault-test.db` e o namespace `desktop-v1`.

1. Abra o site oficial pelo assistente. Entre em sua conta e copie **API ID** e **API Hash** de **API development tools**. O VaultGram guarda as credenciais localmente no perfil de produção.
2. Entre com seu telefone. O assistente informa onde procurar o código quando a TDLib identifica o meio de entrega. Se o Telegram pedir verificação por e-mail ou senha de duas etapas, preencha a etapa correspondente. O VaultGram reaproveita a sessão quando ela já está autenticada.
3. Escolha **Criar meu armazenamento** para provisionar um canal privado, ou **Recuperar armazenamento existente** e cole um link de mensagem do canal privado. Se o canal já for conhecido pela sessão, também é possível usar seu ID TDLib. A consulta usa apenas o canal indicado. Selecione explicitamente o catálogo encontrado para recuperar. Catálogos locais existentes são preservados.
4. Confira a verificação da biblioteca, da sessão, das pastas, do catálogo e da identidade e acesso ao canal. Use **Abrir VaultGram** para iniciar com o perfil de produção.

Use **Fechar e continuar depois** a qualquer momento. Uma operação já enviada pode terminar antes que a janela feche. Depois de uma criação sem resposta, confira no Telegram a marca na descrição do canal e informe um link de mensagem ou o ID para continuar. A retomada nunca cria um segundo canal para a mesma tentativa.

Cadastro de conta, compra, confirmação por QR e verificação móvel especial recebem orientações na própria tela. O AppImage inclui PySide6 e TDLib para o assistente.

[Credenciais da API do Telegram](https://core.telegram.org/api/obtaining_api_id)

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

- Em **Configurações → Telegram e catálogo**, consulte o ambiente ativo, o canal, o namespace e a versão do protocolo. Produção usa credenciais e sessão próprias. O assistente grava as credenciais em `production/credentials.json` na raiz de configuração do VaultGram. A gestão de produção em Configurações reutiliza essas credenciais.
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

A verificação de abertura renderiza o assistente e a janela principal em 1366 × 768 e 1920 × 1080. Os testes do fluxo usam armazenamento temporário, SQLite e transporte em memória. O assistente e o provisionamento de produção aguardam validação operacional controlada com uma conta real.

## Datas

A coluna "Modificado em" mostra a modificação original do arquivo, ou "Desconhecida" para arquivos enviados antes do registro dos timestamps. Pastas usam a última alteração lógica. A ordenação segue o valor exibido (desconhecidas primeiro, em ordem crescente). O painel de detalhes separa "Informações do arquivo original" (Criado em, Modificado em; "Indisponível" ou "Desconhecido" quando não registrados) de "Informações do VaultGram" (Adicionado em, Última alteração, Último acesso). Pastas mostram apenas o segundo grupo.

# Roadmap

| Fase | Entrega | Pronto quando |
|---|---|---|
| 1 (concluída) | Arquitetura + PoC TDLib | PoC roda login → upload → download → SHA-256 com a conta real; fatos [D] de `ARCHITECTURE.md` promovidos a [V] |
| 2 (núcleo simulado validado) | Núcleo sem UI: `Catalog` (SQLite), `FakeTransport`, divisão em volumes, remontagem, `TransferEngine` com retomada | Suíte pytest verde sem rede; arquivo > 2 GB fake dividido e remontado com hash igual |
| 3 (integração pequena verificada) | `TdlibTransport` real atrás do contrato; auth com 2FA; upload/download reais de arquivo grande (> 2 GB) | Teste manual real documentado em PROJECT_CONTEXT.md |
| 4 (recuperação simulada validada) | Catálogo remoto: journal, snapshot, manifestos, `RecoveryService` | Banco apagado e catálogo restaurado igual ao original |
| 5 (interface implementada) | Interface PySide6: navegador de pastas, fila de transferências, busca, favoritos, recentes, lixeira | Fluxos principais usáveis; estados vazio/erro/carregando |
| 6 | Importação de grupos/canais privados (somente chats escolhidos); polimento, empacotamento local | Importação sem alterar a origem |

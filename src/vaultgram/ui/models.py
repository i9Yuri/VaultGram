"""Model/View do navegador e da central de transferências."""

import json
from datetime import UTC, datetime
from typing import ClassVar

from PySide6.QtCore import (
    QAbstractTableModel,
    QDateTime,
    QMimeData,
    QModelIndex,
    QRect,
    QSortFilterProxyModel,
    Qt,
)
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication, QStyle, QStyledItemDelegate, QStyleOptionProgressBar

from .icons import icon
from .theme import NAVY

INTERNAL_MIME = "application/x-vaultgram-nodes"

ROOT_INDEX = QModelIndex()
DISPLAY = Qt.ItemDataRole.DisplayRole
SORT = Qt.ItemDataRole.UserRole
PROGRESS = Qt.ItemDataRole.UserRole + 1
STATES = {
    "queued": "Em espera",
    "running": "Em andamento",
    "pausing": "Pausando",
    "cancelling": "Cancelando",
    "paused": "Pausada",
    "retry": "Aguardando nova tentativa",
    "failed": "Falhou",
    "done": "Concluída",
    "cancelled": "Cancelada",
}
ERRORS = {
    "network": "Falha de rede",
    "send_unconfirmed": "Aguardando confirmação do Telegram",
    "interrupt_unconfirmed": "Interrupção sem confirmação. Reabra a sessão.",
    "flood_wait": "Limite temporário do Telegram",
    "local_io": "Falha de leitura ou gravação local",
    "integrity": "Falha de integridade",
    "remote_missing": "Volume remoto ausente",
    "source_changed": "O arquivo de origem foi modificado, substituído ou movido",
    "source_unverified": "Envio antigo sem verificação integral. Cancele-o e enfileire o arquivo novamente.",
    "destination_exists": "Já existe um arquivo no destino",
    "destination_busy": "Destino já está na fila",
    "destination_conflict": "Há itens com o mesmo caminho de destino",
    "invalid_destination": "O destino precisa ser um diretório existente",
    "unsafe_destination": "A pasta de destino mudou ou contém um link simbólico",
    "remote_identity": "Referência remota divergente",
    "import_protected": "O Telegram protegeu ou restringiu a cópia deste documento",
    "import_source": "Conversa de origem indisponível para importação",
    "import_protocol": "O conjunto exige um manifesto VaultGram válido",
    "import_size": "O Telegram não informou o tamanho do documento",
    "invalid_name": "O nome do documento é inválido para o catálogo",
    "name_conflict": "Nome em conflito na pasta de destino",
    "forbidden": "Operação negada",
    "auth_required": "Sessão indisponível",
    "transport": "Operação recusada pelo Telegram",
}
DIRECTIONS = {"up": "Envio", "down": "Download", "import": "Importação"}


def human_bytes(value: float | None) -> str:
    if value is None:
        return "—"
    if value < 1024:
        return f"{int(value)} B"
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        value /= 1024
        if value < 1024 or unit == "TiB":
            return f"{value:,.1f} {unit}".replace(",", " ").replace(".", ",")
    return "—"


def human_eta(value: float | None) -> str:
    if value is None:
        return "—"
    minutes, seconds = divmod(round(max(0, value)), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} h {minutes:02d} min"
    return f"{minutes} min {seconds:02d} s" if minutes else f"{seconds} s"


def date_text(value: int | None) -> str:
    return (
        QDateTime.fromMSecsSinceEpoch(value // 1_000_000).toString("dd/MM/yyyy  HH:mm")
        if value
        else "—"
    )


def listed_modified(node) -> int | None:
    """Pastas virtuais usam a alteração lógica; arquivos, a modificação original (se conhecida)."""
    return node.modified_at if node.kind == "folder" else node.source_modified_at


def original_date_text(value: int | None, unknown: str) -> str:
    return date_text(value) if value else unknown


def file_icon(node) -> str:
    if node.kind == "folder":
        return "folder"
    mime = node.mime or ""
    for kind in ("image", "video", "audio"):
        if mime.startswith(kind + "/"):
            return kind
    if any(word in mime for word in ("zip", "archive", "compressed", "tar", "rar")):
        return "archive"
    return "file"


def file_type(node) -> str:
    if node.kind == "folder":
        return "Pasta"
    _, dot, extension = node.name.rpartition(".")
    return extension.upper() if dot and extension and len(extension) <= 10 else "Arquivo"


def encode_internal_drag(nodes) -> QMimeData:
    mime = QMimeData()
    payload = [
        {"id": node.id, "kind": node.kind, "parent_id": node.parent_id, "name": node.name}
        for node in nodes
    ]
    mime.setData(INTERNAL_MIME, json.dumps(payload).encode("utf-8"))
    return mime


def decode_internal_drag(mime_data) -> tuple[dict, ...]:
    if mime_data is None or not mime_data.hasFormat(INTERNAL_MIME):
        return ()
    try:
        items = json.loads(bytes(mime_data.data(INTERNAL_MIME)).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
        return ()
    if not isinstance(items, list):
        return ()
    result = []
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            result.append(item)
    return tuple(result)


EXPIRATION = Qt.ItemDataRole.UserRole + 3
EXPIRATION_COLUMN = 5
DAY_NS = 86_400 * 10**9


def retention_display(entry, *, blocked=False, pending=False, enabled=True):
    seconds, nanos = divmod(entry.expires_at_ns, 10**9)
    stamp = datetime.fromtimestamp(seconds, UTC)
    tooltip = f"Fim do prazo em {stamp:%d/%m/%Y %H:%M:%S}.{nanos:09d} UTC."
    remaining = entry.remaining_ns
    if pending:
        text = "Exclusão pendente"
        tooltip += " O lote ainda aguarda conclusão."
    elif blocked:
        text = "Impedido"
        tooltip += " O plano de exclusão indica impedimentos. O prazo não garante a remoção."
    elif remaining == 0:
        text = "Prazo expirado"
    elif remaining < DAY_NS:
        text = "Hoje"
    else:
        days = (remaining + DAY_NS - 1) // DAY_NS
        text = "Em 1 dia" if days == 1 else f"Em {days} dias"
    if not enabled:
        tooltip += " A exclusão automática está desabilitada nesta sessão."
    return text, tooltip, 0 < remaining <= 3 * DAY_NS and not blocked and not pending


class FileModel(QAbstractTableModel):
    headers = ("Nome", "Tipo", "Tamanho", "Modificado em", "Estado", "Expiração")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.nodes = ()
        self.retention = {}

    def replace(self, nodes) -> None:
        nodes = tuple(nodes)
        if nodes == self.nodes:
            return
        self.beginResetModel()
        self.nodes = nodes
        self.endResetModel()

    def set_retention(self, retention):
        if self.retention != retention:
            self.retention = retention
            if self.nodes:
                self.dataChanged.emit(
                    self.index(0, 0), self.index(len(self.nodes) - 1, EXPIRATION_COLUMN)
                )

    def node(self, index):
        return (
            self.nodes[index.row()] if index.isValid() and index.row() < len(self.nodes) else None
        )

    def flags(self, index):
        base = super().flags(index)
        if not index.isValid():
            return base
        node = self.node(index)
        if node is not None and node.trashed_at is None:
            return base | Qt.ItemFlag.ItemIsDragEnabled
        return base

    def mimeTypes(self):
        return [INTERNAL_MIME]

    def mimeData(self, indexes):
        seen = set()
        selected = []
        for index in indexes:
            if not index.isValid() or index.row() in seen:
                continue
            seen.add(index.row())
            if (node := self.node(index)) is not None:
                selected.append(node)
        return encode_internal_drag(selected) if selected else super().mimeData(indexes)

    def supportedDragActions(self):
        return Qt.DropAction.MoveAction

    def rowCount(self, parent=ROOT_INDEX):
        return 0 if parent.isValid() else len(self.nodes)

    def columnCount(self, parent=ROOT_INDEX):
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=DISPLAY):
        if role == DISPLAY and orientation == Qt.Orientation.Horizontal:
            return self.headers[section]
        if role == Qt.ItemDataRole.TextAlignmentRole and orientation == Qt.Orientation.Horizontal:
            return Qt.AlignmentFlag.AlignVCenter | (
                Qt.AlignmentFlag.AlignRight if section == 2 else Qt.AlignmentFlag.AlignLeft
            )
        return None

    def data(self, index, role=DISPLAY):
        if (node := self.node(index)) is None:
            return None
        column = index.column()
        expiry = self.retention.get(node.id)
        if role == EXPIRATION:
            return expiry
        if column == EXPIRATION_COLUMN:
            if expiry and role == DISPLAY:
                return expiry[0]
            if expiry and role == Qt.ItemDataRole.ToolTipRole:
                return expiry[1]
            if expiry and expiry[2] and role == Qt.ItemDataRole.ForegroundRole:
                return QColor(NAVY["warning"])
            if expiry and expiry[2] and role == Qt.ItemDataRole.FontRole:
                font = QFont()
                font.setBold(True)
                return font
            return None
        if column == 0 and expiry and role == Qt.ItemDataRole.ToolTipRole:
            return f"{node.name}\n{expiry[0]} · {expiry[1]}"
        state = "Na lixeira" if node.trashed_at else ("No catálogo" if node.kind == "file" else "—")
        if role == DISPLAY:
            return (
                node.name,
                file_type(node),
                human_bytes(node.size),
                original_date_text(listed_modified(node), "Desconhecida"),
                state,
            )[column]
        if role == SORT:
            return (
                node.name.casefold(),
                file_type(node),
                node.size if node.size is not None else -1,
                listed_modified(node) or -1,
                state,
            )[column]
        if role == Qt.ItemDataRole.DecorationRole and column == 0:
            glyph = file_icon(node)
            return icon(glyph, NAVY["accent"] if glyph == "folder" else NAVY["muted"])
        if role == Qt.ItemDataRole.ToolTipRole:
            if column == 3 and node.kind == "file" and not node.source_modified_at:
                return "Data de modificação original desconhecida"
            return node.name
        if role == Qt.ItemDataRole.TextAlignmentRole and column == 2:
            return Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        return None


class FileSortProxy(QSortFilterProxyModel):
    def __init__(self, model: FileModel, parent=None):
        super().__init__(parent)
        self.setSourceModel(model)
        self.setSortRole(SORT)
        self.setSortCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.setSortLocaleAware(True)


def format_percent(done: int, total: int, state: str = "") -> tuple[int, str]:
    if total <= 0:
        pct = 100 if state == "done" else 0
        return pct, f"{pct}%"
    ratio = min(100.0, max(0.0, done * 100.0 / total))
    pct_int = min(100, int(ratio))
    if (0 < ratio < 10.0) or (99.0 < ratio < 100.0):
        return pct_int, f"{ratio:.1f}%".replace(".", ",")
    return pct_int, f"{pct_int}%"


class TransferModel(QAbstractTableModel):
    headers = ("Arquivo", "Direção", "Estado", "Progresso", "Vol. concl.", "Velocidade", "ETA")
    groups: ClassVar[dict[str, set[str]]] = {
        "Em andamento": {"queued", "running", "pausing", "cancelling", "paused", "retry"},
        "Concluídas": {"done"},
        "Histórico": {"cancelled", "failed"},
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows = ()
        self.all_rows = ()
        self.group = "Em andamento"

    def replace(self, statuses) -> None:
        self.all_rows = tuple(statuses)
        rows = tuple(s for s in reversed(self.all_rows) if s.state in self.groups[self.group])
        if rows == self.rows:
            return
        if tuple(s.id for s in rows) == tuple(s.id for s in self.rows):
            self.rows = rows
            if rows:
                self.dataChanged.emit(
                    self.index(0, 0), self.index(len(rows) - 1, len(self.headers) - 1)
                )
        else:
            self.beginResetModel()
            self.rows = rows
            self.endResetModel()

    def filter(self, group: str) -> None:
        self.group = group
        self.replace(self.all_rows)

    def status(self, index):
        return self.rows[index.row()] if index.isValid() and index.row() < len(self.rows) else None

    def rowCount(self, parent=ROOT_INDEX):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=ROOT_INDEX):
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=DISPLAY):
        if role == DISPLAY and orientation == Qt.Orientation.Horizontal:
            return self.headers[section]
        if (
            role == Qt.ItemDataRole.ToolTipRole
            and orientation == Qt.Orientation.Horizontal
            and section == 4
        ):
            return "Volumes concluídos e confirmados em relação ao total"
        return None

    def data(self, index, role=DISPLAY):
        if (status := self.status(index)) is None:
            return None
        column = index.column()
        indeterminate = status.state == "running" and not status.stage_determinate
        pct_int, pct_text = format_percent(status.bytes_done, status.total, status.state)
        if role == DISPLAY:
            if status.state == "running" and status.stage_detail:
                state = status.stage_detail
            elif status.state == "paused" and status.pause_reason == "auto":
                state = "Pausada automaticamente"
                if status.priority > 0:
                    state += " · Priorizada"
            elif status.state == "retry" and status.error == "send_unconfirmed":
                state = "Aguardando confirmação do Telegram"
            else:
                state = STATES[status.state]
                if status.error:
                    state += " · " + ERRORS.get(status.error, status.error)
                elif status.priority > 0 and status.state in {"queued", "retry"}:
                    state += " · Priorizada"
            if indeterminate:
                short_indet = {
                    "reconciling": "Aguardando confirmação…",
                    "resuming_auto": "Retomada automaticamente…",
                    "confirming_volume": "Confirmando envio…",
                    "copying": "Copiando no Telegram…",
                    "publishing_manifest": "Publicando manifesto…",
                    "updating_catalog": "Atualizando catálogo…",
                    "verifying_sha256": "Verificando SHA-256…",
                    "finalizing": "Finalizando…",
                    "pausing": "Pausando…",
                    "cancelling": "Cancelando…",
                }.get(status.stage, "Em processamento…")
                progress_text = short_indet
            else:
                progress_text = (
                    f"{pct_text} · {human_bytes(status.bytes_done)} / {human_bytes(status.total)}"
                )
            return (
                status.name,
                DIRECTIONS[status.direction],
                state,
                progress_text,
                f"{status.volumes_done} / {status.total_volumes}",
                f"{human_bytes(status.current_speed)}/s"
                if status.current_speed and not indeterminate
                else "—",
                human_eta(status.eta) if not indeterminate else "—",
            )[column]
        if role == PROGRESS and column == 3:
            return -1 if indeterminate else pct_int
        if role == Qt.ItemDataRole.DecorationRole and column == 0:
            return icon("upload" if status.direction != "down" else "download", NAVY["accent"])
        if role == Qt.ItemDataRole.ToolTipRole:
            return self.data(index, DISPLAY)
        return None


class TransferProgressDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        app = QApplication.instance()
        app.style().drawPrimitive(QStyle.PrimitiveElement.PE_PanelItemViewItem, option, painter)
        rect = option.rect.adjusted(10, 7, -10, -7)
        text_rect = QRect(rect.x(), rect.y(), rect.width(), max(16, rect.height() - 12))
        bar_rect = QRect(rect.x(), rect.bottom() - 7, rect.width(), 7)

        painter.save()
        active = bool(option.state & QStyle.StateFlag.State_Selected)
        color = QPalette.ColorRole.HighlightedText if active else QPalette.ColorRole.Text
        painter.setPen(option.palette.color(color))
        painter.setFont(option.font)
        label = option.fontMetrics.elidedText(
            str(index.data(DISPLAY) or ""), Qt.TextElideMode.ElideRight, text_rect.width()
        )
        painter.drawText(
            text_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, label
        )
        painter.restore()

        bar = QStyleOptionProgressBar()
        bar.state = option.state
        progress_palette = QPalette(option.palette)
        fill = QColor(NAVY["progress"])
        progress_palette.setColor(QPalette.ColorRole.Highlight, fill)
        progress_palette.setColor(QPalette.ColorRole.Accent, fill)
        bar.palette = progress_palette
        bar.rect = bar_rect
        progress = index.data(PROGRESS)
        if progress == -1:
            bar.minimum = 0
            bar.maximum = 0
            bar.progress = 0
        else:
            bar.minimum = 0
            bar.maximum = 100
            bar.progress = progress
        bar.textVisible = False
        app.style().drawControl(QStyle.ControlElement.CE_ProgressBar, bar, painter)

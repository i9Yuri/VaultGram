"""Model/View do navegador e da central de transferências."""

import json
from typing import ClassVar

from PySide6.QtCore import (
    QAbstractTableModel,
    QDateTime,
    QMimeData,
    QModelIndex,
    QSortFilterProxyModel,
    Qt,
)
from PySide6.QtWidgets import QApplication, QStyle, QStyledItemDelegate, QStyleOptionProgressBar

from .icons import icon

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
    "source_changed": "Origem alterada",
    "destination_exists": "Já existe um arquivo no destino",
    "remote_identity": "Referência remota divergente",
    "forbidden": "Operação negada",
    "auth_required": "Sessão indisponível",
    "transport": "Operação recusada pelo Telegram",
}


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


class FileModel(QAbstractTableModel):
    headers = ("Nome", "Tipo", "Tamanho", "Modificado em", "Estado")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.nodes = ()

    def replace(self, nodes) -> None:
        nodes = tuple(nodes)
        if nodes == self.nodes:
            return
        self.beginResetModel()
        self.nodes = nodes
        self.endResetModel()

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
        state = "Na lixeira" if node.trashed_at else ("No catálogo" if node.kind == "file" else "—")
        if role == DISPLAY:
            return (
                node.name,
                file_type(node),
                human_bytes(node.size),
                date_text(node.modified_at),
                state,
            )[column]
        if role == SORT:
            return (
                node.name.casefold(),
                file_type(node),
                node.size if node.size is not None else -1,
                node.modified_at,
                state,
            )[column]
        if role == Qt.ItemDataRole.DecorationRole and column == 0:
            glyph = file_icon(node)
            return icon(glyph, "#73afe9" if glyph == "folder" else "#739abf")
        if role == Qt.ItemDataRole.ToolTipRole:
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


class TransferModel(QAbstractTableModel):
    headers = ("Arquivo", "Direção", "Estado", "Progresso", "Volumes", "Velocidade", "ETA")
    groups: ClassVar[dict[str, set[str]]] = {
        "Todas": set(STATES),
        "Em andamento": {"running", "pausing", "cancelling"},
        "Em espera": {"queued", "paused", "retry"},
        "Concluídas": {"done"},
        "Falhas": {"failed", "cancelled"},
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows = ()
        self.all_rows = ()
        self.group = "Todas"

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
        return None

    def data(self, index, role=DISPLAY):
        if (status := self.status(index)) is None:
            return None
        column = index.column()
        if role == DISPLAY:
            state = STATES[status.state]
            if status.error:
                state += " · " + ERRORS.get(status.error, status.error)
            return (
                status.name,
                "Envio" if status.direction == "up" else "Download",
                state,
                f"{human_bytes(status.bytes_done)} / {human_bytes(status.total)}",
                f"{status.volumes_done} / {status.total_volumes}",
                f"{human_bytes(status.current_speed)}/s" if status.current_speed else "—",
                human_eta(status.eta),
            )[column]
        if role == PROGRESS and column == 3:
            return (
                min(100, status.bytes_done * 100 // status.total)
                if status.total
                else (100 if status.state == "done" else 0)
            )
        if role == Qt.ItemDataRole.DecorationRole and column == 0:
            return icon("upload" if status.direction == "up" else "download", "#739abf")
        if role == Qt.ItemDataRole.ToolTipRole:
            return self.data(index, DISPLAY)
        return None


class TransferProgressDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        app = QApplication.instance()
        app.style().drawPrimitive(QStyle.PrimitiveElement.PE_PanelItemViewItem, option, painter)
        bar = QStyleOptionProgressBar()
        bar.state = option.state
        bar.palette = option.palette
        bar.rect = option.rect.adjusted(9, 11, -9, -11)
        bar.minimum = 0
        bar.maximum = 100
        bar.progress = index.data(PROGRESS)
        bar.text = index.data(DISPLAY)
        bar.textVisible = True
        app.style().drawControl(QStyle.ControlElement.CE_ProgressBar, bar, painter)

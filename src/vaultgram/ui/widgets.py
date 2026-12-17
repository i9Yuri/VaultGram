"""Componentes reutilizados nas vistas desktop."""

from PySide6.QtCore import (
    QEvent,
    QItemSelection,
    QItemSelectionModel,
    QModelIndex,
    QPoint,
    QRect,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QColor, QDrag, QPainter, QPalette, QPen, QPixmap, QTextLayout, QTextOption
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QBoxLayout,
    QHBoxLayout,
    QLabel,
    QListView,
    QPushButton,
    QRubberBand,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionButton,
    QStylePainter,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from .controller import local_drop_paths
from .icons import icon
from .models import EXPIRATION, decode_internal_drag, file_icon
from .theme import NAVY


def can_move_items(items: tuple[dict, ...], target_folder_id: str | None) -> bool:
    if not items:
        return False
    if target_folder_id is not None and any(item["id"] == target_folder_id for item in items):
        return False
    return any(item.get("parent_id") != target_folder_id for item in items)


def move_hint(items: tuple[dict, ...], target_name: str) -> str:
    count = len(items)
    noun = "1 item" if count == 1 else f"{count} itens"
    return f'Solte para mover {noun} para "{target_name}"'


def label(text: str = "", style: str = "", *, wrap=False) -> QLabel:
    widget = QLabel(text)
    widget.setObjectName(style)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(wrap)
    return widget


def button(text: str, slot=None, *, glyph="", style="") -> QPushButton:
    widget = QPushButton(text)
    widget.setObjectName(style)
    if glyph:
        widget.setIcon(icon(glyph, NAVY["ink"]) if style == "primary" else icon(glyph))
        widget.setIconSize(QSize(18, 18))
    if slot is not None:
        widget.clicked.connect(slot)
    return widget


def row(*widgets, spacing=8) -> QHBoxLayout:
    layout = QHBoxLayout()
    layout.setSpacing(spacing)
    for widget in widgets:
        layout.addWidget(widget)
    return layout


class AdaptiveToolbar(QWidget):
    """Empilha grupos inteiros quando os controles deixam de caber em linha."""

    def __init__(self):
        super().__init__()
        layout = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        layout.setContentsMargins(0, 1, 0, 1)
        layout.setSpacing(6)

    def add_group(self, group):
        widget = QWidget(self)
        group.setContentsMargins(0, 0, 0, 0)
        widget.setLayout(group)
        self.layout().addWidget(widget)
        return widget

    def event(self, event):
        if event.type() in (QEvent.Type.Resize, QEvent.Type.LayoutRequest):
            layout = self.layout()
            groups = [layout.itemAt(i).widget() for i in range(layout.count())]
            visible = [group for group in groups if not group.isHidden()]
            required = sum(group.sizeHint().width() for group in visible)
            required += layout.spacing() * max(0, len(visible) - 1)
            direction = (
                QBoxLayout.Direction.TopToBottom
                if required > self.width()
                else QBoxLayout.Direction.LeftToRight
            )
            if layout.direction() != direction:
                layout.setDirection(direction)
        return super().event(event)

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        layout = self.layout()
        hint.setWidth(
            max(
                (layout.itemAt(i).minimumSize().width() for i in range(layout.count())),
                default=0,
            )
        )
        return hint


class ElidedLabel(QLabel):
    """Mostra uma linha abreviada e mantém o texto integral acessível."""

    def __init__(self, text="", style="", *, mode=Qt.TextElideMode.ElideRight):
        super().__init__()
        self._mode = mode
        self.setObjectName(style)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setText(text)

    def setText(self, text):
        if text == getattr(self, "_full_text", None):
            return
        self._full_text = text
        self.setAccessibleName(text)
        self.setToolTip(text)
        self.updateGeometry()
        self._fit_text()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_text()

    def _fit_text(self):
        shown = self.fontMetrics().elidedText(
            self._full_text, self._mode, self.contentsRect().width()
        )
        super().setText(shown)

    def sizeHint(self):
        hint = super().sizeHint()
        hint.setWidth(self.fontMetrics().horizontalAdvance(self._full_text))
        return hint


class DropView:
    _allow_external_drops = True
    _drop_target = None
    _hint_active = False

    def set_external_drops_enabled(self, enabled: bool) -> None:
        self._allow_external_drops = enabled

    def _internal_target_at(self, _pos):
        return None

    def _set_drop_target(self, index, hint: str = "") -> None:
        old = self._drop_target
        if old != index:
            self._drop_target = index
            if hasattr(self, "viewport"):
                self.viewport().update()
        if hint:
            self._hint_active = True
            if hasattr(self, "drop_hint"):
                self.drop_hint.emit(hint)
        elif self._hint_active:
            self._hint_active = False
            if hasattr(self, "drop_hint"):
                self.drop_hint.emit("")

    def _clear_drop_target(self) -> None:
        self._set_drop_target(None, "")

    def dragEnterEvent(self, event):
        if not (self.isEnabled() and self.acceptDrops()):
            self._clear_drop_target()
            event.ignore()
            return
        mime = event.mimeData()
        items = decode_internal_drag(mime)
        if items:
            # Aceita na entrada da view para que dragMoveEvent continue acompanhando o cursor até uma pasta.
            self._update_internal_hover(event.position().toPoint(), items)
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            return
        self._clear_drop_target()
        if self._allow_external_drops and local_drop_paths(mime.urls()):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if not (self.isEnabled() and self.acceptDrops()):
            self._clear_drop_target()
            event.ignore()
            return
        mime = event.mimeData()
        items = decode_internal_drag(mime)
        if items:
            if self._update_internal_hover(event.position().toPoint(), items):
                event.setDropAction(Qt.DropAction.MoveAction)
                event.accept()
            else:
                event.ignore()
            return
        self._clear_drop_target()
        if self._allow_external_drops and local_drop_paths(mime.urls()):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()

    def _update_internal_hover(self, pos: QPoint, items: tuple[dict, ...]) -> bool:
        target = self._internal_target_at(pos)
        if target is not None:
            target_id, target_name, index = target
            if can_move_items(items, target_id):
                self._set_drop_target(index, move_hint(items, target_name))
                return True
        self._clear_drop_target()
        return False

    def dragLeaveEvent(self, event):
        self._clear_drop_target()
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        if not (self.isEnabled() and self.acceptDrops()):
            self._clear_drop_target()
            event.ignore()
            return
        mime = event.mimeData()
        items = decode_internal_drag(mime)
        if items:
            target = self._internal_target_at(event.position().toPoint())
            self._clear_drop_target()
            if target is not None:
                target_id, _, _ = target
                if can_move_items(items, target_id):
                    self.internal_dropped.emit(items, target_id)
                    event.setDropAction(Qt.DropAction.MoveAction)
                    event.accept()
                    return
            event.ignore()
            return
        self._clear_drop_target()
        paths = local_drop_paths(mime.urls()) if self._allow_external_drops else ()
        if paths:
            self.dropped.emit(paths)
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self._drop_target is not None:
            self._clear_drop_target()
        super().keyPressEvent(event)

    def _paint_drop_highlight(self, full_row: bool) -> None:
        if self._drop_target is None or not self._drop_target.isValid():
            return
        rect = self.visualRect(self._drop_target)
        if not rect.isValid():
            return
        if full_row:
            rect = QRect(0, rect.y(), self.viewport().width(), rect.height())
        rect = rect.adjusted(2, 2, -2, -2)
        accent = self.palette().color(QPalette.ColorRole.Link)
        fill = QColor(accent)
        fill.setAlpha(38)
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(QPen(accent, 2))
        painter.setBrush(fill)
        painter.drawRoundedRect(rect, 6, 6)
        painter.end()


def build_drag_pixmap(nodes, widget: QWidget) -> tuple[QPixmap, QPoint]:
    fm = widget.fontMetrics()
    if len(nodes) == 1:
        node = nodes[0]
        glyph = file_icon(node)
        color = NAVY["accent"] if glyph == "folder" else NAVY["muted"]
        text = fm.elidedText(node.name, Qt.TextElideMode.ElideRight, 220)
    else:
        glyph = "folder" if all(n.kind == "folder" for n in nodes) else "file"
        color = NAVY["accent"]
        text = f"{len(nodes)} itens"
    icon_size = 18
    pad_x, pad_y, gap = 10, 6, 8
    text_w = max(24, fm.horizontalAdvance(text))
    w = min(280, pad_x * 2 + icon_size + gap + text_w)
    h = max(30, fm.height() + pad_y * 2)
    dpr = max(1.0, float(widget.devicePixelRatioF()))
    pixmap = QPixmap(round(w * dpr), round(h * dpr))
    pixmap.setDevicePixelRatio(dpr)
    pixmap.fill(Qt.GlobalColor.transparent)

    palette = widget.palette()
    bg = QColor(palette.color(QPalette.ColorRole.Base))
    bg.setAlpha(240)
    border = palette.color(QPalette.ColorRole.Link)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(QPen(border, 1))
    painter.setBrush(bg)
    painter.drawRoundedRect(QRect(0, 0, w - 1, h - 1), 7, 7)
    icon(glyph, color).paint(painter, QRect(pad_x, (h - icon_size) // 2, icon_size, icon_size))
    painter.setPen(palette.color(QPalette.ColorRole.Text))
    painter.setFont(widget.font())
    text_rect = QRect(pad_x + icon_size + gap, 0, w - (pad_x * 2 + icon_size + gap), h)
    painter.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)
    painter.end()
    return pixmap, QPoint(14, h // 2)


class _ItemViewDropMixin:
    def _selected_drag_nodes(self):
        if self.model() is None or self.selectionModel() is None:
            return (), ()
        proxy = self.model()
        source_model = proxy.sourceModel() if hasattr(proxy, "sourceModel") else proxy
        indexes = []
        nodes = []
        seen = set()
        for index in self.selectionModel().selectedIndexes():
            if not index.isValid() or index.row() in seen:
                continue
            seen.add(index.row())
            row_idx = index.sibling(index.row(), 0)
            src_idx = proxy.mapToSource(row_idx) if hasattr(proxy, "mapToSource") else row_idx
            node = source_model.node(src_idx) if hasattr(source_model, "node") else None
            if node is not None and node.trashed_at is None:
                indexes.append(row_idx)
                nodes.append(node)
        return tuple(indexes), tuple(nodes)

    def startDrag(self, supportedActions):
        indexes, nodes = self._selected_drag_nodes()
        if not nodes:
            return
        mime = self.model().mimeData(list(indexes))
        if mime is None:
            return
        pixmap, hotspot = build_drag_pixmap(nodes, self)
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.setPixmap(pixmap)
        drag.setHotSpot(hotspot)
        drag.exec(supportedActions, Qt.DropAction.MoveAction)

    def _internal_target_at(self, pos):
        index = self.indexAt(pos)
        if not index.isValid() or self.model() is None:
            return None
        row_index = index.sibling(index.row(), 0)
        proxy = self.model()
        source_index = proxy.mapToSource(row_index) if hasattr(proxy, "mapToSource") else row_index
        source_model = proxy.sourceModel() if hasattr(proxy, "sourceModel") else proxy
        node = source_model.node(source_index) if hasattr(source_model, "node") else None
        if node is None or node.kind != "folder" or node.trashed_at is not None:
            return None
        return node.id, node.name, QModelIndex(row_index)


class FileTable(_ItemViewDropMixin, DropView, QTableView):
    dropped = Signal(object)
    internal_dropped = Signal(object, object)
    drop_hint = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self._band = QRubberBand(QRubberBand.Shape.Rectangle, self.viewport())
        self._band_origin = None
        self._band_cursor = QPoint()
        self._band_base = QItemSelection()
        self._band_modifiers = Qt.KeyboardModifier.NoModifier
        self._band_scroll = QTimer(self, interval=35)
        self._band_scroll.timeout.connect(self._scroll_band)

    def _offset(self):
        return QPoint(self.horizontalOffset(), self.verticalOffset())

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._end_band()
        point = event.position().toPoint()
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self.selectionMode() == QAbstractItemView.SelectionMode.ExtendedSelection
            and self.selectionModel() is not None
            and not self.indexAt(point).isValid()
        ):
            self._band_origin = point + self._offset()
            self._band_cursor = point
            self._band_modifiers = event.modifiers()
            self._band_base = self.selectionModel().selection()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._band_origin is None or not event.buttons() & Qt.MouseButton.LeftButton:
            self._end_band()
            super().mouseMoveEvent(event)
            return
        self._band_cursor = event.position().toPoint()
        if not self._band.isVisible():
            distance = (self._band_cursor + self._offset() - self._band_origin).manhattanLength()
            if distance < QApplication.startDragDistance():
                return
            palette = self.palette()
            palette.setColor(QPalette.ColorRole.Highlight, palette.color(QPalette.ColorRole.Link))
            self._band.setPalette(palette)
            self._band.show()
            if self.hasAutoScroll():
                self._band_scroll.start()
        self._update_band()
        event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._band_origin is not None:
            if self._band.isVisible():
                self._band_cursor = event.position().toPoint()
                self._update_band()
                self._end_band()
                self.setState(QAbstractItemView.State.NoState)
                event.accept()
                return
            self._end_band()
        super().mouseReleaseEvent(event)

    def hideEvent(self, event):
        self._end_band()
        self._clear_drop_target()
        super().hideEvent(event)

    def reset(self):
        self._end_band()
        self._clear_drop_target()
        super().reset()

    def paintEvent(self, event):
        super().paintEvent(event)
        self._paint_drop_highlight(full_row=True)

    def _end_band(self):
        self._band_origin = None
        self._band.hide()
        self._band_scroll.stop()

    def _update_band(self):
        offset = self._offset()
        viewport = self.viewport().rect()
        cursor = QPoint(
            max(0, min(self._band_cursor.x(), viewport.right())),
            max(0, min(self._band_cursor.y(), viewport.bottom())),
        )
        rect = QRect(self._band_origin - offset, cursor).normalized()
        self._band.setGeometry(rect.intersected(viewport))

        # A faixa acompanha as coordenadas do conteúdo, inclusive linhas que já saíram da tela.
        columns = self.horizontalHeader().length()
        rows = self.verticalHeader().length()
        content = rect.translated(offset).intersected(QRect(0, 0, columns, rows))
        matches = QItemSelection()
        if not content.isEmpty():
            first = self.rowAt(content.top() - offset.y())
            last = self.rowAt(content.bottom() - offset.y())
            if first >= 0 and last >= 0:
                model = self.model()
                matches.select(model.index(first, 0), model.index(last, model.columnCount() - 1))

        flags = QItemSelectionModel.SelectionFlag
        if self._band_modifiers & (
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier
        ):
            combined = QItemSelection(self._band_base)
            combined.merge(
                matches,
                flags.Toggle
                if self._band_modifiers & Qt.KeyboardModifier.ControlModifier
                else flags.Select,
            )
            matches = combined
        self.selectionModel().select(matches, flags.ClearAndSelect | flags.Rows)

    def _scroll_band(self):
        if not self._band.isVisible():
            return
        margin = self.autoScrollMargin()
        before = self._offset()
        for pos, extent, bar in (
            (self._band_cursor.x(), self.viewport().width(), self.horizontalScrollBar()),
            (self._band_cursor.y(), self.viewport().height(), self.verticalScrollBar()),
        ):
            if pos < margin:
                bar.setValue(bar.value() - bar.singleStep())
            elif pos >= extent - margin:
                bar.setValue(bar.value() + bar.singleStep())
        if self._offset() != before:
            self._update_band()


class GridItemDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return QSize(158, 116) if index.data(EXPIRATION) else QSize(138, 87)

    def paint(self, painter, option, index):
        self.initStyleOption(option, index)
        option.showDecorationSelected = True
        style = QApplication.style()
        style.drawPrimitive(
            QStyle.PrimitiveElement.PE_PanelItemViewItem, option, painter, option.widget
        )
        rect = option.rect
        painter.save()
        painter.setClipRect(rect)
        icon_rect = QRect(rect.center().x() - 18, rect.y() + 9, 36, 36)
        option.icon.paint(painter, icon_rect)
        text = option.text
        text_width = max(1, rect.width() - 14)
        layout = QTextLayout(text, option.font)
        wrapping = QTextOption()
        wrapping.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(wrapping)
        layout.beginLayout()
        line = layout.createLine()
        if line.isValid():
            line.setLineWidth(text_width)
            first_length = line.textLength()
        else:
            first_length = len(text)
        layout.endLayout()
        active = bool(option.state & QStyle.StateFlag.State_Selected)
        color = QPalette.ColorRole.HighlightedText if active else QPalette.ColorRole.Text
        painter.setPen(option.palette.color(color))
        painter.setFont(option.font)
        text_rect = QRect(rect.x() + 7, rect.y() + 49, text_width, option.fontMetrics.height() + 2)
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignCenter, text[:first_length].rstrip())
        if first_length < len(text):
            tail = option.fontMetrics.elidedText(
                text[first_length:].lstrip(), Qt.TextElideMode.ElideRight, text_width
            )
            text_rect.translate(0, text_rect.height())
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignCenter, tail)
        if expiry := index.data(EXPIRATION):
            font = painter.font()
            if expiry[2]:
                painter.setPen(QColor(NAVY["warning"]))
            font.setBold(expiry[2])
            painter.setFont(font)
            expiry_rect = QRect(rect.x() + 5, rect.y() + 91, rect.width() - 10, 22)
            painter.drawText(expiry_rect, Qt.AlignmentFlag.AlignCenter, expiry[0])
        if option.state & QStyle.StateFlag.State_HasFocus:
            painter.setPen(option.palette.color(QPalette.ColorRole.Link))
            painter.drawRoundedRect(rect.adjusted(1, 1, -2, -2), 6, 6)
        painter.restore()


class FileGrid(_ItemViewDropMixin, DropView, QListView):
    dropped = Signal(object)
    internal_dropped = Signal(object, object)
    drop_hint = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setMovement(QListView.Movement.Static)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setWrapping(True)
        self.setWordWrap(True)
        self.setUniformItemSizes(True)
        self.setGridSize(QSize(148, 98))
        self.setIconSize(QSize(38, 38))
        self.setItemDelegate(GridItemDelegate(self))
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setTextElideMode(Qt.TextElideMode.ElideRight)

    def paintEvent(self, event):
        super().paintEvent(event)
        self._paint_drop_highlight(full_row=False)


class DropTargetButton(QPushButton):
    internal_dropped = Signal(object, object)
    drop_hint = Signal(str)

    def __init__(self, text: str = "", target_folder_id: str | None = None, target_name: str = ""):
        super().__init__(text)
        self.target_folder_id = target_folder_id
        self.target_name = target_name or text
        self._drop_highlighted = False

    def _set_drop_highlight(self, active: bool, hint: str = "") -> None:
        if self._drop_highlighted != active:
            self._drop_highlighted = active
            self.setProperty("dropTarget", active)
            self.style().unpolish(self)
            self.style().polish(self)
        self.drop_hint.emit(hint)

    def dragEnterEvent(self, event):
        if self.isEnabled() and self.acceptDrops():
            items = decode_internal_drag(event.mimeData())
            if can_move_items(items, self.target_folder_id):
                self._set_drop_highlight(True, move_hint(items, self.target_name))
                event.setDropAction(Qt.DropAction.MoveAction)
                event.accept()
                return
        self._set_drop_highlight(False, "")
        event.ignore()

    def dragMoveEvent(self, event):
        self.dragEnterEvent(event)

    def dragLeaveEvent(self, event):
        self._set_drop_highlight(False, "")
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        items = decode_internal_drag(event.mimeData())
        self._set_drop_highlight(False, "")
        if self.isEnabled() and self.acceptDrops() and can_move_items(items, self.target_folder_id):
            self.internal_dropped.emit(items, self.target_folder_id)
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
        else:
            event.ignore()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self._drop_highlighted:
            self._set_drop_highlight(False, "")
        super().keyPressEvent(event)


class BreadcrumbButton(DropTargetButton):
    def minimumSizeHint(self):
        size = super().minimumSizeHint()
        size.setWidth(min(size.width(), self.fontMetrics().horizontalAdvance("…") + 18))
        return size

    def paintEvent(self, event):
        option = QStyleOptionButton()
        self.initStyleOption(option)
        content = self.style().subElementRect(QStyle.SubElement.SE_PushButtonContents, option, self)
        option.text = self.fontMetrics().elidedText(
            option.text, Qt.TextElideMode.ElideRight, content.width(), Qt.TextFlag.TextShowMnemonic
        )
        painter = QStylePainter(self)
        painter.drawControl(QStyle.ControlElement.CE_PushButton, option)


class EmptyState(DropView, QWidget):
    dropped = Signal(object)
    internal_dropped = Signal(object, object)
    drop_hint = Signal(str)

    def __init__(self):
        super().__init__()
        self.setObjectName("emptyState")
        self.art = QLabel()
        self.art.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title = label("", "subhead")
        self.note = label("", "muted", wrap=True)
        self.note.setMaximumWidth(420)
        self.note.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.actions = QPushButton()
        self.actions.hide()
        for item in (self.title, self.note):
            item.setAlignment(Qt.AlignmentFlag.AlignCenter)
        note_row = QHBoxLayout()
        note_row.setContentsMargins(0, 0, 0, 0)
        note_row.addStretch(1)
        note_row.addWidget(self.note, 1)
        note_row.addStretch(1)
        stack = QVBoxLayout(self)
        stack.setContentsMargins(18, 28, 18, 28)
        stack.setSpacing(9)
        stack.addStretch()
        stack.addWidget(self.art)
        stack.addWidget(self.title)
        stack.addLayout(note_row)
        stack.addWidget(self.actions, alignment=Qt.AlignmentFlag.AlignCenter)
        stack.addStretch()

    def show_message(self, glyph: str, title: str, note: str, action: str = "") -> None:
        color = NAVY["danger"] if glyph == "alert" else NAVY["accent"]
        self.art.setPixmap(icon(glyph, color).pixmap(46, 46))
        self.title.setText(title)
        self.note.setText(note)
        self.actions.setText(action)
        self.actions.setVisible(bool(action))

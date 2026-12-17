"""Painéis de detalhes, transferências e configuração."""

from pathlib import Path
from typing import ClassVar

from PySide6.QtCore import (
    QEasingCurve,
    QPropertyAnimation,
    QSettings,
    QSize,
    QStandardPaths,
    Qt,
    Signal,
)
from PySide6.QtGui import QTextOption
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QTabBar,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from .controller import ACTIVE
from .icons import icon
from .integration import open_local
from .models import (
    DIRECTIONS,
    STATES,
    TransferModel,
    TransferProgressDelegate,
    date_text,
    file_type,
    format_percent,
    human_bytes,
    human_eta,
    original_date_text,
)
from .storage_panel import StoragePanel
from .theme import NAVY
from .widgets import AdaptiveToolbar, ElidedLabel, button, label, row


def downloads_path(settings: QSettings) -> str:
    default = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
    return settings.value("downloads", default or str(Path.home()), type=str)


class DetailsPanel(QWidget):
    dismiss = Signal()

    def __init__(self):
        super().__init__()
        self.setObjectName("pane")
        self.setFixedWidth(268)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(15, 16, 15, 14)
        header = row(label("Detalhes", "subhead"))
        header.addStretch()
        action = button("Fechar", lambda: self.dismiss.emit())
        action.setAccessibleName("Fechar painel de detalhes")
        header.addWidget(action)
        outer.addLayout(header)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        self.stack = QVBoxLayout(content)
        self.stack.setContentsMargins(0, 8, 0, 0)
        self.stack.setSpacing(4)
        self.name = label("Selecione um arquivo ou pasta", "subhead", wrap=True)
        self.name.setTextFormat(Qt.TextFormat.PlainText)
        self.stack.addWidget(self.name)
        self.fields = {}
        self.groups = {}
        for key, text in (
            ("type", "Tipo"),
            ("size", "Tamanho"),
            ("location", "Localização"),
            ("expiration", "Expiração na lixeira"),
            ("group_original", "Informações do arquivo original"),
            ("source_created", "Criado em"),
            ("source_modified", "Modificado em"),
            ("group_vault", "Informações do VaultGram"),
            ("telegram_date", "Data da mensagem no Telegram"),
            ("added", "Adicionado em"),
            ("changed", "Última alteração"),
            ("opened", "Último acesso"),
            ("volumes", "Volumes"),
            ("integrity", "Integridade conhecida"),
            ("sha", "SHA-256"),
        ):
            if key.startswith("group_"):
                heading = label(text, "subhead", wrap=True)
                self.stack.addSpacing(12)
                self.stack.addWidget(heading)
                self.groups[key] = heading
                continue
            title = label(text, "muted")
            if key == "sha":
                value = QPlainTextEdit()
                value.setObjectName("checksum")
                value.setAccessibleName("SHA-256")
                value.setReadOnly(True)
                value.setWordWrapMode(QTextOption.WrapMode.WrapAnywhere)
                value.setFixedHeight(66)
                value.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            else:
                value = label("", wrap=True)
                value.setTextFormat(Qt.TextFormat.PlainText)
                value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.stack.addSpacing(7)
            self.stack.addWidget(title)
            self.stack.addWidget(value)
            self.fields[key] = title, value
        self.copy = button("Copiar SHA-256", self._copy)
        self.stack.addWidget(self.copy)
        self.stack.addStretch()
        scroll.setWidget(content)
        outer.addWidget(scroll)
        self.clear()

    def clear(self, message="Selecione um arquivo ou pasta") -> None:
        self.name.setText(message)
        for title, value in self.fields.values():
            title.hide()
            value.hide()
        for heading in self.groups.values():
            heading.hide()
        self.copy.hide()

    def show_expiration(self, info):
        title, value = self.fields["expiration"]
        title.setVisible(info is not None)
        value.setVisible(info is not None)
        value.setText(info[0] if info else "")
        value.setToolTip(info[1] if info else "")
        urgent = bool(info and info[2])
        if value.property("urgent") != urgent:
            value.setProperty("urgent", urgent)
            value.style().unpolish(value)
            value.style().polish(value)

    def show_node(self, node, parents, facts) -> None:
        count, downloaded = facts
        location = " / ".join(("Meu Drive", *(parent.name for parent in parents)))
        integrity = "—"
        if downloaded:
            integrity = "SHA-256 conferido em download neste dispositivo"
        elif node.sha256:
            integrity = (
                "SHA-256 registrado na primeira leitura completa"
                if node.integrity == "recorded"
                else "SHA-256 registrado no manifesto"
            )
        elif node.integrity == "unknown":
            integrity = "SHA-256 desconhecido até a primeira leitura completa"
        self.name.setText(node.name)
        is_file = node.kind == "file"
        self.groups["group_original"].setVisible(is_file)
        self.groups["group_vault"].show()
        data = {
            "type": file_type(node),
            "size": human_bytes(node.size),
            "location": location,
            "source_created": original_date_text(node.source_created_at, "Indisponível")
            if is_file
            else "",
            "source_modified": original_date_text(node.source_modified_at, "Desconhecido")
            if is_file
            else "",
            "added": date_text(node.created_at),
            "telegram_date": date_text(node.telegram_message_at * 10**9)
            if node.telegram_message_at is not None
            else "",
            "changed": date_text(node.modified_at),
            "opened": date_text(node.opened_at),
            "volumes": str(count) if count is not None else "—",
            "integrity": integrity,
            "sha": node.sha256,
        }
        for key, text in data.items():
            title, value = self.fields[key]
            title.setVisible(bool(text))
            value.setVisible(bool(text))
            if text:
                if key == "sha":
                    value.setPlainText(text)
                else:
                    value.setText(text)
        self.copy.setVisible(bool(node.sha256))

    def _copy(self):
        QApplication.clipboard().setText(self.fields["sha"][1].toPlainText())


class TransferPage(QWidget):
    command = Signal(str, object)
    EMPTY_BY_GROUP: ClassVar[dict[str, str]] = {
        "Em andamento": "Nenhuma transferência em andamento.",
        "Concluídas": "Nenhuma transferência concluída.",
        "Histórico": "Nenhuma transferência cancelada ou com falha.",
    }

    def __init__(self):
        super().__init__()
        self.model = TransferModel(self)
        self.summary = label("Nenhuma transferência", "muted")
        self.total_bar = QProgressBar()
        self.total_bar.setTextVisible(False)
        self.total_bar.setFixedHeight(6)
        self.total_bar.hide()
        self.total_bar.setAccessibleName("Progresso agregado da fila")
        self.tabs = QTabBar()
        self.tabs.setAccessibleName("Categorias de transferências")
        self.tabs.setExpanding(False)
        self.tabs.setDrawBase(False)
        self._group_keys = tuple(self.model.groups)
        for group in self._group_keys:
            self.tabs.addTab(group)
        self.tabs.setCurrentIndex(0)
        self.tabs.currentChanged.connect(self._tab_changed)
        self.prioritize_button = button("Priorizar", lambda: self._command("prioritize"))
        self.prioritize_button.setToolTip("Priorizar transferência")
        self.pause_button = button("Pausar", lambda: self._command("pause"))
        self.resume_button = button("Retomar", lambda: self._command("resume"))
        self.cancel_button = button("Cancelar", lambda: self._command("cancel"))
        self.table = QTableView()
        self.table.setAccessibleName("Transferências")
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._local_actions)
        self.table.setModel(self.model)
        self.table.setItemDelegateForColumn(3, TransferProgressDelegate(self.table))
        self.table.setIconSize(QSize(18, 18))
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(54)
        head = self.table.horizontalHeader()
        head.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        for col in (0, 2):
            head.setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)
        for col, width in {1: 74, 3: 178, 4: 82, 5: 94, 6: 72}.items():
            self.table.setColumnWidth(col, width)
        self.table.selectionModel().selectionChanged.connect(self._update_actions)
        self.empty = label(
            "Envios e downloads aparecem aqui quando entram na fila.", "muted", wrap=True
        )
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        bar = AdaptiveToolbar()
        tabs = row(self.tabs)
        tabs.addStretch()
        bar.add_group(tabs)
        commands = row()
        for action in (
            self.prioritize_button,
            self.pause_button,
            self.resume_button,
            self.cancel_button,
        ):
            commands.addWidget(action)
        bar.add_group(commands)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        layout.addWidget(self.summary)
        layout.addWidget(self.total_bar)
        layout.addWidget(bar)
        layout.addWidget(self.table, 1)
        layout.addWidget(self.empty, 1)
        self._busy = False
        self._failed_seen = None
        self._update_actions()
        self._visibility()

    def _local_actions(self, position):
        index = self.table.indexAt(position)
        if not index.isValid() or not (path := self.model.status(index).download_path):
            return
        path = Path(path)
        menu = QMenu(self)
        menu.addAction("Abrir arquivo", lambda: self._open_local(path))
        menu.addAction("Abrir pasta do arquivo", lambda: self._open_local(path.parent))
        menu.exec(self.table.viewport().mapToGlobal(position))
        menu.deleteLater()

    def _open_local(self, path):
        if not open_local(path):
            QMessageBox.warning(self, "VaultGram", "Não foi possível abrir o destino do download.")

    def _tab_changed(self, index: int) -> None:
        if 0 <= index < len(self._group_keys):
            self.model.filter(self._group_keys[index])
            self._visibility()
            self._update_actions()

    def _visibility(self) -> None:
        empty = not self.model.rows
        if self.model.group == "Em andamento" and not self.model.all_rows:
            text = "Envios e downloads aparecem aqui quando entram na fila."
        else:
            text = self.EMPTY_BY_GROUP.get(self.model.group, "Nenhuma transferência.")
        self.empty.setText(text)
        self.table.setVisible(not empty)
        self.empty.setVisible(empty)

    def selected(self):
        return tuple(
            self.model.status(index) for index in self.table.selectionModel().selectedRows()
        )

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        self._update_actions()

    def _update_actions(self, *_):
        states = {s.state for s in self.selected() if s.error != "interrupt_unconfirmed"}
        self.prioritize_button.setEnabled(not self._busy and bool(self._eligible_ids("prioritize")))
        self.pause_button.setEnabled(not self._busy and bool(self._eligible_ids("pause")))
        self.resume_button.setEnabled(not self._busy and bool(self._eligible_ids("resume")))
        self.resume_button.setText(
            "Tentar novamente" if states and states <= {"failed", "retry"} else "Retomar"
        )
        self.cancel_button.setEnabled(not self._busy and bool(self._eligible_ids("cancel")))

    def _eligible_ids(self, name: str):
        def allowed(s) -> bool:
            if s.error == "interrupt_unconfirmed":
                return False
            if name == "prioritize":
                return s.state in {"queued", "retry"} or (
                    s.state == "paused" and s.pause_reason == "auto"
                )
            if name == "pause":
                return s.state in {"queued", "running", "retry"} or (
                    s.state == "paused" and s.pause_reason == "auto"
                )
            if name == "resume":
                return s.state in {"paused", "failed", "retry"}
            return s.state in (ACTIVE | {"failed"}) - {"cancelling"}

        return tuple(s.id for s in self.selected() if allowed(s))

    def _command(self, name: str):
        ids = self._eligible_ids(name)
        if ids:
            self.command.emit(name, ids)

    def update_progress(self, progress):
        self.model.replace(progress.transfers)
        active_items = [s for s in progress.transfers if s.state in ACTIVE]
        active = len(active_items)
        self.tabs.setTabText(0, f"Em andamento ({active})" if active else "Em andamento")
        failed = {s.id for s in progress.transfers if s.state == "failed"}
        new_failures = failed - (self._failed_seen if self._failed_seen is not None else failed)
        self._failed_seen = failed
        if new_failures and self.tabs.currentIndex() == 0:
            # Uma falha nunca deve sumir da vista atual sem aviso: abre onde ela está registrada.
            self.tabs.setCurrentIndex(2)
        label_text = "Fila sem itens ativos"
        if active:
            running_count = sum(1 for s in active_items if s.state == "running")
            queued_count = sum(1 for s in active_items if s.state in {"queued", "retry"})
            auto_paused_count = sum(
                1 for s in active_items if s.state == "paused" and s.pause_reason == "auto"
            )
            paused_count = sum(
                1
                for s in active_items
                if (s.state == "paused" and s.pause_reason != "auto") or s.state == "pausing"
            )
            cancelling_count = sum(1 for s in active_items if s.state == "cancelling")
            counts = []
            if running_count:
                counts.append(
                    "1 em execução" if running_count == 1 else f"{running_count} em execução"
                )
            if queued_count:
                counts.append(
                    "1 aguardando na fila"
                    if queued_count == 1
                    else f"{queued_count} aguardando na fila"
                )
            if auto_paused_count:
                counts.append(
                    "1 pausada automaticamente"
                    if auto_paused_count == 1
                    else f"{auto_paused_count} pausadas automaticamente"
                )
            if paused_count:
                counts.append("1 pausada" if paused_count == 1 else f"{paused_count} pausadas")
            if cancelling_count:
                counts.append(
                    "1 cancelando" if cancelling_count == 1 else f"{cancelling_count} cancelando"
                )
            parts = [", ".join(counts)]
            parts.append(f"{human_bytes(progress.bytes_done)} de {human_bytes(progress.total)}")
            if progress.current_speed:
                parts.append(f"{human_bytes(progress.current_speed)}/s")
            if progress.eta is not None:
                parts.append(f"{human_eta(progress.eta)} restantes")
            label_text = " · ".join(parts)
        self.summary.setText(label_text)
        indeterminate = bool(active_items) and all(
            s.state == "running" and not s.stage_determinate for s in active_items
        )
        if indeterminate:
            self.total_bar.setRange(0, 0)
        else:
            self.total_bar.setRange(0, 100)
            self.total_bar.setValue(
                min(100, progress.bytes_done * 100 // progress.total) if progress.total else 0
            )
        self.total_bar.setVisible(bool(active and (progress.total or indeterminate)))
        self._visibility()
        self._update_actions()


class _DrawerBar(QWidget):
    clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("drawerBar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._pressed = False

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._pressed:
            self._pressed = False
            if self.rect().contains(event.position().toPoint()):
                self.clicked.emit()
            event.accept()
            return
        self._pressed = False
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.clicked.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class _DrawerRow(QWidget):
    command = Signal(str, object)

    def __init__(self, status, *, busy: bool = False, parent=None):
        super().__init__(parent)
        self.setObjectName("drawerRow")
        self.transfer_id = status.id
        self._status = status

        self.glyph = QLabel()
        self.glyph.setFixedSize(18, 18)
        self.name = ElidedLabel(mode=Qt.TextElideMode.ElideMiddle)
        self.name.setMinimumWidth(90)
        self.direction = label("", "muted")
        self.stage = ElidedLabel(style="muted")
        self.stage.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.stage.setMinimumWidth(70)
        self.stage.setMaximumWidth(240)
        self.metrics = label("", "muted")
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(6)
        self.bar.setMinimumWidth(110)

        self.prioritize_button = button(
            "Priorizar", lambda: self.command.emit("prioritize", (self.transfer_id,))
        )
        self.prioritize_button.setToolTip("Priorizar transferência")
        self.pause_button = button(
            "Pausar", lambda: self.command.emit("pause", (self.transfer_id,))
        )
        self.resume_button = button(
            "Retomar", lambda: self.command.emit("resume", (self.transfer_id,))
        )
        self.cancel_button = button(
            "Cancelar", lambda: self.command.emit("cancel", (self.transfer_id,))
        )
        for btn in (
            self.prioritize_button,
            self.pause_button,
            self.resume_button,
            self.cancel_button,
        ):
            btn.setMinimumHeight(26)

        info = QVBoxLayout()
        info.setContentsMargins(0, 0, 0, 0)
        info.setSpacing(3)
        top = row(self.glyph, self.name, self.direction, spacing=8)
        top.setStretch(1, 1)
        top.addWidget(self.stage)
        bottom = row(self.bar, self.metrics, spacing=10)
        bottom.setStretch(0, 1)
        info.addLayout(top)
        info.addLayout(bottom)

        outer = row(spacing=10)
        outer.setContentsMargins(14, 8, 14, 8)
        outer.addLayout(info, 1)
        outer.addWidget(self.prioritize_button)
        outer.addWidget(self.pause_button)
        outer.addWidget(self.resume_button)
        outer.addWidget(self.cancel_button)
        self.setLayout(outer)
        self.update_status(status, busy=busy)

    def update_status(self, status, *, busy: bool = False) -> None:
        self._status = status
        self.glyph.setPixmap(
            icon("upload" if status.direction != "down" else "download", NAVY["accent"]).pixmap(
                16, 16
            )
        )
        self.name.setText(status.name or "Transferência")
        self.direction.setText(DIRECTIONS[status.direction])

        indeterminate = status.state == "running" and not status.stage_determinate
        if status.state == "running" and status.stage_detail:
            stage_text = status.stage_detail
        elif status.state == "paused" and status.pause_reason == "auto":
            stage_text = "Pausada automaticamente"
            if status.priority > 0:
                stage_text += " · Priorizada"
        elif status.state == "retry" and status.error == "send_unconfirmed":
            stage_text = "Aguardando confirmação do Telegram"
        else:
            stage_text = STATES.get(status.state, status.state)
            if status.priority > 0 and status.state in {"queued", "retry"}:
                stage_text += " · Priorizada"
        self.stage.setText(stage_text)

        if indeterminate:
            self.bar.setRange(0, 0)
            self.metrics.setText("Em processamento…")
        else:
            pct_int, pct_text = format_percent(status.bytes_done, status.total, status.state)
            self.bar.setRange(0, 100)
            self.bar.setValue(pct_int)
            parts = [f"{pct_text} · {human_bytes(status.bytes_done)} / {human_bytes(status.total)}"]
            if status.current_speed:
                parts.append(f"{human_bytes(status.current_speed)}/s")
            if status.eta is not None:
                parts.append(human_eta(status.eta))
            self.metrics.setText(" · ".join(parts))

        blocked = status.error == "interrupt_unconfirmed"
        can_prioritize = (
            not busy
            and not blocked
            and (
                status.state in {"queued", "retry"}
                or (status.state == "paused" and status.pause_reason == "auto")
            )
        )
        can_pause = (
            not busy
            and not blocked
            and (
                status.state in {"queued", "running", "retry"}
                or (status.state == "paused" and status.pause_reason == "auto")
            )
        )
        can_resume = not busy and not blocked and status.state in {"paused", "retry"}
        can_cancel = (
            not busy and not blocked and status.state in (ACTIVE | {"failed"}) - {"cancelling"}
        )
        self.prioritize_button.setVisible(can_prioritize)
        self.prioritize_button.setEnabled(can_prioritize)
        self.pause_button.setVisible(can_pause)
        self.pause_button.setEnabled(can_pause)
        self.resume_button.setVisible(can_resume)
        self.resume_button.setEnabled(can_resume)
        self.resume_button.setText("Tentar novamente" if status.state == "retry" else "Retomar")
        self.cancel_button.setVisible(can_cancel)
        self.cancel_button.setEnabled(can_cancel)


class TransferDrawer(QWidget):
    command = Signal(str, object)
    view_all = Signal()
    toggled = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("transferDrawer")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._expanded = False
        self._busy = False
        self._window_height = 880
        self._rows: dict[int, _DrawerRow] = {}

        # Corpo expansível (acima da barra clicável)
        self.body = QWidget()
        self.body.setObjectName("drawerBody")
        self.body.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.body.setMaximumHeight(0)
        self.body.setVisible(False)
        body_layout = QVBoxLayout(self.body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)

        header = QWidget()
        header.setObjectName("drawerHeader")
        header.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        header_row = row(label("Em andamento", "subhead"))
        header_row.setContentsMargins(14, 7, 14, 7)
        header_row.addStretch()
        self.view_all_button = button("Ver todas as transferências", lambda: self.view_all.emit())
        self.view_all_button.setMinimumHeight(26)
        header_row.addWidget(self.view_all_button)
        header.setLayout(header_row)
        body_layout.addWidget(header)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_container = QWidget()
        self.list_layout = QVBoxLayout(self.list_container)
        self.list_layout.setContentsMargins(0, 0, 0, 0)
        self.list_layout.setSpacing(0)
        self.empty = label("Nenhuma transferência em andamento.", "muted", wrap=True)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setContentsMargins(14, 18, 14, 18)
        self.list_layout.addWidget(self.empty)
        self.list_layout.addStretch(1)
        self.scroll.setWidget(self.list_container)
        body_layout.addWidget(self.scroll, 1)

        # Barra inferior clicável (sempre visível)
        self.bar = _DrawerBar()
        self.bar.setAccessibleName("Painel inferior de transferências")
        self.bar.clicked.connect(self.toggle)
        self.bar_icon = QLabel()
        self.bar_icon.setFixedSize(18, 18)
        self.bar_icon.setPixmap(icon("transfers", NAVY["accent"]).pixmap(16, 16))
        self.summary = ElidedLabel("Nenhuma transferência em andamento", "muted")
        self.summary.setMinimumWidth(165)
        self.total_bar = QProgressBar()
        self.total_bar.setTextVisible(False)
        self.total_bar.setFixedHeight(5)
        self.total_bar.setFixedWidth(140)
        self.total_bar.hide()
        self.chevron = QLabel()
        self.chevron.setFixedSize(16, 16)
        self.chevron.setPixmap(icon("chevron-up", NAVY["muted"]).pixmap(14, 14))

        bar_layout = row(self.bar_icon, self.summary, spacing=9)
        bar_layout.setContentsMargins(24, 6, 24, 6)
        bar_layout.setStretch(1, 1)
        bar_layout.addWidget(self.total_bar)
        bar_layout.addWidget(self.chevron)
        self.bar.setLayout(bar_layout)

        self._animation = QPropertyAnimation(self.body, b"maximumHeight", self)
        self._animation.setDuration(200)
        self._animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._animation.finished.connect(self._on_animation_finished)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self.body)
        root.addWidget(self.bar)

    @property
    def expanded(self) -> bool:
        return self._expanded

    def _target_height(self) -> int:
        cap = max(160, int(self._window_height * 0.35))
        if not self._rows:
            return min(cap, 118)
        content_h = 44 + sum(max(58, r.sizeHint().height()) for r in self._rows.values())
        return min(cap, max(120, content_h))

    def update_window_height(self, height: int) -> None:
        self._window_height = max(400, height)
        if self._expanded and self._animation.state() != QPropertyAnimation.State.Running:
            self.body.setMaximumHeight(self._target_height())

    def set_expanded(self, expanded: bool, *, animate: bool = True) -> None:
        if self._expanded == expanded:
            return
        self._expanded = expanded
        self.chevron.setPixmap(
            icon("chevron-down" if expanded else "chevron-up", NAVY["muted"]).pixmap(14, 14)
        )
        self._animation.stop()
        if expanded:
            self.body.setVisible(True)
        target = self._target_height() if expanded else 0
        if animate and QApplication.isEffectEnabled(Qt.UIEffect.UI_AnimateTooltip):
            self._animation.setStartValue(self.body.maximumHeight())
            self._animation.setEndValue(target)
            self._animation.start()
        else:
            self.body.setMaximumHeight(target)
            if not expanded:
                self.body.setVisible(False)
        self.toggled.emit(expanded)

    def toggle(self) -> None:
        self.set_expanded(not self._expanded)

    def _on_animation_finished(self) -> None:
        if not self._expanded:
            self.body.setVisible(False)

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        for item in self._rows.values():
            item.update_status(item._status, busy=busy)

    def update_progress(self, progress) -> None:
        unfinished_states = ACTIVE | {"pausing", "cancelling"}
        items = [s for s in reversed(progress.transfers) if s.state in unfinished_states]
        wanted_ids = [s.id for s in items]

        # Remove apenas itens finalizados (sem reconstruir o painel inteiro)
        for tid in list(self._rows):
            if tid not in wanted_ids:
                widget = self._rows.pop(tid)
                self.list_layout.removeWidget(widget)
                widget.deleteLater()

        for pos, status in enumerate(items):
            if status.id in self._rows:
                row_widget = self._rows[status.id]
                row_widget.update_status(status, busy=self._busy)
            else:
                row_widget = _DrawerRow(status, busy=self._busy)
                row_widget.command.connect(self.command)
                self._rows[status.id] = row_widget
                self.list_layout.insertWidget(pos + 1, row_widget)

        self.empty.setVisible(not items)
        if self._expanded and self._animation.state() != QPropertyAnimation.State.Running:
            self.body.setMaximumHeight(self._target_height())

        if not items:
            self.summary.setText("Nenhuma transferência em andamento")
            self.total_bar.hide()
            return

        running_count = sum(1 for s in items if s.state == "running")
        queued_count = sum(1 for s in items if s.state in {"queued", "retry"})
        auto_paused_count = sum(
            1 for s in items if s.state == "paused" and s.pause_reason == "auto"
        )
        paused_count = sum(
            1
            for s in items
            if (s.state == "paused" and s.pause_reason != "auto") or s.state == "pausing"
        )
        label_parts = ["1 não finalizada" if len(items) == 1 else f"{len(items)} não finalizadas"]
        stage = ""
        if running_count:
            stage = next(
                (s.stage_detail for s in items if s.state == "running" and s.stage_detail), ""
            )
        elif paused_count and not queued_count and not auto_paused_count:
            label_parts.append("Pausada" if paused_count == 1 else f"{paused_count} pausadas")
        elif auto_paused_count and not queued_count and not paused_count:
            label_parts.append(
                "Pausada automaticamente"
                if auto_paused_count == 1
                else f"{auto_paused_count} pausadas automaticamente"
            )
        elif queued_count:
            label_parts.append("Aguardando na fila")

        indeterminate = all(s.state == "running" and not s.stage_determinate for s in items)
        if indeterminate:
            self.total_bar.setRange(0, 0)
        else:
            pct_int, pct_text = format_percent(progress.bytes_done, progress.total)
            self.total_bar.setRange(0, 100)
            self.total_bar.setValue(pct_int)
            label_parts.append(
                f"{pct_text} ({human_bytes(progress.bytes_done)} / {human_bytes(progress.total)})"
            )
        if progress.current_speed and not indeterminate:
            label_parts.append(f"{human_bytes(progress.current_speed)}/s")
        if stage:
            label_parts.append(stage)
        self.summary.setText(" · ".join(label_parts))
        self.total_bar.setVisible(bool(progress.total or indeterminate))


class SettingsPage(QWidget):
    view_changed = Signal(str)
    queue_mode_changed = Signal(str)
    reconnect = Signal()
    recovery = Signal()

    def __init__(self, settings: QSettings):
        super().__init__()
        self.settings = settings
        self.status = label("Sessão ainda não iniciada", "muted", wrap=True)
        self.session_hint = label("", "muted", wrap=True)
        self.session_hint.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.session_hint.hide()
        self.download_folder = label(downloads_path(settings), "muted", wrap=True)
        self.download_folder.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.theme = label("VaultGram Navy", "muted")
        self.view = QComboBox()
        self.view.addItem("Lista", "list")
        self.view.addItem("Grade", "grid")
        self.view.setCurrentIndex(max(0, self.view.findData(settings.value("view", "list"))))
        self.view.currentIndexChanged.connect(self._view_changed)
        self.concurrency = QSpinBox()
        self.concurrency.setRange(1, 4)
        self.concurrency.setValue(concurrency_preference(settings))
        self.concurrency.valueChanged.connect(
            lambda value: self.settings.setValue("concurrency", value)
        )
        self.queue_mode = QComboBox()
        self.queue_mode.addItem("Fila inteligente", "smart")
        self.queue_mode.addItem("Ordem de chegada", "fifo")
        self.queue_mode.setCurrentIndex(
            max(0, self.queue_mode.findData(queue_mode_preference(settings)))
        )
        self.queue_mode.currentIndexChanged.connect(self._queue_mode_changed)
        self.notifications = QCheckBox("Avisar ao terminar um download")
        self.notifications.setChecked(settings.value("notifications", True, type=bool))
        self.notifications.toggled.connect(
            lambda enabled: self.settings.setValue("notifications", enabled)
        )
        self.connect_button = button("Reconectar", lambda: self.reconnect.emit(), glyph="refresh")
        self.recover_button = button(
            "Recuperar catálogo remoto", lambda: self.recovery.emit(), glyph="download"
        )
        self.recover_button.setEnabled(False)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)
        inner = QWidget()
        column = QVBoxLayout(inner)
        column.setContentsMargins(1, 1, 15, 5)
        column.setSpacing(12)
        column.addWidget(label("Aparência", "subhead"))
        appearance = QFormLayout()
        appearance.setSpacing(11)
        appearance.addRow("Tema", self.theme)
        appearance.addRow("Visualização", self.view)
        appearance.addRow("Notificações", self.notifications)
        column.addLayout(appearance)
        column.addSpacing(12)
        column.addWidget(label("Transferências", "subhead"))
        transfer = QFormLayout()
        transfer.setSpacing(11)
        transfer.addRow(
            "Salvar downloads em",
            row(self.download_folder, button("Alterar", self._choose_download_folder)),
        )
        transfer.addRow("Escalonamento da fila", self.queue_mode)
        transfer.addRow(
            "",
            label("Prioriza arquivos pequenos sem descartar progresso.", "muted", wrap=True),
        )
        transfer.addRow("Trabalhadores da fila", self.concurrency)
        transfer.addRow(
            "",
            label(
                "A partir da próxima sessão. O TDLib serializa suas chamadas.", "muted", wrap=True
            ),
        )
        column.addLayout(transfer)
        column.addSpacing(12)
        column.addWidget(label("Telegram e catálogo", "subhead"))
        self.storage_panel = StoragePanel()
        column.addWidget(self.storage_panel)
        column.addWidget(self.status)
        column.addWidget(self.session_hint)
        actions = row(self.connect_button, self.recover_button)
        actions.addStretch()
        column.addLayout(actions)
        column.addStretch()
        scroll.setWidget(inner)

    def _choose_download_folder(self):
        path = QFileDialog.getExistingDirectory(
            self, "Diretório de downloads", self.download_folder.text()
        )
        if path:
            self.settings.setValue("downloads", path)
            self.download_folder.setText(path)

    def _view_changed(self):
        self.view_changed.emit(self.view.currentData())

    def _queue_mode_changed(self):
        mode = self.queue_mode.currentData()
        self.settings.setValue("queue_mode", mode)
        self.queue_mode_changed.emit(mode)


def queue_mode_preference(settings: QSettings) -> str:
    value = settings.value("queue_mode", "smart", type=str)
    return "fifo" if value == "fifo" else "smart"


def concurrency_preference(settings: QSettings) -> int:
    try:
        return max(1, min(4, settings.value("concurrency", 1, type=int)))
    except (TypeError, ValueError):
        return 1

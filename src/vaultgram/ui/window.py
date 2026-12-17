"""Janela principal do VaultGram para Plasma."""

import os
import re
import sys
from pathlib import Path
from time import monotonic

from PySide6.QtCore import (
    QEvent,
    QItemSelectionModel,
    QPropertyAnimation,
    QSignalBlocker,
    QSize,
    Qt,
    QTimer,
)
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QStackedWidget,
    QSystemTrayIcon,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from vaultgram.core.contracts import Change

from .controller import ACTIVE, Listing, Route
from .icons import icon
from .models import EXPIRATION_COLUMN, FileModel, FileSortProxy, human_bytes, retention_display
from .pages import (
    DetailsPanel,
    SettingsPage,
    TransferDrawer,
    TransferPage,
    concurrency_preference,
    downloads_path,
    queue_mode_preference,
)
from .telegram_import import TelegramImportDialog
from .theme import apply_theme
from .widgets import (
    AdaptiveToolbar,
    BreadcrumbButton,
    DropTargetButton,
    EmptyState,
    FileGrid,
    FileTable,
    button,
    label,
    row,
)

PAGES = {
    "drive": ("Meu Drive", "drive"),
    "recent": ("Recentes", "recent"),
    "favorite": ("Favoritos", "star"),
    "transfers": ("Transferências", "transfers"),
    "trash": ("Lixeira", "trash"),
    "settings": ("Configurações", "settings"),
}
EMPTY = {
    "drive": ("folder", "Esta pasta está vazia", "Arraste arquivos do Dolphin ou use Novo."),
    "recent": ("recent", "Nenhum acesso recente", "Os arquivos baixados aparecem aqui."),
    "favorite": (
        "star",
        "Nenhum favorito",
        "Use o menu do item ou a barra de ações para favoritar.",
    ),
    "trash": (
        "trash",
        "A lixeira está vazia",
        "Os itens enviados à lixeira podem ser restaurados aqui.",
    ),
    "search": ("search", "Nenhum resultado", "Tente outro termo da busca."),
}


PURGE_BLOCKERS = {
    "outside_trash": "Há itens fora da lixeira.",
    "missing": "Há itens que já não existem no catálogo.",
    "invalid_hierarchy": "A hierarquia da lixeira está inconsistente.",
    "invalid_node": "Há registros inválidos na seleção.",
    "incomplete_node": "Há arquivos cujo envio ainda não foi concluído.",
    "transfer_pending": "Há transferências pendentes ou que ainda podem ser retomadas.",
    "publication_uncertain": "Há publicações no Telegram sem confirmação.",
    "unconfirmed_volume": "Há volumes sem confirmação de envio.",
    "invalid_manifest": "Há manifestos inválidos ou de outro canal.",
    "invalid_checkpoint_reference": "Há referências inválidas em registros de transferência.",
    "invalid_publication_reference": "Há referências inválidas em registros de publicação.",
    "invalid_journal_reference": "Há referências inválidas no histórico do catálogo.",
    "reference_conflict": "Há volumes com referências divergentes.",
    "recovery_metadata": "A seleção aponta para documentos necessários à recuperação do catálogo.",
    "ownership_unknown": "Não foi possível comprovar a propriedade de alguns volumes.",
    "snapshot_history_incomplete": "O snapshot local não contém o histórico completo.",
    "invalid_journal_history": "O histórico local do catálogo está incompleto ou inconsistente.",
    "invalid_purge_checkpoint": "Há registros de exclusão inválidos.",
}


class VaultWindow(QMainWindow):
    def __init__(self, controller, settings):
        super().__init__()
        self.controller = controller
        self.settings = settings
        self.controller.setParent(self)
        self.route = Route()
        self._search_origin = Route()
        self._history = [self.route]
        self._history_index = 0
        self._listing: Listing | None = None
        self._browse_error = ""
        self._session_state = "connecting"
        self._session_text = "Abrindo a sessão do Telegram…"
        self._details_id = None
        self._retention_refresh = 0.0
        self._closing = False
        self._close_ready = False
        self._view = "list"
        self._done_downloads = None
        self._tray = None
        self._shortcuts = []
        self._drop_feedback_restore = None
        self.setWindowTitle("VaultGram")
        self.setWindowIcon(icon("brand"))
        self.setMinimumSize(990, 640)
        self.resize(1480, 880)

        self._build()
        self._wire()
        self._history_mouse_pressed = set()
        self._mouse_debug = os.environ.get("VAULTGRAM_MOUSE_DEBUG") == "1"
        QApplication.instance().installEventFilter(self)
        apply_theme(self)
        self.set_view(settings.value("view", "list", type=str))
        self._set_route(self.route, history=False)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self._tray = QSystemTrayIcon(icon("brand"), self)
            self._tray.setToolTip("VaultGram")
            self._tray.activated.connect(self._tray_activated)
            self._tray.setVisible(settings.value("notifications", True, type=bool))
            self.settings_page.notifications.toggled.connect(self._tray.setVisible)
        else:
            self.settings_page.notifications.setEnabled(False)
            self.settings_page.notifications.setToolTip("Bandeja de notificações indisponível.")

    def _build(self):
        self.shell = QWidget()
        self.shell.setObjectName("main")
        self.setCentralWidget(self.shell)
        shell = QHBoxLayout(self.shell)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        shell.addWidget(self._sidebar())

        main = QWidget()
        main.setObjectName("content")
        content = QVBoxLayout(main)
        content.setContentsMargins(0, 0, 0, 0)
        content.setSpacing(0)
        shell.addWidget(main, 1)
        content.addWidget(self._top())

        middle = QHBoxLayout()
        middle.setSpacing(0)
        content.addLayout(middle, 1)
        center = QWidget()
        center.setObjectName("content")
        middle.addWidget(center, 1)
        workspace = QVBoxLayout(center)
        workspace.setContentsMargins(25, 18, 25, 16)
        workspace.setSpacing(11)

        self.crumb = QWidget()
        self.crumb_row = row(spacing=4)
        self.crumb.setLayout(self.crumb_row)
        self.crumb.setMinimumHeight(30)
        workspace.addWidget(self.crumb)

        self.title = label("Meu Drive", "title", wrap=True)
        self.subtitle = label("", "muted", wrap=True)
        heading = QVBoxLayout()
        heading.setSpacing(3)
        heading.addWidget(self.title)
        heading.addWidget(self.subtitle)
        workspace.addLayout(heading)

        self.file_controls = self._file_controls()
        workspace.addWidget(self.file_controls)
        workspace.addWidget(self._purge_panel())

        self.pages = QStackedWidget()
        self.files = self._files()
        self.transfers = TransferPage()
        self.settings_page = SettingsPage(self.settings)
        for page in (self.files, self.transfers, self.settings_page):
            self.pages.addWidget(page)
        workspace.addWidget(self.pages, 1)
        self.details_panel = DetailsPanel()
        self.details_panel.hide()
        middle.addWidget(self.details_panel)
        self.transfer_drawer = TransferDrawer()
        content.addWidget(self.transfer_drawer)
        content.addWidget(self._footer())

    def _sidebar(self):
        sidebar = QWidget()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(218)
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(16, 22, 16, 15)
        layout.setSpacing(7)
        logomark = label()
        logomark.setPixmap(icon("brand").pixmap(32, 32))
        brand = row(logomark, label("VaultGram", "brand"), spacing=9)
        brand.addStretch()
        layout.addLayout(brand)
        layout.addSpacing(16)
        self.new_button = button("Novo", glyph="plus", style="primary")
        self.new_menu = QMenu(self.new_button)
        for title, glyph, action in (
            ("Nova pasta", "folder", self._mkdir),
            ("Enviar arquivos", "upload", self._upload_files),
            ("Enviar diretório", "folder", self._upload_directory),
            ("Importar do Telegram", "download", self._import_telegram),
        ):
            self.new_menu.addAction(icon(glyph), title, action)
        self.new_button.setMenu(self.new_menu)
        layout.addWidget(self.new_button)
        layout.addSpacing(15)
        self.nav = {}
        self.nav_group = QButtonGroup(self)
        for name, (title, glyph) in PAGES.items():
            if name == "settings":
                layout.addStretch()
                separator = QFrame()
                separator.setObjectName("rule")
                layout.addWidget(separator)
                layout.addSpacing(4)
            if name == "drive":
                item = DropTargetButton(title, None, title)
                item.setObjectName("nav")
                item.setIcon(icon(glyph))
                item.setIconSize(QSize(18, 18))
                item.clicked.connect(lambda _=False, name=name: self._set_route(Route(name)))
                item.internal_dropped.connect(self._move_dropped)
                item.drop_hint.connect(self._drop_hint)
            else:
                item = button(
                    title,
                    lambda _=False, name=name: self._set_route(Route(name)),
                    glyph=glyph,
                    style="nav",
                )
            item.setCheckable(True)
            self.nav_group.addButton(item)
            layout.addWidget(item)
            self.nav[name] = item
        layout.addSpacing(8)
        self.connection_label = label("Conectando", "state", wrap=True)
        self.connection_label.setAccessibleName("Estado da conexão com Telegram")
        layout.addWidget(self.connection_label)
        self.storage_sidebar = label("VaultGram Test", "environment")
        layout.addWidget(self.storage_sidebar, alignment=Qt.AlignmentFlag.AlignLeft)
        return sidebar

    def _tool(self, glyph, name, slot, *, checkable=False):
        result = QToolButton()
        result.setIcon(icon(glyph))
        result.setIconSize(QSize(18, 18))
        result.setAccessibleName(name)
        result.setToolTip(name)
        result.setCheckable(checkable)
        result.setMinimumWidth(37)
        result.clicked.connect(slot)
        return result

    def _top(self):
        top = QWidget()
        top.setObjectName("top")
        layout = row()
        layout.setContentsMargins(24, 11, 24, 11)
        self.back = self._tool("back", "Voltar (Alt+←)", lambda: self.navigate_history(-1))
        self.forward = self._tool("next", "Avançar (Alt+→)", lambda: self.navigate_history(1))
        self.refresh_button = self._tool("refresh", "Atualizar (F5)", self._refresh)
        for widget in (self.back, self.forward, self.refresh_button):
            layout.addWidget(widget)
        layout.addSpacing(11)
        self.search = QLineEdit()
        self.search.setAccessibleName("Busca global")
        self.search.setPlaceholderText("Buscar no VaultGram")
        self.search.setClearButtonEnabled(True)
        self.search.setEnabled(False)
        self.search_icon = self.search.addAction(
            icon("search"), QLineEdit.ActionPosition.LeadingPosition
        )
        self.search.setMaximumWidth(475)
        self.search.setMinimumWidth(210)
        layout.addWidget(self.search, 3)
        layout.addStretch(1)
        self.queue_indicator = button(
            "Transferências", lambda: self._set_route(Route("transfers")), glyph="transfers"
        )
        self.queue_indicator.setAccessibleName("Abrir central de transferências")
        layout.addWidget(self.queue_indicator)
        top.setLayout(layout)
        return top

    def _file_controls(self):
        bar = AdaptiveToolbar()
        actions = row()
        self.download_button = button("Baixar", self._download, glyph="download")
        self.move_button = button("Mover", self._move, glyph="move")
        self.favorite_button = button("Favoritar", self._favorite, glyph="star")
        self.trash_button = button("Enviar à lixeira", self._trash_restore, glyph="trash")
        self.selected_label = label("", "muted")
        for widget in (
            self.download_button,
            self.move_button,
            self.favorite_button,
            self.trash_button,
        ):
            actions.addWidget(widget)
        actions.addStretch()
        self.file_actions = bar.add_group(actions)
        layout = row(self.selected_label)
        self.sort = QComboBox()
        self.sort.setAccessibleName("Ordenação dos arquivos")
        self.sort.addItems(
            (
                "Nome (A–Z)",
                "Nome (Z–A)",
                "Mais recentes",
                "Mais antigos",
                "Maior tamanho",
                "Menor tamanho",
                "Tipo (A–Z)",
                "Tipo (Z–A)",
                "Estado (A–Z)",
                "Estado (Z–A)",
            )
        )
        layout.addWidget(self.sort)
        self.list_button = self._tool(
            "list", "Visualização em lista", lambda: self.set_view("list"), checkable=True
        )
        self.grid_button = self._tool(
            "grid", "Visualização em grade", lambda: self.set_view("grid"), checkable=True
        )
        self.details_button = self._tool(
            "info", "Mostrar ou ocultar detalhes", self._toggle_details, checkable=True
        )
        self.details_button.setChecked(self.settings.value("details", False, type=bool))
        for widget in (self.list_button, self.grid_button, self.details_button):
            layout.addWidget(widget)
        options = bar.add_group(layout)
        bar.layout().setAlignment(options, Qt.AlignmentFlag.AlignRight)
        return bar

    def _purge_panel(self):
        panel = QWidget()
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(0, 0, 0, 0)
        panel_layout.setSpacing(6)
        self.purge_actions = QWidget()
        actions = row()
        actions.setContentsMargins(0, 0, 0, 0)
        self.purge_button = button("Excluir definitivamente…", self._plan_selected_purge)
        self.empty_trash_button = button(
            "Esvaziar lixeira…", lambda: self.controller.plan_purge(None)
        )
        self.purge_button.setProperty("destructive", True)
        self.empty_trash_button.setProperty("destructive", True)
        actions.addWidget(self.purge_button)
        actions.addWidget(self.empty_trash_button)
        actions.addStretch()
        self.purge_actions.setLayout(actions)
        panel_layout.addWidget(self.purge_actions)

        layout = row()
        self.purge_note = label("", "muted", wrap=True)
        self.purge_note.setTextFormat(Qt.TextFormat.PlainText)
        self.purge_resume = button("Retomar exclusão", self.controller.resume_purge)
        layout.addWidget(self.purge_note, 1)
        layout.addWidget(self.purge_resume)
        panel_layout.addLayout(layout)
        self.purge_panel = panel
        return panel

    def _update_purge_panel(self):
        controller = self.controller
        operation = controller.purge_operation
        orphan_cleanup = operation is not None and operation.orphans
        trash = self.route.page == "trash"
        pending = controller.purge_pending
        text = ""
        if pending:
            if operation is not None and operation.state not in {"done", "rejected"}:
                stage = {
                    "reserved": "Exclusão pendente",
                    "tombstone": "Aguardando confirmação no catálogo remoto",
                    "deleting": "Exclusão pendente",
                }[operation.state]
                if operation.state == "deleting":
                    if controller.purge_running:
                        stage = "Exclusão em andamento"
                    elif operation.error_code in {
                        "forbidden",
                        "integrity",
                        "remote_identity",
                        "catalog_conflict",
                        "orphan_scope",
                        "orphan_protected",
                        "purge_stale",
                    }:
                        stage = "Exclusão impedida"
                    elif (
                        operation.uncertain_volumes or operation.error_code == "delete_unconfirmed"
                    ):
                        stage = "Exclusão com confirmação incerta"
                if orphan_cleanup:
                    stage = stage.replace("Exclusão", "Limpeza simulada", 1)
                parts = [
                    stage + ".",
                    f"{operation.confirmed_volumes} de {operation.total_volumes} volumes confirmados.",
                ]
                if operation.uncertain_volumes:
                    parts.append(f"Confirmações incertas: {operation.uncertain_volumes}.")
                if operation.error_message:
                    parts.append(operation.error_message)
                text = " ".join(parts)
            else:
                text = "Reservando a exclusão…"
            if not controller.purge_blocks_catalog:
                text += (
                    " Alterações e transferências de outros itens estão disponíveis."
                    " Conclua este lote para recuperar o catálogo ou iniciar outra exclusão."
                )
            elif not controller.purge_running:
                text += " Alterações e transferências aguardam a confirmação no catálogo remoto."
            if not controller.purge_available:
                text += " A exclusão está desabilitada nesta sessão."
        elif orphan_cleanup and self.route.page == "settings":
            if operation.state == "done":
                text = f"Limpeza simulada concluída. {operation.confirmed_volumes} volumes confirmados."
            elif operation.state == "rejected":
                text = operation.error_message or "Limpeza simulada impedida."
        elif trash and controller.ready:
            if not controller.purge_available:
                text = "A exclusão definitiva está desabilitada nesta sessão. A exclusão automática também está desabilitada. Os itens ainda podem ser restaurados."
            elif operation and not orphan_cleanup and operation.state == "done":
                text = "Exclusão concluída."
            elif operation and not orphan_cleanup and operation.state == "rejected":
                text = operation.error_message or "O lote foi rejeitado. Revise a seleção."
        self.purge_note.setText(text)
        self.purge_note.setVisible(bool(text))
        self.purge_actions.setVisible(trash)
        self.purge_panel.setVisible(trash or bool(text))
        self.purge_resume.setVisible(pending and not controller.purge_running)
        self.purge_resume.setText("Retomar limpeza" if orphan_cleanup else "Retomar exclusão")
        self.purge_resume.setEnabled(
            controller.ready
            and controller.purge_available
            and not controller.purge_running
            and operation is not None
            and pending
            and (not orphan_cleanup or controller.orphan_cleanup_available)
        )

    def _purge_changed(self):
        self._update_retention()
        self._command_changed(self.controller.command_busy)

    def _plan_selected_purge(self):
        nodes = self._selected()
        if self.route.page == "trash" and nodes and self.purge_button.isEnabled():
            self.controller.plan_purge(tuple(node.id for node in nodes))

    def _show_purge_plan(self, plan):
        if self.route.page != "trash" or not self.controller.mutations_allowed:
            return
        if plan.blockers:
            reasons = dict.fromkeys(
                PURGE_BLOCKERS.get(
                    blocker.code, "O catálogo não pôde confirmar a segurança da exclusão."
                )
                for blocker in plan.blockers
            )
            summary = "\n".join(reasons)
            dialog = QMessageBox(
                QMessageBox.Icon.Warning,
                "Exclusão bloqueada",
                summary,
                QMessageBox.StandardButton.Ok,
                self,
            )
        elif not plan.node_ids:
            self._feedback("A lixeira não tem itens para excluir.")
            return
        else:
            scope = "Esvaziar lixeira" if plan.selection is None else "Excluir definitivamente"
            summary = (
                f"{plan.file_count} {'arquivo' if plan.file_count == 1 else 'arquivos'} e "
                f"{plan.folder_count} {'pasta' if plan.folder_count == 1 else 'pastas'}. "
                f"Tamanho lógico: {human_bytes(plan.logical_size)}.\n\n"
                "Esta operação é irreversível. Depois da exclusão, os itens não poderão ser restaurados."
            )
            if plan.shared_volumes:
                summary += "\n\nOs volumes utilizados por outros itens serão preservados."
            dialog = QMessageBox(
                QMessageBox.Icon.Warning,
                scope,
                summary,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                self,
            )
            dialog.setDefaultButton(QMessageBox.StandardButton.No)
            dialog.setEscapeButton(QMessageBox.StandardButton.No)
            dialog.button(QMessageBox.StandardButton.Yes).setText(scope)
            dialog.button(QMessageBox.StandardButton.Yes).setProperty("destructive", True)
            dialog.button(QMessageBox.StandardButton.No).setText("Voltar")
        dialog.setTextFormat(Qt.TextFormat.PlainText)

        def confirmed(result):
            if result == QMessageBox.StandardButton.Yes and not plan.blockers:
                self.controller.start_purge(plan)

        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.finished.connect(confirmed)
        dialog.open()

    def _show_orphan_plan(self, plan):
        controller = self.controller
        if self.route.page != "settings" or not controller.mutations_allowed:
            return
        count = len(plan.discardable.volumes)
        scope = "1 volume descartável" if count == 1 else f"{count} volumes descartáveis"
        summary = [
            f"{scope} · {human_bytes(plan.discardable.logical_size)} liberáveis.",
            f"{human_bytes(plan.recoverable.logical_size)} em volumes recuperáveis preservados.",
        ]
        if plan.uncertain.volumes:
            summary.append(f"{len(plan.uncertain.volumes)} registros incertos serão preservados.")
        summary.extend(
            dict.fromkeys(
                PURGE_BLOCKERS.get(issue.code, "Há registros sem evidência suficiente.")
                for issue in plan.issues
            )
        )
        available = controller.orphan_cleanup_available
        if not available:
            summary.append("A limpeza funciona apenas em simulação com transporte habilitado.")
        elif controller.purge_pending:
            summary.append("Conclua a operação pendente antes de iniciar outro lote.")
        can_start = available and count > 0 and not plan.issues and not controller.purge_pending
        if can_start:
            summary.append("Confirme a remoção desses volumes no armazenamento simulado.")
        buttons = QMessageBox.StandardButton
        dialog = QMessageBox(
            QMessageBox.Icon.Warning if can_start else QMessageBox.Icon.Information,
            "Manutenção do armazenamento",
            "\n\n".join(summary),
            (buttons.Yes | buttons.No) if can_start else buttons.Ok,
            self,
        )
        if can_start:
            dialog.setDefaultButton(buttons.No)
            dialog.setEscapeButton(buttons.No)
            dialog.button(buttons.Yes).setText("Executar limpeza simulada")
            dialog.button(buttons.Yes).setProperty("destructive", True)
            dialog.button(buttons.No).setText("Voltar")

            def confirmed(result):
                if result == buttons.Yes:
                    controller.start_orphan_cleanup(plan)

            dialog.finished.connect(confirmed)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.open()

    def _files(self):
        self.file_model = FileModel(self)
        self.file_sort = FileSortProxy(self.file_model, self)
        self.table = FileTable()
        self.table.setAccessibleName("Arquivos e pastas em lista")
        self.grid = FileGrid()
        self.grid.setAccessibleName("Arquivos e pastas em grade")
        self.file_stack = QStackedWidget()
        self.empty = EmptyState()
        self.empty.actions.clicked.connect(self._empty_action)
        self.file_stack.addWidget(self.empty)
        for widget in (self.table, self.grid):
            widget.setModel(self.file_sort)
            widget.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
            widget.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
            widget.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            widget.customContextMenuRequested.connect(
                lambda pos, view=widget: self._context(view, pos)
            )
            widget.doubleClicked.connect(self._open)
            widget.dropped.connect(self._dropped)
            widget.internal_dropped.connect(self._move_dropped)
            widget.drop_hint.connect(self._drop_hint)
            self.file_stack.addWidget(widget)
        self.empty.dropped.connect(self._dropped)
        self.grid.setSelectionModel(self.table.selectionModel())
        self.table.selectionModel().selectionChanged.connect(self._selection_changed)
        self.table.setShowGrid(False)
        self.table.setIconSize(QSize(20, 20))
        self.table.setAlternatingRowColors(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(43)
        self.table.setSortingEnabled(True)
        header = self.table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col, width in {1: 99, 2: 103, 3: 163, 4: 105, EXPIRATION_COLUMN: 151}.items():
            self.table.setColumnWidth(col, width)
        self._sort_column = (
            (0, False),
            (0, True),
            (3, True),
            (3, False),
            (2, True),
            (2, False),
            (1, False),
            (1, True),
            (4, False),
            (4, True),
        )
        self.sort.currentIndexChanged.connect(self._change_sort)
        header.sortIndicatorChanged.connect(self._sorting_changed)
        try:
            value = self.settings.value("sort", 0, type=int)
        except (TypeError, ValueError):
            value = 0
        value = max(0, min(value, self.sort.count() - 1))
        self.sort.setCurrentIndex(value)
        self._change_sort(value)
        return self.file_stack

    def _footer(self):
        panel = QWidget()
        panel.setObjectName("footer")
        layout = row()
        layout.setContentsMargins(24, 6, 24, 6)
        self.feedback = label("Abrindo o catálogo…", "feedback")
        self._feedback_opacity = QGraphicsOpacityEffect(self.feedback)
        self._feedback_opacity.setOpacity(1.0)
        self.feedback.setGraphicsEffect(self._feedback_opacity)
        self._feedback_animation = QPropertyAnimation(self._feedback_opacity, b"opacity", self)
        self._feedback_animation.setDuration(110)
        self._feedback_animation.setStartValue(0.85)
        self._feedback_animation.setEndValue(1.0)
        self.feedback.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.feedback.setMaximumHeight(34)
        self.feedback.setWordWrap(True)
        self.sync_state = label("", "muted")
        layout.addWidget(self.feedback, 1)
        layout.addWidget(self.sync_state)
        panel.setLayout(layout)
        return panel

    def _wire(self):
        controller = self.controller
        controller.session_changed.connect(self._session)
        controller.browse_changed.connect(self._show_listing)
        controller.browse_failed.connect(self._listing_failed)
        controller.catalog_changed.connect(self._load)
        controller.details_changed.connect(self._show_details)
        controller.command_changed.connect(self._command_changed)
        controller.purge_changed.connect(self._purge_changed)
        controller.purge_planned.connect(self._show_purge_plan)
        controller.progress_changed.connect(self._progress)
        controller.error.connect(self._error)
        controller.activity.connect(self._feedback)
        controller.closed.connect(self._finish_close)
        self.transfers.command.connect(self._transfer_command)
        self.transfer_drawer.command.connect(self._transfer_command)
        self.transfer_drawer.view_all.connect(lambda: self._set_route(Route("transfers")))
        self.details_panel.dismiss.connect(lambda: self.details_button.click())
        self.settings_page.view_changed.connect(self.set_view)
        self.settings_page.queue_mode_changed.connect(self.controller.set_queue_mode)
        self.settings_page.reconnect.connect(self._reconnect)
        self.settings_page.recovery.connect(self._recover)
        panel = self.settings_page.storage_panel
        panel.create.connect(self._create_storage)
        panel.discover.connect(self._discover_storage)
        panel.recover.connect(self._recover_storage)
        panel.resume.connect(self._resume_storage)
        panel.switch.connect(self._switch_storage)
        panel.maintenance.connect(controller.plan_orphans)
        controller.orphans_planned.connect(self._show_orphan_plan)
        controller.storage_prompt.connect(self._prompt_storage)
        controller.storage_changed.connect(self._storage_changed)
        controller.profile_opened.connect(self._profile_opened)
        self._storage_changed()

        self.search_timer = QTimer(self)
        self.search_timer.setSingleShot(True)
        self.search_timer.setInterval(240)
        self.search_timer.timeout.connect(self._search)
        self.search.textChanged.connect(lambda: self.search_timer.start())
        self.search.returnPressed.connect(self._search)
        for key, action in (
            ("Ctrl+F", self.search.setFocus),
            ("Ctrl+L", self.search.setFocus),
            ("Alt+Left", lambda: self.navigate_history(-1)),
            ("Alt+Right", lambda: self.navigate_history(1)),
            ("F5", self._refresh),
            ("Ctrl+Shift+N", self._mkdir),
            ("Ctrl+U", self._upload_files),
        ):
            self._shortcut(key, self, action, Qt.ShortcutContext.WindowShortcut)
        for view in (self.table, self.grid):
            for key, action in (
                ("F2", self._rename),
                ("Delete", self._trash_restore),
                ("Return", self._enter),
                ("Ctrl+D", self._favorite),
                ("Alt+Return", self._open_details),
                ("Backspace", self._go_parent),
            ):
                self._shortcut(key, view, action, Qt.ShortcutContext.WidgetWithChildrenShortcut)

    def _shortcut(self, key, widget, callback, context):
        shortcut = QShortcut(QKeySequence(key), widget)
        shortcut.setContext(context)
        shortcut.activated.connect(callback)
        self._shortcuts.append(shortcut)

    def _set_route(self, route: Route, *, history=True):
        if history and route != self.route:
            if route.page == "search" and self.route.page == "search":
                self._history[self._history_index] = route
            else:
                del self._history[self._history_index + 1 :]
                self._history.append(route)
                self._history_index = len(self._history) - 1
        previous = self.route
        self.route = route
        self.search_timer.stop()
        with QSignalBlocker(self.search):
            self.search.setText(route.query if route.page == "search" else "")
        nav_key = route.page if route.page in self.nav else "drive"
        self.nav[nav_key].setChecked(True)
        self.back.setEnabled(self._history_index > 0)
        self.forward.setEnabled(self._history_index < len(self._history) - 1)
        self._browse_error = ""
        if previous != route:
            self._listing = None
            self.file_model.replace(())
        if route.page == "settings":
            self.pages.setCurrentWidget(self.settings_page)
        elif route.page == "transfers":
            self.pages.setCurrentWidget(self.transfers)
        else:
            self.pages.setCurrentWidget(self.files)
        self._layout_for_route()
        self._update_heading()
        self._load()

    def _layout_for_route(self):
        browsing = self.route.page not in {"transfers", "settings"}
        self.crumb.setVisible(browsing)
        self.file_controls.setVisible(browsing)
        trash = self.route.page == "trash"
        self.table.setColumnHidden(EXPIRATION_COLUMN, not trash)
        self.table.setColumnHidden(4, trash)
        self.table.setColumnHidden(3, trash and self.details_button.isChecked())
        self.grid.setGridSize(QSize(168, 122) if trash else QSize(148, 98))
        self._update_retention()
        self.details_panel.setVisible(browsing and self.details_button.isChecked())
        self._selection_changed()

    def _belongs_to_window(self, receiver) -> bool:
        if receiver is self.windowHandle():
            return True
        return isinstance(receiver, QWidget) and receiver.window() is self

    def eventFilter(self, receiver, event):
        kind = event.type()
        if self._mouse_debug and kind in (
            QEvent.Type.MouseButtonPress,
            QEvent.Type.MouseButtonRelease,
            QEvent.Type.MouseButtonDblClick,
            QEvent.Type.KeyPress,
        ):
            extra_btn = hasattr(event, "button") and event.button() not in (
                Qt.MouseButton.NoButton,
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.RightButton,
                Qt.MouseButton.MiddleButton,
            )
            extra_key = hasattr(event, "key") and event.key() in (
                Qt.Key.Key_Back,
                Qt.Key.Key_Forward,
            )
            if extra_btn or extra_key:
                detail = event.button() if extra_btn else event.key()
                print(
                    f"[mouse-debug] type={kind.name} receiver={type(receiver).__name__} "
                    f"detail={detail}",
                    file=sys.stderr,
                    flush=True,
                )

        app = QApplication.instance()
        modal_free = (
            not self._closing
            and app.activePopupWidget() is None
            and app.activeModalWidget() is None
            and self._belongs_to_window(receiver)
        )
        if (
            modal_free
            and kind == QEvent.Type.KeyPress
            and event.key() in (Qt.Key.Key_Back, Qt.Key.Key_Forward)
        ):
            event.accept()
            self.navigate_history(-1 if event.key() == Qt.Key.Key_Back else 1)
            return True
        if kind in (
            QEvent.Type.MouseButtonPress,
            QEvent.Type.MouseButtonRelease,
            QEvent.Type.MouseButtonDblClick,
        ) and event.button() in (Qt.MouseButton.BackButton, Qt.MouseButton.ForwardButton):
            button = event.button()
            pressed_here = button in self._history_mouse_pressed
            if modal_free:
                event.accept()
                if kind == QEvent.Type.MouseButtonRelease:
                    self._history_mouse_pressed.discard(button)
                    if pressed_here:
                        self.navigate_history(-1 if button == Qt.MouseButton.BackButton else 1)
                else:
                    self._history_mouse_pressed.add(button)
                return True
            self._history_mouse_pressed.discard(button)
        return super().eventFilter(receiver, event)

    def navigate_history(self, offset: int):
        index = self._history_index + offset
        if 0 <= index < len(self._history):
            self._history_index = index
            self._set_route(self._history[index], history=False)

    def open_folder(self, folder_id: str | None):
        self._set_route(Route("drive", folder_id))

    def _go_parent(self):
        if self.route.page == "drive" and self.route.folder and self._listing:
            self.open_folder(self._listing.trail[-1].parent_id)

    def _search(self):
        self.search_timer.stop()
        if not self.controller.ready:
            return
        query = self.search.text().strip()
        if query:
            if self.route.page != "search":
                self._search_origin = self.route
            self._set_route(Route("search", query=query))
        elif self.route.page == "search":
            self._set_route(self._search_origin)

    def _update_heading(self):
        route = self.route
        if route.page == "search":
            self.title.setText("Resultados da busca")
        elif route.page == "drive" and self._listing and self._listing.trail:
            raw = self._listing.trail[-1].name
            self.title.setText(raw)
            self.title.setToolTip(raw)
        else:
            self.title.setText(PAGES[route.page][0])
            self.title.setToolTip("")
        if route.page == "settings":
            description = "Aparência, transferências e sessão"
        elif route.page == "transfers":
            description = "Acompanhe e controle os envios e downloads"
        elif self._listing:
            count = len(self._listing.nodes)
            description = "1 item" if count == 1 else f"{count} itens"
            if route.page == "search":
                description += f" · {route.query}"
        else:
            description = self._session_text if not self.controller.ready else ""
        self.subtitle.setText(description)
        self.subtitle.setVisible(bool(description))
        while self.crumb_row.count():
            item = self.crumb_row.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        internal_drop = self._can_internal_drop()
        root_crumb = DropTargetButton("Meu Drive", None, "Meu Drive")
        root_crumb.setObjectName("crumb")
        root_crumb.clicked.connect(lambda: self.open_folder(None))
        root_crumb.internal_dropped.connect(self._move_dropped)
        root_crumb.drop_hint.connect(self._drop_hint)
        root_crumb.setAcceptDrops(internal_drop)
        self.crumb_row.addWidget(root_crumb)
        if self._listing and self._listing.trail:
            ancestors = self._listing.trail
            if len(ancestors) > 3:
                more = button("…", style="crumb")
                more.setAccessibleName("Níveis anteriores")
                menu = QMenu(more)
                for node in ancestors[:-3]:
                    action = menu.addAction(node.name.replace("&", "&&"))
                    action.triggered.connect(lambda _=False, nid=node.id: self.open_folder(nid))
                more.setMenu(menu)
                self.crumb_row.addWidget(more)
                ancestors = ancestors[-3:]
            for node in ancestors:
                symbol = label()
                symbol.setPixmap(icon("chevron").pixmap(13, 13))
                self.crumb_row.addWidget(symbol)
                crumb = BreadcrumbButton(
                    node.name.replace("&", "&&"), target_folder_id=node.id, target_name=node.name
                )
                crumb.setObjectName("crumb")
                crumb.clicked.connect(lambda _=False, nid=node.id: self.open_folder(nid))
                crumb.internal_dropped.connect(self._move_dropped)
                crumb.drop_hint.connect(self._drop_hint)
                crumb.setAcceptDrops(internal_drop)
                crumb.setToolTip(node.name)
                self.crumb_row.addWidget(crumb)
        elif route.page not in {"drive", "transfers", "settings"}:
            separator = label()
            separator.setPixmap(icon("chevron").pixmap(13, 13))
            self.crumb_row.addWidget(separator)
            self.crumb_row.addWidget(label(self.title.text(), "muted"))
        self.crumb_row.addStretch()

    def _load(self):
        if self.route.page in {"settings", "transfers"} or self._closing:
            return
        if not self._listing:
            self._show_content()
        self.controller.browse(self.route)

    def _update_retention(self):
        listing = self._listing
        data = {}
        if self.route.page == "trash" and listing and listing.route == self.route:
            operation = self.controller.purge_operation
            reserved = (
                set(operation.node_ids)
                if operation and operation.state not in {"done", "rejected"}
                else set()
            )
            data = {
                entry.node_id: retention_display(
                    entry,
                    blocked=entry.node_id in listing.blocked_expiration,
                    pending=entry.node_id in reserved,
                    enabled=self.controller.purge_available,
                )
                for entry in listing.retention
            }
        self.file_model.set_retention(data)
        self.details_panel.show_expiration(data.get(self._details_id))

    def _show_listing(self, listing: Listing):
        if listing.route != self.route:
            return
        selected = {node.id for node in self._selected()}
        old = self.file_model.nodes
        self._listing = listing
        self._browse_error = ""
        self.file_model.replace(listing.nodes)
        self._retention_refresh = monotonic() + 60
        self._update_retention()
        if selected and self.file_model.nodes != old:
            selection = self.table.selectionModel()
            for source_row, node in enumerate(listing.nodes):
                if node.id in selected:
                    new = self.file_sort.mapFromSource(self.file_model.index(source_row, 0))
                    selection.select(
                        new,
                        QItemSelectionModel.SelectionFlag.Select
                        | QItemSelectionModel.SelectionFlag.Rows,
                    )
        self._update_heading()
        self._show_content()
        self._selection_changed()

    def _listing_failed(self, code, message):
        self._browse_error = message
        self._show_content()
        self._feedback(message, True)

    def _show_content(self):
        if self._browse_error:
            self.empty.show_message(
                "alert", "Falha ao abrir o catálogo", self._browse_error, "Tentar novamente"
            )
        elif not self.controller.ready:
            if self._session_state == "connecting":
                self.empty.show_message("status", "Conectando ao Telegram", self._session_text)
            else:
                self.empty.show_message(
                    "alert", "Sessão indisponível", self._session_text, "Abrir configurações"
                )
        elif not self._listing:
            self.empty.show_message("folder", "Carregando catálogo…", "Consultando o banco local.")
        elif self._session_state == "recovery_required":
            self.empty.show_message(
                "download",
                "Catálogo disponível no Telegram",
                self._session_text,
                "Abrir configurações",
            )
        elif not self._listing.nodes:
            glyph, title, note = EMPTY[self.route.page]
            self.empty.show_message(
                glyph, title, note, "Criar pasta" if self.route.page == "drive" else ""
            )
        else:
            self.file_stack.setCurrentWidget(self.grid if self._view == "grid" else self.table)
            return
        self.file_stack.setCurrentWidget(self.empty)

    def _empty_action(self):
        if self._browse_error:
            self._refresh()
        elif not self.controller.mutations_allowed:
            self._set_route(Route("settings"))
        elif self.route.page == "drive":
            self._mkdir()

    def _change_sort(self, index):
        col, descending = self._sort_column[index]
        order = Qt.SortOrder.DescendingOrder if descending else Qt.SortOrder.AscendingOrder
        self.table.sortByColumn(col, order)
        self.settings.setValue("sort", index)

    def _sorting_changed(self, col, order):
        key = col, order == Qt.SortOrder.DescendingOrder
        if key in self._sort_column:
            index = self._sort_column.index(key)
            with QSignalBlocker(self.sort):
                self.sort.setCurrentIndex(index)
            self.settings.setValue("sort", index)

    def set_view(self, mode: str):
        self._view = "grid" if mode == "grid" else "list"
        self.settings.setValue("view", self._view)
        self.list_button.setChecked(self._view == "list")
        self.grid_button.setChecked(self._view == "grid")
        with QSignalBlocker(self.settings_page.view):
            self.settings_page.view.setCurrentIndex(self.settings_page.view.findData(self._view))
        if self.route.page in EMPTY:
            self._show_content()

    def _selected_indexes(self):
        return tuple(
            index for index in self.table.selectionModel().selectedIndexes() if index.column() == 0
        )

    def _selected(self):
        return tuple(
            self.file_model.node(self.file_sort.mapToSource(index))
            for index in self._selected_indexes()
        )

    def _selection_changed(self, *_):
        nodes = self._selected()
        usable = self.controller.mutations_allowed and not self.controller.command_busy
        self.settings_page.storage_panel.maintenance_button.setEnabled(usable)
        files = bool(nodes)  # arquivos e pastas podem ser baixados
        trash = self.route.page == "trash"
        visible = bool(nodes)
        for widget in (self.download_button, self.move_button, self.favorite_button):
            widget.setVisible(visible and not trash)
        self.trash_button.setVisible(visible)
        self.file_actions.setVisible(visible)
        self.purge_button.setVisible(trash and visible)
        self.empty_trash_button.setVisible(trash)
        purge_allowed = (
            usable and self.controller.purge_available and not self.controller.purge_pending
        )
        self.purge_button.setEnabled(purge_allowed and trash and visible)
        self.empty_trash_button.setEnabled(
            purge_allowed and trash and bool(self._listing and self._listing.nodes)
        )
        self._update_purge_panel()
        self.download_button.setEnabled(usable and files and not trash)
        self.move_button.setEnabled(usable and visible and not trash)
        self.favorite_button.setEnabled(usable and visible and not trash)
        self.favorite_button.setText(
            "Remover favorito" if visible and all(node.favorite for node in nodes) else "Favoritar"
        )
        self.trash_button.setEnabled(usable and visible)
        self.trash_button.setText("Restaurar" if trash else "Enviar à lixeira")
        self.selected_label.setText(f"{len(nodes)} selecionados" if len(nodes) > 1 else "")
        self.selected_label.setVisible(len(nodes) > 1)
        drop = self._can_create()
        internal_drop = self._can_internal_drop()
        self.new_button.setEnabled(drop)
        for view in (self.table, self.grid):
            view.setDragEnabled(internal_drop)
            view.set_external_drops_enabled(drop)
            view.setAcceptDrops(drop or internal_drop)
            view.viewport().setAcceptDrops(drop or internal_drop)
        self.empty.set_external_drops_enabled(drop)
        self.empty.setAcceptDrops(drop)
        self.nav["drive"].setAcceptDrops(internal_drop)
        for crumb in self.crumb.findChildren(DropTargetButton):
            crumb.setAcceptDrops(internal_drop)
        self._details_id = nodes[0].id if len(nodes) == 1 else None
        if self.details_panel.isVisible():
            if self._details_id:
                self.controller.details(self._details_id)
            else:
                self.details_panel.clear(
                    f"{len(nodes)} itens selecionados" if nodes else "Selecione um arquivo ou pasta"
                )

    def _toggle_details(self, visible: bool):
        self.settings.setValue("details", visible)
        self.details_panel.setVisible(visible and self.route.page in EMPTY)
        self.table.setColumnHidden(3, visible and self.route.page == "trash")
        self._selection_changed()

    def _open_details(self):
        if not self.details_button.isChecked():
            self.details_button.click()

    def _show_details(self, node_id, data):
        if node_id == self._details_id:
            self.details_panel.show_node(*data)
            self.details_panel.show_expiration(self.file_model.retention.get(node_id))

    def _context(self, view, pos):
        idx = view.indexAt(pos)
        selection = view.selectionModel()
        if idx.isValid() and not selection.isSelected(idx):
            selection.setCurrentIndex(
                idx,
                QItemSelectionModel.SelectionFlag.ClearAndSelect
                | QItemSelectionModel.SelectionFlag.Rows,
            )
        menu = QMenu(self)
        nodes = self._selected() if idx.isValid() else ()
        if nodes:
            if self.route.page == "trash":
                menu.addAction("Restaurar", self._trash_restore).setEnabled(
                    self.trash_button.isEnabled()
                )
                menu.addAction("Excluir definitivamente…", self._plan_selected_purge).setEnabled(
                    self.purge_button.isEnabled()
                )
            else:
                if len(nodes) == 1 and nodes[0].kind == "folder":
                    menu.addAction("Abrir pasta", self._enter)
                for text, operation, enabled in (
                    ("Baixar…", self._download, self.download_button.isEnabled()),
                    ("Renomear…", self._rename, len(nodes) == 1 and self.move_button.isEnabled()),
                    ("Mover…", self._move, self.move_button.isEnabled()),
                    (self.favorite_button.text(), self._favorite, self.favorite_button.isEnabled()),
                    ("Enviar à lixeira", self._trash_restore, self.trash_button.isEnabled()),
                ):
                    menu.addAction(text, operation).setEnabled(enabled)
            menu.addSeparator()
            menu.addAction("Detalhes", self._open_details)
        elif self._can_create():
            menu.addAction("Nova pasta", self._mkdir)
            menu.addAction("Enviar arquivos…", self._upload_files)
            menu.addAction("Enviar diretório…", self._upload_directory)
        if menu.actions():
            menu.exec(view.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def _can_create(self):
        return (
            self.controller.mutations_allowed
            and not self.controller.command_busy
            and self.route.page == "drive"
            and bool(self._listing)
        )

    def _can_internal_drop(self):
        return (
            self.controller.mutations_allowed
            and not self.controller.command_busy
            and self.route.page != "trash"
            and bool(self._listing)
        )

    def _drop_hint(self, text: str):
        if text:
            if self._drop_feedback_restore is None:
                self._drop_feedback_restore = (
                    self.feedback.text(),
                    bool(self.feedback.property("problem")),
                )
            self._feedback(text)
        elif self._drop_feedback_restore is not None:
            previous, problem = self._drop_feedback_restore
            self._drop_feedback_restore = None
            if not self.controller.command_busy:
                self._feedback(previous, problem)

    def _move_dropped(self, items, dest_folder_id):
        self._drop_feedback_restore = None
        if not self._can_internal_drop():
            return
        movable = [
            item
            for item in items
            if item.get("parent_id") != dest_folder_id and item["id"] != dest_folder_id
        ]
        if movable:
            self.controller.change([Change(item["id"], "move", dest_folder_id) for item in movable])

    def _mkdir(self):
        if self._can_create():
            name, ok = QInputDialog.getText(self, "Nova pasta", "Nome da pasta")
            if ok:
                self.controller.mkdir(name, self.route.folder)

    def _upload_files(self):
        if self._can_create():
            paths, _ = QFileDialog.getOpenFileNames(self, "Enviar arquivos", str(Path.home()))
            if paths:
                self._dropped(tuple(map(Path, paths)))

    def _upload_directory(self):
        if self._can_create():
            path = QFileDialog.getExistingDirectory(self, "Enviar diretório", str(Path.home()))
            if path:
                self._dropped((Path(path),))

    def _import_telegram(self):
        if not self._can_create():
            return
        folder = self.route.folder

        def choose(folders):
            dialog = TelegramImportDialog(self.controller, folders, folder, self)
            dialog.accepted.connect(lambda: self._set_route(Route("transfers")))
            dialog.open()

        self.controller.destinations(choose)

    def _dropped(self, paths):
        if self._can_create():
            self.controller.upload(paths, self.route.folder)

    def _open(self, index):
        if self.route.page == "trash":
            self._open_details()
            return
        node = self.file_model.node(self.file_sort.mapToSource(index))
        if node and node.kind == "folder":
            self.open_folder(node.id)
        elif node:
            self._download_nodes((node,))

    def _enter(self):
        indexes = self._selected_indexes()
        if len(indexes) == 1:
            self._open(indexes[0])

    def _rename(self):
        nodes = self._selected()
        if len(nodes) != 1 or not self.move_button.isEnabled():
            return
        node = nodes[0]
        name, ok = QInputDialog.getText(self, "Renomear", "Novo nome", text=node.name)
        if ok and name != node.name:
            self.controller.change([Change(node.id, "rename", name)])

    def _move(self):
        nodes = self._selected()
        if not nodes or not self.move_button.isEnabled():
            return

        def choose(options):
            dialog = QDialog(self)
            dialog.setWindowTitle("Mover para")
            dialog.resize(420, 400)
            tree = QTreeWidget(dialog)
            tree.setHeaderLabels(["Pasta de destino"])
            ancestors = {}
            for node_id, name, depth in options:
                item = QTreeWidgetItem([name])
                item.setData(0, Qt.ItemDataRole.UserRole, node_id)
                if depth == 0:
                    tree.addTopLevelItem(item)
                else:
                    ancestors[depth - 1].addChild(item)
                ancestors[depth] = item
            tree.expandToDepth(1)
            tree.setCurrentItem(tree.topLevelItem(0))
            buttons = QDialogButtonBox(
                QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
            )
            buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Mover")
            buttons.accepted.connect(dialog.accept)
            buttons.rejected.connect(dialog.reject)
            layout = QVBoxLayout(dialog)
            layout.addWidget(tree)
            layout.addWidget(buttons)
            if dialog.exec() and tree.currentItem():
                dest = tree.currentItem().data(0, Qt.ItemDataRole.UserRole)
                self.controller.change([Change(node.id, "move", dest) for node in nodes])

        self.controller.destinations(choose)

    def _favorite(self):
        nodes = self._selected()
        if nodes and self.favorite_button.isEnabled():
            value = not all(node.favorite for node in nodes)
            self.controller.change([Change(node.id, "favorite", value) for node in nodes])

    def _trash_restore(self):
        if self.trash_button.isEnabled():
            action = "restore" if self.route.page == "trash" else "trash"
            self.controller.change([Change(node.id, action) for node in self._selected()])

    def _download(self):
        if self.download_button.isEnabled():
            self._download_nodes(self._selected())

    def _download_nodes(self, nodes):
        if not nodes or not self.controller.mutations_allowed or self.controller.command_busy:
            return
        root = downloads_path(self.settings)
        if any(node.kind == "folder" for node in nodes):
            # Um único diálogo por operação; a hierarquia é recriada dentro do destino.
            directory = QFileDialog.getExistingDirectory(self, "Destino do download", root)
            if directory:
                self.controller.download_tree(tuple(node.id for node in nodes), Path(directory))
            return
        if len(nodes) == 1:
            node = nodes[0]
            path, _ = QFileDialog.getSaveFileName(
                self,
                "Salvar arquivo",
                str(Path(root) / node.name),
                options=QFileDialog.Option.DontConfirmOverwrite,
            )
            destinations = ((node.id, Path(path)),) if path else ()
        else:
            directory = QFileDialog.getExistingDirectory(self, "Destino dos downloads", root)
            destinations = (
                tuple((node.id, Path(directory) / node.name) for node in nodes) if directory else ()
            )
        if destinations:
            self.controller.download(destinations)

    def _refresh(self):
        if not self.controller.ready:
            self._reconnect()
            return
        self._browse_error = ""
        self._load()
        self.controller.refresh()
        self._feedback("Atualização solicitada.")

    def _storage_changed(self):
        controller = self.controller
        self.settings_page.storage_panel.update_storage(
            controller.active_identity if controller.ready else None,
            controller.profile,
            controller.setup_status,
            controller.setup_discovery,
            controller.storage_message,
            available=controller.storage is not None,
            busy=controller.storage_busy,
        )
        self.storage_sidebar.setText(
            "VaultGram Produção" if controller.profile == "production" else "VaultGram Test"
        )
        self._selection_changed()
        if controller.storage_busy:
            self.settings_page.connect_button.setEnabled(False)
            self.settings_page.recover_button.setEnabled(False)
        elif self._session_state != "connecting":
            self.settings_page.connect_button.setEnabled(True)
            self.settings_page.recover_button.setEnabled(controller.ready)

    def _profile_opened(self, profile):
        current = self.settings.value("storage_profile", "test", type=str)
        if profile != current:
            self.settings.setValue("storage_profile", profile)
            self.settings.sync()
            self.search.clear()
            self._search_origin = Route()
            self._listing = None
            self._history = [Route()]
            self._history_index = 0
            self.file_model.replace(())
            self._set_route(Route(), history=False)

    def _create_storage(self):
        namespace, ok = QInputDialog.getText(
            self, "Armazenamento de produção", "Namespace", text="arquivos"
        )
        if not ok:
            return
        title, ok = QInputDialog.getText(self, "Canal privado", "Título do canal", text="VaultGram")
        if ok and self._confirm(
            "Criar canal privado?",
            "Será criado um canal dedicado na conta de produção. O perfil de teste será preservado.",
        ):
            self.controller.create_storage(namespace.strip(), title.strip(), confirm=True)

    def _discover_storage(self):
        text, ok = QInputDialog.getText(
            self, "Procurar armazenamentos", "IDs TDLib dos canais separados por espaço ou vírgula"
        )
        if not ok:
            return
        try:
            ids = tuple(int(value) for value in re.split(r"[\s,;]+", text.strip()))
        except ValueError:
            self._feedback("Informe IDs numéricos TDLib dos canais privados.", True)
            return
        self.controller.discover_storage(ids)

    def _recover_storage(self, identity):
        if self._confirm(
            "Recuperar armazenamento selecionado?",
            f"Canal {identity.chat_id} · Namespace {identity.namespace}. O catálogo existente será preservado.",
        ):
            self.controller.recover_storage(identity)

    def _resume_storage(self):
        status = self.controller.setup_status
        if status and status.state == "channel_uncertain":
            text, ok = QInputDialog.getText(
                self,
                "Confirmar canal criado",
                "ID TDLib do canal cuja descrição contém a marca exibida",
            )
            if ok:
                try:
                    channel_id = int(text)
                except ValueError:
                    self._feedback("Informe o ID numérico do canal.", True)
                    return
                self.controller.resume_storage(channel_id=channel_id)
        else:
            self.controller.resume_storage()

    def _switch_storage(self, profile):
        if self._confirm(
            "Trocar perfil de armazenamento?",
            "O VaultGram reabrirá a sessão do perfil selecionado. Cada catálogo fica no seu próprio perfil.",
        ):
            self.controller.switch_profile(profile, concurrency_preference(self.settings))

    def _prompt_storage(self, kind, respond):
        if self._closing:
            respond(None)
            return
        prompts = {
            "phone": "Telefone com código do país",
            "code": "Código do Telegram",
            "password": "Senha de duas etapas",
            "email": "E-mail de autenticação",
            "email_code": "Código recebido por e-mail",
        }
        text, accepted = QInputDialog.getText(
            self,
            "Autenticar produção",
            prompts.get(kind, "Credencial"),
            QLineEdit.EchoMode.Password
            if kind in {"password", "email_code"}
            else QLineEdit.EchoMode.Normal,
        )
        respond(text if accepted else None)

    def _recover(self):
        if not self.controller.can_recover:
            self._feedback("Aguarde a tarefa de rede atual para recuperar o catálogo.", True)
            return
        if self._confirm(
            "Recuperar catálogo remoto?",
            "O VaultGram consultará as revisões do canal autorizado e aplicará as alterações faltantes ao banco local.",
        ):
            self.controller.recover()

    def _confirm(self, title, message) -> bool:
        dialog = QMessageBox(
            QMessageBox.Icon.Question,
            title,
            message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            self,
        )
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setDefaultButton(QMessageBox.StandardButton.No)
        dialog.button(QMessageBox.StandardButton.Yes).setText("Confirmar")
        dialog.button(QMessageBox.StandardButton.No).setText("Voltar")
        return dialog.exec() == QMessageBox.StandardButton.Yes

    def _reconnect(self):
        self.controller.reconnect_session(
            concurrency_preference(self.settings), queue_mode_preference(self.settings)
        )

    def _session(self, state, message):
        was_opening = self._session_state == "connecting"
        self._session_state = state
        self._session_text = message
        self.settings_page.status.setText(message)
        self.settings_page.connect_button.setEnabled(state != "connecting")
        self.settings_page.recover_button.setEnabled(self.controller.ready)
        self.settings_page.session_hint.setVisible(state == "auth_required")
        if state == "auth_required" and self.controller.profile == "production":
            self.settings_page.session_hint.setText(
                "Use a configuração de produção com as credenciais do perfil de produção."
            )
        elif state == "auth_required":
            self.settings_page.session_hint.setText(
                "Para renovar a sessão existente, execute no terminal do VaultGram:\n"
                ".venv/bin/python -m vaultgram.poc.validate login\nDepois use Reconectar."
            )
        visual = {
            "ready": "ready",
            "connecting": "connecting",
            "recovery_required": "warning",
            "flood_wait": "warning",
        }.get(state, "error")
        self.connection_label.setProperty("connection", visual)
        self.connection_label.style().unpolish(self.connection_label)
        self.connection_label.style().polish(self.connection_label)
        self.connection_label.setText(
            {
                "ready": "Sessão Telegram ativa",
                "connecting": "Conectando ao Telegram",
                "recovery_required": "Recuperação disponível",
                "flood_wait": "Telegram limitou a fila",
            }.get(state, "Conexão indisponível")
        )
        self.connection_label.setToolTip(message)
        self.search.setEnabled(self.controller.ready)
        self._storage_changed()
        if state == "ready" and was_opening:
            self._feedback("Catálogo local disponível.")
        if state in {"ready", "recovery_required"} and (was_opening or not self._listing):
            self._load()
        elif self.route.page in EMPTY:
            self._show_content()
        if state not in {"ready", "connecting"} and not self.controller.ready:
            self._feedback(message, True)

    def _command_changed(self, busy):
        blocked = busy or self.controller.purge_blocks_catalog
        self.transfers.set_busy(blocked)
        self.transfer_drawer.set_busy(blocked)
        self._selection_changed()
        if busy:
            self._feedback("Aplicando a operação…")

    def _feedback(self, text, problem=False):
        if (
            not problem
            and self.isVisible()
            and self.feedback.text() != text
            and QApplication.isEffectEnabled(Qt.UIEffect.UI_AnimateTooltip)
        ):
            self._feedback_animation.start()
        self.feedback.setText(text)
        self.feedback.setToolTip(text)
        self.feedback.setProperty("problem", problem)
        self.feedback.style().unpolish(self.feedback)
        self.feedback.style().polish(self.feedback)

    def _error(self, code, message):
        self._feedback(message.splitlines()[0], True)
        self.feedback.setToolTip(message)
        if code == "batch":
            dialog = QMessageBox(
                QMessageBox.Icon.Warning,
                "Alguns itens não entraram na fila",
                message,
                QMessageBox.StandardButton.Ok,
                self,
            )
            dialog.setTextFormat(Qt.TextFormat.PlainText)
            dialog.exec()

    def _progress(self, progress):
        if self.route.page == "trash" and monotonic() >= self._retention_refresh:
            self._retention_refresh = monotonic() + 60
            self._load()
        self.transfers.update_progress(progress)
        self.transfer_drawer.update_progress(progress)
        active = sum(s.state in ACTIVE for s in progress.transfers)
        self.queue_indicator.setText(f"Transferências · {active}" if active else "Transferências")
        self.sync_state.setText(
            f"Revisões a publicar: {progress.pending_changes}" if progress.pending_changes else ""
        )
        completed = {
            s.id for s in progress.transfers if s.direction == "down" and s.state == "done"
        }
        if self._done_downloads is not None and (new := completed - self._done_downloads):
            self._feedback(
                "Download concluído." if len(new) == 1 else f"{len(new)} downloads concluídos."
            )
            if self._tray and self._tray.isVisible() and not self.isActiveWindow():
                self._tray.showMessage(
                    "VaultGram",
                    "Download concluído." if len(new) == 1 else f"{len(new)} downloads concluídos.",
                )
        self._done_downloads = completed

    def _tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.showNormal()
            self.raise_()
            self.activateWindow()

    def _transfer_command(self, command, ids):
        if command != "cancel" or self._confirm(
            "Cancelar transferências?", "Os itens selecionados deixarão a fila de execução."
        ):
            self.controller.transfer_command(command, ids)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.transfer_drawer.update_window_height(self.height())

    def closeEvent(self, event):
        if self._close_ready:
            event.accept()
            return
        event.ignore()
        if not self._closing:
            self._closing = True
            self._feedback("Encerrando a sessão. Aguardando a operação em andamento…")
            self.controller.close()

    def _finish_close(self):
        self._close_ready = True
        self.settings.sync()
        self.close()

import os
import threading
import time
from contextlib import contextmanager

import pytest
from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QTimer, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from test_core_storage import MemoryTransport
from vaultgram.core.contracts import Config, VaultError
from vaultgram.core.service import VaultService
from vaultgram.ui.controller import DesktopController, Route, local_drop_paths
from vaultgram.ui.models import FileModel, FileSortProxy


@pytest.fixture(scope="module")
def app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


def until(app, predicate, limit=3):
    end = time.monotonic() + limit
    while not predicate() and time.monotonic() < end:
        app.processEvents()
        QTest.qWait(10)
    assert predicate()


def test_file_model_numeric_sort_and_dolphin_paths(app, tmp_path):
    with VaultService(tmp_path / "vault.db", MemoryTransport(), Config(-100777, "ui")) as svc:
        for name, size in [("dez.txt", 10), ("dois.txt", 2)]:
            src = tmp_path / name
            src.write_bytes(b"x" * size)
            svc.enqueue_upload(src)
        svc.run_ready()
        model = FileModel()
        model.replace(svc.list())
        proxy = FileSortProxy(model)
        proxy.sort(2, Qt.SortOrder.AscendingOrder)
        assert model.node(proxy.mapToSource(proxy.index(0, 0))).name == "dois.txt"
    local = tmp_path / "com espaço.txt"
    assert local_drop_paths([QUrl.fromLocalFile(str(local)), QUrl("https://example.com/x")]) == (
        local,
    )


def test_controller_keeps_gui_and_pause_responsive_during_transfer(app, tmp_path):
    transport = MemoryTransport()
    reached, release = threading.Event(), threading.Event()
    source = tmp_path / "source.bin"
    source.write_bytes(b"abcdefghijklmnop")

    def block(doc):
        if doc.caption.startswith('VG1 {"v":1,"u"') and not reached.is_set():
            reached.set()
            release.wait(4)

    transport.on_send = block

    @contextmanager
    def factory(concurrency, _report):
        with VaultService(
            tmp_path / "vault.db",
            transport,
            Config(-100777, "ui", volume_size=4, concurrency=concurrency),
        ) as svc:
            yield svc

    controller = DesktopController(factory)
    updates, browse, closed, ticks = [], [], [], []
    controller.progress_changed.connect(updates.append)
    controller.browse_changed.connect(browse.append)
    controller.closed.connect(lambda: closed.append(True))
    try:
        controller.connect_session(1)
        until(app, lambda: controller.ready)
        controller.browse(Route())
        until(app, lambda: bool(browse))
        assert not browse[-1].nodes
        controller.upload((source,), None)
        until(app, reached.is_set)
        QTimer.singleShot(0, lambda: ticks.append(True))
        until(app, lambda: bool(ticks))
        until(app, lambda: any(s.state == "running" for p in updates for s in p.transfers))
        tid = next(s.id for p in updates for s in p.transfers if s.state == "running")
        controller.transfer_command("pause", (tid,))
        until(app, lambda: not controller.command_busy)
        assert any(s.state == "pausing" for s in updates[-1].transfers if s.id == tid)
        release.set()
        until(app, lambda: any(s.state == "paused" for p in updates for s in p.transfers))
        controller.transfer_command("resume", (tid,))
        # A finalização inclui commits duráveis no disco do runner.
        until(app, lambda: any(s.state == "done" for p in updates for s in p.transfers), limit=15)
        controller.browse(Route("search", query="source"))
        until(app, lambda: browse[-1].route.page == "search")
        assert browse[-1].nodes[0].name == "source.bin"
        status = next(s for p in reversed(updates) for s in p.transfers if s.state == "done")
        assert (status.volumes_done, status.total_volumes) == (4, 4)
    finally:
        release.set()
        controller.close()
        until(app, lambda: bool(closed))


def test_controller_reports_auth_failure_and_can_retry(app, tmp_path):
    attempts = []

    @contextmanager
    def factory(concurrency, _report):
        attempts.append(concurrency)
        if len(attempts) == 1:
            raise VaultError("auth_required", "sessão ausente")
        with VaultService(tmp_path / "vault.db", MemoryTransport(), Config(-100777, "ui")) as svc:
            yield svc

    controller = DesktopController(factory)
    states, closed = [], []
    controller.session_changed.connect(lambda state, _: states.append(state))
    controller.closed.connect(lambda: closed.append(True))
    try:
        controller.connect_session(1)
        until(app, lambda: "auth_required" in states)
        assert not controller.ready
        controller.connect_session(2)
        until(app, lambda: controller.ready)
        assert attempts == [1, 2]
    finally:
        controller.close()
        until(app, lambda: bool(closed))


def test_window_navigates_switches_layout_and_persists_preferences(app, tmp_path):
    from PySide6.QtCore import QSettings

    from vaultgram.ui.window import VaultWindow

    remote = MemoryTransport()

    @contextmanager
    def factory(concurrency, _report):
        with VaultService(tmp_path / "window.db", remote, Config(-100777, "window")) as svc:
            folder = svc.mkdir("Projetos")
            svc.mkdir("Arquivo", folder)
            yield svc

    settings = QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)
    controller = DesktopController(factory)
    window = VaultWindow(controller, settings)
    window.resize(1366, 768)
    window.show()
    controller.connect_session(1)
    try:
        until(app, lambda: window.file_model.rowCount() == 1)
        root = window.file_model.nodes[0]
        window.open_folder(root.id)
        until(
            app,
            lambda: bool(window.file_model.nodes) and window.file_model.nodes[0].name == "Arquivo",
        )
        window.set_view("grid")
        assert window.file_stack.currentWidget() is window.grid
        assert settings.value("view") == "grid"
        window.navigate_history(-1)
        until(
            app, lambda: bool(window.file_model.nodes) and window.file_model.nodes[0].id == root.id
        )
        window.search.setText("Arquivo")
        until(
            app,
            lambda: (
                window.route.page == "search"
                and bool(window.file_model.nodes)
                and window.file_model.nodes[0].name == "Arquivo"
            ),
        )
        assert not window.new_button.isEnabled()
        assert window.width() == 1366
        window.open_folder(None)
        until(app, window.new_button.isEnabled)
        grid_index = window.file_sort.index(0, 0)
        QTest.mouseClick(
            window.grid.viewport(),
            Qt.MouseButton.LeftButton,
            pos=window.grid.visualRect(grid_index).center(),
        )
        assert window.move_button.isEnabled()

        source = tmp_path / "arquivo arrastado.txt"
        source.write_text("Somente dados sintéticos do teste")
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(source))])
        drag_args = (
            Qt.DropAction.CopyAction,
            mime,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        try:
            enter = QDragEnterEvent(QPointF(180, 110), *drag_args)
        except TypeError:  # Qt 6.7 oferece apenas a assinatura com QPoint.
            enter = QDragEnterEvent(QPoint(180, 110), *drag_args)
        drop = QDropEvent(
            QPointF(180, 110),
            Qt.DropAction.CopyAction,
            mime,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(window.grid.viewport(), enter)
        QApplication.sendEvent(window.grid.viewport(), drop)
        assert enter.isAccepted() and drop.isAccepted()
        until(app, lambda: any(node.name == source.name for node in window.file_model.nodes))
        assert len(remote.volumes()) == 1
    finally:
        window.close()
        until(app, lambda: not window.isVisible())


def test_new_database_requires_explicit_recovery_before_mutations(app, tmp_path):
    remote = MemoryTransport()
    config = Config(remote.chat_id, "recovery")
    with VaultService(tmp_path / "first.db", remote, config) as svc:
        svc.mkdir("Backup")
        svc.sync()

    @contextmanager
    def factory(_concurrency, _report):
        with VaultService(tmp_path / "new.db", remote, config) as svc:
            yield svc

    controller = DesktopController(factory)
    states, listings, closed = [], [], []
    controller.session_changed.connect(lambda state, _: states.append(state))
    controller.browse_changed.connect(listings.append)
    controller.closed.connect(lambda: closed.append(True))
    try:
        controller.connect_session(1)
        until(app, lambda: "recovery_required" in states)
        assert controller.ready
        assert not controller.mutations_allowed
        controller.mkdir("Não deve ser criada", None)
        controller.browse(Route())
        until(app, lambda: bool(listings))
        assert not listings[-1].nodes
        controller.recover()
        until(app, lambda: controller.mutations_allowed)
        controller.browse(Route())
        until(app, lambda: bool(listings[-1].nodes))
        assert [node.name for node in listings[-1].nodes] == ["Backup"]
    finally:
        controller.close()
        until(app, lambda: bool(closed))


def test_empty_state_keeps_full_auxiliary_text_height(app):
    from vaultgram.ui.widgets import EmptyState

    widget = EmptyState()
    for width in (300, 860):
        widget.resize(width, 300)
        widget.show()
        widget.show_message(
            "folder",
            "Esta pasta está vazia",
            "Arraste arquivos do Dolphin para esta pasta ou use Novo para escolher arquivos.",
            "Criar pasta",
        )
        app.processEvents()
        note = widget.note
        assert note.height() >= note.heightForWidth(note.width())
    widget.close()


def test_mouse_history_uses_window_scope_and_one_move_per_click(app, tmp_path):
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QDialog

    from vaultgram.ui.window import VaultWindow

    controller = DesktopController(None)
    window = VaultWindow(
        controller, QSettings(str(tmp_path / "mouse.ini"), QSettings.Format.IniFormat)
    )
    window.show()
    try:
        for page in ("recent", "favorite"):
            window._set_route(Route(page))
        for target in (window.table.viewport(), window.grid.viewport(), window.empty):
            window.file_stack.setCurrentWidget(
                target.parentWidget() if target is not window.empty else target
            )
            QTest.mouseClick(target, Qt.MouseButton.BackButton)
            assert window.route.page == "recent"
            assert window.back.isEnabled() and window.forward.isEnabled()
            QTest.mouseClick(target, Qt.MouseButton.ForwardButton)
            assert window.route.page == "favorite"
            assert not window.forward.isEnabled()

        QTest.mouseClick(window.empty, Qt.MouseButton.ForwardButton)
        assert window.route.page == "favorite"
        dialog = QDialog(window)
        dialog.setModal(True)
        dialog.show()
        app.processEvents()
        QTest.mouseClick(window.empty, Qt.MouseButton.BackButton)
        assert window.route.page == "favorite"
        dialog.close()
        window.activateWindow()
        app.processEvents()
        QTest.keyClick(window, Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
        assert window.route.page == "recent"
        QTest.keyClick(window, Qt.Key.Key_Right, Qt.KeyboardModifier.AltModifier)
        assert window.route.page == "favorite"
    finally:
        window.close()
        until(app, lambda: not window.isVisible())


def test_list_rubber_band_selects_rows_from_blank_area(app):
    from PySide6.QtCore import QEvent, QItemSelectionModel
    from PySide6.QtGui import QMouseEvent, QStandardItemModel
    from PySide6.QtWidgets import QAbstractItemView, QRubberBand

    from vaultgram.ui.widgets import FileTable

    table = FileTable()
    model = QStandardItemModel(5, 2, table)
    table.setModel(model)
    table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.resize(400, 340)
    table.show()
    app.processEvents()
    viewport = table.viewport()
    selection = table.selectionModel()
    start = QPoint(175, table.rowViewportPosition(4) + table.rowHeight(4) + 15)

    def move_to(y, modifier):
        point = QPointF(25, y)
        move = QMouseEvent(
            QEvent.Type.MouseMove,
            point,
            point,
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
            modifier,
        )
        app.sendEvent(viewport, move)

    def drag(y, modifier):
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, modifier, start)
        move_to(y, modifier)
        band = viewport.findChild(QRubberBand)
        assert band and band.isVisible()
        return band

    try:
        band = drag(table.rowViewportPosition(2) + 3, Qt.KeyboardModifier.NoModifier)
        assert {i.row() for i in selection.selectedRows()} == {2, 3, 4}
        assert len(selection.selectedIndexes()) == 6
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=QPoint(25, 64))
        assert not band.isVisible()
        selection.select(
            model.index(0, 0),
            QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows,
        )
        band = drag(table.rowViewportPosition(3) + 3, Qt.KeyboardModifier.ControlModifier)
        assert {i.row() for i in selection.selectedRows()} == {0, 2}
        QTest.mouseRelease(
            viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, QPoint(25, 94)
        )
        assert not band.isVisible()

        # Um arraste sobre um item permanece com o Qt, sem abrir o retângulo de área vazia.
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=QPoint(25, 15))
        move_to(85, Qt.KeyboardModifier.NoModifier)
        assert not band.isVisible()
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=QPoint(25, 85))

        # A área vazia à direita permite iniciar com a lista já cheia e testar a rolagem.
        model.setRowCount(60)
        app.processEvents()
        start = QPoint(viewport.width() - 10, 12)
        assert not table.indexAt(start).isValid()
        edge = viewport.height() - 3
        drag(edge, Qt.KeyboardModifier.NoModifier)
        until(app, lambda: table.verticalScrollBar().value() > 1)
        assert any(index.row() == 0 for index in selection.selectedRows())
        assert max(index.row() for index in selection.selectedRows()) > 9
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=QPoint(25, edge))
        assert not band.isVisible()
    finally:
        table.close()


def test_navy_overrides_legacy_appearance(app, tmp_path):
    from PySide6.QtCore import QSettings
    from PySide6.QtGui import QColor, QPalette
    from PySide6.QtWidgets import QComboBox, QToolTip

    from vaultgram.ui.window import VaultWindow

    previous = app.palette()
    previous_font = app.font()
    previous_tooltip = QToolTip.palette()
    system_palette = QPalette()
    system_palette.setColor(QPalette.ColorRole.Window, QColor("white"))
    system_palette.setColor(QPalette.ColorRole.Highlight, QColor("magenta"))
    app.setPalette(system_palette)
    settings = QSettings(str(tmp_path / "legacy.ini"), QSettings.Format.IniFormat)
    settings.setValue("theme", "light")
    window = VaultWindow(DesktopController(None), settings)
    try:
        for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
            palette = app.palette()
            assert palette.color(group, QPalette.ColorRole.Window).name() == "#080f1c"
            assert palette.color(group, QPalette.ColorRole.Base).name() == "#152238"
            assert palette.color(group, QPalette.ColorRole.Highlight).name() == "#27466d"
            assert palette.color(group, QPalette.ColorRole.ToolTipText).name() == "#edf2f9"
        assert window.settings_page.theme.text() == "VaultGram Navy"
        assert not isinstance(window.settings_page.theme, QComboBox)
    finally:
        window.close()
        app.setPalette(previous)
        app.setFont(previous_font)
        QToolTip.setPalette(previous_tooltip)


def test_file_actions_fit_beside_details_at_minimum_width(app, tmp_path):
    from PySide6.QtCore import QSettings

    from vaultgram.ui.window import VaultWindow

    window = VaultWindow(
        DesktopController(None),
        QSettings(str(tmp_path / "compact.ini"), QSettings.Format.IniFormat),
    )
    window.resize(window.minimumSize())
    window.show()
    try:
        window._toggle_details(True)
        window.file_controls.show()
        actions = (
            window.download_button,
            window.move_button,
            window.favorite_button,
            window.trash_button,
        )
        for action in actions:
            action.show()
        app.processEvents()
        for control in (*actions, window.sort):
            assert control.width() >= control.sizeHint().width()
        assert window.sort.mapTo(window, QPoint()).y() > actions[-1].mapTo(window, QPoint()).y()

        window.resize(1366, 768)
        app.processEvents()
        action_bottom = actions[-1].mapTo(window, actions[-1].rect().bottomLeft()).y()
        assert window.sort.mapTo(window, QPoint()).y() < action_bottom
    finally:
        window.close()

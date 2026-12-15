from contextlib import contextmanager

import pytest
from PySide6.QtCore import QMimeData, QPoint, QPointF, QSettings, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDragLeaveEvent, QDragMoveEvent, QDropEvent, QKeyEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from test_core_storage import MemoryTransport
from test_desktop import until
from vaultgram.core.contracts import Config
from vaultgram.core.service import VaultService
from vaultgram.ui.controller import DesktopController
from vaultgram.ui.models import INTERNAL_MIME, decode_internal_drag
from vaultgram.ui.widgets import DropTargetButton, EmptyState, build_drag_pixmap
from vaultgram.ui.window import VaultWindow


@pytest.fixture(scope="module")
def app():
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


def _build_window(app, tmp_path):
    transport = MemoryTransport()
    settings = QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)

    @contextmanager
    def factory(concurrency, _report):
        with VaultService(
            tmp_path / "vault.db",
            transport,
            Config(-100777, "ui", volume_size=64, concurrency=concurrency),
        ) as svc:
            yield svc

    controller = DesktopController(factory)
    window = VaultWindow(controller, settings)
    window.resize(1200, 760)
    window.show()
    controller.connect_session(1)
    until(app, lambda: controller.ready and window._listing is not None)
    return window, controller, transport


def _seed_tree(app, window, controller, tmp_path):
    controller.mkdir("Destino", None)
    until(app, lambda: any(n.name == "Destino" for n in window.file_model.nodes))
    controller.mkdir("Subpasta", None)
    until(app, lambda: any(n.name == "Subpasta" for n in window.file_model.nodes))
    src_a = tmp_path / "alpha.txt"
    src_b = tmp_path / "beta.txt"
    src_a.write_bytes(b"aaa")
    src_b.write_bytes(b"bbb")
    controller.upload((src_a, src_b), None)
    until(
        app,
        lambda: (
            len(window.file_model.nodes) == 4
            and not controller.command_busy
            and not controller._network_busy
        ),
    )


def _row_center(view, model, proxy, name: str) -> QPoint:
    for row in range(proxy.rowCount()):
        idx = proxy.index(row, 0)
        node = model.node(proxy.mapToSource(idx))
        if node and node.name == name:
            return view.visualRect(idx).center()
    raise AssertionError(f"{name} não encontrado")


def _send_drop(widget, pos: QPoint, mime: QMimeData, action=Qt.DropAction.MoveAction):
    pos_f = QPointF(pos)
    enter = QDragEnterEvent(
        pos_f, action, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
    )
    QApplication.sendEvent(widget, enter)
    move = QDragMoveEvent(
        pos_f, action, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
    )
    QApplication.sendEvent(widget, move)
    accepted = move.isAccepted()
    if accepted:
        drop = QDropEvent(
            pos_f, action, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
        )
        QApplication.sendEvent(widget, drop)
    else:
        QApplication.sendEvent(widget, QDragLeaveEvent())
    return accepted


def test_internal_drag_drop_single_and_multiple_in_list_and_grid(app, tmp_path):
    window, controller, transport = _build_window(app, tmp_path)
    closed = []
    controller.closed.connect(lambda: closed.append(True))
    try:
        _seed_tree(app, window, controller, tmp_path)
        sends_before = dict(transport.data)

        # Arraste individual na lista para a pasta Destino
        alpha_idx = next(
            window.file_sort.index(r, 0)
            for r in range(window.file_sort.rowCount())
            if window.file_model.node(
                window.file_sort.mapToSource(window.file_sort.index(r, 0))
            ).name
            == "alpha.txt"
        )
        mime_single = window.file_sort.mimeData([alpha_idx])
        assert mime_single.hasFormat(INTERNAL_MIME)
        assert not mime_single.urls()
        dest_pos = _row_center(window.table, window.file_model, window.file_sort, "Destino")
        assert _send_drop(window.table.viewport(), dest_pos, mime_single)
        until(app, lambda: all(n.name != "alpha.txt" for n in window.file_model.nodes))

        # Arraste múltiplo na grade (beta.txt + Subpasta -> Destino)
        window.set_view("grid")
        app.processEvents()
        grid_indexes = [
            window.file_sort.index(r, 0)
            for r in range(window.file_sort.rowCount())
            if window.file_model.node(
                window.file_sort.mapToSource(window.file_sort.index(r, 0))
            ).name
            in {"beta.txt", "Subpasta"}
        ]
        mime_multi = window.file_sort.mimeData(grid_indexes)
        assert len(decode_internal_drag(mime_multi)) == 2
        dest_grid_pos = _row_center(window.grid, window.file_model, window.file_sort, "Destino")
        assert _send_drop(window.grid.viewport(), dest_grid_pos, mime_multi)
        until(
            app,
            lambda: (
                len(window.file_model.nodes) == 1 and window.file_model.nodes[0].name == "Destino"
            ),
        )

        # Nenhuma retransmissão de volumes de arquivo (apenas revisões de catálogo no sync)
        new_docs = [doc for mid, doc in transport.data.items() if mid not in sends_before]
        assert not any(getattr(doc, "caption", "").startswith('VG1 {"v":1,"u"') for doc in new_docs)

        # Abrir Destino e mover um item para Meu Drive pela barra lateral e outro pelo breadcrumb
        dest_id = window.file_model.nodes[0].id
        window.open_folder(dest_id)
        until(app, lambda: window.route.folder == dest_id and len(window.file_model.nodes) == 3)

        alpha_in_dest = next(
            window.file_sort.index(r, 0)
            for r in range(window.file_sort.rowCount())
            if window.file_model.node(
                window.file_sort.mapToSource(window.file_sort.index(r, 0))
            ).name
            == "alpha.txt"
        )
        assert _send_drop(
            window.nav["drive"],
            window.nav["drive"].rect().center(),
            window.file_sort.mimeData([alpha_in_dest]),
        )
        until(app, lambda: len(window.file_model.nodes) == 2)

        beta_in_dest = next(
            window.file_sort.index(r, 0)
            for r in range(window.file_sort.rowCount())
            if window.file_model.node(
                window.file_sort.mapToSource(window.file_sort.index(r, 0))
            ).name
            == "beta.txt"
        )
        root_crumb = next(
            b for b in window.crumb.findChildren(DropTargetButton) if b.target_folder_id is None
        )
        assert _send_drop(
            root_crumb,
            root_crumb.rect().center(),
            window.file_sort.mimeData([beta_in_dest]),
        )
        until(app, lambda: len(window.file_model.nodes) == 1)

        window.open_folder(None)
        until(app, lambda: window.route.folder is None and len(window.file_model.nodes) == 3)
        assert {n.name for n in window.file_model.nodes} == {"Destino", "alpha.txt", "beta.txt"}
    finally:
        window.close()
        until(app, lambda: bool(closed))


def test_invalid_targets_highlight_esc_cancel_and_external_drop(app, tmp_path):
    window, controller, _ = _build_window(app, tmp_path)
    closed = []
    controller.closed.connect(lambda: closed.append(True))
    try:
        _seed_tree(app, window, controller, tmp_path)

        # Destino inválido: soltar sobre um arquivo (beta.txt)
        alpha_idx = next(
            window.file_sort.index(r, 0)
            for r in range(window.file_sort.rowCount())
            if window.file_model.node(
                window.file_sort.mapToSource(window.file_sort.index(r, 0))
            ).name
            == "alpha.txt"
        )
        mime_alpha = window.file_sort.mimeData([alpha_idx])
        beta_pos = _row_center(window.table, window.file_model, window.file_sort, "beta.txt")
        assert not _send_drop(window.table.viewport(), beta_pos, mime_alpha)

        # Destino inválido: soltar pasta sobre si mesma
        dest_idx = next(
            window.file_sort.index(r, 0)
            for r in range(window.file_sort.rowCount())
            if window.file_model.node(
                window.file_sort.mapToSource(window.file_sort.index(r, 0))
            ).name
            == "Destino"
        )
        dest_pos = _row_center(window.table, window.file_model, window.file_sort, "Destino")
        assert not _send_drop(
            window.table.viewport(), dest_pos, window.file_sort.mimeData([dest_idx])
        )

        # Destino inválido: mover item da raiz para Meu Drive (já está lá)
        assert not _send_drop(window.nav["drive"], window.nav["drive"].rect().center(), mime_alpha)

        # Destaque visual + feedback contextual + cancelamento com Esc
        move_ev = QDragMoveEvent(
            QPointF(dest_pos),
            Qt.DropAction.MoveAction,
            mime_alpha,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(
            window.table.viewport(),
            QDragEnterEvent(
                QPointF(dest_pos),
                Qt.DropAction.MoveAction,
                mime_alpha,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            ),
        )
        QApplication.sendEvent(window.table.viewport(), move_ev)
        assert move_ev.isAccepted()
        assert window.table._drop_target is not None
        assert "Destino" in window.feedback.text()

        esc = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(window.table, esc)
        assert window.table._drop_target is None

        # dragLeave também limpa destaque
        QApplication.sendEvent(window.table.viewport(), move_ev)
        assert window.table._drop_target is not None
        QApplication.sendEvent(window.table.viewport(), QDragLeaveEvent())
        assert window.table._drop_target is None

        # Diferenciação: drop externo do Dolphin continua enviando arquivo
        extra = tmp_path / "dolphin.txt"
        extra.write_bytes(b"dolphin")
        ext_mime = QMimeData()
        ext_mime.setUrls([QUrl.fromLocalFile(str(extra))])
        empty_pos = QPoint(20, window.table.viewport().height() - 10)
        assert _send_drop(window.table.viewport(), empty_pos, ext_mime, Qt.DropAction.CopyAction)
        until(app, lambda: any(n.name == "dolphin.txt" for n in window.file_model.nodes))

        # Seleção por retângulo no espaço vazio da lista continua intacta
        start = QPoint(10, window.table.viewport().height() - 5)
        end = QPoint(200, 10)
        QTest.mousePress(window.table.viewport(), Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(window.table.viewport(), pos=end)
        QTest.mouseRelease(window.table.viewport(), Qt.MouseButton.LeftButton, pos=end)
        assert len(window._selected()) >= 1
    finally:
        window.close()
        until(app, lambda: bool(closed))


def test_name_conflict_during_internal_drop_preserves_catalog(app, tmp_path):
    window, controller, _ = _build_window(app, tmp_path)
    closed = []
    controller.closed.connect(lambda: closed.append(True))
    try:
        controller.mkdir("PastaA", None)
        until(app, lambda: any(n.name == "PastaA" for n in window.file_model.nodes))
        pasta_id = next(n.id for n in window.file_model.nodes if n.name == "PastaA")

        f1 = tmp_path / "dup.txt"
        f1.write_bytes(b"1")
        controller.upload((f1,), None)
        until(app, lambda: not controller.command_busy)
        controller.upload((f1,), pasta_id)
        until(
            app,
            lambda: (
                len(window.file_model.nodes) == 2
                and not controller.command_busy
                and not controller._network_busy
            ),
        )

        dup_idx = next(
            window.file_sort.index(r, 0)
            for r in range(window.file_sort.rowCount())
            if window.file_model.node(
                window.file_sort.mapToSource(window.file_sort.index(r, 0))
            ).name
            == "dup.txt"
        )
        pasta_pos = _row_center(window.table, window.file_model, window.file_sort, "PastaA")
        assert _send_drop(window.table.viewport(), pasta_pos, window.file_sort.mimeData([dup_idx]))
        until(app, lambda: not controller.command_busy and window.feedback.property("problem"))
        # O item permanece na raiz (não houve sobrescrita silenciosa)
        assert any(n.name == "dup.txt" for n in window.file_model.nodes)
    finally:
        window.close()
        until(app, lambda: bool(closed))


def test_empty_state_note_is_centered_and_responsive(app):
    empty = EmptyState()
    empty.show_message(
        "folder", "Esta pasta está vazia", "Arraste arquivos do Dolphin ou use Novo."
    )
    empty.resize(900, 500)
    empty.show()
    app.processEvents()

    assert abs(empty.note.geometry().center().x() - empty.rect().center().x()) <= 2
    assert empty.note.height() >= empty.note.heightForWidth(empty.note.width())

    empty.resize(280, 420)
    app.processEvents()
    assert empty.note.width() <= 280
    assert empty.note.height() >= empty.note.heightForWidth(empty.note.width())
    empty.close()


def test_compact_drag_pixmap_and_window_handle_mouse_navigation(app, tmp_path):
    from PySide6.QtGui import QMouseEvent

    from vaultgram.core.contracts import Node
    from vaultgram.ui.controller import Route
    from vaultgram.ui.widgets import FileTable

    n1 = Node(
        "id1",
        None,
        "file",
        "documento_muito_longo_" * 4 + ".pdf",
        123,
        "h",
        "application/pdf",
        "ready",
        False,
        None,
        0,
        0,
        None,
    )
    n2 = Node("id2", None, "folder", "Pasta", None, None, None, "ready", False, None, 0, 0, None)

    table = FileTable()
    pix_single, hotspot = build_drag_pixmap((n1,), table)
    assert 0 < pix_single.width() / pix_single.devicePixelRatioF() <= 280
    assert 0 < pix_single.height() / pix_single.devicePixelRatioF() <= 48
    assert hotspot.x() > 0 and hotspot.y() > 0

    pix_multi, _ = build_drag_pixmap((n1, n2), table)
    assert 0 < pix_multi.width() / pix_multi.devicePixelRatioF() <= 200

    # Simula eventos na QWindow (windowHandle) como ocorre no Wayland/Plasma
    controller = DesktopController(None)
    window = VaultWindow(
        controller, QSettings(str(tmp_path / "wh.ini"), QSettings.Format.IniFormat)
    )
    window.show()
    app.processEvents()
    try:
        window._set_route(Route("recent"))
        window._set_route(Route("favorite"))
        handle = window.windowHandle()
        assert handle is not None
        pos = QPointF(40, 40)
        QApplication.sendEvent(
            handle,
            QMouseEvent(
                QMouseEvent.Type.MouseButtonPress,
                pos,
                pos,
                Qt.MouseButton.BackButton,
                Qt.MouseButton.BackButton,
                Qt.KeyboardModifier.NoModifier,
            ),
        )
        QApplication.sendEvent(
            handle,
            QMouseEvent(
                QMouseEvent.Type.MouseButtonRelease,
                pos,
                pos,
                Qt.MouseButton.BackButton,
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            ),
        )
        assert window.route.page == "recent"

        QTest.keyClick(window, Qt.Key.Key_Forward)
        assert window.route.page == "favorite"
    finally:
        window.close()
        until(app, lambda: not window.isVisible())


def test_internal_drop_entering_on_source_item_then_moving_to_folder(app, tmp_path):
    window, controller, _ = _build_window(app, tmp_path)
    closed = []
    controller.closed.connect(lambda: closed.append(True))
    try:
        _seed_tree(app, window, controller, tmp_path)

        # Fluxo real em lista: dragEnter acontece sobre o próprio arquivo (não-pasta),
        # move passa por espaço inválido e entra sobre a pasta Destino, depois solta.
        alpha_idx = next(
            window.file_sort.index(r, 0)
            for r in range(window.file_sort.rowCount())
            if window.file_model.node(
                window.file_sort.mapToSource(window.file_sort.index(r, 0))
            ).name
            == "alpha.txt"
        )
        mime_alpha = window.file_sort.mimeData([alpha_idx])
        alpha_pos = _row_center(window.table, window.file_model, window.file_sort, "alpha.txt")
        dest_pos = _row_center(window.table, window.file_model, window.file_sort, "Destino")

        enter = QDragEnterEvent(
            QPointF(alpha_pos),
            Qt.DropAction.MoveAction,
            mime_alpha,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(window.table.viewport(), enter)
        assert enter.isAccepted()
        assert window.table._drop_target is None

        move_dest = QDragMoveEvent(
            QPointF(dest_pos),
            Qt.DropAction.MoveAction,
            mime_alpha,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(window.table.viewport(), move_dest)
        assert move_dest.isAccepted()
        assert window.table._drop_target is not None

        QApplication.sendEvent(
            window.table.viewport(),
            QDropEvent(
                QPointF(dest_pos),
                Qt.DropAction.MoveAction,
                mime_alpha,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            ),
        )
        until(app, lambda: all(n.name != "alpha.txt" for n in window.file_model.nodes))

        # Fluxo real em grade: dragEnter sobre beta.txt -> dragMove sobre Destino -> drop
        window.set_view("grid")
        app.processEvents()
        beta_idx = next(
            window.file_sort.index(r, 0)
            for r in range(window.file_sort.rowCount())
            if window.file_model.node(
                window.file_sort.mapToSource(window.file_sort.index(r, 0))
            ).name
            == "beta.txt"
        )
        mime_beta = window.file_sort.mimeData([beta_idx])
        beta_pos = _row_center(window.grid, window.file_model, window.file_sort, "beta.txt")
        dest_grid_pos = _row_center(window.grid, window.file_model, window.file_sort, "Destino")

        enter_grid = QDragEnterEvent(
            QPointF(beta_pos),
            Qt.DropAction.MoveAction,
            mime_beta,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(window.grid.viewport(), enter_grid)
        assert enter_grid.isAccepted()

        move_grid = QDragMoveEvent(
            QPointF(dest_grid_pos),
            Qt.DropAction.MoveAction,
            mime_beta,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(window.grid.viewport(), move_grid)
        assert move_grid.isAccepted()
        assert window.grid._drop_target is not None

        QApplication.sendEvent(
            window.grid.viewport(),
            QDropEvent(
                QPointF(dest_grid_pos),
                Qt.DropAction.MoveAction,
                mime_beta,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            ),
        )
        until(app, lambda: all(n.name != "beta.txt" for n in window.file_model.nodes))
    finally:
        window.close()
        until(app, lambda: bool(closed))

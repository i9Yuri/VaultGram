"""Orquestra tarefas Qt sem executar SQLite, filesystem ou rede na thread da janela."""

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from time import time

from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot

from vaultgram.core.contracts import Change, Node, VaultError

ACTIVE = {"queued", "running", "retry", "paused", "pausing", "cancelling"}


@dataclass(frozen=True)
class Route:
    page: str = "drive"
    folder: str | None = None
    query: str = ""


@dataclass(frozen=True)
class Listing:
    route: Route
    nodes: tuple[Node, ...]
    trail: tuple[Node, ...]


def local_drop_paths(urls) -> tuple[Path, ...]:
    return tuple(
        dict.fromkeys(
            Path(url.toLocalFile())
            for url in urls
            if url.isLocalFile() and not url.host() and Path(url.toLocalFile()).is_absolute()
        )
    )


def trail(service, parent_id: str | None) -> tuple[Node, ...]:
    parents = []
    while parent_id is not None:
        node = service.get(parent_id)
        parents.append(node)
        parent_id = node.parent_id
    return tuple(reversed(parents))


class DesktopController(QObject):
    browse_changed = Signal(object)
    browse_failed = Signal(str, str)
    progress_changed = Signal(object)
    details_changed = Signal(str, object)
    session_changed = Signal(str, str)
    activity = Signal(str)
    error = Signal(str, str)
    command_changed = Signal(bool)
    catalog_changed = Signal()
    closed = Signal()
    _finished = Signal(object, object)
    _connection_report = Signal(str)

    def __init__(self, session_factory, parent=None):
        super().__init__(parent)
        self._factory = session_factory
        self._local = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vault-catalog")
        self._network = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vault-session")
        self._finished.connect(self._deliver, Qt.ConnectionType.QueuedConnection)
        self._connection_report.connect(self._report, Qt.ConnectionType.QueuedConnection)
        self._service = None
        self._session = None
        self._route_generation = 0
        self._polling = False
        self._network_busy = False
        self._closing = Event()
        self._closing_started = False
        self._needs_sync = False
        self._sync_serial = 0
        self._network_retry = 0.0
        self._network_failures = 0
        self._blocked = 0.0
        self._blocked_label = False
        self._eligible = False
        self._done_uploads = None
        self._queue_due = False
        self._requires_recovery = False
        self.ready = False
        self.command_busy = False
        self._queue_mode = "smart"
        self._timer = QTimer(self)
        self._timer.setInterval(650)
        self._timer.timeout.connect(self.poll)

    def _submit(self, pool, action, callback) -> None:
        future = pool.submit(action)
        future.add_done_callback(lambda result: self._finished.emit(callback, result))

    @Slot(object, object)
    def _deliver(self, callback, future: Future) -> None:
        callback(future)

    @staticmethod
    def _error(exc: Exception) -> tuple[str, str]:
        if isinstance(exc, VaultError):
            return exc.code, str(exc)
        return "unexpected", "A operação falhou. Tente novamente ou reabra o aplicativo."

    @Slot(str)
    def _report(self, text: str) -> None:
        if not self.ready and not self._closing.is_set():
            self.session_changed.emit("connecting", text)

    def connect_session(self, concurrency: int, queue_mode: str = "smart") -> None:
        if self._network_busy or self.ready or self._closing.is_set():
            return
        self._queue_mode = "fifo" if queue_mode == "fifo" else "smart"
        self._network_busy = True
        self.session_changed.emit("connecting", "Abrindo a sessão do Telegram…")

        def open_session():
            self._session = self._factory(concurrency, self._connection_report.emit)
            try:
                self._service = self._session.__enter__()
                self._service.set_queue_mode(self._queue_mode)
            except BaseException:
                self._session = None
                raise
            try:
                self._connection_report.emit("Verificando o catálogo do VaultGram Test…")
                return self._service.requires_initial_recovery()
            except BaseException:
                self._close_session()
                raise

        def connected(result):
            self._network_busy = False
            if self._closing.is_set():
                return
            if (exc := result.exception()) is not None:
                self.session_changed.emit(*self._error(exc))
                return
            self.ready = True
            self._network_retry = 0
            self._network_failures = 0
            self._requires_recovery = result.result()
            if self._requires_recovery:
                self.session_changed.emit(
                    "recovery_required",
                    "Catálogo remoto encontrado. Confirme a recuperação em Configurações.",
                )
            else:
                self.session_changed.emit("ready", "Sessão autenticada")
            self._timer.start()
            self.poll()

        self._submit(self._network, open_session, connected)

    def reconnect_session(self, concurrency: int, queue_mode: str | None = None) -> None:
        if queue_mode is not None:
            self._queue_mode = "fifo" if queue_mode == "fifo" else "smart"
        if not self.ready:
            self.connect_session(concurrency, self._queue_mode)
            return
        if self._network_busy or self._closing.is_set():
            self.activity.emit("Aguarde a operação de rede atual antes de reconectar.")
            return
        self.ready = False
        self._network_busy = True
        self._timer.stop()
        self.session_changed.emit("connecting", "Reabrindo a sessão do Telegram…")

        def drained(_):
            self._submit(self._network, self._close_session, reopened)

        def reopened(result):
            self._network_busy = False
            if self._closing.is_set():
                return
            if (exc := result.exception()) is not None:
                self.session_changed.emit(*self._error(exc))
                return
            self.connect_session(concurrency, self._queue_mode)

        self._submit(self._local, lambda: None, drained)

    def _close_session(self) -> None:
        session, self._session = self._session, None
        self._service = None
        if session is not None:
            session.__exit__(None, None, None)

    @property
    def mutations_allowed(self) -> bool:
        return self.ready and not self._requires_recovery

    def browse(self, route: Route) -> None:
        if not self.ready or self._closing.is_set():
            return
        self._route_generation += 1
        generation = self._route_generation

        def read():
            service = self._service
            if route.page == "drive":
                return Listing(
                    route, tuple(service.list(route.folder)), trail(service, route.folder)
                )
            if route.page == "search":
                return Listing(route, tuple(service.search(route.query)), ())
            read_collection = {
                "recent": service.recents,
                "favorite": service.favorites,
                "trash": service.trash,
            }[route.page]
            return Listing(route, tuple(read_collection()), ())

        def loaded(result):
            if generation != self._route_generation or self._closing.is_set():
                return
            if (exc := result.exception()) is not None:
                self.browse_failed.emit(*self._error(exc))
            else:
                self.browse_changed.emit(result.result())

        self._submit(self._local, read, loaded)

    def details(self, node_id: str) -> None:
        if not self.ready or self._closing.is_set():
            return

        def read():
            node = self._service.get(node_id)
            return node, trail(self._service, node.parent_id), self._service.file_facts(node_id)

        def complete(result):
            if not self._closing.is_set() and not result.exception():
                self.details_changed.emit(node_id, result.result())

        self._submit(self._local, read, complete)

    def destinations(self, callback: Callable) -> None:
        if not self.ready or self.command_busy or self._closing.is_set():
            return

        def enumerate_folders():
            options = [(None, "Meu Drive", 0)]
            pending = [
                (node, 1) for node in reversed(self._service.list()) if node.kind == "folder"
            ]
            while pending:
                node, depth = pending.pop()
                options.append((node.id, node.name, depth))
                pending.extend(
                    (child, depth + 1)
                    for child in reversed(self._service.list(node.id))
                    if child.kind == "folder"
                )
            return options

        self._command(enumerate_folders, "", callback=callback)

    def _command(self, action, message: str, *, mutation=False, callback=None) -> None:
        if not self.mutations_allowed or self.command_busy or self._closing.is_set():
            return
        self.command_busy = True
        self.command_changed.emit(True)

        def complete(result):
            self.command_busy = False
            if self._closing.is_set():
                return
            self.command_changed.emit(False)
            if mutation:
                self._needs_sync = True
                self._sync_serial += 1
                self.catalog_changed.emit()
            if (exc := result.exception()) is not None:
                self.error.emit(*self._error(exc))
            elif callback:
                callback(result.result())
            elif message:
                self.activity.emit(message)
            self.poll()

        self._submit(self._local, action, complete)

    def mkdir(self, name: str, parent_id: str | None) -> None:
        self._command(lambda: self._service.mkdir(name, parent_id), "Pasta criada.", mutation=True)

    def change(self, changes: list[Change]) -> None:
        self._command(lambda: self._service.change(changes), "Catálogo atualizado.", mutation=True)

    def _batch(self, items, work) -> list[str]:
        failures = []
        for item in items:
            try:
                work(item)
            except (VaultError, OSError) as exc:
                name = item.name if isinstance(item, Path) else item[1].name
                failures.append(f"{name} — {self._error(exc)[1]}")
        return failures

    def _batch_result(self, failures: list[str]) -> None:
        if failures:
            self.error.emit(
                "batch",
                "\n".join(failures[:8])
                + (f"\nMais {len(failures) - 8} falhas." if len(failures) > 8 else ""),
            )
        else:
            self.activity.emit("Itens adicionados à fila.")

    def upload(self, paths: tuple[Path, ...], parent_id: str | None) -> None:
        def add(path):
            if path.is_dir():
                self._service.enqueue_directory(path, parent_id)
            else:
                self._service.enqueue_upload(path, parent_id)

        self._command(
            lambda: self._batch(paths, add), "", mutation=True, callback=self._batch_result
        )

    def download(self, destinations: tuple[tuple[str, Path], ...]) -> None:
        self._command(
            lambda: self._batch(destinations, lambda item: self._service.enqueue_download(*item)),
            "",
            callback=self._batch_result,
        )

    def download_tree(self, node_ids: tuple[str, ...], directory: Path) -> None:
        def enqueue():
            try:
                self._service.enqueue_tree_download(list(node_ids), directory)
            except (VaultError, OSError) as exc:
                return [f"{directory.name} — {self._error(exc)[1]}"]
            return []

        self._command(enqueue, "", callback=self._batch_result)

    def set_queue_mode(self, mode: str) -> None:
        normalized = "fifo" if mode == "fifo" else "smart"
        self._queue_mode = normalized
        if self.ready and self._service is not None and not self._closing.is_set():
            self._service.set_queue_mode(normalized)
            self.poll()

    def transfer_command(self, command: str, ids: tuple[int, ...]) -> None:
        if not self.mutations_allowed or self.command_busy or self._closing.is_set():
            return

        def apply():
            operation = {
                "pause": self._service.pause,
                "resume": self._service.resume,
                "cancel": self._service.cancel,
                "prioritize": self._service.prioritize,
            }[command]
            for tid in ids:
                operation(tid)
            return self._service.progress()

        self._command(apply, "", callback=self.progress_changed.emit)
        self.activity.emit(
            {
                "pause": "Solicitando a pausa…",
                "resume": "Solicitando a retomada…",
                "cancel": "Solicitando o cancelamento…",
                "prioritize": "Priorizando transferência…",
            }[command]
        )

    @Slot()
    def poll(self) -> None:
        if not self.ready or self._polling or self._closing.is_set():
            return
        self._polling = True

        def read_progress():
            return self._service.progress()

        def complete(result):
            self._polling = False
            if self._closing.is_set():
                return
            if (exc := result.exception()) is not None:
                self.error.emit(*self._error(exc))
                return
            progress = result.result()
            self.progress_changed.emit(progress)
            interval = (
                450
                if any(s.state in {"running", "pausing", "cancelling"} for s in progress.transfers)
                else 1400
            )
            if self._timer.interval() != interval:
                self._timer.setInterval(interval)
            self._blocked = progress.blocked_until
            if self._blocked > time():
                if not self._blocked_label:
                    self.session_changed.emit(
                        "flood_wait", "Telegram limitou temporariamente a fila."
                    )
                self._blocked_label = True
            elif self._blocked_label:
                self._blocked_label = False
                self.session_changed.emit("ready", "Sessão autenticada")
            uploads = {
                s.id for s in progress.transfers if s.direction == "up" and s.state == "done"
            }
            if self._done_uploads is not None and uploads != self._done_uploads:
                self.catalog_changed.emit()
            self._done_uploads = uploads
            self._eligible = any(
                s.state == "queued"
                or (s.state == "retry" and s.next_retry_at <= time())
                or (s.state == "paused" and s.pause_reason == "auto")
                for s in progress.transfers
            )
            if self._eligible or self._needs_sync or progress.pending_changes:
                self._run_network()

        self._submit(self._local, read_progress, complete)

    def refresh(self) -> None:
        if self.ready and not self._closing.is_set():
            self._network_retry = 0
            self._needs_sync = True
            self._sync_serial += 1
            self.poll()

    def recover(self) -> None:
        self._run_network(recover=True)

    @property
    def can_recover(self) -> bool:
        return self.ready and not self._network_busy and self._blocked <= time()

    def _run_network(self, *, recover=False) -> None:
        if not self.ready or self._network_busy or self._closing.is_set() or self._blocked > time():
            return
        if not recover and self._network_retry > time():
            return
        if self._requires_recovery and not recover:
            return
        self._network_busy = True
        serial = self._sync_serial
        if recover:
            self.activity.emit("Recuperando o catálogo remoto…")
        if self._eligible and not recover:
            self._queue_due = True

        def run():
            if recover:
                return self._service.recover()
            if self._queue_due:
                return self._service.run_ready(self._closing.is_set)
            return self._service.sync()

        def finished(result):
            self._network_busy = False
            self._queue_due = False
            if self._closing.is_set():
                return
            if (exc := result.exception()) is not None:
                code, message = self._error(exc)
                self._network_failures += 1
                self._network_retry = time() + (
                    (exc.retry_after or 60)
                    if code == "flood_wait"
                    else min(300, 2 ** min(self._network_failures, 8))
                )
                if code not in {"network", "flood_wait", "busy", "send_unconfirmed"}:
                    self._network_retry = float("inf")
                self.session_changed.emit(code, message)
                self.error.emit(code, message)
            else:
                self._network_failures = 0
                self._network_retry = 0
                if recover:
                    self._requires_recovery = False
                if not recover and serial == self._sync_serial:
                    self._needs_sync = False
                result_value = result.result()
                operation_errors = (
                    {s.error for s in result_value} if isinstance(result_value, list) else set()
                )
                if "auth_required" in operation_errors:
                    self.session_changed.emit(
                        "auth_required", "Sessão do Telegram inválida ou expirada."
                    )
                elif "network" in operation_errors:
                    self.session_changed.emit("network", "Telegram temporariamente indisponível.")
                elif not self._blocked_label:
                    self.session_changed.emit("ready", "Sessão autenticada")
                if recover:
                    self.activity.emit(
                        f"Recuperação concluída. {result.result()} revisões aplicadas."
                    )
                self.catalog_changed.emit()
            self.poll()

        self._submit(self._network, run, finished)

    def close(self) -> None:
        if self._closing_started:
            return
        self._closing_started = True
        self._closing.set()
        self._timer.stop()

        def pause_active():
            if self._service:
                for status in self._service.progress().transfers:
                    if status.state == "running":
                        try:
                            self._service.pause(status.id)
                        except VaultError:
                            pass

        def stopped(_):
            def finished(_):
                self._local.shutdown(wait=False)
                self._network.shutdown(wait=False)
                self.closed.emit()

            self._submit(self._network, self._close_session, finished)

        self._submit(self._local, pause_active, stopped)

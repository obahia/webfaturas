import faulthandler
import os
import queue
import sys
import threading
import traceback
from datetime import date, datetime, timedelta
from pathlib import Path

from PySide6.QtCore import QDate, QObject, QSettings, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDateEdit, QFileDialog, QFrame,
    QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMessageBox,
    QPlainTextEdit, QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

from .browser import (
    KINDS, NotLoggedIn, PortalSession, SyncCancelled, app_data_dir, default_output_dir, write_index,
)


class PortalWorker(QObject):
    """Corre o Playwright numa thread Python normal (threading.Thread) com uma fila
    de comandos. NÃO usar QThread: o Playwright síncrono usa greenlets e dentro de
    uma QThread o processo morre com 'access violation'.

    Os métodos públicos são chamados pela janela (thread principal) e só põem
    comandos na fila; os sinais emitidos aqui chegam à janela em modo queued."""

    status = Signal(str)
    log = Signal(str)
    opened = Signal(bool)
    login_state = Signal(bool)
    progress = Signal(int, int)
    sync_done = Signal(dict)
    sync_failed = Signal(str)
    needs_login = Signal(str)  # sessão perdida: o Chrome volta a aparecer para novo login
    stopped = Signal()

    def __init__(self):
        super().__init__()
        self.session = PortalSession()
        self.cancel_event = threading.Event()
        self._check_pending = threading.Event()
        self._stopped = threading.Event()
        self._queue: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="playwright", daemon=True)
        self._thread.start()

    # ---------------------------------------------- API (thread principal)
    def is_running(self) -> bool:
        # Não usar is_alive(): 'stopped' é emitido antes de _run retornar.
        return self._thread.is_alive() and not self._stopped.is_set()

    def open_portal(self):
        self._queue.put(("open", ()))

    def check_login(self):
        # No máximo uma verificação na fila (durante um sync fica à espera atrás dele).
        if self._check_pending.is_set():
            return
        self._check_pending.set()
        self._queue.put(("check", ()))

    def sync(self, kind, start_iso, end_iso, out_dir):
        self._queue.put(("sync", (kind, start_iso, end_iso, out_dir)))

    def shutdown(self):
        self._queue.put(("shutdown", ()))

    # ------------------------------------------- thread do Playwright
    def _run(self):
        handlers = {"open": self._open, "check": self._check, "sync": self._sync}
        try:
            while True:
                cmd, args = self._queue.get()
                if cmd == "shutdown":
                    break
                try:
                    handlers[cmd](*args)
                except Exception:  # noqa: BLE001 — nunca deixar a thread morrer
                    self.log.emit(traceback.format_exc())
        finally:
            try:
                self.session.close()
            except Exception:  # noqa: BLE001
                pass
            self._stopped.set()
            self.stopped.emit()

    def _open(self):
        self.status.emit("A abrir o Google Chrome…")
        try:
            self.session.open()
            self.session.set_window_state("normal")  # se já estava aberto e minimizado
            self.opened.emit(True)
            self.status.emit("Faz login na janela do Chrome. Depois do login a app continua sozinha.")
        except Exception as exc:  # noqa: BLE001
            self.opened.emit(False)
            self.sync_failed.emit(f"Não foi possível abrir o navegador:\n{exc}")

    def _check(self):
        self._check_pending.clear()
        if not self.session.is_open:
            self.opened.emit(False)
            return
        logged = self.session.is_logged_in()
        if not self.session.is_open:  # o utilizador fechou o Chromium
            self.opened.emit(False)
            return
        self.login_state.emit(logged)

    def _sync(self, kind, start_iso, end_iso, out_dir):
        # cancel_event é limpo na thread principal (start_sync), para um Cancelar
        # clicado antes de isto arrancar não se perder.
        try:
            if self.cancel_event.is_set():
                raise SyncCancelled()
            self.session.set_window_state("minimized")  # o utilizador acompanha pela app
            start, end = date.fromisoformat(start_iso), date.fromisoformat(end_iso)
            target = Path(out_dir) / kind
            self.status.emit(f"A consultar Faturas e Recibos: {KINDS[kind]['label']}…")
            rows = self.session.list_invoices(kind, start, end, self.log.emit, self.cancel_event.is_set)
            if not rows:
                self.sync_done.emit({"total": 0, "novos": 0, "existentes": 0, "erros": 0,
                                     "pasta": str(target)})
                return
            csv_path = write_index(rows, kind, target)
            self.log.emit(f"Lista guardada em {csv_path}")
            self.status.emit(f"A gerar {len(rows)} PDF(s)…")
            stats = self.session.download_pdfs(
                kind, rows, target, self.log.emit, self.progress.emit, self.cancel_event.is_set,
            )
            stats.update(total=len(rows), pasta=str(target))
            self.sync_done.emit(stats)
        except SyncCancelled:
            self.sync_failed.emit("Sincronização cancelada. Os PDFs já gerados ficaram guardados.")
        except NotLoggedIn as exc:
            if self.cancel_event.is_set():  # cancelado ou a fechar: não mostrar login
                self.sync_failed.emit("Sincronização cancelada. Os PDFs já gerados ficaram guardados.")
                return
            if self.session.is_open:
                self.session.show_login()
            if self.session.is_open:  # show_login pode ter detetado o Chrome fechado
                self.needs_login.emit(str(exc))
            else:
                self.sync_failed.emit(str(exc))
        except Exception as exc:  # noqa: BLE001
            self.log.emit(traceback.format_exc())
            self.sync_failed.emit(f"Erro na sincronização:\n{exc}")


class MainWindow(QMainWindow):
    """Fluxo: o utilizador escolhe tipo, período e pasta → clica em «Entrar na AT e
    descarregar» → o Chrome abre no login → depois do login o Chrome minimiza e o
    progresso segue nesta janela."""

    def __init__(self):
        super().__init__()
        self.setWindowTitle("WebFaturas")
        self.resize(820, 700)
        self.pending_sync = False  # clicou no botão e está à espera do login
        self.logged_in = False     # último estado conhecido da sessão
        # Depois de uma sessão perdida, só aceitar 'logado' depois de ver 'não logado'
        # (senão a deteção pelo endereço relançava o sync em ciclo).
        self.awaiting_logout = False
        self.relogin_count = 0
        self.syncing = False
        self.closing = False
        self.force_close = False
        self.current_start = None
        self.current_end = None
        # Preferências e data da última sincronização sem erros (registo do Windows, HKCU).
        self.settings = QSettings("WebFaturas", "WebFaturas")

        # ---- worker (thread Python própria para o Playwright)
        self.worker = PortalWorker()
        self.worker.stopped.connect(self.close)
        self.worker.status.connect(self.set_status)
        self.worker.log.connect(self.append_log)
        self.worker.opened.connect(self.on_opened)
        self.worker.login_state.connect(self.on_login_state)
        self.worker.progress.connect(self.on_progress)
        self.worker.sync_done.connect(self.on_sync_done)
        self.worker.sync_failed.connect(self.on_sync_failed)
        self.worker.needs_login.connect(self.on_needs_login)

        self.login_timer = QTimer(self)
        self.login_timer.setInterval(2000)
        self.login_timer.timeout.connect(self.worker.check_login)

        # ---- UI
        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(10)

        title = QLabel("WebFaturas")
        title.setStyleSheet("font-size: 28px; font-weight: 700;")
        subtitle = QLabel("Descarrega os PDFs de Faturas e Recibos (Portal das Finanças)")
        subtitle.setStyleSheet("color: #98a2b3; font-size: 13px;")
        layout.addWidget(title)
        layout.addWidget(subtitle)
        layout.addSpacing(6)

        # 1) o que descarregar
        form = QGridLayout()
        form.setHorizontalSpacing(10)
        self.kind = QComboBox()
        for key, cfg in KINDS.items():
            self.kind.addItem(cfg["label"], key)
        self.start = QDateEdit(self._default_start())
        self.end = QDateEdit(QDate.currentDate())
        for widget in (self.start, self.end):
            widget.setCalendarPopup(True)
            widget.setDisplayFormat("dd/MM/yyyy")
        self.out_dir = QLineEdit(str(self.settings.value("out_dir", str(default_output_dir()))))
        saved_kind = self.kind.findData(self.settings.value("kind", "adquirente"))
        if saved_kind >= 0:
            self.kind.setCurrentIndex(saved_kind)
        self.out_dir.editingFinished.connect(lambda: self.settings.setValue("out_dir", self.out_dir.text()))
        self.kind.currentIndexChanged.connect(lambda _i: self.settings.setValue("kind", self.kind.currentData()))
        self.browse_btn = browse = QPushButton("Escolher…")
        browse.clicked.connect(self.choose_dir)

        form.addWidget(QLabel("Tipo"), 0, 0)
        form.addWidget(self.kind, 0, 1, 1, 3)
        form.addWidget(QLabel("De"), 1, 0)
        form.addWidget(self.start, 1, 1)
        form.addWidget(QLabel("Até"), 1, 2)
        form.addWidget(self.end, 1, 3)
        form.addWidget(QLabel("Pasta"), 2, 0)
        dir_row = QHBoxLayout()
        dir_row.addWidget(self.out_dir)
        dir_row.addWidget(browse)
        form.addLayout(dir_row, 2, 1, 1, 3)
        layout.addLayout(form)

        # 2) um só botão: abre o Chrome no login e, depois do login, descarrega
        self.go_btn = QPushButton("Entrar na AT e descarregar")
        self.go_btn.setMinimumHeight(48)
        self.go_btn.setStyleSheet(
            "QPushButton { background: #1570ef; color: white; font-size: 15px; font-weight: 600;"
            " border: none; border-radius: 8px; }"
            "QPushButton:hover { background: #175cd3; }"
            "QPushButton:disabled { background: #84adf0; color: #eef4ff; }"
        )
        self.go_btn.clicked.connect(self.go)
        layout.addWidget(self.go_btn)

        # 3) acompanhar
        panel = QFrame()
        panel.setObjectName("statusPanel")
        panel.setStyleSheet(
            "#statusPanel { background: #f2f4f7; border-radius: 10px; }"
            "#statusPanel QLabel { color: #101828; font-size: 13px; padding: 10px; }"
        )
        panel_layout = QVBoxLayout(panel)
        self.status = QLabel("Escolhe o período e a pasta e clica em «Entrar na AT e descarregar».")
        self.status.setWordWrap(True)
        panel_layout.addWidget(self.status)
        layout.addWidget(panel)

        buttons = QHBoxLayout()
        self.cancel_btn = QPushButton("Cancelar")
        self.cancel_btn.setMinimumHeight(36)
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self.cancel_sync)
        self.folder_btn = QPushButton("Abrir pasta")
        self.folder_btn.setMinimumHeight(36)
        self.folder_btn.clicked.connect(self.open_folder)
        buttons.addWidget(self.cancel_btn)
        buttons.addWidget(self.folder_btn)
        layout.addLayout(buttons)

        self.progress_bar = QProgressBar()
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        self.log_box = QPlainTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setPlaceholderText("Registo da sincronização…")
        layout.addWidget(self.log_box, 1)

        note = QLabel(
            "Fonte: Portal das Finanças › Faturas e Recibos › Consultar. Cada PDF é o documento "
            "original (o mesmo do botão Imprimir). PDFs já descarregados são saltados. "
            "O período começa sozinho 7 dias antes da última sincronização sem erros."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: #98a2b3; font-size: 12px;")
        layout.addWidget(note)
        self.setCentralWidget(central)

    def _last_ok(self):
        """Data até onde tudo já foi sincronizado sem erros (ou None)."""
        value = QDate.fromString(str(self.settings.value("last_ok_end", "")), "yyyy-MM-dd")
        if value.isValid() and value.toPython() <= date.today():
            return value.toPython()
        return None

    def _coverage_anchor(self) -> date:
        """Onde tem de começar uma sincronização para não deixar buracos."""
        last_ok = self._last_ok()
        return last_ok if last_ok else date(date.today().year, 1, 1)

    def _default_start(self) -> QDate:
        """1.ª vez: desde 1 de janeiro. Depois: 7 dias antes da última sincronização
        sem erros (apanha documentos emitidos com data anterior mas lançados tarde)."""
        last_ok = self._last_ok()
        if last_ok:
            start = last_ok - timedelta(days=7)
            return QDate(start.year, start.month, start.day)
        return QDate(date.today().year, 1, 1)

    # ------------------------------------------------------------------ slots UI
    @Slot(str)
    def set_status(self, text):
        self.status.setText(text)

    @Slot(str)
    def append_log(self, text):
        self.log_box.appendPlainText(text)
        _write_log(text + "\n")

    def _dates_ok(self) -> bool:
        if self.start.date() > self.end.date():
            self.set_status("Datas inválidas: «De» é depois de «Até».")
            return False
        return True

    def go(self):
        """Botão principal: abre o Chrome no login (ou reaproveita a sessão) e fica à
        espera do login para descarregar."""
        if self.syncing or self.pending_sync or not self._dates_ok():
            return
        self.settings.setValue("out_dir", self.out_dir.text())
        self.pending_sync = True
        self.awaiting_logout = False
        self.relogin_count = 0
        self._set_busy(True)
        if self.logged_in and self.login_timer.isActive():
            self._start_pending()  # sessão já aberta: descarrega logo
        else:
            self.worker.open_portal()

    def _set_busy(self, busy: bool):
        """Enquanto espera o login ou descarrega, o formulário fica bloqueado: o que se
        descarrega é o que estava escolhido quando se clicou no botão."""
        for widget in (self.kind, self.start, self.end, self.out_dir, self.browse_btn, self.go_btn):
            widget.setEnabled(not busy)
        self.cancel_btn.setEnabled(busy)

    def _start_pending(self):
        self.pending_sync = False
        if not self.start_sync():
            self._set_busy(False)

    def _bring_to_front(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    @Slot(bool)
    def on_opened(self, ok):
        if self.closing:
            return
        if ok:
            if not self.login_timer.isActive():
                self.login_timer.start()
            return
        # Chrome fechado (pelo utilizador ou por erro ao abrir)
        self.login_timer.stop()
        self.logged_in = False
        self.awaiting_logout = False
        if not self.syncing:
            self.pending_sync = False
            self._set_busy(False)
            self.set_status("A janela do Chrome foi fechada. Clica em «Entrar na AT e descarregar» para voltar a entrar.")

    @Slot(bool)
    def on_login_state(self, logged):
        self.logged_in = logged
        if self.awaiting_logout:
            if not logged:
                self.awaiting_logout = False  # a página de login já está à vista
            return
        if logged and self.pending_sync and not self.syncing and not self.closing:
            self._start_pending()

    def choose_dir(self):
        path = QFileDialog.getExistingDirectory(self, "Pasta para guardar os PDFs", self.out_dir.text())
        if path:
            self.out_dir.setText(path)
            self.settings.setValue("out_dir", path)  # setText não emite editingFinished

    def open_folder(self):
        path = Path(self.out_dir.text())
        path.mkdir(parents=True, exist_ok=True)
        os.startfile(str(path))  # noqa: S606 — Windows only

    def start_sync(self) -> bool:
        """Devolve True se a sincronização arrancou."""
        if self.syncing or not self._dates_ok():
            return False
        start, end = self.start.date().toPython(), self.end.date().toPython()
        self.syncing = True
        self.current_start = start
        self.current_end = end
        self.worker.cancel_event.clear()
        self._set_busy(True)
        self.progress_bar.setValue(0)
        self.set_status("Login feito. A descarregar… (o Chrome fica minimizado, acompanha aqui)")
        self.append_log(f"--- Sincronização {start:%d/%m/%Y} → {end:%d/%m/%Y}")
        self.worker.sync(self.kind.currentData(), start.isoformat(), end.isoformat(), self.out_dir.text())
        self._bring_to_front()
        return True

    def cancel_sync(self):
        if self.pending_sync and not self.syncing:
            # ainda à espera do login: só desiste
            self.pending_sync = False
            self.awaiting_logout = False
            self._set_busy(False)
            self.set_status("Cancelado. Clica em «Entrar na AT e descarregar» quando quiseres.")
            return
        self.worker.cancel_event.set()
        self.cancel_btn.setEnabled(False)
        self.set_status("A cancelar…")

    @Slot(str)
    def on_needs_login(self, message):
        """Sessão expirou a meio: o Chrome voltou a aparecer; depois do novo login continua."""
        self.append_log(message)
        if self.worker.cancel_event.is_set() or self.closing:
            self._sync_finished()
            self.set_status("Cancelado. Os PDFs já descarregados ficaram guardados.")
            return
        self.relogin_count += 1
        if self.relogin_count >= 3:
            self._sync_finished()
            self.set_status("O Portal continua a recusar a sessão. Fecha o Chrome, abre outra vez e tenta de novo.")
            QMessageBox.warning(self, "WebFaturas", message)
            return
        self.syncing = False
        self.logged_in = False
        self.pending_sync = True
        self.awaiting_logout = True
        self._set_busy(True)
        self.set_status("A sessão da AT expirou. Faz login outra vez na janela do Chrome; "
                        "a app continua sozinha (os PDFs já descarregados ficam).")

    @Slot(int, int)
    def on_progress(self, done, total):
        self.progress_bar.setMaximum(max(total, 1))
        self.progress_bar.setValue(done)

    def _sync_finished(self):
        self.syncing = False
        self.pending_sync = False
        self.awaiting_logout = False
        self._set_busy(False)

    @Slot(dict)
    def on_sync_done(self, stats):
        self._sync_finished()
        if stats["total"] == 0:
            msg = "Nenhum documento em Faturas e Recibos para esse período."
        else:
            msg = (f"Concluído: {stats['total']} documento(s), {stats['novos']} PDF(s) novo(s), "
                   f"{stats['existentes']} já existia(m), {stats['erros']} erro(s).")
        self.set_status(msg)
        self.append_log(msg + f"\nPasta: {stats['pasta']}")
        # Só avança a data se: sem erros (senão os falhados ficavam fora do próximo período)
        # e o período começou antes do que já estava coberto (senão ficava um buraco).
        if stats["erros"] == 0 and self.current_end and self.current_start <= self._coverage_anchor():
            new_end = min(self.current_end, date.today())
            prev = self._last_ok()
            if prev is None or new_end > prev:
                self.settings.setValue("last_ok_end", new_end.isoformat())
            self.start.setDate(self._default_start())
        if stats["novos"] and not self.closing:
            folder = Path(stats["pasta"])
            try:
                if folder.is_dir():
                    os.startfile(str(folder))  # noqa: S606 — Windows only
            except OSError:
                pass

    @Slot(str)
    def on_sync_failed(self, message):
        self._sync_finished()
        self.set_status(message.splitlines()[0])
        self.append_log(message)
        if not self.closing:
            QMessageBox.warning(self, "WebFaturas", message)

    def closeEvent(self, event):
        # Só fecha depois de a thread do Playwright fechar o Chromium (senão fica
        # órfão). worker.stopped chama close() outra vez e aí já aceitamos.
        if self.worker.is_running() and not self.force_close:
            if not self.closing:
                self.closing = True
                self.login_timer.stop()
                self.worker.cancel_event.set()
                self.setEnabled(False)
                self.set_status("A terminar… (a fechar o navegador)")
                self.worker.shutdown()
                # Se o Chromium encravar, fecha na mesma ao fim de 20 s (a thread é daemon).
                QTimer.singleShot(20000, self._force_close)
            event.ignore()
            return
        event.accept()

    def _force_close(self):
        self.force_close = True
        self.close()


_LOG_FILE = None
_LOG_LOCK = threading.Lock()


def _write_log(text: str) -> None:
    if not _LOG_FILE:
        return
    with _LOG_LOCK:
        try:
            _LOG_FILE.write(text)
        except (OSError, ValueError):
            pass


def _setup_crash_log():
    """Erros (incluindo crashes nativos) vão para %LOCALAPPDATA%\\WebFaturas\\webfaturas.log,
    porque o .exe não tem consola."""
    global _LOG_FILE
    path = app_data_dir() / "webfaturas.log"
    _LOG_FILE = open(path, "a", encoding="utf-8", buffering=1)  # noqa: SIM115 — aberto toda a vida da app
    _LOG_FILE.write(f"\n===== arranque {datetime.now():%Y-%m-%d %H:%M:%S} =====\n")
    faulthandler.enable(_LOG_FILE)

    def hook(exc_type, exc, tb):
        _write_log("".join(traceback.format_exception(exc_type, exc, tb)))
        sys.__excepthook__(exc_type, exc, tb)

    sys.excepthook = hook
    threading.excepthook = lambda args: hook(args.exc_type, args.exc_value, args.exc_traceback)


def main():
    _setup_crash_log()
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    window = MainWindow()
    window.show()
    sys.exit(app.exec())

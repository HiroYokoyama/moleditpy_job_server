from ._qt_callbacks import connect_queued
from ..history import FINE_SECONDS, TIERS, thin
from .meters import DEFAULT_SPAN, LONG_SPANS, SERIES_COLORS, SPANS, Gauge, Trend, percent
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from collections import deque
from html import escape
from urllib.parse import urlsplit
from urllib.error import URLError
from datetime import datetime
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QRunnable, QThreadPool, QTimer, Signal, Qt
from PySide6.QtGui import QIcon, QAction, QBrush, QColor
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QGridLayout,
    QMenu,
    QPlainTextEdit,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QInputDialog,
    QStatusBar,
    QMessageBox,
    QMenuBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QAbstractItemView,
    QTabWidget,
    QToolButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .. import PLUGIN_VERSION
from ..auth import device_origin
from ..client import ClientError, JobServerClient
from .units import STORAGE_HELP, GBSpinBox, FocusSpinBox, byte_size, gb
from .network import LanAddressList
from .gui_log import LOG, attach as attach_gui_log, thread_stack
from ..schemas import NOTE_MAX
from ..gpus import count as pc_gpus
from ..settings import (
    Settings,
    normalize_theme_color,
    pc_description,
    pc_resources,
    pc_size_label,
)
from .theme import build_palette, build_stylesheet, derive_background_tokens


#: Seconds a worker call may run before the window gives up on it. Its requests
#: time out after 3 s each, so only a call that is truly stuck gets this far.
STUCK_SECONDS = 60
#: Seconds a call may wait for the worker thread to pick it up. Calls run one
#: at a time, so the thread is idle whenever one is queued; past this the pool
#: is not starting work at all.
START_SECONDS = 10
#: Seconds a returned call's result may take to reach the window through its
#: queued signal before the refresh timer delivers it instead.
DELIVERY_SECONDS = 2


class Signals(QObject):
    finished = Signal(object)
    failed = Signal(str)


class StatusMessage(QLabel):
    """One line of the status bar: a long or multi-line message is cut to one
    line and shown whole as the tooltip, so it never resizes the window."""

    def __init__(self):
        super().__init__("")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

    def setText(self, text):
        super().setText(" ".join(str(text).split()))
        self.setToolTip(text)


def failure_text(exc):
    """What a failed call says, never blank: a bare timeout's str() is only "timed out"."""
    text = str(exc).strip()
    name = type(exc).__name__
    return f"{name}: {text}" if text and name not in text else (text or name)


class Task(QRunnable):
    def __init__(self, call, label=""):
        super().__init__()
        self.call, self.signals = call, Signals()
        self.label = label or getattr(call, "__qualname__", repr(call))
        self.queued = time.monotonic()
        self.started = None  # monotonic time the worker began, None while queued
        self.ended = None  # monotonic time the call returned or raised
        # ("finished", value) or ("failed", message), kept so the window can
        # still collect it if the queued signal carrying it never arrives.
        self.outcome = None
        self.thread_ident = None
        self.abandoned = False
        # Taken by whichever thread runs the call, so a call handed to a
        # second thread after the pool failed to start it never runs twice.
        self._claim = threading.Lock()

    def run(self):
        if not self._claim.acquire(blocking=False):
            return
        self.thread_ident = threading.get_ident()
        self.started = time.monotonic()
        try:
            result = self.call()
        except BaseException as exc:  # noqa: BLE001 - the window must hear of every end
            LOG.warning(
                "Task %s failed after %.1f s: %s",
                self.label,
                time.monotonic() - self.started,
                failure_text(exc),
                exc_info=not isinstance(exc, (OSError, ClientError, ValueError)),
            )
            message = str(exc) or type(exc).__name__
            # ended first: the window reads outcome from another thread.
            self.ended = time.monotonic()
            self.outcome = ("failed", message)
            self.signals.failed.emit(message)
            return
        self.ended = time.monotonic()
        self.outcome = ("finished", result)
        self.signals.finished.emit(result)


# Past a limit, such as CPU use beyond every core into hyper-threads: beyond red.
PAST_LIMIT = "#7b1fa2"

#: Banner colours per server status: indicator dot and a translucent tint that
#: reads on both light and dark palettes.
STATUS_COLORS = {
    "online": ("#2e7d32", "rgba(46, 125, 50, 0.14)"),
    "warning": ("#e08600", "rgba(224, 134, 0, 0.16)"),
    "offline": ("#c62828", "rgba(198, 40, 40, 0.14)"),
    "unknown": ("#757575", "rgba(117, 117, 117, 0.14)"),
}

#: Job state colours in the queue table.
#: A calculation that keeps every core busy reads a little over the core line
#: (the OS and the GUI use some too), and that is still just "full", not "past it".
OVER_LIMIT_MARGIN = 10


def past_limit(limit):
    """The whole-PC CPU share above which a reading is purple; never for no limit."""
    return 101 if limit is None else min(limit + OVER_LIMIT_MARGIN, 100)


STATE_COLORS = {
    "HELD": "#757575",
    "RUNNING": "#2e7d32",
    "PENDING": "#e08600",
    "QUEUED": "#e08600",
    "BLOCKED": "#e08600",
    "FAILED": "#c62828",
    "CANCELLED": "#757575",
    "CANCELED": "#757575",
}


TERMINAL_STATES = {"DONE", "FAILED", "CANCELLED", "CANCELED", "LOST"}

#: The job table's columns, left to right. Code finds a column by name, so
#: adding one does not shift what another reads.
JOB_COLUMNS = (
    "No.",
    "Name",
    "Owner",
    "State",
    "Priority",
    "Reserved",
    "Disk",
    "Elapsed",
    "Note",
    "Submitted",
    "Started",
    "Job ID",
)
JOB_COLUMN = {name: index for index, name in enumerate(JOB_COLUMNS)}
#: Item data role holding the value a column sorts by, when its text would sort wrongly.
SORT_ROLE = Qt.ItemDataRole.UserRole + 1


class Sortable(str):
    """A table cell's text that sorts by ``key`` instead, such as "1.5 GiB" by its bytes."""

    def __new__(cls, text, key):
        value = super().__new__(cls, text)
        value.key = key
        return value


class SortItem(QTableWidgetItem):
    """Sorts by SORT_ROLE when both cells have one; a cell without one sorts as larger."""

    def __lt__(self, other):
        mine, theirs = self.data(SORT_ROLE), other.data(SORT_ROLE)
        if mine is not None and theirs is not None:
            return mine < theirs
        if mine is not None or theirs is not None:
            return mine is not None
        return self.text().casefold() < other.text().casefold()


def note_cell(note):
    """A note in one table cell: its first line; the whole note is the tooltip."""
    text = (note or "").strip()
    return text.splitlines()[0] if text else ""


def elapsed_seconds(job, now):
    started, ended = job.get("started_at"), job.get("ended_at")
    if not isinstance(started, (int, float)) or isinstance(started, bool):
        return None
    end = ended if isinstance(ended, (int, float)) and not isinstance(ended, bool) else now
    return max(0, int(end - started))


def started_key(job):
    started = job.get("started_at")
    return started if isinstance(started, (int, float)) and not isinstance(started, bool) else None


def reserved_key(job):
    resources = (job.get("spec") or {}).get("resources") or {}
    cores = resources.get("cpus_per_task")
    if not isinstance(cores, int) or isinstance(cores, bool):
        return None
    memory = resources.get("memory_mb")
    return (
        cores,
        memory if isinstance(memory, (int, float)) and not isinstance(memory, bool) else 0,
    )


def number_key(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def reserved_text(job):
    """What a job takes from the budget, such as "4 cores · 8.0 GiB"."""
    resources = (job.get("spec") or {}).get("resources") or {}
    cores = resources.get("cpus_per_task")
    if not isinstance(cores, int) or isinstance(cores, bool):
        return "—"
    gpus = resources.get("gpus")
    # Named only when the job asks for GPUs, so other rows read as before.
    gpu = f" · {gpus} GPU{'' if gpus == 1 else 's'}" if isinstance(gpus, int) and gpus > 0 else ""
    return f"{cores} core{'' if cores == 1 else 's'} · {gb(resources.get('memory_mb'))} GiB{gpu}"


def elapsed_text(job, now):
    """How long a job has run, or ran; "—" for one that has not started.

    Whole minutes only: a finer clock would change the row at every refresh,
    and an unchanged table is left alone.
    """
    started, ended = job.get("started_at"), job.get("ended_at")
    if not isinstance(started, (int, float)) or isinstance(started, bool):
        return "—"
    end = ended if isinstance(ended, (int, float)) and not isinstance(ended, bool) else now
    minutes = max(0, int(end - started)) // 60
    if minutes < 1:
        return "< 1 min"
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes:02d} min"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h"


JOB_PAGE = 100
EVENT_LIMIT = 200
#: The queue filter's choices and the job states each one shows.
JOB_FILTERS = {
    "Running and waiting": {"RUNNING", "PENDING", "QUEUED", "BLOCKED", "HELD", "UPLOADING"},
    "All jobs": None,
    "Running": {"RUNNING"},
    "Waiting": {"PENDING", "QUEUED", "BLOCKED", "HELD", "UPLOADING"},
    "Finished": {"DONE"},
    "Failed or cancelled": {"FAILED", "CANCELLED", "CANCELED", "LOST"},
}
FILE_MANAGER = "File Explorer" if os.name == "nt" else "the file manager"


class Dashboard(QDialog):
    def __init__(self, parent=None, config=None):
        super().__init__(parent)
        self.setWindowTitle(f"Job Server v{PLUGIN_VERSION}")
        self.setWindowIcon(QIcon(str(Path(__file__).resolve().parents[1] / "web" / "icon.png")))
        self.resize(1000, 780)
        # A control panel, not a question: it stays open beside MoleditPy
        # and the jobs it watches, so it is a modeless window with the
        # usual minimise/maximise buttons, and it can go full screen
        # (View menu, F11). The Window type, not Dialog: on Windows a
        # dialog with a maximise button gets its close button greyed out.
        self.setModal(False)
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowMaximizeButtonHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        self.config = Path(config) if config else Settings().root / "settings.json"
        if self.config.exists():
            self.settings = Settings.load(self.config)
        else:
            cpus, memory_mb = pc_resources()
            self.settings = Settings(cpus=cpus, memory_mb=memory_mb)
        self.client = JobServerClient(
            f"http://127.0.0.1:{self.settings.port}",
            self.settings.root / "identity" / "admin-device.key",
            timeout=3,
        )
        attach_gui_log(self.settings.root / "logs")
        LOG.info("Job Server window %s opened (pid %d)", PLUGIN_VERSION, os.getpid())
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        # Set once the pool fails to start a call: from then on each call
        # gets its own daemon thread.
        self._own_threads = False
        self._tasks = set()
        self._current_task = None
        self._refresh_failures = 0
        self.busy = False
        self._pending_tasks = deque()
        self._pending_lifecycle = set()
        self._lifecycle_running = False
        # A save changed the file under a running daemon and no start followed.
        self._unapplied = False
        self.setup_dialog = None
        self._setup_checked = False
        self.detail_dialog = None
        self.history_rows = deque()
        self.span = DEFAULT_SPAN
        # Until a span button is clicked, the lines widen with the time the window
        # has been open, so a dashboard left running shows the whole stretch.
        self._span_chosen = False
        self._opened = time.monotonic()
        self._thinned = 0.0
        self.job_records = {}
        self.usernames = {}
        self.user_records = {}
        self.device_records = {}
        self.me = None
        self.own_device = None
        self.job_page = 0
        self._initial_palette = self.palette()
        self._theme_color = self.settings.theme_color
        self._theme_tokens = None
        layout = QVBoxLayout(self)
        self.menu_bar = QMenuBar(self)
        layout.setMenuBar(self.menu_bar)
        self._menus()
        # The banner shows the server state, and the setup wizard and the docs
        # carry the exposure warning. The status bar at the foot answers what
        # the user just did, on every tab, and never moves the tabs.
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        self.status_bar = QStatusBar(self)
        self.status_bar.setSizeGripEnabled(False)
        self.status_bar.setStyleSheet("QStatusBar { border-top: 1px solid palette(mid); }")
        self.message = StatusMessage()
        self.status_bar.addWidget(self.message, 1)
        self.status_bar.setFixedHeight(self.status_bar.sizeHint().height())
        layout.addWidget(self.status_bar)
        self._dashboard()
        self._users()
        self._activity()
        self._settings()
        self._apply_theme(self._theme_color)
        self.tabs.currentChanged.connect(lambda _: self._refresh_activity())
        self.timer = QTimer(self)
        self.timer.setInterval(3000)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()

    def _menus(self):
        def action(menu, text, callback):
            item = QAction(text, self)
            item.triggered.connect(callback)
            menu.addAction(item)
            return item

        files = self.menu_bar.addMenu("File")
        action(files, "Setup guide...", self.open_setup)
        files.addSeparator()
        action(files, "Open Web UI", self.open_web_ui)
        action(files, "Open Logs...", self.open_logs)
        files.addSeparator()
        action(files, "Close", self.close)
        server = self.menu_bar.addMenu("Server")
        self.start_action = action(server, "Start", self.start_daemon)
        self.stop_action = action(server, "Stop (preserve jobs)", self.stop_daemon)
        self.restart_action = action(server, "Restart", self.restart_daemon)
        server.addSeparator()
        action(server, "Refresh", self.refresh)
        action(server, "Copy connection addresses", self.copy_connection_addresses)
        action(
            server,
            "Copy Tailscale Serve command",
            lambda: QApplication.clipboard().setText(
                f"tailscale serve --bg http://127.0.0.1:{self.settings.port}"
            ),
        )
        view = self.menu_bar.addMenu("View")
        self.fullscreen_action = action(view, "Full screen", self.toggle_fullscreen)
        self.fullscreen_action.setCheckable(True)
        self.fullscreen_action.setShortcut("F11")
        view.addSeparator()
        self.theme_color_action = action(view, "Background color...", self.choose_theme_color)
        self.reset_theme_color_action = action(
            view, "Reset background color", self.reset_theme_color
        )
        account = self.menu_bar.addMenu("Account")
        self.sign_in_action = action(account, "Sign in / register device...", self.sign_in)
        self.change_password_action = action(account, "Change my password...", self.change_password)
        account.addSeparator()
        action(account, "Create initial administrator...", self.bootstrap)
        self.add_user_action = action(account, "Add user or administrator...", self.add_user)
        self.reset_password_action = action(
            account, "Reset selected user's password...", self.reset_password
        )
        self.toggle_user_action = action(account, "Disable selected user...", self.toggle_user)
        self.toggle_role_action = action(
            account, "Make selected user an administrator...", self.toggle_role
        )
        self.delete_user_action = action(account, "Delete selected user...", self.delete_user)
        self.copy_user_action = action(account, "Copy username", self.copy_username)
        account.addSeparator()
        self.revoke_device_action = action(account, "Revoke selected device...", self.revoke_device)
        self.copy_device_action = action(account, "Copy device ID", self.copy_device_id)
        queue = self.menu_bar.addMenu("Queue")
        action(queue, "Pause queue", lambda: self.pause(True))
        action(queue, "Resume queue", lambda: self.pause(False))
        queue.addSeparator()
        self.detail_action = action(queue, "Job details...", self.open_job_details)
        self.folder_action = action(
            queue, f"Open job folder in {FILE_MANAGER}", self.open_job_folder
        )
        self.copy_job_action = action(queue, "Copy job ID", self.copy_job_id)
        queue.addSeparator()
        self.note_action = action(queue, "Edit note...", self.edit_note)
        self.priority_action = action(queue, "Set priority...", self.set_priority)
        self.resources_action = action(
            queue, "Change reserved cores and memory...", self.change_resources
        )
        self.dependency_action = action(
            queue, "Change dependency (after job)...", self.change_dependency
        )
        self.hold_action = action(queue, "Hold (keep from starting)", lambda: self.hold(True))
        self.release_action = action(queue, "Release hold", lambda: self.hold(False))
        self.force_action = action(
            queue, "Force run, ignoring budget...", lambda: self.force_run(True)
        )
        self.unforce_action = action(
            queue, "Cancel force-run request", lambda: self.force_run(False)
        )
        self.owner_action = action(queue, "Change owner...", self.change_owner)
        self.cancel_action = action(queue, "Cancel selected job...", self.cancel)
        self.lost_action = action(queue, "Mark stuck job as lost...", self.mark_lost)
        queue.addSeparator()
        self.records_action = action(
            queue, "Write job records to job folders...", self.write_job_records
        )
        help_menu = self.menu_bar.addMenu("Help")
        action(help_menu, "About Job Server...", self.show_about)

    def toggle_fullscreen(self):
        """Full screen and back (View menu or F11; Esc leaves full screen)."""
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()
        self.fullscreen_action.setChecked(self.isFullScreen())

    def _apply_theme(self, color):
        """Apply *color* (#RRGGBB) as the dashboard background, or restore default on ``""``."""
        color = normalize_theme_color(color or "")
        if color:
            tokens = derive_background_tokens(color)
            self._theme_tokens = tokens
            self.setPalette(build_palette(tokens, self._initial_palette))
            self.setStyleSheet(build_stylesheet(tokens))
            veil = QColor(str(tokens["card"]))
            swatch_color = color
            swatch_border = str(tokens["border"])
        else:
            self._theme_tokens = None
            self.setStyleSheet("")
            self.setPalette(self._initial_palette)
            if getattr(self, "status_bar", None) is not None:
                self.status_bar.setStyleSheet("QStatusBar { border-top: 1px solid palette(mid); }")
            veil = self._initial_palette.window().color()
            swatch_color = veil.name()
            swatch_border = "#8a8a8a"
        for value in getattr(self, "metric_values", {}).values():
            value.setStyleSheet(
                f"background: rgba({veil.red()}, {veil.green()}, {veil.blue()}, 0.78);"
                " border-radius: 4px; padding: 0 5px 1px 2px;"
            )
        for widget in (
            *getattr(self, "metric_trends", {}).values(),
            *getattr(self, "metric_bars", {}).values(),
        ):
            widget.update()
        if getattr(self, "reset_theme_color_action", None) is not None:
            self.reset_theme_color_action.setEnabled(bool(color))
        if getattr(self, "reset_theme_button", None) is not None:
            self.reset_theme_button.setEnabled(bool(color))
        if getattr(self, "theme_color_label", None) is not None:
            self.theme_color_label.setText(color or "Default")
        if getattr(self, "theme_swatch", None) is not None:
            self.theme_swatch.setStyleSheet(
                f"background-color: {swatch_color}; border: 1px solid {swatch_border};"
                " border-radius: 4px;"
            )
        if getattr(self, "description_label", None) is not None:
            self._refresh_description_label()

    def _refresh_description_label(self):
        muted = (
            str(self._theme_tokens["muted"])
            if getattr(self, "_theme_tokens", None) is not None
            else "#6e7681"
        )
        label = escape(pc_description(), quote=False)
        if self.settings.description:
            note = escape(self.settings.description, quote=False)
            label += f' <span style="color: {muted};">{note}</span>'
        self.description_label.setText(label)

    def set_theme_color(self, color):
        """Set and persist the dashboard background color (or ``""`` for default)."""
        normalized = normalize_theme_color(color or "")
        self._theme_color = normalized
        self._apply_theme(normalized)
        self.settings = replace(self.settings, theme_color=normalized)
        if getattr(self, "config", None) is not None and self.config.exists():
            try:
                on_disk = Settings.load(self.config)
                replace(on_disk, theme_color=normalized).save(self.config)
            except (OSError, ValueError):
                LOG.warning("Could not persist theme_color to %s", self.config, exc_info=True)
        if getattr(self, "message", None) is not None:
            self.message.setText(
                f"Background color set to {normalized}."
                if normalized
                else "Background color reset to default."
            )

    def choose_theme_color(self):
        """Open a color picker with live background preview; cancel restores the previous color."""
        previous = getattr(self, "_theme_color", "")
        initial = (
            QColor(previous)
            if previous
            else self._initial_palette.window().color()
        )
        dialog = QColorDialog(initial, self)
        dialog.setWindowTitle("Choose background color")
        dialog.currentColorChanged.connect(
            lambda current: self._apply_theme(current.name()) if current.isValid() else None
        )
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.selectedColor().isValid():
            self.set_theme_color(dialog.selectedColor().name())
        else:
            self._apply_theme(previous)

    def reset_theme_color(self):
        """Restore the default system background color."""
        self.set_theme_color("")

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_F11:
            self.toggle_fullscreen()
            return
        if event.key() == Qt.Key.Key_Escape and self.isFullScreen():
            # Esc is also a dialog's close key; in full screen it only
            # leaves full screen, so a stray Esc never closes the window
            # out from under the jobs it is watching.
            self.toggle_fullscreen()
            return
        super().keyPressEvent(event)

    def copy_connection_addresses(self):
        urls = self.settings.connection_urls or [f"http://127.0.0.1:{self.settings.port}"]
        QApplication.clipboard().setText("\n".join(urls))
        self.message.setText(f"Copied {len(urls)} connection address(es). No credentials included.")

    def open_logs(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        directory = self.settings.root / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))

    def show_about(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("About Job Server")
        layout = QVBoxLayout(dialog)
        icon = QLabel()
        icon.setPixmap(self.windowIcon().pixmap(64, 64))
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(icon)
        title = QLabel(f"Job Server v{PLUGIN_VERSION}")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        font = title.font()
        font.setBold(True)
        title.setFont(font)
        layout.addWidget(title)
        about = QLabel("Runs queued calculations on this PC for MoleditPy Job Manager clients.")
        about.setWordWrap(True)
        about.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(about)
        link = QLabel(
            '<a href="https://github.com/HiroYokoyama/moleditpy_job_server">'
            "github.com/HiroYokoyama/moleditpy_job_server</a>"
        )
        link.setOpenExternalLinks(True)
        link.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(link)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, parent=dialog)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.exec()

    def _dashboard(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(14)
        layout.addWidget(self._status_banner())
        metrics = QGridLayout()
        metrics.setSpacing(12)
        self.metric_values = {}
        self.metric_bars = {}
        self.metric_trends = {}
        self.metric_cards = {}
        self.metrics_grid = metrics
        self.gpu_detail = QLabel("")
        self.gpu_detail.setStyleSheet("color: palette(placeholder-text);")
        for index, (key, title) in enumerate(
            (
                ("running", "Running jobs"),
                ("cpu_usage", "CPU in use now (whole PC)"),
                ("cpu", "CPU cores reserved / budget"),
                ("pending", "Waiting jobs"),
                ("memory_usage", "Memory in use now (whole PC, usable)"),
                ("memory", "Memory reserved / budget"),
                ("gpu_usage", "GPU in use now (all GPUs, a line each)"),
                ("gpu", "GPUs reserved / budget"),
            )
        ):
            card = QGroupBox(title)
            self.metric_cards[key] = card
            card.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
            content = QHBoxLayout(card)
            # The plot runs up behind the figure: the number reads against its own history.
            column = QGridLayout()
            value = QLabel("—")
            value.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            # A veil in the card's own colour keeps the figure readable where the line crosses it.
            veil = value.palette().window().color()
            value.setStyleSheet(
                f"background: rgba({veil.red()}, {veil.green()}, {veil.blue()}, 0.78);"
                " border-radius: 4px; padding: 0 5px 1px 2px;"
            )
            font = value.font()
            font.setPointSize(font.pointSize() + 6)
            font.setBold(True)
            value.setFont(font)
            self.metric_values[key] = value
            share = key in ("cpu", "memory", "cpu_usage", "memory_usage", "gpu_usage", "gpu")
            # Recent history under each figure, so a spike between glances still shows.
            trend = Trend("%" if share else "", 100 if share else None)
            column.addWidget(trend, 0, 0)
            column.addWidget(value, 0, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            if key == "gpu_usage":
                # The key to the lines, under the graph's time axis.
                column.setVerticalSpacing(12)
                column.addWidget(self.gpu_detail, 1, 0)
                # Its height grows with the GPU count, so the card must too.
                card.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
            self.metric_trends[key] = trend
            if share:
                gauge = Gauge()
                content.addWidget(gauge)
                self.metric_bars[key] = gauge
                self._set_usage(key, None, None)
            else:
                content.addStrut(Gauge().height())  # Count cards line up with dial cards.
            content.addLayout(column, 1)
        self._place_metric_cards(False)
        layout.addLayout(metrics)
        under = QHBoxLayout()
        under.addStretch(1)
        # The span the lines cover; the server keeps the longest, so switching is instant.
        self.span_buttons = QButtonGroup(self)
        for seconds, label in SPANS:
            button = QToolButton()
            button.setText(label)
            button.setCheckable(True)
            button.setChecked((seconds, label) == DEFAULT_SPAN)
            button.setAutoRaise(True)
            button.clicked.connect(lambda _=False, span=(seconds, label): self._choose_span(span))
            self.span_buttons.addButton(button)
            under.addWidget(button)
        # The longest spans, rarely wanted, in a list so the buttons stay few.
        self.long_span = QComboBox()
        self.long_span.addItem("Longer...")
        for _seconds, label in LONG_SPANS:
            self.long_span.addItem(label)
        self.long_span.setToolTip("Server load over days, kept in memory since the server started")
        self.long_span.currentIndexChanged.connect(self._choose_long_span)
        under.addWidget(self.long_span)
        layout.addLayout(under)
        filters = QHBoxLayout()
        self.job_caption = QLabel("Jobs — right-click for actions")
        filters.addWidget(self.job_caption, 1)
        self.job_search = QLineEdit()
        self.job_search.setPlaceholderText("Filter by name, owner or ID")
        self.job_search.setClearButtonEnabled(True)
        self.job_search.setMinimumWidth(210)
        self.job_search.textChanged.connect(lambda _: self._apply_job_filter())
        filters.addWidget(self.job_search)
        self.job_filter = QComboBox()
        self.job_filter.addItems(JOB_FILTERS)
        # What is still to happen is what an administrator opens the queue for;
        # finished and failed jobs are one choice away.
        self.job_filter.setCurrentText("Running and waiting")
        self.job_filter.currentIndexChanged.connect(lambda _: self._apply_job_filter())
        filters.addWidget(self.job_filter)
        self.newer_jobs = QPushButton("Newer")
        self.newer_jobs.clicked.connect(lambda: self._job_page(-1))
        filters.addWidget(self.newer_jobs)
        self.older_jobs = QPushButton("Older")
        self.older_jobs.clicked.connect(lambda: self._job_page(1))
        filters.addWidget(self.older_jobs)
        self.newer_jobs.setEnabled(False)
        self.older_jobs.setEnabled(False)
        layout.addLayout(filters)
        self.jobs = QTableWidget(0, len(JOB_COLUMNS))
        self.jobs.setHorizontalHeaderLabels(list(JOB_COLUMNS))
        self.jobs.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.jobs.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.jobs.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.jobs.verticalHeader().setVisible(False)
        self.jobs.verticalHeader().setDefaultSectionSize(34)
        self._table_layout(self.jobs, (56, 220, 100, 110, 70, 130, 90, 90, 260, 170, 170, 270))
        # Fixed widths the user can drag; a stretched name was squeezed to a few
        # letters once the note column took its share. The table scrolls instead.
        # Click a heading to sort; numbers, sizes and times sort by value. The
        # newest job comes first until the user picks another order.
        self.jobs.setSortingEnabled(True)
        self.jobs.horizontalHeader().setSortIndicatorShown(True)
        self.jobs.sortItems(JOB_COLUMN["No."], Qt.SortOrder.DescendingOrder)
        self.jobs.setShowGrid(False)
        self.jobs.itemSelectionChanged.connect(self._update_job_actions)
        self.jobs.cellDoubleClicked.connect(lambda *_: self.open_job_details())
        self._context_menu(self.jobs)
        self._update_job_actions()
        layout.addWidget(self.jobs)
        self.tabs.addTab(page, "Dashboard")

    def _status_banner(self):
        banner = QFrame()
        banner.setObjectName("statusBanner")
        row = QHBoxLayout(banner)
        row.setContentsMargins(14, 10, 14, 10)
        row.setSpacing(12)
        self.status_dot = QLabel()
        self.status_dot.setFixedSize(16, 16)
        row.addWidget(self.status_dot, 0, Qt.AlignmentFlag.AlignTop)
        text = QVBoxLayout()
        text.setSpacing(2)
        self.connection_status = QLabel()
        font = self.connection_status.font()
        font.setPointSize(font.pointSize() + 4)
        font.setBold(True)
        self.connection_status.setFont(font)
        text.addWidget(self.connection_status)
        self.status_detail = QLabel()
        self.status_detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        text.addWidget(self.status_detail)
        self.description_label = QLabel()
        self.description_label.setWordWrap(True)
        self.description_label.setTextFormat(Qt.TextFormat.RichText)
        self.description_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        text.addWidget(self.description_label)
        # One line, like the status bar: a hint that wrapped grew the banner and
        # moved everything under it each time the server state changed.
        self.resources = StatusMessage()
        text.addWidget(self.resources)
        row.addLayout(text, 1)
        self.status_checked = QLabel()
        row.addWidget(self.status_checked, 0, Qt.AlignmentFlag.AlignTop)
        self.status_banner = banner
        self.set_status("unknown", "Checking server…", "Waiting for the first health check.")
        self.status_checked.clear()
        return banner

    def set_status(self, level, headline, hint, version=None):
        """Show the server state as a coloured banner with its address and next step."""
        dot, tint = STATUS_COLORS[level]
        self.status_level = level
        self.status_banner.setStyleSheet(
            f"#statusBanner {{ background: {tint}; border: 1px solid {dot}; border-radius: 8px; }}"
        )
        self.status_dot.setStyleSheet(f"background: {dot}; border-radius: 8px;")
        self.connection_status.setText(headline)
        address = self.client.url
        if self.settings.connection_urls:
            address += "  ·  Web " + " · ".join(self.settings.connection_urls)
        if version:
            address += "  ·  v" + version
        self.status_detail.setText(address)
        # Which PC this is, in the owner's words where they gave any: the
        # fixed line naming the PC and its OS, then their note in grey.
        self._refresh_description_label()
        self.resources.setText(hint)
        self.status_checked.setText("Checked " + datetime.now().strftime("%H:%M:%S"))

    def _users(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        identity = QHBoxLayout()
        self.account_label = QLabel("Not signed in.")
        identity.addWidget(self.account_label, 1)
        identity.addWidget(
            self._action_button(self.change_password_action, "Change my password...")
        )
        layout.addLayout(identity)
        users_box = QGroupBox("Users — right-click a user for actions")
        users_layout = QVBoxLayout(users_box)
        self.users = QTableWidget(0, 5)
        self.users.setHorizontalHeaderLabels(
            ["Username", "Role", "Status", "Active devices", "Created (local)"]
        )
        self._table_layout(self.users, (230, 110, 90, 100, 200))
        users_layout.addWidget(self.users)
        user_buttons = QHBoxLayout()
        for item, text in (
            (self.add_user_action, "Add user..."),
            (self.reset_password_action, "Reset password..."),
            (self.toggle_user_action, None),
            (self.toggle_role_action, None),
            (self.delete_user_action, "Delete user..."),
        ):
            user_buttons.addWidget(self._action_button(item, text))
        user_buttons.addStretch()
        users_layout.addLayout(user_buttons)
        layout.addWidget(users_box, 1)
        devices_box = QGroupBox("Registered devices — right-click a device for actions")
        devices_layout = QVBoxLayout(devices_box)
        self.devices = QTableWidget(0, 6)
        self.devices.setHorizontalHeaderLabels(
            [
                "Device ID",
                "Username",
                "Status",
                "Last access (local)",
                "Last from",
                "Registered (local)",
            ]
        )
        self._table_layout(self.devices, (270, 130, 130, 200, 220, 200))
        devices_layout.addWidget(self.devices)
        device_buttons = QHBoxLayout()
        device_buttons.addWidget(self._action_button(self.revoke_device_action, "Revoke device..."))
        device_buttons.addStretch()
        devices_layout.addLayout(device_buttons)
        layout.addWidget(devices_box, 1)
        for table in (self.users, self.devices):
            table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
            table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
            table.verticalHeader().setVisible(False)
            table.itemSelectionChanged.connect(self._update_account_actions)
            self._context_menu(table)
        self._update_account_actions()
        # "&&" shows a literal ampersand; a single "&" is taken as a mnemonic.
        self.tabs.addTab(page, "Users && Devices")

    def _action_button(self, item, text=None):
        """A button that follows a menu action's enabled state and, without `text`, its label."""
        button = QPushButton(text or item.text())
        button.clicked.connect(lambda: item.trigger())
        button.setEnabled(item.isEnabled())

        def follow():
            button.setEnabled(item.isEnabled())
            if text is None:
                button.setText(item.text().replace(" selected user", ""))
            button.setToolTip(item.toolTip())

        item.changed.connect(follow)
        follow()
        return button

    def _activity(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(
            QLabel(
                f"The latest {EVENT_LIMIT} recorded actions, newest first. Passwords are never recorded."
            )
        )
        self.activity = QTableWidget(0, 4)
        self.activity.setHorizontalHeaderLabels(["Time (local)", "Action", "By", "Details"])
        self.activity.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.activity.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.activity.verticalHeader().setVisible(False)
        self._table_layout(self.activity, (210, 190, 130, 380))
        layout.addWidget(self.activity)
        self.tabs.addTab(page, "Activity")

    def _context_actions(self, table):
        """What a right-click offers for the current row; None draws a separator."""
        if table is self.jobs:
            return [
                self.detail_action,
                self.folder_action,
                self.copy_job_action,
                self.note_action,
                None,
                self.priority_action,
                self.resources_action,
                self.dependency_action,
                self.hold_action,
                self.release_action,
                self.force_action,
                self.unforce_action,
                self.owner_action,
                None,
                self.cancel_action,
                self.lost_action,
            ]
        if table is self.users:
            return [
                self.add_user_action,
                None,
                self.reset_password_action,
                self.toggle_user_action,
                self.toggle_role_action,
                None,
                self.copy_user_action,
                None,
                self.delete_user_action,
            ]
        return [self.revoke_device_action, None, self.copy_device_action]

    def _context_menu(self, table):
        def show(position):
            item = table.itemAt(position)
            if item is not None:
                table.setCurrentCell(item.row(), item.column())
            else:
                table.setCurrentCell(-1, -1)
                table.clearSelection()
            self._update_job_actions()
            self._update_account_actions()
            menu = QMenu(self)
            for entry in self._context_actions(table):
                if entry is None:
                    menu.addSeparator()
                else:
                    menu.addAction(entry)
            menu.exec(table.viewport().mapToGlobal(position))
            menu.deleteLater()

        table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        table.customContextMenuRequested.connect(show)

    @staticmethod
    def _table_layout(table, widths):
        table.setWordWrap(False)
        table.horizontalHeader().setHighlightSections(False)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        table.horizontalHeader().setStretchLastSection(True)
        for column, width in enumerate(widths):
            table.horizontalHeader().resizeSection(column, width)

    def _settings(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        self.fields = {}

        def number(key, maximum, minimum=1):
            if key.endswith("_mb"):
                field = GBSpinBox(maximum)
                field.set_mb(getattr(self.settings, key))
            else:
                field = FocusSpinBox()
                field.setRange(minimum, maximum)
                field.setValue(getattr(self.settings, key))
            self.fields[key] = field
            return field

        about = QGroupBox("This PC")
        about_form = QFormLayout(about)
        self.description_edit = QLineEdit(self.settings.description)
        self.description_edit.setMaxLength(500)
        self.description_edit.setPlaceholderText(
            "This is a shared job server. Please keep to "
            f"{self.settings.cpus} cores and {gb(self.settings.memory_mb)} GB "
            "of memory per job unless you ask first."
        )
        about_form.addRow("Description", self.description_edit)
        about_help = QLabel(
            "Your note about this PC, shown after the fixed line "
            f"“{pc_description()}” in this window's status banner and "
            "answered with /health, so a person or an AI agent meeting "
            "this server for the first time knows what the PC is for. "
            "/health is answered before sign-in, so anyone who can reach "
            "this server can read the note — do not put anything private "
            "in it."
        )
        about_help.setWordWrap(True)
        about_form.addRow(about_help)
        theme_row = QHBoxLayout()
        self.theme_swatch = QFrame()
        self.theme_swatch.setFixedSize(22, 22)
        self.theme_color_label = QLabel(self._theme_color or "Default")
        self.choose_theme_button = QPushButton("Choose color...")
        self.choose_theme_button.clicked.connect(self.choose_theme_color)
        self.reset_theme_button = QPushButton("Reset")
        self.reset_theme_button.clicked.connect(self.reset_theme_color)
        theme_row.addWidget(self.theme_swatch)
        theme_row.addWidget(self.theme_color_label)
        theme_row.addWidget(self.choose_theme_button)
        theme_row.addWidget(self.reset_theme_button)
        theme_row.addStretch(1)
        about_form.addRow("Background color", theme_row)
        layout.addWidget(about)

        network = QGroupBox("Network")
        form = QFormLayout(network)
        form.addRow("Local administration port (HTTP)", number("port", 65535))
        self.lan_tls = QCheckBox("Enable local HTTPS with a persistent local CA")
        self.lan_tls.setChecked(self.settings.lan_tls)
        form.addRow(self.lan_tls)
        form.addRow("HTTPS port", number("tls_port", 65535))
        self.ca_button = QPushButton("Create / show CA certificate...")
        self.ca_button.clicked.connect(self.show_local_ca)
        form.addRow("", self.ca_button)
        self.regenerate_ca_button = QPushButton("Regenerate CA certificate...")
        self.regenerate_ca_button.clicked.connect(self.regenerate_ca)
        form.addRow("", self.regenerate_ca_button)
        self.allow_lan_http = QCheckBox("Allow unencrypted HTTP on trusted LAN addresses")
        self.allow_lan_http.setChecked(self.settings.allow_lan_http)
        self.allow_lan_http.setToolTip(
            "Passwords, tokens and job data are readable on the network. "
            "Only private IP addresses and .local names are accepted; HTTPS remains recommended."
        )
        form.addRow(self.allow_lan_http)
        self.lan_addresses = LanAddressList(self.settings.lan_addresses, self.settings.lan_hostname)
        form.addRow("Reachable from other PCs at", self.lan_addresses)
        self.connect_urls = QLabel()
        self.connect_urls.setWordWrap(True)
        self.connect_urls.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        form.addRow("Connect using", self.connect_urls)
        self.public_urls = QPlainTextEdit(
            "\n".join(
                url for url in self.settings.connection_urls if url not in self.settings.lan_urls
            )
        )
        self.public_urls.setPlaceholderText("Tailscale or HTTPS proxy, one per line")
        self.public_urls.setMaximumHeight(60)
        form.addRow("Other web URLs", self.public_urls)
        address_help = QLabel(
            "Local only by default. For another PC, enable HTTPS or LAN HTTP, tick what it will "
            "use and allow the port in the OS firewall. Other web URLs open no listener."
        )
        address_help.setWordWrap(True)
        form.addRow(address_help)

        def update_lan_fields():
            secure = self.lan_tls.isChecked()
            listening = secure or self.allow_lan_http.isChecked()
            self.ca_button.setEnabled(secure)
            form.setRowVisible(self.fields["tls_port"], secure)
            form.setRowVisible(self.ca_button, secure)
            form.setRowVisible(self.regenerate_ca_button, secure)
            form.setRowVisible(self.lan_addresses, listening)
            form.setRowVisible(self.connect_urls, listening)

        def update_connect_urls():
            urls = self._network_preview().lan_urls
            self.connect_urls.setText("\n".join(urls) or "Tick an address above.")

        self.allow_lan_http.toggled.connect(update_lan_fields)
        self.lan_tls.toggled.connect(update_lan_fields)
        self.allow_lan_http.toggled.connect(update_connect_urls)
        self.lan_tls.toggled.connect(update_connect_urls)
        self.lan_addresses.changed.connect(update_connect_urls)
        self.fields["port"].valueChanged.connect(update_connect_urls)
        self.fields["tls_port"].valueChanged.connect(update_connect_urls)
        update_connect_urls()
        update_lan_fields()
        layout.addWidget(network)

        resources = QGroupBox("Resources")
        limits = QFormLayout(resources)
        for key, label, maximum in (
            ("cpus", "CPU budget (cores)", 4096),
            ("memory_mb", "Memory budget", 2147483647),
            ("max_active_per_user", "Active jobs per user", 10000),
            ("max_queued_per_user", "Queued jobs per user", 100000),
            ("storage_quota_mb", "Storage per user/job", 2147483647),
        ):
            limits.addRow(label, number(key, maximum))
        storage_help = QLabel(STORAGE_HELP)
        storage_help.setWordWrap(True)
        limits.addRow(storage_help)
        # 0 for a PC whose jobs use no GPU; jobs asking for one are then refused.
        gpu_field = number("gpus", 64, minimum=0)
        gpu_field.setToolTip(
            "NVIDIA GPUs jobs may reserve. Each job is pinned to its own with CUDA_VISIBLE_DEVICES."
        )
        limits.addRow("GPU budget (NVIDIA)", gpu_field)
        cpus, memory_mb = pc_resources()
        self.match_pc_button = QPushButton(pc_size_label(gb(memory_mb)))

        def match_pc():
            self.fields["cpus"].setValue(cpus)
            self.fields["memory_mb"].set_mb(memory_mb)
            self.fields["gpus"].setValue(pc_gpus())

        self.match_pc_button.clicked.connect(match_pc)
        limits.addRow("", self.match_pc_button)
        layout.addWidget(resources)

        job_setup = QGroupBox("Commands before each job")
        job_setup_layout = QVBoxLayout(job_setup)
        self.job_setup = QPlainTextEdit("\n".join(self.settings.job_setup_commands))
        self.job_setup.setPlaceholderText(
            '$env:OMP_NUM_THREADS = "4"\nconda activate orca'
            if self.settings.execution_os == "windows"
            else "export OMP_NUM_THREADS=4\nconda activate orca"
        )
        self.job_setup.setMaximumHeight(70)
        job_setup_layout.addWidget(self.job_setup)
        job_setup_help = QLabel(
            "Runs at the start of every new job, before the client's own commands, in the job's "
            "shell. Applies to all users after a restart. Environment variables set here last "
            "for that job."
        )
        job_setup_help.setWordWrap(True)
        job_setup_layout.addWidget(job_setup_help)
        layout.addWidget(job_setup)

        storage = QGroupBox("Job working directory")
        storage_layout = QVBoxLayout(storage)
        location = QHBoxLayout()
        self.job_dir = QLineEdit(self.settings.job_dir)
        self.job_dir.setPlaceholderText(f"Default: {self.settings.root}")
        location.addWidget(self.job_dir)
        browse_jobs = QPushButton("Browse...")

        def choose_job_dir():
            path = QFileDialog.getExistingDirectory(
                self, "Select job working directory", self.job_dir.text()
            )
            if path:
                self.job_dir.setText(path)

        browse_jobs.clicked.connect(choose_job_dir)
        location.addWidget(browse_jobs)
        storage_layout.addLayout(location)
        job_help = QLabel(
            "Applies to new jobs after a restart; existing jobs stay where they are. "
            "Job files keep the folder's permissions, so choose a private folder."
        )
        job_help.setWordWrap(True)
        storage_layout.addWidget(job_help)
        layout.addWidget(storage)

        def folder_row(value, placeholder, title):
            row = QHBoxLayout()
            edit = QLineEdit(value)
            edit.setPlaceholderText(placeholder)
            row.addWidget(edit)
            button = QPushButton("Browse...")

            def choose():
                path = QFileDialog.getExistingDirectory(self, title, edit.text())
                if path:
                    edit.setText(path)

            button.clicked.connect(choose)
            row.addWidget(button)
            return row, edit

        finished = QGroupBox("Finished jobs folder")
        finished_layout = QVBoxLayout(finished)
        row, self.finished_dir = folder_row(
            self.settings.finished_dir,
            "Off: finished jobs stay in the working directory",
            "Select the finished jobs folder",
        )
        finished_layout.addLayout(row)
        self.finished_date_prefix = QCheckBox(
            "Start folder names with the submission time (20261114-1738_<job name>)"
        )
        self.finished_date_prefix.setChecked(self.settings.finished_date_prefix)
        finished_layout.addWidget(self.finished_date_prefix)
        finished_help = QLabel(
            "When set, each job that ends is moved here as <user>/<submitted>_<job name>, or "
            "<user>/<job name> without the time (a number is added if the name is taken). "
            "Clients can still browse and download it. Applies to jobs that end after a "
            "restart; folders already moved keep their names. Choose a private folder."
        )
        finished_help.setWordWrap(True)
        finished_layout.addWidget(finished_help)
        move_existing = QPushButton("Move existing finished jobs now")
        move_existing.setToolTip(
            "Also move jobs that ended before the folder was set. Uses the folder the running "
            "server was started with."
        )
        move_existing.clicked.connect(self.move_finished_jobs)
        finished_layout.addWidget(move_existing, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(finished)

        backup = QGroupBox("Database backups")
        backup_form = QFormLayout(backup)
        self.db_backup = QCheckBox("Back up server.db automatically")
        self.db_backup.setChecked(self.settings.db_backup)
        backup_form.addRow(self.db_backup)
        backup_form.addRow("Every (hours)", number("db_backup_hours", 8760))
        backup_form.addRow("Copies to keep", number("db_backup_keep", 1000))
        row, self.db_backup_dir = folder_row(
            self.settings.db_backup_dir,
            f"Default: {self.settings.root / 'backups'}",
            "Select the database backup folder",
        )
        backup_form.addRow("Folder", row)
        backup_help = QLabel(
            "Backups hold accounts and password hashes: keep the folder private. "
            "Another disk protects against a disk failure."
        )
        backup_help.setWordWrap(True)
        backup_form.addRow(backup_help)
        layout.addWidget(backup)

        runtime_box = QGroupBox("Daemon Python runtime")
        runtime_layout = QVBoxLayout(runtime_box)
        runtime = QHBoxLayout()
        self.python_path = QLineEdit(self.settings.python_executable)
        self.python_path.setPlaceholderText(
            "Automatic for Python-based MoleditPy; select Python for portable builds"
        )
        runtime.addWidget(self.python_path)
        browse = QPushButton("Browse Python...")

        def choose_python():
            path, _ = QFileDialog.getOpenFileName(
                self,
                "Select Python runtime",
                self.python_path.text(),
                "Python executable (python*.exe python*);;All files (*)",
            )
            if path:
                self.python_path.setText(path)

        browse.clicked.connect(choose_python)
        runtime.addWidget(browse)
        runtime_layout.addLayout(runtime)
        runtime_note = QLabel(
            "Executor and WSL settings are in the JSON configuration. "
            "Stopping or reloading this window preserves running jobs."
        )
        runtime_note.setWordWrap(True)
        runtime_layout.addWidget(runtime_note)
        layout.addWidget(runtime_box)
        layout.addWidget(
            QLabel(
                "When the server is running, saving offers a restart so the changes apply at once."
            )
        )
        self.save_settings_button = QPushButton("Save configuration")
        self.save_settings_button.clicked.connect(self.save_settings_and_offer_restart)
        layout.addWidget(self.save_settings_button)
        layout.addStretch()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(page)
        self.tabs.addTab(scroll, "Settings")

    def task(
        self,
        call,
        on_ok=None,
        *,
        interactive=True,
        success_message=None,
        on_error=None,
        on_start=None,
    ):
        if self.busy:
            if interactive:
                self._pending_tasks.append((call, on_ok, success_message, on_error, on_start))
                self.message.setText(
                    "Operation queued; waiting for the current operation to finish."
                )
            return
        if not interactive and self._pending_tasks:
            return
        self.busy = True
        if on_start:
            on_start()
        task = Task(call)
        self._tasks.add(task)
        self._current_task = task
        delivered = []

        def finished(value):
            # The signal and the timer's fallback can both deliver a result.
            if delivered:
                return
            delivered.append(True)
            self._tasks.discard(task)
            if task.abandoned:
                LOG.info("Task %s finished after it was abandoned; result ignored", task.label)
                return
            self._current_task = None
            self.busy = False
            # The queue must move on even when showing a result fails, or every
            # later refresh would wait behind the queued operation for good.
            try:
                if on_ok:
                    on_ok(value)
                if success_message:
                    QMessageBox.information(self, "Success", success_message)
            except Exception:
                LOG.exception("Showing the result of %s failed", task.label)
            finally:
                self._run_pending_task()

        def failed(message):
            if delivered:
                return
            delivered.append(True)
            self._tasks.discard(task)
            if task.abandoned:
                LOG.info("Task %s failed after it was abandoned: %s", task.label, message)
                return
            self._current_task = None
            self.busy = False
            try:
                self.message.setText(message)
                if on_error:
                    on_error(message)
                if interactive:
                    QMessageBox.warning(self, "Job Server", message)
            except Exception:
                LOG.exception("Reporting the failure of %s failed", task.label)
            finally:
                self._run_pending_task()

        task.deliver = {"finished": finished, "failed": failed}
        cleanup = (task.signals.finished, task.signals.failed)
        task.receivers = (
            connect_queued(task.signals.finished, finished, self, (object,), cleanup=cleanup),
            connect_queued(task.signals.failed, failed, self, (str,), cleanup=cleanup),
        )
        if self._own_threads:
            self._start_thread(task)
        else:
            self.pool.start(task)

    def _start_thread(self, task):
        """Run ``task`` on a plain daemon thread instead of the Qt pool."""
        try:
            threading.Thread(target=task.run, name="job-server-window-task", daemon=True).start()
        except RuntimeError as exc:
            LOG.error("Task %s could not start a thread: %s", task.label, failure_text(exc))
            task.deliver["failed"](
                f"The window could not start a worker thread: {failure_text(exc)}"
            )

    def _watch_current_task(self):
        """Collect a result whose signal was lost, and start a call the pool did not.

        Runs on every 3-second tick, server start/stop/restart included. A
        Job Server window on Windows once went 17 hours without trouble and
        then never showed another refresh: each call was reported stuck with
        no Python frame on its thread, so it either never started or returned
        without the window hearing of it. Both cases are handled here instead
        of waiting out STUCK_SECONDS on every call.
        """
        task = self._current_task
        if not self.busy or task is None:
            return
        now = time.monotonic()
        if task.outcome is not None:
            if now - task.ended >= DELIVERY_SECONDS:
                LOG.warning(
                    "Task %s returned %.0f s ago but its result never reached the window; "
                    "delivering it from the refresh timer",
                    task.label,
                    now - task.ended,
                )
                # The lost signal would also have deleted these.
                for receiver in task.receivers:
                    receiver.deleteLater()
                kind, value = task.outcome
                task.deliver[kind](value)
            return
        if task.started is None and now - task.queued >= START_SECONDS:
            LOG.error(
                "Task %s was not started by the worker pool after %.0f s (%d active pool "
                "thread(s), %d Python thread(s)); running it and later calls on separate threads",
                task.label,
                now - task.queued,
                self.pool.activeThreadCount(),
                threading.active_count(),
            )
            self.pool.tryTake(task)
            self._own_threads = True
            self._start_thread(task)

    def _recover_stuck_task(self):
        """Let the window go on when a worker call never returns.

        Every operation, the 3-second refresh included, runs one at a time on
        a single worker thread. Its requests time out, but a call that blocks
        anyway would otherwise leave the window frozen on its last message
        (such as "Server is not responding") until it was restarted. Past
        STUCK_SECONDS the call is written to gui.log with its stack and
        abandoned: its result is ignored, and later work gets a new thread
        and a new connection. Server start, stop and restart wait longer on
        purpose and are never abandoned once they have begun.
        """
        if not self.busy and self._pending_tasks:
            LOG.warning("Queued operations were left waiting with no task running; starting them")
            self._run_pending_task()
            return
        task = self._current_task
        if not self.busy or task is None:
            return
        # A task the pool never started counts from when it was queued.
        spent = time.monotonic() - (task.started or task.queued)
        if spent < STUCK_SECONDS:
            return
        if task.started is None:
            where = "it never started on a worker thread"
        else:
            where = "Worker stack:\n" + thread_stack(task.thread_ident)
        LOG.error(
            "Task %s has not returned after %.0f s; abandoning it. %s", task.label, spent, where
        )
        task.abandoned = True
        self._tasks.discard(task)
        self._current_task = None
        self.busy = False
        # The blocked thread keeps the old pool and connection; nothing new waits on them.
        if not self._own_threads:
            self.pool = QThreadPool(self)
            self.pool.setMaxThreadCount(1)
        self.client = JobServerClient(
            self.client.url, self.client.key_path, timeout=self.client.timeout
        )
        self.message.setText(
            f"An earlier request did not return after {spent:.0f} s and was abandoned; "
            "details are in File > Open Logs > gui.log."
        )
        self._run_pending_task()

    def _run_pending_task(self):
        if self._pending_tasks and not self.busy:
            call, on_ok, success_message, on_error, on_start = self._pending_tasks.popleft()
            self.task(
                call, on_ok, success_message=success_message, on_error=on_error, on_start=on_start
            )

    def refresh(self):
        self._watch_current_task()
        # A minimized window shows nothing, so it asks the server nothing; the
        # history it missed arrives in one piece when it is restored.
        if self.isMinimized() and not self._pending_lifecycle:
            return
        # The setup guide's own calls run meanwhile; only their lost results are collected.
        if self.setup_dialog is not None and self.setup_dialog.isVisible():
            return
        if self._pending_lifecycle:
            # Only a start, stop or restart that has begun is waited out; one queued
            # behind a call that never returns would otherwise never begin.
            if not self._lifecycle_running:
                self._recover_stuck_task()
            return
        self._recover_stuck_task()

        page = self.job_page
        since = self.history_rows[-1][0] if self.history_rows else 0
        client = self.client

        def history():
            # The lines are extra: a daemon from before 0.12 has no history, and a failed
            # read must not take the figures and job list down with it.
            try:
                return client.request("GET", f"/system/resources/history?since={since}")
            except Exception as exc:  # noqa: BLE001 - logged; the rest of the refresh goes on
                logging.info("Job Server: load history unavailable: %s", exc)
                return None

        def work():
            try:
                health = self.client.request("GET", "/health", authenticated=False)
            except URLError as exc:
                if isinstance(exc.reason, ConnectionRefusedError):
                    return {"offline": True}
                raise
            except ConnectionRefusedError:
                return {"offline": True}
            if not self.client.key_path.exists():
                return {"health": health}
            try:
                return {
                    "health": health,
                    "me": self.client.request("GET", "/me"),
                    "own_device": self._own_device_id(),
                    "resources": self.client.request("GET", "/system/resources"),
                    "jobs": self.client.request(
                        "GET",
                        "/admin/jobs"
                        if not page
                        else f"/admin/jobs?limit={JOB_PAGE}&offset={page * JOB_PAGE}",
                    ),
                    "users": self.client.request("GET", "/admin/users"),
                    "devices": self.client.request("GET", "/admin/devices"),
                    "history": history(),
                }
            except Exception as exc:
                # /health answered, so the daemon is online; only the signed-in calls failed.
                return {"health": health, "error": str(exc)}

        def display(data):
            if self._refresh_failures:
                LOG.info("Refresh recovered after %d failure(s)", self._refresh_failures)
                self._refresh_failures = 0
            if self._pending_lifecycle:
                return
            if data.get("offline"):
                self.set_status("offline", "Server is OFF", "Choose Server > Start when ready.")
                self._clear_dashboard()
                return
            version = data["health"]["server_version"]
            self.message.clear()
            if "resources" not in data:
                self._clear_dashboard()
                if "error" in data:
                    self.set_status(
                        "warning",
                        "Server online — sign-in failed",
                        data["error"] + " Use Account > Sign in / register device.",
                        version,
                    )
                else:
                    self.set_status(
                        "warning",
                        "Server online — not signed in",
                        "Use Account > Sign in / register device to view resources and jobs.",
                        version,
                    )
                return
            self.me, self.own_device = data["me"], data["own_device"]
            self.account_label.setText(f"Signed in as {self.me['username']} ({self.me['role']}).")
            resource = data["resources"]
            if resource.get("paused"):
                self.set_status(
                    "warning",
                    "Server online — queue paused",
                    "Waiting jobs do not start until Queue > Resume queue. Running jobs continue.",
                    version,
                )
            else:
                self.set_status(
                    "online",
                    "Server online — accepting jobs",
                    "",
                    version,
                )
            for key in ("running", "pending"):
                self.metric_values[key].setText(str(resource.get(key, "—")))
            self.metric_values["cpu"].setText(
                f"{resource.get('reserved_cpus', '—')} / {resource.get('cpus', '—')}"
            )
            self.metric_values["memory"].setText(
                f"{gb(resource.get('reserved_memory_mb'))} / {gb(resource.get('memory_mb'))} GiB"
            )
            self._set_usage("cpu", resource.get("reserved_cpus"), resource.get("cpus"))
            self._set_usage("memory", resource.get("reserved_memory_mb"), resource.get("memory_mb"))
            cpu_now, memory_now = resource.get("cpu_percent"), resource.get("memory_percent")
            self.metric_values["cpu_usage"].setText("—" if cpu_now is None else f"{cpu_now:.0f}%")
            self.metric_values["memory_usage"].setText(
                "—"
                if memory_now is None
                else f"{gb(resource.get('memory_used_mb'))} / {gb(resource.get('memory_total_mb'))} GiB"
            )
            # 100% is every thread; past the dotted line the hyper-threads are in use.
            cores, threads = resource.get("cpu_cores"), resource.get("cpu_threads")
            hyper = isinstance(cores, int) and isinstance(threads, int) and 0 < cores < threads
            cores_share = 100 * cores / threads if hyper else None
            self.metric_trends["cpu_usage"].set_marker(cores_share, "Phys. cores" if hyper else "")
            self.metric_bars["cpu_usage"].setMark(cores_share)
            self._set_usage("cpu_usage", cpu_now, 100, limit=cores_share)
            self._set_usage("memory_usage", memory_now, 100)
            self._show_gpus(resource)
            self._merge_history(data.get("history"))
            self._grow_span()
            self._equalize_metric_cards()
            usernames = {u["id"]: u["username"] for u in data["users"]}
            self.usernames = usernames
            self.job_records = {job["id"]: job for job in data["jobs"]}
            now = time.time()
            self.fill(
                self.jobs,
                [
                    (
                        Sortable(str(j.get("number") or ""), number_key(j.get("number"))),
                        j["spec"]["name"],
                        usernames.get(j["owner_id"], "(deleted user)"),
                        j["display_state"]
                        + (" · force requested" if j.get("force_run") else "")
                        + (" · needs recheck" if self._stuck(j) else ""),
                        Sortable(str(j.get("priority", 0)), number_key(j.get("priority", 0))),
                        Sortable(reserved_text(j), reserved_key(j)),
                        Sortable(byte_size(j.get("disk_bytes")), number_key(j.get("disk_bytes"))),
                        Sortable(elapsed_text(j, now), elapsed_seconds(j, now)),
                        note_cell(j["spec"].get("note")),
                        Sortable(self.timestamp(j.get("created_at")), j.get("created_at")),
                        # A queued job has no start yet; "Never" would read as an error.
                        Sortable(
                            self.timestamp(started_key(j)) if started_key(j) is not None else "—",
                            started_key(j),
                        ),
                        j["id"],
                    )
                    for j in data["jobs"]
                ],
                identifiers=[j["id"] for j in data["jobs"]],
            )
            self._note_tooltips()
            # "· 1 GPU" made the reservation too long for the column set for
            # cores and memory alone. Only ever widened, so a width the user
            # dragged is not undone at every refresh.
            header = self.jobs.horizontalHeader()
            needed = self.jobs.sizeHintForColumn(5) + 12
            if header.sectionSize(5) < needed:
                header.resizeSection(5, needed)
            self._color_states()
            self._apply_job_filter()
            self._update_job_actions()
            first = page * JOB_PAGE + 1
            count = len(data["jobs"])
            self.job_caption.setText(
                f"Jobs {first}–{first + count - 1} — right-click for actions"
                if count
                else "No jobs on this page."
            )
            self.newer_jobs.setEnabled(page > 0)
            self.older_jobs.setEnabled(count == JOB_PAGE)
            self.user_records = {u["id"]: u for u in data["users"]}
            self.device_records = {d["id"]: d for d in data["devices"]}
            active = {}
            for device in data["devices"]:
                if device["revoked_at"] is None:
                    active[device["user_id"]] = active.get(device["user_id"], 0) + 1
            self.fill(
                self.users,
                [
                    (
                        u["username"] + (" (you)" if u["id"] == self.me["user_id"] else ""),
                        "administrator" if u["role"] == "admin" else "user",
                        "Enabled" if u["enabled"] else "Disabled",
                        active.get(u["id"], 0),
                        self.timestamp(u.get("created_at")),
                    )
                    for u in data["users"]
                ],
                identifiers=[u["id"] for u in data["users"]],
            )
            self.fill(
                self.devices,
                [
                    (
                        d["id"],
                        usernames.get(d["user_id"], d["user_id"]),
                        ("Revoked" if d["revoked_at"] is not None else "Active")
                        + (" · this window" if d["id"] == self.own_device else ""),
                        self.timestamp(d["last_access"]),
                        device_origin(d),
                        self.timestamp(d.get("created_at")),
                    )
                    for d in data["devices"]
                ],
            )
            self._dim_rows(self.users, lambda row: self.users.item(row, 2).text() == "Disabled")
            self._dim_rows(
                self.devices, lambda row: self.devices.item(row, 2).text().startswith("Revoked")
            )
            self._update_account_actions()
            self._refresh_activity()

        def unavailable(reason):
            self._refresh_failures += 1
            if self._refresh_failures == 1 or self._refresh_failures % 100 == 0:
                LOG.warning("Refresh failed (%d in a row): %s", self._refresh_failures, reason)
            if self._pending_lifecycle:
                return
            self.set_status(
                "offline",
                "Server offline",
                "Nothing answers on this port. Choose Server > Start, or see File > Open Logs.",
            )
            self._clear_dashboard()

        self.task(work, display, interactive=False, on_error=unavailable)

    def _clear_dashboard(self):
        self.job_records = {}
        self.usernames = {}
        self.user_records = {}
        self.device_records = {}
        self.me = None
        self.own_device = None
        self.account_label.setText("Not signed in.")
        self.newer_jobs.setEnabled(False)
        self.older_jobs.setEnabled(False)
        for value in self.metric_values.values():
            value.setText("—")
        for key in self.metric_bars:
            self._set_usage(key, None, None)
        self.history_rows.clear()
        for trend in self.metric_trends.values():
            trend.set_samples([])
        for table in (self.jobs, self.users, self.devices, self.activity):
            self.fill(table, [])
        self._update_job_actions()
        self._update_account_actions()
        if self.detail_dialog is not None:
            self.detail_dialog.invalidate(
                "Connection unavailable. Sign in and refresh to view this job."
            )

    # Where each figure sits in a history sample from the server.
    HISTORY_COLUMNS = {
        "running": 1,
        "pending": 2,
        "cpu_usage": 3,
        "memory_usage": 4,
        "cpu": 5,
        "memory": 6,
        "gpu_usage": 7,
        "gpu": 8,
    }

    def _merge_history(self, history):
        if not history:
            return
        last = self.history_rows[-1][0] if self.history_rows else 0
        self.history_rows.extend(row for row in history["samples"] if row[0] > last)
        now = history.get("now") or time.time()
        horizon = now - history.get("keep_seconds", SPANS[-1][0])
        while self.history_rows and self.history_rows[0][0] < horizon:
            self.history_rows.popleft()
        # A window left open collects every sample; once a minute the older ones are
        # averaged the way the server keeps them, so a day open stays a few thousand rows.
        if time.monotonic() - self._thinned >= 60:
            self._thinned = time.monotonic()
            self.history_rows = deque(thin(self.history_rows, now))
        gap = 3 * history.get("interval", 10)
        # Older rows are averages minutes or hours apart; a line through them breaks
        # only where the server was not running.
        tiers = [(now - FINE_SECONDS + gap, 3 * TIERS[0][0])] + [
            (now - keep + 3 * period, 3 * coarser)
            for (period, keep), (coarser, _) in zip(TIERS, TIERS[1:])
        ]
        for trend in self.metric_trends.values():
            trend.tiers = tiers
        for key, column in self.HISTORY_COLUMNS.items():
            if key == "gpu_usage":
                # A list per sample, one value per GPU: one line each.
                lists = [
                    row[column] if len(row) > column and isinstance(row[column], list) else None
                    for row in self.history_rows
                ]
                count = max((len(values) for values in lists if values), default=0)
                self.metric_trends[key].set_series(
                    [
                        [
                            (row[0], values[index] if values and index < len(values) else None)
                            for row, values in zip(self.history_rows, lists)
                        ]
                        for index in range(count)
                    ],
                    gap=gap,
                )
                continue
            self.metric_trends[key].set_samples(
                # A server from before the GPU fields sends shorter rows.
                [(row[0], row[column] if len(row) > column else None) for row in self.history_rows],
                gap=gap,
            )

    def _choose_span(self, span):
        self._span_chosen = True
        self.long_span.blockSignals(True)
        self.long_span.setCurrentIndex(0)
        self.long_span.blockSignals(False)
        self._set_span(span)

    def _choose_long_span(self, index):
        if index <= 0:
            return
        self._span_chosen = True
        # No button stands for a span from the list.
        self.span_buttons.setExclusive(False)
        for button in self.span_buttons.buttons():
            button.setChecked(False)
        self.span_buttons.setExclusive(True)
        self._set_span(LONG_SPANS[index - 1])

    def _grow_span(self, now=None):
        """The shortest span that covers the time since the window opened, up to the
        longest; never after a span was chosen."""
        if self._span_chosen:
            return
        open_for = (time.monotonic() if now is None else now) - self._opened
        wanted = next((span for span in SPANS if span[0] >= open_for), SPANS[-1])
        if wanted[0] <= self.span[0]:
            return
        self._set_span(wanted)
        for button, span in zip(self.span_buttons.buttons(), SPANS):
            button.setChecked(span == wanted)

    def _set_span(self, span):
        self.span = span
        for trend in self.metric_trends.values():
            trend.set_span(*span)

    def _place_metric_cards(self, gpus):
        """Lay the cards out in half-rows. With the GPU row, the queue cards take
        one and a half rows each so the first column has no empty cell under it;
        without it the grid is the two rows it always was."""
        grid = self.metrics_grid
        for card in self.metric_cards.values():
            grid.removeWidget(card)
        queue_span = 3 if gpus else 2
        placements = {
            "running": (0, 0, queue_span),
            "pending": (queue_span, 0, queue_span),
            "cpu_usage": (0, 1, 2),
            "cpu": (0, 2, 2),
            "memory_usage": (2, 1, 2),
            "memory": (2, 2, 2),
            "gpu_usage": (4, 1, 2),
            "gpu": (4, 2, 2),
        }
        for key, (row, column, span) in placements.items():
            card = self.metric_cards[key]
            visible = gpus or not key.startswith("gpu")
            card.setVisible(visible)
            if key in ("running", "pending"):
                vertical = QSizePolicy.Policy.Preferred if gpus else QSizePolicy.Policy.Fixed
                card.setSizePolicy(QSizePolicy.Policy.Preferred, vertical)
            if visible:
                grid.addWidget(card, row, column, span, 1)
        self._gpu_row_shown = gpus
        self._equalize_metric_cards()

    def _equalize_metric_cards(self):
        """One height for every dial card, and exactly one and a half of it for
        each queue card. Left to their own size hints, the GPU card grew with its
        key while the budget beside it did not, and the queue cards took up the
        difference unevenly, so no edge lined up."""
        cards = self.metric_cards
        shown = getattr(self, "_gpu_row_shown", False)
        # In a queue card one and a half rows tall the graph takes the extra
        # height, rather than leaving it empty above and below a short line.
        for key in ("running", "pending"):
            trend = self.metric_trends[key]
            trend.setMaximumHeight(16777215 if shown else 80)
            trend.setSizePolicy(
                QSizePolicy.Policy.Expanding,
                QSizePolicy.Policy.Expanding if shown else QSizePolicy.Policy.Fixed,
            )
        if not shown:
            for card in cards.values():
                card.setMinimumHeight(0)
                card.setMaximumHeight(16777215)
            return
        spacing = self.metrics_grid.verticalSpacing()
        dials = [
            cards[key] for key in ("cpu_usage", "cpu", "memory_usage", "memory", "gpu_usage", "gpu")
        ]

        def invalidate(layout):
            # The nested layouts too: each keeps its own cached hint, and one
            # taken before the key's text was set left the key on the time axis.
            for index in range(layout.count()):
                child = layout.itemAt(index).layout()
                if child is not None:
                    invalidate(child)
            layout.invalidate()

        for card in dials:
            invalidate(card.layout())
        height = max(card.sizeHint().height() for card in dials)
        for card in dials:
            card.setFixedHeight(height)
        # Two dial rows span two half-rows and a gap; a queue card spans three
        # half-rows and two gaps: 1.5 * height + spacing / 2.
        for key in ("running", "pending"):
            cards[key].setFixedHeight(int(1.5 * height + spacing / 2))

    def _show_gpus(self, resource):
        """The GPU cards, on a server that reports any. Nothing at all without them."""
        usage = resource.get("gpu_usage") if isinstance(resource.get("gpu_usage"), list) else []
        total = resource.get("gpus") if isinstance(resource.get("gpus"), int) else 0
        shown = bool(usage or total)
        if shown != getattr(self, "_gpu_row_shown", False):
            self._place_metric_cards(shown)
        if not shown:
            return
        self.metric_cards["gpu_usage"].setVisible(bool(usage))
        self.metric_cards["gpu"].setVisible(bool(total))
        reserved = resource.get("reserved_gpus") or 0
        self.metric_values["gpu"].setText(f"{reserved} / {total}")
        self._set_usage("gpu", reserved, total or None)
        # The dial and figure are all GPUs together; the graph has a line for each.
        busy = [
            g.get("utilization_percent")
            for g in usage
            if isinstance(g.get("utilization_percent"), (int, float))
        ]
        together = sum(busy) / len(busy) if busy else None
        self.metric_values["gpu_usage"].setText("—" if together is None else f"{together:.0f}%")
        self._set_usage("gpu_usage", together, 100)
        lines = []
        for position, g in enumerate(usage):
            utilization = g.get("utilization_percent")
            line = f"GPU {escape(str(g.get('index')))}&nbsp;&nbsp;" + (
                "—" if utilization is None else f"{utilization}%"
            )
            if isinstance(g.get("memory_used_mb"), int) and isinstance(
                g.get("memory_total_mb"), int
            ):
                line += f" · {gb(g['memory_used_mb'])} / {gb(g['memory_total_mb'])} GiB"
            # The dot is the line's colour on the graph: this list is its key.
            color = SERIES_COLORS[position % len(SERIES_COLORS)]
            lines.append(f"<span style='color:{color}'>&#9679;</span> {line}")
        self.gpu_detail.setText("<br>".join(lines))
        # The key grows with the GPU count, and every card follows it.
        self._equalize_metric_cards()

    def _set_usage(self, key, used, budget, limit=None):
        """Colour by the share of ``limit`` (100% unless given): green, amber from 70%,
        red from 90%, and purple well past the limit, such as more threads busy
        than a hyper-threaded PC has cores."""
        share = percent(used, budget)
        value = 0 if share is None else round(share)
        of_limit = 100 * (share or 0) / (limit or 100)
        color = (
            PAST_LIMIT
            if (share or 0) > past_limit(limit)
            else "#c62828"
            if of_limit >= 90
            else "#e08600"
            if of_limit >= 70
            else "#2e7d32"
        )
        gauge = self.metric_bars[key]
        gauge.setValue(value)
        gauge.setKnown(share is not None)
        gauge.setColor(color)

    def _note_tooltips(self):
        """The whole note on hover, since the cell shows only its first line."""
        column = JOB_COLUMN["Note"]
        for row in range(self.jobs.rowCount()):
            first, item = self.jobs.item(row, 0), self.jobs.item(row, column)
            if first is None or item is None:
                continue
            record = self.job_records.get(first.data(Qt.ItemDataRole.UserRole), {})
            note = ((record.get("spec") or {}).get("note") or "").strip()
            # Qt renders text that looks like HTML as rich text; a note is plain text.
            item.setToolTip(
                f"<p style='white-space:pre-wrap'>{escape(note, quote=False)}</p>" if note else ""
            )

    def _color_states(self):
        for row in range(self.jobs.rowCount()):
            item = self.jobs.item(row, JOB_COLUMN["State"])
            color = STATE_COLORS.get(item.text().split(" ", 1)[0]) if item else None
            if color:
                item.setForeground(QBrush(QColor(color)))
                font = item.font()
                font.setBold(True)
                item.setFont(font)

    @staticmethod
    def _dim_rows(table, dimmed):
        color = QBrush(QColor("#8a8a8a"))
        for row in range(table.rowCount()):
            if dimmed(row):
                for column in range(table.columnCount()):
                    item = table.item(row, column)
                    if item is not None:
                        item.setForeground(color)

    def _apply_job_filter(self):
        states = JOB_FILTERS[self.job_filter.currentText()]
        words = self.job_search.text().casefold().split()
        for row in range(self.jobs.rowCount()):
            cells = [self.jobs.item(row, column) for column in range(self.jobs.columnCount())]
            text = " ".join(cell.text() for cell in cells if cell is not None).casefold()
            state_cell = cells[JOB_COLUMN["State"]]
            state = state_cell.text().split(" ", 1)[0] if state_cell is not None else ""
            self.jobs.setRowHidden(
                row,
                (states is not None and state not in states)
                or not all(word in text for word in words),
            )

    def _job_page(self, step):
        self.job_page = max(0, self.job_page + step)
        self.refresh()

    def _refresh_activity(self):
        """Read the log only while it is on screen; it is not worth polling otherwise."""
        if self.tabs.currentWidget() is not self.activity.parentWidget() or self.me is None:
            return
        names = dict(self.usernames)

        def describe(event):
            try:
                details = json.loads(event["details"])
            except (TypeError, ValueError):
                details = {}
            if event.get("job_id"):
                details["job"] = event["job_id"]
            if details.get("user_id") in names:
                details["user"] = names[details.pop("user_id")]
            return " · ".join(f"{key}: {value}" for key, value in details.items())

        def display(events):
            self.fill(
                self.activity,
                [
                    (
                        self.timestamp(e["timestamp"]),
                        e["event"].replace("_", " "),
                        names.get(e["actor"], "(deleted user)") if e["actor"] else "local / system",
                        describe(e),
                    )
                    for e in events
                ],
                identifiers=[e["seq"] for e in events],
            )

        self.task(
            lambda: self.client.request("GET", f"/admin/events?newest={EVENT_LIMIT}"),
            display,
            interactive=False,
        )

    @staticmethod
    def timestamp(value):
        if value is None:
            return "Never"
        try:
            return datetime.fromtimestamp(value).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError, OSError, OverflowError):
            return "—"

    @staticmethod
    def _table_contents(table):
        """Each row's identifier and texts, in the table's current order."""
        contents = []
        for row in range(table.rowCount()):
            texts = tuple(
                item.text() if (item := table.item(row, column)) is not None else None
                for column in range(table.columnCount())
            )
            first = table.item(row, 0)
            contents.append((first.data(Qt.ItemDataRole.UserRole) if first else None, texts))
        return contents

    @staticmethod
    def fill(table, rows, identifiers=None):
        wanted = [
            (
                identifiers[row] if identifiers is not None else str(values[0]),
                tuple(str(value) for value in values)
                + (None,) * (table.columnCount() - len(values)),
            )
            for row, values in enumerate(rows)
        ]
        current = Dashboard._table_contents(table)
        # A periodic refresh that changes nothing must not touch the table: rebuilding
        # it moved the view back to the selected row while the user was scrolling.
        if table.isSortingEnabled():
            if sorted(current, key=repr) == sorted(wanted, key=repr):
                return
        elif current == wanted:
            return
        selected = Dashboard.selected(table)
        current_column = max(table.currentColumn(), 0)
        scroll = (table.verticalScrollBar().value(), table.horizontalScrollBar().value())
        sorting = table.isSortingEnabled()
        signals = table.blockSignals(True)
        try:
            table.setSortingEnabled(False)
            table.clearContents()
            table.setRowCount(len(rows))
            for row, values in enumerate(rows):
                identifier = identifiers[row] if identifiers is not None else str(values[0])
                for column, value in enumerate(values):
                    item = SortItem(str(value))
                    if isinstance(value, Sortable) and value.key is not None:
                        item.setData(SORT_ROLE, value.key)
                    if column == 0:
                        item.setData(Qt.ItemDataRole.UserRole, identifier)
                    table.setItem(row, column, item)
            table.setSortingEnabled(sorting)
            table.clearSelection()
            table.setCurrentCell(-1, -1)
            for row in range(table.rowCount()):
                if (
                    selected is not None
                    and table.item(row, 0).data(Qt.ItemDataRole.UserRole) == selected
                ):
                    table.setCurrentCell(row, min(current_column, table.columnCount() - 1))
                    break
        finally:
            table.setSortingEnabled(sorting)
            table.blockSignals(signals)
            # Selecting scrolls to the row; the user's own scroll position wins.
            table.verticalScrollBar().setValue(scroll[0])
            table.horizontalScrollBar().setValue(scroll[1])

    def _network_preview(self):
        """The network settings as currently chosen in the form."""
        listening = self.allow_lan_http.isChecked() or self.lan_tls.isChecked()
        addresses = self.lan_addresses.addresses() if listening else []
        return replace(
            self.settings,
            allow_lan_http=self.allow_lan_http.isChecked(),
            lan_tls=self.lan_tls.isChecked(),
            port=self.fields["port"].value(),
            tls_port=self.fields["tls_port"].value(),
            lan_bind_address=next(iter(addresses), ""),
            lan_extra_addresses=addresses[1:],
            lan_hostname=self.lan_addresses.hostname() if addresses else "",
        )

    def _confirm_ca_replacement(self, candidate):
        """Ask before a `.local` name replaces the CA; None if declined, else whether to retire it."""
        if not candidate.lan_hostname:
            return False
        from ..tls import needs_new_ca

        if not needs_new_ca(candidate):
            return False
        answer = QMessageBox.question(
            self,
            "Replace the local CA?",
            f"The current local CA cannot issue a certificate for {candidate.lan_hostname}, "
            "so it must be replaced.\n\nEvery PC and browser that trusts it must trust the new "
            "CA, and older Job Manager releases cannot do so. Replace it?",
        )
        if answer != QMessageBox.StandardButton.Yes:
            self.message.setText(f"Not saved. {candidate.lan_hostname} needs a new local CA.")
            return None
        return True

    def save_settings(self):
        if self._pending_lifecycle:
            self.message.setText(
                "Wait for the server operation to finish before saving configuration."
            )
            return False
        try:
            preview = self._network_preview()
            urls = [
                url
                for url in self.public_urls.toPlainText().split()
                if url.rstrip("/") not in self.settings.lan_urls
            ]
            candidate = replace(
                self.settings,
                description=self.description_edit.text().strip(),
                theme_color=getattr(self, "_theme_color", self.settings.theme_color),
                python_executable=self.python_path.text().strip(),
                job_dir=self.job_dir.text().strip(),
                finished_dir=self.finished_dir.text().strip(),
                finished_date_prefix=self.finished_date_prefix.isChecked(),
                db_backup=self.db_backup.isChecked(),
                db_backup_dir=self.db_backup_dir.text().strip(),
                job_setup_commands=[
                    line.strip()
                    for line in self.job_setup.toPlainText().splitlines()
                    if line.strip()
                ],
                public_url="",
                public_urls=urls,
                allow_lan_http=self.allow_lan_http.isChecked(),
                lan_tls=self.lan_tls.isChecked(),
                lan_bind_address=preview.lan_bind_address,
                lan_extra_addresses=preview.lan_extra_addresses,
                lan_hostname=preview.lan_hostname,
                **{
                    key: field.mb() if isinstance(field, GBSpinBox) else field.value()
                    for key, field in self.fields.items()
                },
            )
            candidate.validate()
            retire = self._confirm_ca_replacement(candidate)
            if retire is None:
                return False
            candidate.save(self.config)
            # Only once the new name is saved: a failed save must leave the CA in use.
            if retire:
                from ..tls import retire_ca

                retire_ca(candidate)
            if replace(candidate, theme_color="") != replace(self.settings, theme_color=""):
                self._unapplied = True
            self.settings = candidate
            self.public_urls.setPlainText(
                "\n".join(url for url in candidate.connection_urls if url not in candidate.lan_urls)
            )
            self.message.setText(f"Saved {self.config}. Choose Server > Restart to apply.")
            return True
        except Exception as exc:
            self.message.setText(str(exc))
            return False

    def save_settings_and_offer_restart(self):
        if self.save_settings():
            self.offer_restart_after_save()

    def offer_restart_after_save(self):
        """Saving only writes the file; offer the restart that applies it.

        Called after a save from the Settings tab or the setup guide, never
        from save_settings() itself: several flows save as a step of their
        own (showing the CA, regenerating it) and must not be interrupted.
        A stopped server needs no offer; it reads the file at its next start.
        """
        from ..lifecycle import directory_is_idle

        if directory_is_idle(self.settings.root):
            self._unapplied = False
            self.message.setText(f"Saved {self.config}. The server uses it when it starts.")
            return
        if not self._unapplied:
            # Saving unchanged settings is no reason to interrupt clients.
            self.message.setText(f"Saved {self.config}. No setting changed.")
            return
        answer = QMessageBox.question(
            self,
            "Restart the server?",
            "The saved settings apply only after a restart. Running jobs are "
            "preserved; connected clients reconnect. Restart now?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.restart_daemon()

    def regenerate_ca(self):
        if not self.save_settings():
            return
        from ..tls import ca_path, retire_ca

        if ca_path(self.settings).exists():
            answer = QMessageBox.question(
                self,
                "Regenerate the local CA?",
                "A new CA and server certificate replace the current ones. Every PC and browser "
                "that trusts the current CA must trust the new one. The old files move to a "
                "retired- folder. Restart the server to use the new CA. Regenerate it?",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            try:
                retire_ca(self.settings)
            except (OSError, ValueError) as exc:
                self.message.setText(f"The CA was not regenerated: {exc}")
                return
        self.show_local_ca()

    def show_local_ca(self):
        if not self.save_settings():
            return
        settings = self.settings

        def work():
            from ..tls import ca_path, ensure_certificates, _read
            from ..trust import validate_ca
            from cryptography.hazmat.primitives import hashes, serialization

            ensure_certificates(settings)
            certificate = validate_ca(_read(ca_path(settings)))
            return (
                certificate.public_bytes(serialization.Encoding.PEM),
                certificate.fingerprint(hashes.SHA256()).hex().upper(),
                ca_path(settings),
            )

        def display(info):
            pem, fingerprint, path = info
            dialog = QDialog(self)
            dialog.setWindowTitle("Local HTTPS CA certificate")
            dialog.resize(760, 270)
            layout = QFormLayout(dialog)
            explanation = QLabel(
                "Compare this SHA-256 fingerprint on the connecting PC before trusting the CA. "
                "Only the public certificate is exported."
            )
            explanation.setWordWrap(True)
            layout.addRow(explanation)
            field = QLineEdit(fingerprint)
            field.setReadOnly(True)
            layout.addRow("SHA-256 fingerprint", field)
            location = QLineEdit(str(path))
            location.setReadOnly(True)
            layout.addRow("Public CA certificate", location)
            copy = QPushButton("Copy fingerprint")
            copy.clicked.connect(lambda: QApplication.clipboard().setText(fingerprint))
            layout.addRow(copy)
            export = QPushButton("Export public CA certificate...")

            def save():
                target, _ = QFileDialog.getSaveFileName(
                    dialog, "Export public CA", "job-server-ca.pem", "CA certificate (*.pem)"
                )
                if target:
                    Path(target).write_bytes(pem)

            export.clicked.connect(save)
            layout.addRow(export)
            if os.name == "nt":
                trust = QPushButton("Trust CA for this Windows user...")

                def install():
                    if (
                        QMessageBox.question(
                            dialog,
                            "Trust local CA",
                            "Add this CA to the current Windows user's trusted roots? Applications using "
                            "that store will trust certificates issued by this CA.\n\nSHA-256: "
                            + fingerprint,
                        )
                        != QMessageBox.StandardButton.Yes
                    ):
                        return
                    from ..trust import trust_windows_user_ca

                    self.task(
                        lambda: trust_windows_user_ca(pem, fingerprint),
                        success_message="CA trusted for the current Windows user.",
                    )

                trust.clicked.connect(install)
                layout.addRow(trust)
            close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
            close.rejected.connect(dialog.reject)
            layout.addRow(close)
            dialog.show()
            self.ca_dialog = dialog

        self.task(work, display)

    def require_own_daemon(self):
        from ..daemon_ownership import verify_local_daemon

        verify_local_daemon(self.settings.root, urlsplit(self.client.url).port)

    def _start_daemon(self):
        settings = self.settings
        url = f"http://127.0.0.1:{settings.port}"
        if self.client.url != url:
            self.client = JobServerClient(
                url,
                settings.root / "identity" / "admin-device.key",
                timeout=3,
            )
        from ..lifecycle import start_daemon

        # Saved only for a new daemon: a running one keeps what it read at start.
        if not start_daemon(
            settings,
            self.config,
            before_launch=lambda: settings.save(self.config),
            probe=self.client,
        ):
            return "Daemon is already running; reusing it."
        self.client = JobServerClient(
            url, settings.root / "identity" / "admin-device.key", timeout=3
        )
        self._unapplied = False  # the new process read the file just saved
        return "Server is running. Active jobs are preserved."

    def _server_task(self, name, call, title, done):
        action = {
            "start": self.start_action,
            "stop": self.stop_action,
            "restart": self.restart_action,
        }[name]
        if name in self._pending_lifecycle:
            self.message.setText(f"Server {name} is already pending.")
            return
        self._pending_lifecycle.add(name)
        self.save_settings_button.setEnabled(False)
        action.setEnabled(False)

        def starting():
            self._lifecycle_running = True
            self.set_status("warning", title, "Waiting for the server to confirm completion.")

        def finished(value):
            self._lifecycle_running = False
            self._pending_lifecycle.discard(name)
            self.save_settings_button.setEnabled(not self._pending_lifecycle)
            action.setEnabled(True)
            done(value)

        def failed(message):
            self._lifecycle_running = False
            self._pending_lifecycle.discard(name)
            self.save_settings_button.setEnabled(not self._pending_lifecycle)
            action.setEnabled(True)
            self.set_status("warning", "Server operation failed", message)

        if self.busy:
            self.set_status("warning", title + " — queued", "Waiting for the current operation.")
        self.task(call, finished, on_error=failed, on_start=starting)

    def _server_started(self, _):
        self.set_status(
            "online", "Server is running", "Ready for connections. Active jobs are preserved."
        )
        self.refresh()

    def start_daemon(self):
        # A daemon this window cannot reach (its port changed while it ran, or
        # an older version started it) still holds the data folder, so a new
        # one would only exit at startup. Offer to replace it instead.
        fallback = self._offer_process_stop()
        if fallback is False:
            return

        def work():
            if fallback is not None:
                fallback()
            return self._start_daemon()

        self._server_task("start", work, "Starting server…", self._server_started)

    def _offer_process_stop(self):
        """Offer to stop an unverifiable daemon by process, for Stop/Restart.

        Returns a stop callable when this directory's daemon is running
        but cannot be verified and the user confirms stopping its process;
        False when the user declines; None when the verified path applies
        (daemon stopped, or ownership verifies). The process stop sends no
        credentials and so does not require this window's device
        registration — requiring it would deadlock the window, because
        registration itself verifies ownership before enrolling.
        """
        from ..daemon_ownership import daemon_processes
        from ..lifecycle import directory_is_idle, stop_processes_and_wait

        if self._pending_lifecycle or directory_is_idle(self.settings.root):
            return None
        try:
            self.require_own_daemon()
        except RuntimeError:
            pass
        else:
            return None
        processes = daemon_processes(self.settings.root)
        if not processes:
            return None
        listing = ", ".join(str(process.pid) for process in processes)
        answer = QMessageBox.question(
            self,
            "Stop the unverified daemon?",
            "A daemon is using this server's data folder, but it cannot be "
            "verified as this Job Server — for example it was started by an "
            "older version, or its port was changed while it ran. It cannot "
            "be stopped with credentials, and this window cannot sign in to "
            f"it. Stop its process directly (PID {listing})? No credentials "
            "are sent, and running jobs are preserved.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return False
        return lambda: stop_processes_and_wait(self.settings.root)

    def stop_daemon(self):
        from ..lifecycle import stop_and_wait

        def stopped(_):
            self.set_status("offline", "Server is OFF", "Active job supervisors are preserved.")

        fallback = self._offer_process_stop()
        if fallback is False:
            return
        if fallback is not None:
            self._server_task("stop", fallback, "Stopping server…", stopped)
            return
        if not self.require_admin_registration():
            return
        self._server_task(
            "stop",
            lambda: stop_and_wait(self.client, self.settings.root),
            "Stopping server…",
            stopped,
        )

    def open_web_ui(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        QDesktopServices.openUrl(QUrl(next(iter(self.settings.connection_urls), self.client.url)))

    def restart_daemon(self):
        from ..lifecycle import stop_and_wait

        fallback = self._offer_process_stop()
        if fallback is False:
            return
        if fallback is not None:

            def work():
                fallback()
                return self._start_daemon()

            self._server_task("restart", work, "Restarting server…", self._server_started)
            return
        if not self.require_admin_registration():
            return

        def work():
            stop_and_wait(self.client, self.settings.root)
            return self._start_daemon()

        self._server_task("restart", work, "Restarting server…", self._server_started)

    def pause(self, value):
        self.task(
            lambda: self.client.request("POST", "/admin/queue/pause", {"paused": value}),
            lambda _: self.refresh(),
            success_message="Queue paused." if value else "Queue resumed.",
        )

    def credentials(self, title):
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        layout = QFormLayout(dialog)
        username, password = QLineEdit(dialog), QLineEdit(dialog)
        username.setObjectName("username")
        password.setObjectName("password")
        password.setEchoMode(QLineEdit.EchoMode.Password)
        layout.addRow("Username", username)
        layout.addRow("Password", password)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=dialog,
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        username.setFocus()
        result = None
        if dialog.exec() == QDialog.DialogCode.Accepted:
            result = (username.text().strip(), password.text())
        password.clear()
        dialog.deleteLater()
        return result

    def sign_in(self):
        def signed_in(_):
            QMessageBox.information(self, "Success", "This administration window is signed in.")
            self.refresh()

        if self.client.key_path.exists():

            def authenticate():
                try:
                    self.client.authenticate()
                except ClientError as exc:
                    if exc.status == 401 and exc.body.get("code") == "invalid_device":
                        return "revoked"
                    raise
                return None

            def authenticated(result):
                if result == "revoked":
                    self._register_again(signed_in)
                else:
                    signed_in(result)

            self.task(authenticate, authenticated)
        else:
            credentials = self.credentials("Register administrator device")
            if credentials:

                def work():
                    self.require_own_daemon()
                    return self.client.enroll(*credentials)

                self.task(work, signed_in)

    def _own_device_id(self):
        from ..credentials import load_key

        try:
            return load_key(self.client.key_path)["device_id"]
        except Exception:
            return None

    def _register_again(self, signed_in):
        """A revoked key cannot sign in again, so replace it only after a new one is accepted."""
        if (
            QMessageBox.question(
                self,
                "Register this window again",
                "This window's device was revoked or its account was disabled. Register a new device "
                "with your username and password?",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        credentials = self.credentials("Register administrator device")
        if not credentials:
            return
        target = self.client.key_path
        pending = target.with_name(target.name + ".new")

        def work():
            self.require_own_daemon()
            pending.unlink(missing_ok=True)
            try:
                JobServerClient(self.client.url, pending, timeout=3).enroll(*credentials)
                os.replace(pending, target)
            finally:
                pending.unlink(missing_ok=True)
            self.client.token, self.client.expires = None, 0

        self.task(work, signed_in)

    def require_admin_registration(self):
        if self.client.key_path and self.client.key_path.is_file():
            return True
        QMessageBox.warning(
            self,
            "Job Server — Administrator sign-in required",
            "Use Account → Sign in / register device in this administration window before this operation.\n\n"
            "If no administrator exists yet, use Account → Create initial administrator "
            "on the server PC. This works while the daemon is running.\n\n"
            "Signing in through the browser or Job Manager does not register this window.",
        )
        return False

    def has_administrator(self):
        import sqlite3

        database = self.settings.root / "server.db"
        if not database.exists():
            return False
        connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2)
        try:
            return (
                connection.execute(
                    "SELECT 1 FROM users WHERE role='admin' AND enabled=1 LIMIT 1"
                ).fetchone()
                is not None
            )
        finally:
            connection.close()

    def open_setup(self):
        from .setup import SetupDialog

        if self.setup_dialog is None or not self.setup_dialog.isVisible():
            self.setup_dialog = SetupDialog(self)
        self.setup_dialog.show()
        self.setup_dialog.raise_()
        self.setup_dialog.activateWindow()

    def _first_setup(self):
        if not self.isVisible():
            return
        try:
            if not self.has_administrator():
                self.open_setup()
        except Exception as exc:
            self.message.setText("Unable to check setup: " + str(exc))

    def _start_and_sign_in(self, credentials=None):
        self._start_daemon()
        self.require_own_daemon()
        if self.client.key_path.exists():
            self.client.authenticate()
        elif credentials:
            self.client.enroll(*credentials)
        else:
            raise ValueError("Sign in with the existing administrator username and password")
        me = self.client.request("GET", "/me")
        if me["role"] != "admin":
            raise ValueError("An administrator account is required for this window")

    def create_administrator(self, credentials):
        from ..auth import Auth
        from ..db import Database

        db = Database(self.settings.root)
        try:
            Auth(db, self.settings).create_initial_admin(*credentials)
        finally:
            db.close()

    def create_and_sign_in(self, credentials):
        self.create_administrator(credentials)
        self._start_and_sign_in(credentials)

    def bootstrap(self):
        credentials = self.credentials("Create administrator, start server and sign in")
        if not credentials:
            return

        def created(_):
            self.message.setText("Administrator created. This window is signed in.")
            self.refresh()

        self.task(
            lambda: self.create_and_sign_in(credentials),
            created,
            success_message="Administrator created. The server is running and this window is signed in.",
        )

    def add_user(self):
        if not self.require_admin_registration():
            return
        from .account import ask_new_user

        created = ask_new_user(self)
        if created:
            username, password, role = created
            self.task(
                lambda: self.client.request(
                    "POST",
                    "/admin/users",
                    {"username": username, "password": password, "role": role},
                ),
                lambda _: self.refresh(),
                success_message="Administrator created." if role == "admin" else "User created.",
            )

    def change_password(self):
        if not self.require_admin_registration():
            return
        from .account import ask_password

        answer = ask_password(
            self,
            "Change my password",
            "Other sign-ins for this account end. This window stays signed in.",
            ask_current=True,
            revoke_label="Also revoke my other registered devices",
        )
        if not answer:
            return
        current, new, revoke = answer

        def changed(result):
            self.refresh()
            revoked = result.get("devices_revoked", 0) if isinstance(result, dict) else 0
            self.message.setText(f"Password changed. {revoked} other device(s) revoked.")

        self.task(
            lambda: self.client.request(
                "POST",
                "/me/password",
                {"current_password": current, "new_password": new, "revoke_devices": revoke},
            ),
            changed,
            success_message="Your password was changed.",
        )

    def _user_name(self, identifier):
        return self.user_records.get(identifier, {}).get("username", "this user")

    def reset_password(self):
        user = self.selected(self.users)
        if not user or not self.require_admin_registration():
            return
        from .account import ask_password

        answer = ask_password(
            self,
            "Reset password",
            f"Set a new password for {self._user_name(user)} and end their current sign-ins. "
            "Give it to them over a private channel; they can change it afterwards.",
            revoke_label="Also revoke their registered devices (recommended if the account may be compromised)",
        )
        if not answer:
            return
        _, new, revoke = answer
        self.task(
            lambda: self.client.request(
                "POST",
                f"/admin/users/{user}/password",
                {"new_password": new, "revoke_devices": revoke},
            ),
            lambda _: self.refresh(),
            success_message="Password reset.",
        )

    def toggle_user(self):
        user = self.selected(self.users)
        if user and self.user_records.get(user, {}).get("enabled", 1) == 0:
            self.enable_user()
        else:
            self.disable_user()

    def enable_user(self):
        user = self.selected(self.users)
        if not user or not self.require_admin_registration():
            return
        if (
            QMessageBox.question(
                self,
                "Enable user",
                f"Enable {self._user_name(user)}? Their password and any devices they did not lose "
                "access to start working again.",
            )
            == QMessageBox.StandardButton.Yes
        ):
            self.task(
                lambda: self.client.request("POST", f"/admin/users/{user}/enable"),
                lambda _: self.refresh(),
                success_message="User enabled.",
            )

    def toggle_role(self):
        user = self.selected(self.users)
        if not user or not self.require_admin_registration():
            return
        current = self.user_records.get(user, {}).get("role", "user")
        role = "user" if current == "admin" else "admin"
        text = (
            f"Make {self._user_name(user)} an administrator? Administrators can manage every "
            "user and job on this server, including other administrators."
            if role == "admin"
            else f"Make {self._user_name(user)} a regular user? They lose administration at once and "
            "see only their own jobs."
        )
        if (
            QMessageBox.question(self, "Change account type", text)
            == QMessageBox.StandardButton.Yes
        ):
            self.task(
                lambda: self.client.request("POST", f"/admin/users/{user}/role", {"role": role}),
                lambda _: self.refresh(),
                success_message="Account type changed.",
            )

    def delete_user(self):
        user = self.selected(self.users)
        if not user or not self.require_admin_registration():
            return
        name = self._user_name(user)
        typed, accepted = QInputDialog.getText(
            self,
            "Delete user",
            f"Delete {name} permanently? Their sign-in and devices are removed and this cannot be "
            "undone. Their finished jobs and files stay on the server under a deleted owner; "
            "administrators can still open them.\n\n"
            "To keep the account recoverable, disable it instead.\n\n"
            f"Type {name} to confirm:",
        )
        if not accepted:
            return
        if typed.strip() != name:
            self.message.setText("Not deleted: the name did not match.")
            return
        self.task(
            lambda: self.client.request("DELETE", f"/admin/users/{user}"),
            lambda _: self.refresh(),
            success_message="User deleted.",
        )

    def copy_username(self):
        user = self.selected(self.users)
        if user in self.user_records:
            QApplication.clipboard().setText(self.user_records[user]["username"])

    def copy_device_id(self):
        device = self.selected(self.devices)
        if device:
            QApplication.clipboard().setText(device)

    def copy_job_id(self):
        job = self.selected(self.jobs)
        if job:
            QApplication.clipboard().setText(job)

    def _update_account_actions(self):
        user = self.selected(self.users)
        record = self.user_records.get(user)
        own = bool(self.me) and user == self.me.get("user_id")
        signed_in = self.me is not None
        self.change_password_action.setEnabled(signed_in)
        self.add_user_action.setEnabled(signed_in)
        self.reset_password_action.setEnabled(bool(record) and not own)
        self.toggle_user_action.setEnabled(bool(record) and not own)
        self.toggle_role_action.setEnabled(bool(record) and not own)
        self.delete_user_action.setEnabled(bool(record) and not own)
        self.copy_user_action.setEnabled(bool(record))
        disabled = bool(record) and not record["enabled"]
        self.toggle_user_action.setText(
            "Enable selected user..." if disabled else "Disable selected user..."
        )
        self.toggle_role_action.setText(
            "Make selected user a regular user..."
            if record and record["role"] == "admin"
            else "Make selected user an administrator..."
        )
        tip = (
            "Your own account: use Change my password, or ask another administrator." if own else ""
        )
        for item in (
            self.reset_password_action,
            self.toggle_user_action,
            self.toggle_role_action,
            self.delete_user_action,
        ):
            item.setToolTip(tip)
        device = self.selected(self.devices)
        known = self.device_records.get(device)
        self.revoke_device_action.setEnabled(bool(known) and known["revoked_at"] is None)
        self.copy_device_action.setEnabled(device is not None)

    def _job_folder(self, identifier):
        """The job's real folder on this PC. Opens a folder only; never runs a job's file."""
        from ..files import is_link
        from ..jobs import work_directory

        if str(uuid.UUID(identifier)) != identifier:
            raise ValueError("Not a job ID")
        database = self.settings.root / "server.db"
        connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2)
        try:
            connection.row_factory = sqlite3.Row
            row = connection.execute("SELECT * FROM jobs WHERE id=?", (identifier,)).fetchone()
        finally:
            connection.close()
        if row is None:
            raise ValueError("This job is not on this server.")
        archive = row["archive_path"] if "archive_path" in row.keys() else ""
        folder = work_directory(self.settings, row["work_root"], identifier, archive_path=archive)
        if not folder.is_dir():
            raise ValueError("This job has no folder yet: its files are still being uploaded.")
        if is_link(folder) or is_link(folder.parent):
            raise ValueError("This job's folder is a link, so it was not opened.")
        return folder

    def open_job_folder(self, identifier=None):
        identifier = identifier or self.selected(self.jobs)
        if not identifier or not self.require_admin_registration():
            return
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        def opened(folder):
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
                QMessageBox.warning(self, "Job Server", f"Could not open {folder}")

        # Off the GUI thread: a stopped WSL distribution can stall any access to its path.
        self.task(lambda: self._job_folder(identifier), opened)

    @staticmethod
    def selected(table):
        row = table.currentRow()
        item = table.item(row, 0) if row >= 0 else None
        if item is None:
            return None
        identifier = item.data(Qt.ItemDataRole.UserRole)
        return identifier if identifier is not None else item.text()

    @staticmethod
    def _stuck(job):
        return job.get("state") == "RUNNING" and str(job.get("reason", "")).startswith(
            "NEEDS_RECHECK"
        )

    def move_finished_jobs(self):
        if not self.require_admin_registration():
            return
        if (
            QMessageBox.question(
                self,
                "Move finished jobs",
                "Move every job that has already ended into the finished jobs folder, as "
                "<user>/<job name>? Running and waiting jobs are not touched, and clients can "
                "still download the moved results.\n\nThe running server's folder is used: save "
                "and restart first if you have just changed it.",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return

        def done(result):
            self.message.setText(
                f"{result['queued']} finished job(s) are being moved to {result['destination']}."
            )
            self.refresh()

        self.task(lambda: self.client.request("POST", "/admin/jobs/move-finished"), done)

    def write_job_records(self):
        if not self.require_admin_registration():
            return
        if (
            QMessageBox.question(
                self,
                "Write job records",
                "Write each job's record from the server database into its job folder, as "
                ".moleditpy_server_job.json: owner, note and note history, times, outcome, "
                "the account and machine it ran under, and its activity.\n\nRecords are "
                "kept up to date as jobs change; this writes them again for every job, "
                "including jobs from before records existed. Existing records are extended, "
                "not replaced. It runs in the background a batch at a time.",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return

        def done(result):
            self.message.setText(
                f"Writing records for {result['queued']} job(s) in the background."
            )

        self.task(lambda: self.client.request("POST", "/admin/jobs/write-records"), done)

    def mark_lost(self):
        identifier = self.selected(self.jobs)
        if not identifier or not self.require_admin_registration():
            return
        if (
            QMessageBox.question(
                self,
                "Mark job as lost",
                "The server can no longer follow this job, for example after a restart of this PC. "
                "Marking it lost releases its CPU and memory reservation.\n\n"
                f"{self.job_records.get(identifier, {}).get('reason', '')}\n\n"
                "If its calculation might still be running, check first. Mark it lost?",
            )
            == QMessageBox.StandardButton.Yes
        ):
            self.task(
                lambda: self.client.request("POST", f"/admin/jobs/{identifier}/mark-lost"),
                lambda _: self.refresh(),
                success_message="Job marked as lost.",
            )

    def _update_job_actions(self):
        identifier = self.selected(self.jobs)
        record = self.job_records.get(identifier, {})
        pending = record.get("state", record.get("display_state")) in {
            "PENDING",
            "QUEUED",
            "BLOCKED",
            "HELD",
        }
        held = bool(record.get("held", False))
        self.lost_action.setEnabled(self._stuck(record))
        self.detail_action.setEnabled(identifier is not None)
        self.folder_action.setEnabled(identifier is not None)
        self.copy_job_action.setEnabled(identifier is not None)
        self.cancel_action.setEnabled(
            identifier is not None
            and record.get("state", record.get("display_state")) not in TERMINAL_STATES
        )
        self.priority_action.setEnabled(pending)
        self.note_action.setEnabled(identifier is not None)
        # A running job's reservation can be corrected too, such as a mistaken core count.
        self.resources_action.setEnabled(
            pending or record.get("state", record.get("display_state")) == "RUNNING"
        )
        if getattr(self, "dependency_action", None) is not None:
            self.dependency_action.setEnabled(pending)
        self.hold_action.setEnabled(pending and not held)
        self.release_action.setEnabled(pending and held)
        self.force_action.setEnabled(pending and not record.get("force_run", False))
        self.unforce_action.setEnabled(pending and record.get("force_run", False))
        self.owner_action.setEnabled(
            identifier is not None
            and record.get("state", record.get("display_state")) != "UPLOADING"
        )

    def open_job_details(self):
        identifier = self.selected(self.jobs)
        if identifier is None or not self.require_admin_registration():
            return
        from .job_detail import JobDetailDialog

        if self.detail_dialog is None:
            self.detail_dialog = JobDetailDialog(self)
        record = self.job_records.get(identifier, {})
        owner = self.usernames.get(record.get("owner_id"), record.get("owner_id", "—"))
        self.detail_dialog.show_job(identifier, owner)

    def set_priority(self):
        identifier = self.selected(self.jobs)
        if identifier is None or not self.require_admin_registration():
            return
        value, accepted = QInputDialog.getInt(
            self,
            "Set job priority",
            "Higher numbers run first; equal priorities keep submission order.",
            self.job_records.get(identifier, {}).get("priority", 0),
            -1000,
            1000,
        )
        if accepted:
            self.task(
                lambda: self.client.request(
                    "POST", f"/admin/jobs/{identifier}/priority", {"priority": value}
                ),
                lambda _: self.refresh(),
                success_message="Job priority updated.",
            )

    def change_resources(self):
        identifier = self.selected(self.jobs)
        if identifier is None or not self.require_admin_registration():
            return
        current = (self.job_records.get(identifier, {}).get("spec") or {}).get("resources") or {}
        dialog = QDialog(self)
        dialog.setWindowTitle("Change reserved cores and memory")
        form = QFormLayout(dialog)
        running = self.job_records.get(identifier, {}).get("state") == "RUNNING"
        form.addRow(
            QLabel(
                (
                    "What this running job takes from the server's budget. The change counts at once; "
                    "the running process itself is not touched. "
                    if running
                    else "What this waiting job takes from the server's budget while it runs. "
                )
                + "0 and 0 suit a job that only waits for something else."
            )
        )
        # A forced job may hold more than the budget; showing it clamped would shrink it on OK.
        cpus = int(current.get("cpus_per_task", 1))
        memory_mb = int(current.get("memory_mb", 512))
        cores = FocusSpinBox()
        cores.setRange(0, max(self.settings.cpus, 1, cpus))
        cores.setValue(cpus)
        memory = GBSpinBox(max(self.settings.memory_mb, 1, memory_mb))
        memory.setMinimum(0)
        memory.set_mb(memory_mb)
        form.addRow("CPU cores", cores)
        form.addRow("Memory", memory)
        gpus = None
        if self.settings.gpus or current.get("gpus"):
            gpus = FocusSpinBox()
            gpus.setRange(0, max(self.settings.gpus, int(current.get("gpus", 0))))
            gpus.setValue(int(current.get("gpus", 0)))
            # Its devices are fixed in the environment it started with.
            gpus.setEnabled(not running)
            form.addRow("GPUs", gpus)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        body = {"cpus_per_task": cores.value(), "memory_mb": memory.mb()}
        if gpus is not None and not running:
            body["gpus"] = gpus.value()
        self.task(
            lambda: self.client.request("POST", f"/admin/jobs/{identifier}/resources", body),
            lambda _: self.refresh(),
            success_message="Reservation changed.",
        )

    def change_dependency(self):
        identifier = self.selected(self.jobs)
        if identifier is None or not self.require_admin_registration():
            return
        spec = self.job_records.get(identifier, {}).get("spec") or {}
        current_after = (spec.get("after_job") or "").strip()
        current_chain = bool(spec.get("chain_any", False))
        dialog = QDialog(self)
        dialog.setWindowTitle("Change dependency (after job)")
        form = QFormLayout(dialog)
        hint = QLabel(
            "Wait for another job to finish before starting. Choose None to clear the "
            "dependency and let this job queue immediately."
        )
        hint.setWordWrap(True)
        form.addRow(hint)
        selector = QComboBox()
        selector.setEditable(True)
        selector.addItem("(None — start without waiting)", "")
        others = sorted(
            (
                (jid, rec)
                for jid, rec in self.job_records.items()
                if jid != identifier
            ),
            key=lambda item: (item[1].get("created_at") or 0, item[0]),
            reverse=True,
        )
        selected_index = 0
        for jid, rec in others:
            number = rec.get("number")
            name = (rec.get("spec") or {}).get("name") or jid[:8]
            state_label = rec.get("display_state") or rec.get("state") or ""
            prefix = f"#{number} · " if number is not None else ""
            selector.addItem(f"{prefix}{name} ({state_label}) — {jid}", jid)
            if jid == current_after:
                selected_index = selector.count() - 1
        if current_after and selected_index == 0:
            selector.setCurrentText(current_after)
        else:
            selector.setCurrentIndex(selected_index)
        form.addRow("After job", selector)
        chain_any = QCheckBox("Continue even if the earlier job fails")
        chain_any.setChecked(current_chain if current_after else False)

        def selected_after():
            idx = selector.currentIndex()
            if idx >= 0 and selector.currentText() == selector.itemText(idx):
                return (selector.itemData(idx) or "").strip()
            return selector.currentText().strip()

        def sync_chain():
            has_after = bool(selected_after())
            chain_any.setEnabled(has_after)
            if not has_after:
                chain_any.setChecked(False)

        selector.currentTextChanged.connect(lambda _text: sync_chain())
        sync_chain()
        form.addRow("", chain_any)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        after_job = selected_after() or None
        body = {
            "after_job": after_job,
            "chain_any": bool(chain_any.isChecked()) if after_job else False,
        }
        self.task(
            lambda: self.client.request("POST", f"/jobs/{identifier}/dependency", body),
            lambda _: self.refresh(),
            success_message="Dependency updated." if after_job else "Dependency cleared.",
        )

    def edit_note(self):
        identifier = self.selected(self.jobs)
        if identifier is None or not self.require_admin_registration():
            return
        current = (self.job_records.get(identifier, {}).get("spec") or {}).get("note") or ""
        text, accepted = QInputDialog.getMultiLineText(
            self,
            "Edit note",
            "Free text kept with this job and shown in the shared queue:",
            current,
        )
        if not accepted or text == current:
            return
        if len(text) > NOTE_MAX:
            self.message.setText(f"A note can be at most {NOTE_MAX} characters.")
            return
        self.task(
            lambda: self.client.request("POST", f"/jobs/{identifier}/note", {"note": text}),
            lambda _: self.refresh(),
            success_message="Note saved." if text else "Note cleared.",
        )

    def hold(self, value=True):
        identifier = self.selected(self.jobs)
        if identifier is None or not self.require_admin_registration():
            return
        self.task(
            lambda: self.client.request("POST", f"/jobs/{identifier}/hold", {"held": value}),
            lambda _: self.refresh(),
            success_message="Job held; it will not start until released."
            if value
            else "Hold released.",
        )

    def force_run(self, value=True):
        identifier = self.selected(self.jobs)
        if identifier is None or not self.require_admin_registration():
            return
        if (
            value
            and QMessageBox.question(
                self,
                "Force run selected job",
                "Start this waiting job ahead of queue order, even while paused, and override CPU, "
                "memory and active-job limits? Existing jobs keep running. Dependencies still apply. "
                "Overcommitting memory can cause jobs to fail.",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        # The one thing a force run does not override: say so when it applies, so a
        # job that stays waiting does not look like a request that was lost.
        earlier = (self.job_records.get(identifier, {}).get("spec") or {}).get("after_job")
        requested = (
            f"Force run requested. This job waits for job {earlier} to finish and starts after that."
            if earlier
            else "Force run requested. The job starts within a few seconds."
        )
        self.task(
            lambda: self.client.request(
                "POST", f"/admin/jobs/{identifier}/force-run", {"force_run": value}
            ),
            lambda _: self.refresh(),
            success_message=requested if value else "Force-run request cancelled.",
        )

    def change_owner(self):
        """Hand the selected job to another enabled user."""
        identifier = self.selected(self.jobs)
        if identifier is None or not self.require_admin_registration():
            return
        current = self.job_records.get(identifier, {}).get("owner_id")
        users = sorted(
            (u for u in self.user_records.values() if u.get("enabled") and u["id"] != current),
            key=lambda u: u["username"].lower(),
        )
        if not users:
            self.message.setText("No other enabled user to give this job to.")
            return
        names = [u["username"] for u in users]
        name, accepted = QInputDialog.getItem(
            self,
            "Change owner",
            f"Give this job, now owned by {self.usernames.get(current, '(deleted user)')}, to:\n"
            "It moves to their job list and counts against their running limit.",
            names,
            0,
            False,
        )
        if not accepted:
            return
        user_id = users[names.index(name)]["id"]
        self.task(
            lambda: self.client.request(
                "POST", f"/admin/jobs/{identifier}/owner", {"user_id": user_id}
            ),
            lambda _: self.refresh(),
            success_message=f"Job given to {name}.",
        )

    def cancel(self):
        job_id = self.selected(self.jobs)
        if (
            job_id
            and self.require_admin_registration()
            and QMessageBox.question(self, "Cancel job", "Stop this job and its child processes?")
            == QMessageBox.StandardButton.Yes
        ):
            self.task(
                lambda: self.client.request("POST", f"/jobs/{job_id}/cancel"),
                lambda _: self.refresh(),
                success_message="Job cancellation requested.",
            )

    def disable_user(self):
        user = self.selected(self.users)
        if (
            user
            and QMessageBox.question(
                self,
                "Disable user",
                f"Disable {self._user_name(user)}? Their sign-ins and devices stop working at once. "
                "Their queued and running jobs are not cancelled. You can enable the account later.",
            )
            == QMessageBox.StandardButton.Yes
        ):
            self.task(
                lambda: self.client.request("POST", f"/admin/users/{user}/disable"),
                lambda _: self.refresh(),
                success_message="User disabled.",
            )

    def revoke_device(self):
        device = self.selected(self.devices)
        if (
            device
            and QMessageBox.question(
                self,
                "Revoke device",
                "This is this window's own device. It stays signed out until you register again "
                "with your password. Revoke it?"
                if device == self.own_device
                else "Revoke this device key and its active tokens? This cannot be undone; "
                "the device has to register again.",
            )
            == QMessageBox.StandardButton.Yes
        ):
            self.task(
                lambda: self.client.request("POST", f"/admin/devices/{device}/revoke"),
                lambda _: self.refresh(),
                success_message="Device revoked.",
            )

    def closeEvent(self, event):
        if self.detail_dialog is not None:
            self.detail_dialog.close()
        if self.setup_dialog is not None:
            self.setup_dialog.close()
        self.timer.stop()
        # Window disposal never shuts down the separately owned daemon.
        super().closeEvent(event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange and not self.isMinimized():
            QTimer.singleShot(0, self.refresh)

    def showEvent(self, event):
        self.timer.start()
        super().showEvent(event)
        if not self._setup_checked:
            self._setup_checked = True
            QTimer.singleShot(0, self._first_setup)

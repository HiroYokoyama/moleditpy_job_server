"""Qt is imported only when a menu action opens a window."""


def missing_dependencies():
    from importlib.util import find_spec
    from .runtime import DEPENDENCY_FLOORS

    return [name for name in (*DEPENDENCY_FLOORS, "pydantic") if find_spec(name) is None]


def pip_command(packages):
    """The command that installs or updates *packages* for this very Python."""
    import sys
    from .runtime import DEPENDENCY_FLOORS

    python = "python" if getattr(sys, "frozen", False) else sys.executable
    if " " in python:
        # PowerShell takes a quoted program for a text unless & comes first.
        python = ("& " if sys.platform == "win32" else "") + f'"{python}"'
    requirements = " ".join(f'"{name}>={DEPENDENCY_FLOORS[name]}"' for name in packages)
    return f"{python} -m pip install --upgrade {requirements}"


def dependency_dialog(parent, missing):
    from PySide6.QtWidgets import QMessageBox
    from .runtime import DEPENDENCY_FLOORS

    QMessageBox.warning(
        parent,
        "Job Server — Missing libraries",
        "Job Server could not load these Python libraries: "
        + ", ".join(missing)
        + "\n\nInstall or repair the dependencies in the Python environment used by MoleditPy, "
        "then try opening Job Server again.\n\n"
        + pip_command(DEPENDENCY_FLOORS)
        + "\n\nFor a portable/frozen MoleditPy application, use its supported dependency "
        "installation method. A separate daemon Python environment also needs these libraries.",
    )


def server_outdated(config=None):
    """The outdated libraries that would keep the server from starting.

    Empty if the server runs in a Python of its own: this one does not matter then.
    """
    import sys
    from .runtime import outdated_dependencies
    from .settings import Settings

    try:
        if Settings.load(config).python_executable or getattr(sys, "frozen", False):
            return {}
    except (OSError, ValueError, TypeError):
        pass  # the window reports unreadable settings itself
    return outdated_dependencies()


def outdated_dialog(parent, outdated):
    """Tell how to update before the setup runs into it; True to open anyway."""
    from PySide6.QtWidgets import QApplication, QMessageBox
    from .runtime import DEPENDENCY_FLOORS

    versions = "\n".join(
        f"  {name}: {installed or 'unknown'} installed, {DEPENDENCY_FLOORS[name]} or later needed"
        for name, installed in outdated.items()
    )
    command = pip_command(outdated)
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle("Job Server — Outdated libraries")
    box.setText("The server cannot start with these Python libraries:\n\n" + versions)
    box.setInformativeText(
        "Close MoleditPy, run this in a terminal and open Job Server again:\n\n"
        + command
        + "\n\nA server that is already running is not affected."
    )
    copy = box.addButton("Copy Command", QMessageBox.ButtonRole.AcceptRole)
    anyway = box.addButton("Open Anyway", QMessageBox.ButtonRole.DestructiveRole)
    box.addButton(QMessageBox.StandardButton.Close)
    box.setDefaultButton(copy)
    box.exec()
    if box.clickedButton() is copy:
        QApplication.clipboard().setText(command)
    return box.clickedButton() is anyway


def may_open(parent, config=None):
    """Check the libraries before the window opens, not when the setup starts the server."""
    missing = missing_dependencies()
    if missing:
        dependency_dialog(parent, missing)
        return False
    outdated = server_outdated(config)
    return not outdated or outdated_dialog(parent, outdated)


def initialize(context):
    from pathlib import Path

    icon = str(Path(__file__).parent / "web" / "icon.png")

    def open_dashboard():
        existing = context.get_window("job_server_dashboard")
        if existing is not None:
            existing.show()
            existing.raise_()
            existing.activateWindow()
            return
        parent = context.get_main_window()
        if not may_open(parent):
            return
        try:
            from .ui.dashboard import Dashboard

            dialog = Dashboard(parent)
        except ImportError as exc:
            # Include missing transitive modules and broken binary imports that
            # cannot be detected by find_spec, without hiding unrelated errors.
            dependency_dialog(parent, [exc.name or str(exc)])
            return
        context.register_window("job_server_dashboard", dialog)
        dialog.show()

    # Users & Devices, Settings and Open Logs live inside the dashboard window
    # (tabs and File menu), so MoleditPy needs only this one entry.
    context.add_menu_action("Extensions/Job Server...", open_dashboard, icon=icon)

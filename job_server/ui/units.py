"""Memory and storage are stored in MB (API and settings) but shown in GiB (1024 MB), the unit Windows calls GB."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDoubleSpinBox, QSpinBox

MB_PER_GB = 1024

#: What "Storage per user/job" does, for the Settings tab and the setup guide.
STORAGE_HELP = (
    "Storage per user/job: a running job is stopped as FAILED once its work folder, scratch "
    "files included, passes this size. Large ORCA or Gaussian jobs can write many GiB of "
    "scratch, so set it to what this PC's disk can spare per job. It also limits a user's "
    "queued input files together and the size of a folder's ZIP download."
)


def gb(mb):
    """Return an MB amount in GiB, always to one decimal place, such as "16.0", "0.5" or "—"."""
    if mb is None or isinstance(mb, bool) or not isinstance(mb, (int, float)):
        return "—"
    return f"{mb / MB_PER_GB:.1f}"


def byte_size(size_bytes):
    """Return a byte count in binary units, such as "512 B", "1.5 KB" or "—"."""
    if (
        size_bytes is None
        or isinstance(size_bytes, bool)
        or not isinstance(size_bytes, (int, float))
    ):
        return "—"
    if size_bytes < 1024:
        return f"{int(size_bytes)} B"
    value = float(size_bytes)
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1024
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}"


class FocusedWheel:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, event):
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()


class FocusSpinBox(FocusedWheel, QSpinBox):
    pass


class GBSpinBox(FocusedWheel, QDoubleSpinBox):
    """Edits an MB setting in GiB, rounding back to whole MB once the value is edited."""

    def __init__(self, maximum_mb, parent=None):
        super().__init__(parent)
        self.setDecimals(1)
        self.setSingleStep(0.5)
        self.setSuffix(" GiB")
        self.setRange(0.1, maximum_mb / MB_PER_GB)
        self._exact = self._shown = None

    def mb(self):
        # One decimal of GiB is 102.4 MB, so an untouched field keeps the exact amount.
        if self._exact is not None and self.value() == self._shown:
            return self._exact
        return round(self.value() * MB_PER_GB)

    def set_mb(self, value):
        self.setValue(value / MB_PER_GB)
        # Unless the range clamped it, the shown value is only the rounding of this one.
        fits = abs(self.value() - value / MB_PER_GB) <= 0.5 / 10 ** self.decimals() + 1e-9
        self._exact, self._shown = (value, self.value()) if fits else (None, None)

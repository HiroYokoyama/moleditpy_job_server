"""A dial for a share of capacity, and a trend line of the last few minutes."""

import math
import time

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QSizePolicy, QToolTip, QWidget

# The spans the dashboard offers as buttons, as (seconds, label), and the longer
# ones it offers in a list beside them; the server keeps the longest.
SPANS = (
    (5 * 60, "5 min"),
    (15 * 60, "15 min"),
    (60 * 60, "1 h"),
    (6 * 60 * 60, "6 h"),
    (24 * 60 * 60, "24 h"),
)
LONG_SPANS = (
    (7 * 24 * 60 * 60, "7 days"),
    (30 * 24 * 60 * 60, "30 days"),
    (90 * 24 * 60 * 60, "3 months"),
)
DEFAULT_SPAN = SPANS[0]
TREND_LIGHT, TREND_DARK = "#2a78d6", "#3987e5"
#: One colour per line where a trend has several, such as one per GPU. The
#: first is the single-line colour, so GPU 0 reads like every other trend.
SERIES_COLORS = (
    "#2a78d6",
    "#e8710a",
    "#12a4a4",
    "#8e44ad",
    "#c62828",
    "#6d8b1e",
    "#d4a017",
    "#5c6bc0",
)


def _dark(widget):
    return widget.palette().window().color().lightness() < 128


def _ink(widget, alpha):
    color = QColor(widget.palette().windowText().color())
    color.setAlphaF(alpha)
    return color


class Gauge(QWidget):
    """A 270° dial with the percentage in its middle; keeps QProgressBar's value()."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._value = 0
        self._known = False
        self._color = QColor("#2e7d32")
        self.mark = None
        self.setFixedSize(QSize(68, 68))

    def setMark(self, value):
        """A light dotted tick across the dial at ``value`` percent, or none."""
        mark = None if value is None else max(0.0, min(100.0, float(value)))
        if mark != self.mark:
            self.mark = mark
            self.update()

    def setValue(self, value):
        self._value = max(0, min(100, int(value)))
        self.update()

    def value(self):
        return self._value

    def setKnown(self, known):
        self._known = bool(known)
        self.update()

    def setColor(self, color):
        self._color = QColor(color)
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        side = min(self.width(), self.height()) - 8
        rect = QRectF((self.width() - side) / 2, (self.height() - side) / 2, side, side)
        # Qt angles are in 1/16 degree, counter-clockwise from 3 o'clock: start at
        # 7:30 and sweep clockwise through 270 degrees.
        start, span = 225 * 16, -270 * 16
        track = QPen(_ink(self, 0.15), 7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        painter.setPen(track)
        painter.drawArc(rect, start, span)
        if self._known and self._value > 0:
            painter.setPen(QPen(self._color, 7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawArc(rect, start, int(span * self._value / 100))
        if self.mark is not None:
            # Where the limit falls, such as every core busy, as a light dotted tick.
            angle = math.radians(225 - 270 * self.mark / 100)
            centre, radius = rect.center(), side / 2
            inner, outer = radius - 8, radius + 6
            dots = QPen(_ink(self, 0.7), 1.6, Qt.PenStyle.CustomDashLine, Qt.PenCapStyle.FlatCap)
            dots.setDashPattern([1.0, 1.0])
            painter.setPen(dots)
            painter.drawLine(
                QPointF(centre.x() + inner * math.cos(angle), centre.y() - inner * math.sin(angle)),
                QPointF(centre.x() + outer * math.cos(angle), centre.y() - outer * math.sin(angle)),
            )
        font = QFont(self.font())
        font.setBold(True)
        font.setPointSizeF(max(7.0, font.pointSizeF()))
        painter.setFont(font)
        painter.setPen(_ink(self, 0.9 if self._known else 0.45))
        painter.drawText(
            rect, Qt.AlignmentFlag.AlignCenter, f"{self._value}%" if self._known else "—"
        )


def round_top(largest):
    """A round number above the largest count (1, 2, 5, 10, 20, 50...), so the line
    never lies on the top of the plot and the scale changes rarely."""
    step = 1.0
    while True:
        for factor in (1, 2, 5):
            if factor * step > largest:
                return factor * step
        step *= 10


class Trend(QWidget):
    """One measure over the chosen span, with its value under the pointer."""

    def __init__(self, unit="", maximum=None, parent=None, clock=time.time):
        super().__init__(parent)
        self.unit = unit
        self.maximum = maximum
        self.clock = clock
        self.samples = []
        self.span, self.span_label = DEFAULT_SPAN
        self.gap = 30.0
        #: (time, gap) pairs: samples older than the time are averages, as far
        #: apart as the gap allows before the line breaks.
        self.tiers = ()
        self.marker = None
        #: Extra lines drawn instead of the single one: a list of sample lists.
        self.series = None
        self.series_label = "GPU"
        self._hover = None
        self.setMouseTracking(True)
        self.setMinimumHeight(76)
        self.setMaximumHeight(80)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_samples(self, samples, gap=None):
        """``(time, value)`` pairs, oldest first; None or a missing stretch breaks the line."""
        self.samples = [(when, None if value is None else float(value)) for when, value in samples]
        if gap is not None:
            self.gap = gap
        self._hover = None
        self.update()

    def set_series(self, series, gap=None):
        """Several lines at once, one colour each and no fill, such as one per GPU.
        The first also drives the pointer read-out, which names every line."""
        self.series = [
            [(when, None if value is None else float(value)) for when, value in samples]
            for samples in series
        ]
        self.set_samples(self.series[0] if self.series else [], gap)

    def set_marker(self, value, label=""):
        """A dotted line at ``value`` with a small label, or none when ``value`` is None."""
        marker = None if value is None else (float(value), label)
        if marker != self.marker:
            self.marker = marker
            self.update()

    def set_span(self, seconds, label):
        self.span, self.span_label = seconds, label
        self._hover = None
        self.update()

    def _visible(self, samples=None):
        horizon = self.clock() - self.span
        return [
            (when, value)
            for when, value in (self.samples if samples is None else samples)
            if when >= horizon
        ]

    def _scale(self):
        values = [value for _, value in self._visible() if value is not None]
        if self.maximum is not None:
            return self.maximum or 1.0
        return round_top(max(values + [0.0]))

    def top_label(self):
        """What the line at the top of the plot stands for."""
        return f"{self._scale():g}{self.unit}"

    def _axis_font(self):
        font = QFont(self.font())
        font.setPointSizeF(max(6.5, font.pointSizeF() - 1.5))
        return font

    def _ceiling(self):
        """Where the top-of-scale line sits: low enough for its label to sit above it."""
        return QFontMetricsF(self._axis_font()).height() + 2

    def _plot_height(self):
        """The line's own height, above the small time axis."""
        return self.height() - QFontMetricsF(self._axis_font()).height() - 3

    def _gap_after(self, when):
        limit = self.gap
        for older, gap in self.tiers:
            if when < older and gap > limit:
                limit = gap
        return limit

    def _points(self, samples=None):
        """(time, value, point) per drawn sample; a None point where the line must break.

        A card is a few hundred pixels wide and a long span holds thousands of rows,
        so each pixel column keeps only its lowest and highest sample: the line looks
        the same, peaks included, for a fraction of the work on every repaint."""
        now, top = self.clock(), self._scale()
        ceiling = self._ceiling()
        width, height = self.width() - 2, self._plot_height() - ceiling - 2
        points, previous, column, bucket = [], None, None, []

        def flush():
            if len(bucket) > 2:
                low = min(bucket, key=lambda entry: entry[1])
                high = max(bucket, key=lambda entry: entry[1])
                chosen = [low] if low is high else sorted((low, high), key=lambda e: e[0])
            else:
                chosen = bucket
            for when, value, x in chosen:
                y = ceiling + height * (1 - min(value, top) / top)
                points.append((when, value, QPointF(x, y)))
            bucket.clear()

        for when, value in self._visible(samples):
            # The server samples every few seconds; a longer silence is time it was not running.
            if previous is not None and when - previous > self._gap_after(previous):
                flush()
                points.append((previous, None, None))
            previous = when
            if value is None:
                flush()
                points.append((when, None, None))
                continue
            x = 1 + width * (1 - (now - when) / self.span)
            if int(x) != column:
                flush()
                column = int(x)
            bucket.append((when, value, x))
        flush()
        return points

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(_ink(self, 0.12), 1))
        base = self._plot_height() - 1.5
        painter.drawLine(QPointF(0, base), QPointF(self.width(), base))
        # The top of the scale: without it a line's height says nothing.
        painter.setPen(QPen(_ink(self, 0.22), 1))
        painter.drawLine(QPointF(0, self._ceiling()), QPointF(self.width(), self._ceiling()))
        # Says what the line spans; without it the width means nothing.
        painter.setFont(self._axis_font())
        painter.setPen(_ink(self, 0.55))
        axis = QRectF(0, self._plot_height(), self.width(), self.height() - self._plot_height())
        painter.drawText(
            axis,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom,
            f"{self.span_label} ago",
        )
        painter.drawText(axis, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom, "now")
        color = QColor(TREND_DARK if _dark(self) else TREND_LIGHT)
        if self.series is not None:
            # Several lines and no fill: overlapping areas would hide each other.
            for index, samples in enumerate(self.series):
                line, started = QPainterPath(), False
                for _when, _value, point in self._points(samples):
                    if point is None:
                        started = False
                    elif started:
                        line.lineTo(point)
                    else:
                        line.moveTo(point)
                        started = True
                painter.setPen(
                    QPen(
                        QColor(SERIES_COLORS[index % len(SERIES_COLORS)]),
                        2,
                        Qt.PenStyle.SolidLine,
                        Qt.PenCapStyle.RoundCap,
                        Qt.PenJoinStyle.RoundJoin,
                    )
                )
                painter.drawPath(line)
            self._paint_labels(painter)
            if self._hover is not None:
                x = self._hover[2].x()
                painter.setPen(QPen(_ink(self, 0.35), 1))
                painter.drawLine(QPointF(x, 0), QPointF(x, self._plot_height()))
            return
        points = self._points()
        path, started = QPainterPath(), False
        for _when, _value, point in points:
            if point is None:
                started = False
            elif started:
                path.lineTo(point)
            else:
                path.moveTo(point)
                started = True
        # A faint fill under the line gives the plot weight without hiding the figure over it.
        shade = QColor(color)
        shade.setAlphaF(0.10)
        run = []
        for _when, _value, point in [*points, (None, None, None)]:
            if point is not None:
                run.append(point)
                continue
            if len(run) > 1:
                area = QPainterPath(QPointF(run[0].x(), base))
                for corner in run:
                    area.lineTo(corner)
                area.lineTo(QPointF(run[-1].x(), base))
                painter.fillPath(area, shade)
            run = []
        painter.setPen(
            QPen(
                color, 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin
            )
        )
        painter.drawPath(path)
        if self.marker is not None:
            # A dotted line at a level worth knowing, such as where every core is busy.
            level, text = self.marker
            top = self._scale()
            span = self._plot_height() - self._ceiling() - 2
            y = self._ceiling() + span * (1 - min(level, top) / top)
            painter.setPen(QPen(_ink(self, 0.45), 1, Qt.PenStyle.DotLine))
            painter.drawLine(QPointF(0, y), QPointF(self.width(), y))
            if text:
                height = QFontMetricsF(painter.font()).height()
                painter.setPen(_ink(self, 0.55))
                painter.drawText(
                    QRectF(0, y - height - 1, self.width(), height),
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom,
                    text,
                )
        self._paint_labels(painter)
        if self._hover is not None:
            _when, _value, point = self._hover
            painter.setPen(QPen(_ink(self, 0.35), 1))
            painter.drawLine(QPointF(point.x(), 0), QPointF(point.x(), self._plot_height()))
            painter.setPen(QPen(self.palette().window().color(), 2))
            painter.setBrush(color)
            painter.drawEllipse(point, 4, 4)

    def _paint_labels(self, painter):
        # What the top line stands for, just above its right end.
        height = QFontMetricsF(painter.font()).height()
        corner = QRectF(0, self._ceiling() - height - 1, self.width(), height)
        painter.setPen(_ink(self, 0.55))
        painter.drawText(
            corner, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom, self.top_label()
        )

    def describe(self, when, value):
        if self.series is not None:
            stamp = time.strftime("%H:%M:%S", time.localtime(when))
            values = []
            for index, samples in enumerate(self.series):
                at = dict(samples).get(when)
                values.append(
                    f"{self.series_label} {index} "
                    + ("—" if at is None else f"{at:.0f}{self.unit}")
                )
            return f"{stamp} — " + " · ".join(values)
        stamp = time.strftime("%H:%M:%S", time.localtime(when))
        amount = f"{value:.0f}" if self.unit == "%" or value == int(value) else f"{value:.1f}"
        return f"{stamp} — {amount}{self.unit}"

    def mouseMoveEvent(self, event):
        x = event.position().x()
        nearest = min(
            ((when, value, point) for when, value, point in self._points() if point is not None),
            key=lambda sample: abs(sample[2].x() - x),
            default=None,
        )
        # Only a sample close to the pointer is described: across a gap there is nothing to read.
        if nearest is None or abs(nearest[2].x() - x) > 12:
            self._hover = None
            QToolTip.hideText()
        else:
            self._hover = nearest
            QToolTip.showText(
                event.globalPosition().toPoint(), self.describe(nearest[0], nearest[1]), self
            )
        self.update()

    def leaveEvent(self, event):
        self._hover = None
        QToolTip.hideText()
        self.update()
        super().leaveEvent(event)


def percent(used, budget):
    try:
        return max(0.0, min(100.0, 100.0 * used / budget))
    except (TypeError, ZeroDivisionError):
        return None

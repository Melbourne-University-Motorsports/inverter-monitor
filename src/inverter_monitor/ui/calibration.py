from __future__ import annotations

import time
from collections import deque

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from inverter_monitor.calibration import (
    CALIBRATION_WATCH_ADDRESSES,
    DEFAULT_RESOLVER_DELAY,
    DEFAULT_TARGET_RPM,
    DIRECTION_MIN_RPM,
    EEPROM_COMMIT_COMMAND,
    EEPROM_COMMIT_UNLOCK,
    EEPROM_STATE_BUSY,
    GAMMA_ADJUST_ADDRESS,
    GAMMA_ADJUST_EEPROM_ADDRESS,
    GAMMA_TOLERANCE_X10,
    HAND_TURN_RPM,
    MAX_GAMMA_ADJUST_X10,
    MAX_RESOLVER_DELAY,
    MIN_GAMMA_ADJUST_X10,
    RESOLVER_DELAY_COMMAND_ADDRESS,
    RESOLVER_DELAY_EEPROM_ADDRESS,
    VSM_FAULT,
    VSM_RECYCLE,
    VSM_WAIT,
    CalibrationReading,
    clamp_delay,
    clamp_gamma_x10,
    direction_matches_goal,
    encode_u16,
    evaluate_speed_agreement,
    gamma_converged,
    gamma_error_x10,
    gamma_follows_forward,
    gamma_goal_x10,
    inferred_forward,
    next_gamma_adjust,
    read_calibration,
    write_blocked_reason,
)
from inverter_monitor.store import StoreSnapshot
from inverter_monitor.ui.theme import (
    BORDER,
    CARD_MARGINS,
    DIM,
    FAULT,
    OK,
    PAGE_MARGINS,
    PANEL_ALT,
    WARN,
    mono_font,
    set_tone,
)
from inverter_monitor.ui.widgets import Card


# A Gamma write changes Delta on the inverter side, so the loop needs a round
# trip to come back before another correction is meaningful. This is a rate
# limit, not a per-value latch: once it expires, Apply Next sends again.
GAMMA_RESEND_COOLDOWN_S = 0.5


def _counts(value: int | None) -> str:
    return "not reading" if value is None else str(value)


def _deg_x10(value: int | None) -> str:
    if value is None:
        return "not reading"
    return f"{value}  ({value / 10:.1f}°)"


def _signed_deg_x10(value: int) -> str:
    return f"{value:+d}  ({value / 10:+.1f}°)"


def _vsm_short(vsm: int | None) -> str:
    names = {
        0: "0 · Start",
        1: "1 · Pre-charge Init",
        2: "2 · Pre-charge Active",
        3: "3 · Pre-charge Complete",
        4: "4 · Wait",
        5: "5 · Ready",
        6: "6 · Motor Running",
        7: "7 · Fault",
        14: "14 · Shutdown",
        15: "15 · Recycle Power",
    }
    if vsm is None:
        return "VSM —"
    return f"VSM {names.get(vsm, str(vsm))}"


def _how_to(*steps: str) -> QVBoxLayout:
    box = QVBoxLayout()
    box.setContentsMargins(0, 2, 0, 8)
    box.setSpacing(4)
    for index, step in enumerate(steps, start=1):
        label = QLabel(f"{index}.  {step}")
        label.setWordWrap(True)
        box.addWidget(label)
    return box


class _StatusBadge(QLabel):
    """Semantic status pill that never appends misleading ON/off suffixes."""

    def __init__(self, text: str = "—", tone: str | None = "dim", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setObjectName("flagChip")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.set_badge(text, tone)

    def set_badge(self, text: str, tone: str | None) -> None:
        self.setText(text)
        set_tone(self, tone)


class _Callout(QFrame):
    """Sub-card callout for step goals, warnings, and instructions."""

    def __init__(self, title: str, body: str = "", tone: str | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("subCard")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(2)
        self.title_label = QLabel(title)
        self.title_label.setObjectName("liveBadge")
        self.body_label = QLabel(body)
        self.body_label.setWordWrap(True)
        layout.addWidget(self.title_label)
        if body:
            layout.addWidget(self.body_label)
        else:
            self.body_label.hide()
        set_tone(self, tone)

    def set_content(self, title: str, body: str, tone: str | None = None) -> None:
        self.title_label.setText(title)
        self.body_label.setText(body)
        self.body_label.setVisible(bool(body))
        set_tone(self, tone)


class _CountsCard(Card):
    """Shows the RMS GUI integer (e.g. 900) with an optional engineering note."""

    def __init__(self, title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(*CARD_MARGINS)
        heading = QLabel(title)
        heading.setObjectName("muted")
        self._value = QLabel("—")
        self._value.setObjectName("metric")
        self._note = QLabel("")
        self._note.setObjectName("unit")
        self._note.setWordWrap(True)
        layout.addWidget(heading)
        layout.addWidget(self._value)
        layout.addWidget(self._note)
        layout.addStretch()

    def set_counts(self, value: int | None, note: str = "", *, tone: str | None = None) -> None:
        missing = value is None
        self._value.setText("—" if missing else str(value))
        self._note.setText("not available on this source" if missing else note)
        set_tone(self._value, "dim" if missing else tone)


class _ErrorBar(QWidget):
    """Visual convergence bar for Gamma error centered at 0 with ±tolerance green band."""

    SPAN_X10 = 200  # ±20.0° full-scale visual range; larger errors clamp to edges.

    def __init__(self, tolerance_x10: int = GAMMA_TOLERANCE_X10, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._tolerance = tolerance_x10
        self._error: int | None = None
        self.setMinimumHeight(34)
        self.setMaximumHeight(34)

    def set_error(self, error_x10: int | None) -> None:
        if self._error != error_x10:
            self._error = error_x10
            self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = self.width()
        h = self.height()
        pad_x = 12
        track_h = 10
        track_y = (h - track_h) / 2
        track_w = max(20, w - 2 * pad_x)
        track_rect = QRectF(pad_x, track_y, track_w, track_h)

        # Base track
        painter.setPen(QPen(QColor(BORDER), 1))
        painter.setBrush(QColor(PANEL_ALT))
        painter.drawRoundedRect(track_rect, 5, 5)

        # Green convergence zone centered at 0 (±tolerance, at least 10px wide so it's visible)
        center_x = pad_x + track_w / 2
        tol_half = max(7.0, (self._tolerance / self.SPAN_X10) * (track_w / 2))
        zone = QRectF(center_x - tol_half, track_y + 1, tol_half * 2, track_h - 2)
        painter.setPen(Qt.PenStyle.NoPen)
        ok_fill = QColor(OK)
        ok_fill.setAlpha(95)
        painter.setBrush(ok_fill)
        painter.drawRoundedRect(zone, 3, 3)

        # Center tick
        painter.setPen(QPen(QColor(OK), 1.5))
        painter.drawLine(int(center_x), int(track_y - 3), int(center_x), int(track_y + track_h + 3))

        if self._error is None:
            painter.end()
            return

        clamped = max(-self.SPAN_X10, min(self.SPAN_X10, self._error))
        norm = clamped / self.SPAN_X10
        marker_x = center_x + norm * (track_w / 2 - 4)

        if abs(self._error) <= self._tolerance:
            color = QColor(OK)
        elif abs(self._error) <= 60:
            color = QColor(WARN)
        else:
            color = QColor(FAULT)

        painter.setPen(QPen(QColor("#14161a"), 1.5))
        painter.setBrush(color)
        painter.drawEllipse(QRectF(marker_x - 6, h / 2 - 6, 12, 12))

        # Subtle edge indicators if clamped beyond ±200
        if abs(self._error) > self.SPAN_X10:
            painter.setPen(QPen(color, 1.5))
            arrow = "◀" if self._error < 0 else "▶"
            x_pos = 2 if self._error < 0 else w - 12
            painter.drawText(int(x_pos), int(h / 2 + 4), arrow)

        painter.end()


class _SessionStrip(Card):
    """Persistent top bar: RAM vs EEPROM values + live connection/safety pills."""

    revert_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 8, 14, 8)
        outer.setSpacing(6)

        top = QHBoxLayout()
        top.setSpacing(16)

        # Left: Memory Values vs EEPROM table
        left = QVBoxLayout()
        left.setSpacing(4)
        self.summary = QLabel("Memory Values (RAM) vs Saved EEPROM")
        self.summary.setObjectName("muted")
        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(2)
        now_h = QLabel("RAM (Active)")
        saved_h = QLabel("EEPROM (Saved)")
        now_h.setObjectName("muted")
        saved_h.setObjectName("muted")
        delay_h = QLabel("Resolver Delay")
        gamma_h = QLabel("Gamma Adjust")
        self.delay_now = QLabel("not reading")
        self.delay_ee = QLabel("not reading")
        self.gamma_now = QLabel("not reading")
        self.gamma_ee = QLabel("not reading")
        self.delay_note = _StatusBadge("—", "dim")
        self.gamma_note = _StatusBadge("—", "dim")
        grid.addWidget(now_h, 0, 1)
        grid.addWidget(saved_h, 0, 2)
        grid.addWidget(delay_h, 1, 0)
        grid.addWidget(self.delay_now, 1, 1)
        grid.addWidget(self.delay_ee, 1, 2)
        grid.addWidget(self.delay_note, 1, 3)
        grid.addWidget(gamma_h, 2, 0)
        grid.addWidget(self.gamma_now, 2, 1)
        grid.addWidget(self.gamma_ee, 2, 2)
        grid.addWidget(self.gamma_note, 2, 3)
        grid.setColumnStretch(4, 1)
        left.addWidget(self.summary)
        left.addLayout(grid)

        # Right: Live safety badges + Revert RAM to EEPROM escape hatch
        right = QVBoxLayout()
        right.setSpacing(6)
        pills = QHBoxLayout()
        pills.setSpacing(6)
        self.rs232_badge = _StatusBadge("RS232 OFF", "warn")
        self.vsm_badge = _StatusBadge("VSM —", "dim")
        self.enable_badge = _StatusBadge("ENABLE —", "dim")
        pills.addStretch()
        pills.addWidget(self.rs232_badge)
        pills.addWidget(self.vsm_badge)
        pills.addWidget(self.enable_badge)

        actions = QHBoxLayout()
        actions.addStretch()
        self.revert_btn = QPushButton("Revert RAM to EEPROM")
        self.revert_btn.setEnabled(False)
        self.revert_btn.setToolTip("Write saved EEPROM Delay & Gamma back into active RAM.")
        self.revert_btn.clicked.connect(self.revert_requested.emit)
        actions.addWidget(self.revert_btn)

        right.addLayout(pills)
        right.addLayout(actions)
        right.addStretch()

        top.addLayout(left, 1)
        top.addLayout(right)
        outer.addLayout(top)

        # Global safety/connection banner (visible across ALL steps when blocked)
        self.global_banner = QLabel("")
        self.global_banner.setWordWrap(True)
        self.global_banner.hide()
        outer.addWidget(self.global_banner)

    def update_from(
        self,
        reading: CalibrationReading,
        *,
        rs232: bool,
        source: str,
        blocked: str | None,
    ) -> None:
        self.delay_now.setText(_counts(reading.delay_command))
        self.delay_ee.setText(_counts(reading.delay_eeprom))
        self.gamma_now.setText(_deg_x10(reading.gamma_adjust_x10))
        self.gamma_ee.setText(_deg_x10(reading.gamma_eeprom_x10))
        _set_sync_badge(self.delay_note, reading.delay_matches_eeprom())
        _set_sync_badge(self.gamma_note, reading.gamma_matches_eeprom())

        if rs232:
            self.rs232_badge.set_badge("RS232 LIVE", "ok")
        else:
            self.rs232_badge.set_badge("RS232 OFF", "warn")

        vsm_text = _vsm_short(reading.vsm)
        if reading.vsm in (VSM_WAIT, VSM_FAULT):
            self.vsm_badge.set_badge(vsm_text, "ok" if reading.vsm == VSM_WAIT else "warn")
        elif reading.vsm is None:
            self.vsm_badge.set_badge(vsm_text, "dim")
        else:
            self.vsm_badge.set_badge(vsm_text, "fault")

        if reading.enable is None:
            self.enable_badge.set_badge("ENABLE —", "dim")
        elif reading.enable == 0:
            self.enable_badge.set_badge("ENABLE OFF", "ok")
        else:
            self.enable_badge.set_badge("ENABLE ON", "fault")

        any_diff = (
            reading.delay_matches_eeprom() is False
            or reading.gamma_matches_eeprom() is False
        )
        have_ee = reading.delay_eeprom is not None or reading.gamma_eeprom_x10 is not None
        self.revert_btn.setEnabled(rs232 and blocked is None and any_diff and have_ee)

        if blocked:
            self.global_banner.setText(f"Writes blocked: {blocked}")
            set_tone(self.global_banner, "fault")
            self.global_banner.show()
        elif not rs232:
            msg = (
                "RS232 is not running — connect over RS232 in the top bar to tune or save calibration."
                if source == "RS232"
                else "Switch to RS232 in the top bar — calibration writes require RS232 Memory View."
            )
            self.global_banner.setText(msg)
            set_tone(self.global_banner, "warn")
            self.global_banner.show()
        else:
            self.global_banner.hide()
            set_tone(self.global_banner, None)


def _set_sync_badge(badge: _StatusBadge, match: bool | None) -> None:
    if match is True:
        badge.set_badge("Matches EEPROM", "ok")
    elif match is False:
        badge.set_badge("Unsaved in RAM", "warn")
    else:
        badge.set_badge("—", "dim")


class _StepPage(QWidget):
    def __init__(
        self,
        title: str,
        goal: str,
        *steps: str,
        show_prev: bool = True,
        show_next: bool = True,
        next_label: str = "Next Step →",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        heading = QLabel(title)
        heading.setObjectName("vsmName")
        inner = QVBoxLayout()
        inner.setContentsMargins(16, 6, 12, 10)
        inner.setSpacing(8)
        inner.addWidget(heading)
        if goal:
            self.goal_callout = _Callout("Goal", goal, tone=None)
            inner.addWidget(self.goal_callout)
        if steps:
            inner.addLayout(_how_to(*steps))
        self.body = QVBoxLayout()
        self.body.setSpacing(8)
        inner.addLayout(self.body)
        inner.addStretch()

        nav = QHBoxLayout()
        self.prev_btn = QPushButton("← Previous")
        self.next_btn = QPushButton(next_label)
        self.next_btn.setObjectName("primary")
        if show_prev:
            nav.addWidget(self.prev_btn)
        else:
            self.prev_btn.hide()
        nav.addStretch()
        if show_next:
            nav.addWidget(self.next_btn)
        else:
            self.next_btn.hide()
        inner.addLayout(nav)

        wrap = QWidget()
        wrap.setLayout(inner)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(wrap)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(scroll)


class CalibrationPage(QWidget):
    """Guided resolver calibration. Iterate in RAM; EEPROM is an optional last persist."""

    ram_write_requested = Signal(int, int)
    eeprom_commit_requested = Signal()

    _STEP_LABELS = (
        "1. Setup",
        "2. Resolver delay",
        "3. Direction",
        "4. Gamma adjust",
        "5. Save EEPROM",
    )

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._rs232 = False
        self._reading = CalibrationReading()
        self._motion: deque[tuple[int, int]] = deque(maxlen=24)
        self._peak_cos: int | None = None
        self._peak_delay: int | None = None
        self._pending_delay: int | None = None
        self._next_gamma: int | None = None
        self._gamma_sent_at: float | None = None
        self._gamma_from: int | None = None
        self._manual_delay_touched = False
        self._manual_gamma_touched = False
        # Last Gamma correction taken while Delta was valid, with the RPM it was
        # measured at. Kept so it can be sent with the motor stopped.
        self._staged_gamma: int | None = None
        self._staged_delta: int | None = None
        self._staged_rpm: int | None = None
        self._history: list[str] = []

        self.steps = QListWidget()
        self.steps.setFixedWidth(220)
        for label in self._STEP_LABELS:
            QListWidgetItem(label, self.steps)
        self.steps.setCurrentRow(0)

        self.stack = QStackedWidget()
        self.setup_page = self._build_setup()
        self.delay_page = self._build_delay()
        self.direction_page = self._build_direction()
        self.gamma_page = self._build_gamma()
        self.save_page = self._build_save()
        self._pages = (
            self.setup_page,
            self.delay_page,
            self.direction_page,
            self.gamma_page,
            self.save_page,
        )
        for index, page in enumerate(self._pages):
            self.stack.addWidget(page)
            page.prev_btn.clicked.connect(lambda _=False, i=index: self._go_step(i - 1, -1))
            page.next_btn.clicked.connect(lambda _=False, i=index: self._go_step(i + 1, +1))
        self.steps.currentRowChanged.connect(self.stack.setCurrentIndex)

        self.session = _SessionStrip()
        self.session.revert_requested.connect(self._revert_ram_to_eeprom)
        self.write_status = QLabel("")
        self.write_status.setWordWrap(True)
        self.write_status.hide()

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self.steps)
        splitter.addWidget(self.stack)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)

        root = QVBoxLayout(self)
        root.setContentsMargins(*PAGE_MARGINS)
        root.setSpacing(8)
        root.addWidget(self.session)
        root.addWidget(splitter, 1)
        root.addWidget(self.write_status)
        self._refresh_delay_skip()

    def poll_addresses(self) -> tuple[int, ...]:
        return CALIBRATION_WATCH_ADDRESSES

    @property
    def next_gamma(self) -> int | None:
        return self._next_gamma

    def _go_step(self, target: int, direction: int) -> None:
        if target == 1 and self.skip_delay.isChecked():
            target += direction
        target = max(0, min(len(self._pages) - 1, target))
        self.steps.setCurrentRow(target)

    # ------------------------------------------------------------------
    # Step 1: Setup
    # ------------------------------------------------------------------
    def _build_setup(self) -> _StepPage:
        page = _StepPage(
            "1. Setup & Pre-Flight Checks",
            "Confirm RS232 is connected and the inverter is safe to tune in RAM before spinning the shaft.",
            show_prev=False,
            next_label="Start Calibration →",
        )
        checklist = Card()
        cl_layout = QGridLayout(checklist)
        cl_layout.setContentsMargins(*CARD_MARGINS)
        cl_layout.setHorizontalSpacing(14)
        cl_layout.setVerticalSpacing(8)

        self.check_rs232_badge = _StatusBadge("WAITING", "warn")
        self.check_rs232_text = QLabel("Connect RS232 in the top toolbar to read and tune calibration words.")
        self.check_rs232_text.setWordWrap(True)

        self.check_safety_badge = _StatusBadge("WAITING", "dim")
        self.check_safety_text = QLabel("Inverter must be disabled (Enable OFF) in Wait (4) or Fault (7).")
        self.check_safety_text.setWordWrap(True)

        self.check_signals_badge = _StatusBadge("WAITING", "dim")
        self.check_signals_text = QLabel("Waiting for live Delay, Gamma, and Feedback Speed readings.")
        self.check_signals_text.setWordWrap(True)

        rows = (
            ("RS232 Link", self.check_rs232_badge, self.check_rs232_text),
            ("Write Safety", self.check_safety_badge, self.check_safety_text),
            ("Resolver Signals", self.check_signals_badge, self.check_signals_text),
        )
        for row_idx, (name, badge, text) in enumerate(rows):
            lbl = QLabel(name)
            lbl.setObjectName("liveBadge")
            cl_layout.addWidget(lbl, row_idx, 0)
            cl_layout.addWidget(badge, row_idx, 1)
            cl_layout.addWidget(text, row_idx, 2)
        cl_layout.setColumnStretch(2, 1)

        # Keep legacy banner attributes for any callers/tests that inspect them
        self.source_banner = QLabel("Start RS232.")
        self.source_banner.setWordWrap(True)
        self.source_banner.hide()
        self.state_banner = QLabel("")
        self.state_banner.setWordWrap(True)
        self.state_banner.hide()

        bench_card = _Callout(
            "Bench / Dyno Physical Setup",
            "• Motor shaft must be free to turn externally (by hand, drill, or dyno).\n"
            "• Keep HV motor phases connected — back-EMF is required for Voltage Feedback Speed and Delta Resolver.\n"
            "• Do NOT command torque or enable the inverter; you spin the motor externally while Enable stays OFF.",
        )

        self.skip_delay = QCheckBox("SIN/COS encoder — skip Step 2 (Resolver delay)")
        self.skip_delay.toggled.connect(self._refresh_delay_skip)

        page.body.addWidget(checklist)
        page.body.addWidget(bench_card)
        page.body.addWidget(self.skip_delay)
        return page

    # ------------------------------------------------------------------
    # Step 2: Resolver Delay
    # ------------------------------------------------------------------
    def _build_delay(self) -> _StepPage:
        page = _StepPage(
            "2. Resolver Delay",
            "Target: Maximize Cos corr by sweeping Delay (0–6250, typical start 1100) while holding the shaft fixed at a Cos peak.",
            "Phase A — Find shaft peak: slowly turn the shaft by hand until Cos corr is highest (Sin corr near 0), then hold the shaft still.",
            "Click Reset Peak so earlier shaft movement doesn't skew the peak tracker.",
            "Phase B — Sweep delay: use nudges or type a Delay value until Cos corr is maximized, then click Apply Peak.",
        )
        self.cos_card = _CountsCard("Cos corr (×100)")
        self.sin_card = _CountsCard("Sin corr (×100)")
        self.delay_live = _CountsCard("Active Delay (RAM)")
        row = QHBoxLayout()
        row.addWidget(self.cos_card)
        row.addWidget(self.sin_card)
        row.addWidget(self.delay_live)

        # Peak tracker sub-card
        peak_card = Card()
        peak_layout = QHBoxLayout(peak_card)
        peak_layout.setContentsMargins(*CARD_MARGINS)
        self.peak_label = QLabel("No peak recorded yet — hold shaft at Cos peak, then sweep delay.")
        self.peak_label.setWordWrap(True)
        self.use_peak_btn = QPushButton("Apply Peak")
        self.use_peak_btn.setObjectName("primary")
        self.use_peak_btn.clicked.connect(self._use_peak_delay)
        self.reset_peak_btn = QPushButton("Reset Peak")
        self.reset_peak_btn.clicked.connect(self._reset_peak)
        peak_layout.addWidget(self.peak_label, 1)
        peak_layout.addWidget(self.use_peak_btn)
        peak_layout.addWidget(self.reset_peak_btn)

        # Manual + nudge controls card
        ctrl_card = Card()
        ctrl_layout = QVBoxLayout(ctrl_card)
        ctrl_layout.setContentsMargins(*CARD_MARGINS)
        ctrl_layout.setSpacing(8)

        manual_row = QHBoxLayout()
        manual_row.addWidget(QLabel("Manual Delay (0–6250)"))
        self.delay_spin = QSpinBox()
        self.delay_spin.setRange(0, MAX_RESOLVER_DELAY)
        self.delay_spin.setValue(DEFAULT_RESOLVER_DELAY)
        self.delay_spin.valueChanged.connect(self._on_delay_spin_edited)
        self.write_delay_btn = QPushButton("Write Delay")
        self.write_delay_btn.clicked.connect(self._write_manual_delay)
        self.set_1100_btn = QPushButton(f"Start at {DEFAULT_RESOLVER_DELAY}")
        self.set_1100_btn.clicked.connect(lambda: self._write_delay(DEFAULT_RESOLVER_DELAY))
        manual_row.addWidget(self.delay_spin)
        manual_row.addWidget(self.write_delay_btn)
        manual_row.addWidget(self.set_1100_btn)
        manual_row.addStretch()

        self._delay_write_buttons = [self.set_1100_btn, self.use_peak_btn, self.write_delay_btn]
        nudges = QHBoxLayout()
        nudges.addWidget(QLabel("Nudge"))
        for delta in (-100, -10, -1, 1, 10, 100):
            btn = QPushButton(f"{delta:+d}")
            btn.clicked.connect(lambda _checked=False, step=delta: self._nudge_delay(step))
            nudges.addWidget(btn)
            self._delay_write_buttons.append(btn)
        nudges.addStretch()

        self.delay_status = QLabel("")
        self.delay_status.setObjectName("muted")
        self.delay_status.setWordWrap(True)
        self.delay_status.hide()

        ctrl_layout.addLayout(manual_row)
        ctrl_layout.addLayout(nudges)
        ctrl_layout.addWidget(self.delay_status)

        page.body.addLayout(row)
        page.body.addWidget(peak_card)
        page.body.addWidget(ctrl_card)
        return page

    # ------------------------------------------------------------------
    # Step 3: Direction & Phase Check
    # ------------------------------------------------------------------
    def _build_direction(self) -> _StepPage:
        page = _StepPage(
            "3. Direction & Phase Check",
            f"Verify two checks before tuning Gamma: (A) hand-turning forward (≥ {HAND_TURN_RPM} RPM) increases Gamma Resolver; "
            f"(B) drill-spinning (≥ {DIRECTION_MIN_RPM} RPM) makes Feedback Speed and Voltage Feedback Speed match in sign and magnitude.",
            "Check A (Hand-turn): spin forward by hand — Feedback Speed should be positive and Gamma Resolver should climb (0 → 3600).",
            f"Check B (Drill spin): spin at ≥ {DIRECTION_MIN_RPM} RPM — Feedback Speed and Voltage Feedback Speed must agree. If signs disagree, swap any two motor phase leads.",
        )
        self.speed_card = _CountsCard("Feedback speed (RPM)")
        self.voltage_speed_card = _CountsCard("Voltage feedback speed (RPM)")
        self.gamma_resolver_card = _CountsCard("Gamma resolver (×10)")
        row = QHBoxLayout()
        row.addWidget(self.speed_card)
        row.addWidget(self.voltage_speed_card)
        row.addWidget(self.gamma_resolver_card)

        checks_card = Card()
        cg = QGridLayout(checks_card)
        cg.setContentsMargins(*CARD_MARGINS)
        cg.setHorizontalSpacing(14)
        cg.setVerticalSpacing(8)

        self.forward_chip = _StatusBadge("STOPPED", "dim")
        self.forward_desc = QLabel(f"Turn shaft by hand (≥ {HAND_TURN_RPM} RPM) to identify forward (+RPM).")
        self.forward_desc.setWordWrap(True)

        self.gamma_dir_chip = _StatusBadge("WAITING", "dim")
        self.gamma_dir_desc = QLabel("Gamma Resolver should climb when spinning forward.")
        self.gamma_dir_desc.setWordWrap(True)

        self.speed_match_chip = _StatusBadge(f"NEED ≥ {DIRECTION_MIN_RPM} RPM", "dim")
        self.speed_match_desc = QLabel(f"Spin with a drill at ≥ {DIRECTION_MIN_RPM} RPM to compare back-EMF voltage speed.")
        self.speed_match_desc.setWordWrap(True)

        for idx, (title, badge, desc) in enumerate(
            (
                ("Shaft Direction", self.forward_chip, self.forward_desc),
                ("Gamma Follows Forward", self.gamma_dir_chip, self.gamma_dir_desc),
                ("Speed & Phase Match", self.speed_match_chip, self.speed_match_desc),
            )
        ):
            lbl = QLabel(title)
            lbl.setObjectName("liveBadge")
            cg.addWidget(lbl, idx, 0)
            cg.addWidget(badge, idx, 1)
            cg.addWidget(desc, idx, 2)
        cg.setColumnStretch(2, 1)

        reset_row = QHBoxLayout()
        self.reset_motion_btn = QPushButton("Reset direction samples")
        self.reset_motion_btn.clicked.connect(self._reset_motion)
        reset_row.addWidget(self.reset_motion_btn)
        reset_row.addStretch()

        self.direction_detail = QLabel("")
        self.direction_detail.setWordWrap(True)
        self.direction_detail.hide()

        page.body.addLayout(row)
        page.body.addWidget(checks_card)
        page.body.addLayout(reset_row)
        page.body.addWidget(self.direction_detail)
        return page

    # ------------------------------------------------------------------
    # Step 4: Gamma Adjust (Auto + Manual)
    # ------------------------------------------------------------------
    def _build_gamma(self) -> _StepPage:
        page = _StepPage(
            "4. Gamma Adjust (Auto & Manual)",
            f"Target: Delta Resolver = +900 ± {GAMMA_TOLERANCE_X10} (+90.0° ± {GAMMA_TOLERANCE_X10 / 10:.1f}°) Forward, "
            f"or −900 ± {GAMMA_TOLERANCE_X10} (−90.0° ± {GAMMA_TOLERANCE_X10 / 10:.1f}°, wraps 2700) Reverse. "
            f"Spin externally ≥ {DIRECTION_MIN_RPM} RPM (≥ Target RPM uses latched 1000 RPM Delta).",
        )
        self.delta_card = _CountsCard("Delta resolver (×10)")
        self.gamma_card = _CountsCard("Active Gamma (RAM)")
        self.gamma_speed_card = _CountsCard("Speed (RPM)")
        row = QHBoxLayout()
        row.addWidget(self.delta_card)
        row.addWidget(self.gamma_card)
        row.addWidget(self.gamma_speed_card)

        # Target + convergence visual card
        target_card = Card()
        tc_layout = QVBoxLayout(target_card)
        tc_layout.setContentsMargins(14, 10, 14, 10)
        tc_layout.setSpacing(6)

        ctrl_top = QHBoxLayout()
        self.forward_radio = QRadioButton("Forward (+900 / +90.0°)")
        self.reverse_radio = QRadioButton("Reverse (−900 / −90.0°)")
        self.forward_radio.setChecked(True)
        self.direction_group = QButtonGroup(self)
        self.direction_group.addButton(self.forward_radio)
        self.direction_group.addButton(self.reverse_radio)
        self.forward_radio.toggled.connect(self._gamma_goal_changed)

        self.target_rpm = QSpinBox()
        self.target_rpm.setRange(100, 8000)
        self.target_rpm.setValue(DEFAULT_TARGET_RPM)
        self.target_rpm.setToolTip(
            "At or above Target RPM, reads the inverter's latched Delta_at_1000RPM register; "
            "below Target RPM (down to 300 RPM), uses live filtered Delta."
        )
        self.target_rpm.valueChanged.connect(self._target_rpm_changed)

        self.gamma_converged_chip = _StatusBadge("WAITING", "dim")

        ctrl_top.addWidget(self.forward_radio)
        ctrl_top.addWidget(self.reverse_radio)
        ctrl_top.addStretch()
        ctrl_top.addWidget(QLabel("Target RPM"))
        ctrl_top.addWidget(self.target_rpm)
        ctrl_top.addSpacing(8)
        ctrl_top.addWidget(self.gamma_converged_chip)

        self.gamma_error_label = QLabel(
            f"Target: +900 (+90.0°)  ·  Tolerance: ±{GAMMA_TOLERANCE_X10} (±{GAMMA_TOLERANCE_X10 / 10:.1f}°)  ·  Waiting for Delta"
        )
        self.gamma_error_label.setWordWrap(True)
        self.error_bar = _ErrorBar(GAMMA_TOLERANCE_X10)

        self.direction_mismatch_banner = QLabel("")
        self.direction_mismatch_banner.setWordWrap(True)
        self.direction_mismatch_banner.hide()

        tc_layout.addLayout(ctrl_top)
        tc_layout.addWidget(self.gamma_error_label)
        tc_layout.addWidget(self.error_bar)
        tc_layout.addWidget(self.direction_mismatch_banner)

        # Auto-converge & Manual override side-by-side so both are immediately visible
        controls_row = QHBoxLayout()
        controls_row.setSpacing(10)

        auto_card = QFrame()
        auto_card.setObjectName("subCard")
        auto_layout = QVBoxLayout(auto_card)
        auto_layout.setContentsMargins(12, 10, 12, 10)
        auto_layout.setSpacing(6)
        auto_heading = QLabel("Auto-Converge")
        auto_heading.setObjectName("liveBadge")
        self.apply_gamma_btn = QPushButton("Apply Next")
        self.apply_gamma_btn.setObjectName("primary")
        self.apply_gamma_btn.setEnabled(False)
        self.apply_gamma_btn.clicked.connect(self._apply_gamma)
        self.gamma_formula_label = QLabel("")
        self.gamma_formula_label.setObjectName("muted")
        self.gamma_formula_label.setWordWrap(True)
        self.gamma_status = QLabel("Waiting for Delta and Gamma.")
        self.gamma_status.setObjectName("muted")
        self.gamma_status.setWordWrap(True)
        auto_layout.addWidget(auto_heading)
        auto_layout.addWidget(self.apply_gamma_btn)
        auto_layout.addWidget(self.gamma_formula_label)
        auto_layout.addWidget(self.gamma_status)
        auto_layout.addStretch()

        manual_card = QFrame()
        manual_card.setObjectName("subCard")
        manual_layout = QVBoxLayout(manual_card)
        manual_layout.setContentsMargins(12, 10, 12, 10)
        manual_layout.setSpacing(6)
        manual_heading = QLabel("Manual Override")
        manual_heading.setObjectName("liveBadge")
        manual_hint = QLabel(
            "Type any signed Gamma (Deg × 10) or nudge if auto-converge hunts."
        )
        manual_hint.setObjectName("muted")
        manual_hint.setWordWrap(True)

        manual_row = QHBoxLayout()
        self.manual_gamma_spin = QSpinBox()
        self.manual_gamma_spin.setRange(MIN_GAMMA_ADJUST_X10, MAX_GAMMA_ADJUST_X10)
        self.manual_gamma_spin.setValue(0)
        self.manual_gamma_spin.valueChanged.connect(self._on_manual_gamma_edited)
        self.manual_gamma_deg = QLabel("(0.0°)")
        self.manual_gamma_deg.setObjectName("muted")
        self.write_manual_gamma_btn = QPushButton("Write Gamma")
        self.write_manual_gamma_btn.clicked.connect(self._write_manual_gamma)
        self.sync_gamma_btn = QPushButton("Sync RAM")
        self.sync_gamma_btn.clicked.connect(self._sync_manual_gamma_from_ram)
        manual_row.addWidget(self.manual_gamma_spin)
        manual_row.addWidget(self.manual_gamma_deg)
        manual_row.addWidget(self.write_manual_gamma_btn)
        manual_row.addWidget(self.sync_gamma_btn)
        manual_row.addStretch()

        self._gamma_manual_buttons = [self.write_manual_gamma_btn]
        nudge_row = QHBoxLayout()
        for delta in (-100, -10, -1, 1, 10, 100):
            btn = QPushButton(f"{delta:+d}")
            btn.clicked.connect(lambda _checked=False, step=delta: self._nudge_gamma(step))
            nudge_row.addWidget(btn)
            self._gamma_manual_buttons.append(btn)
        nudge_row.addStretch()

        manual_layout.addWidget(manual_heading)
        manual_layout.addWidget(manual_hint)
        manual_layout.addLayout(manual_row)
        manual_layout.addLayout(nudge_row)
        manual_layout.addStretch()

        controls_row.addWidget(auto_card, 1)
        controls_row.addWidget(manual_card, 1)

        # Iteration / write log
        log_label = QLabel("Calibration Write Log")
        log_label.setObjectName("muted")
        self.gamma_log = QTextEdit()
        self.gamma_log.setReadOnly(True)
        self.gamma_log.setFont(mono_font(11))
        self.gamma_log.setMaximumHeight(96)
        self.gamma_log.setPlaceholderText("RAM and EEPROM writes will appear here with RPM and Delta context.")

        page.body.addLayout(row)
        page.body.addWidget(target_card)
        page.body.addLayout(controls_row)
        page.body.addWidget(log_label)
        page.body.addWidget(self.gamma_log)
        return page

    # ------------------------------------------------------------------
    # Step 5: Save EEPROM
    # ------------------------------------------------------------------
    def _build_save(self) -> _StepPage:
        page = _StepPage(
            "5. Save to EEPROM",
            "Optional final step: commit your tuned RAM Delay and Gamma to non-volatile EEPROM so they survive a 12V power cycle.",
            show_next=False,
        )
        diff_card = Card()
        diff_layout = QGridLayout(diff_card)
        diff_layout.setContentsMargins(*CARD_MARGINS)
        diff_layout.setHorizontalSpacing(18)
        diff_layout.setVerticalSpacing(8)

        for col, text in enumerate(("Parameter", "Saved (EEPROM)", "Active (RAM)", "Status")):
            h = QLabel(text)
            h.setObjectName("muted")
            diff_layout.addWidget(h, 0, col)

        self.save_delay_ee = QLabel("not reading")
        self.save_delay_ram = QLabel("not reading")
        self.save_delay_badge = _StatusBadge("—", "dim")

        self.save_gamma_ee = QLabel("not reading")
        self.save_gamma_ram = QLabel("not reading")
        self.save_gamma_badge = _StatusBadge("—", "dim")

        diff_layout.addWidget(QLabel("Resolver Delay (0x0118)"), 1, 0)
        diff_layout.addWidget(self.save_delay_ee, 1, 1)
        diff_layout.addWidget(self.save_delay_ram, 1, 2)
        diff_layout.addWidget(self.save_delay_badge, 1, 3)

        diff_layout.addWidget(QLabel("Gamma Adjust (0x011A)"), 2, 0)
        diff_layout.addWidget(self.save_gamma_ee, 2, 1)
        diff_layout.addWidget(self.save_gamma_ram, 2, 2)
        diff_layout.addWidget(self.save_gamma_badge, 2, 3)
        diff_layout.setColumnStretch(4, 1)

        self.ram_vs_eeprom = QLabel("Start RS232.")
        self.ram_vs_eeprom.setWordWrap(True)

        action_row = QHBoxLayout()
        self.program_btn = QPushButton("Program EEPROM")
        self.program_btn.setObjectName("danger")
        self.program_btn.setEnabled(False)
        self.program_btn.clicked.connect(self.eeprom_commit_requested.emit)
        action_row.addWidget(self.program_btn)
        action_row.addStretch()

        post_card = _Callout(
            "What happens during & after Program EEPROM",
            "1. While programming (EEprom_State = 7), EEPROM readbacks temporarily drop to 0 — this is normal. Do NOT cut 12V power.\n"
            "2. Once done, VSM enters Recycle Power (15).\n"
            "3. Turn 12V OFF for 20–30 seconds, then turn 12V back ON and confirm the Saved column matches your tuned values.",
        )

        page.body.addWidget(diff_card)
        page.body.addWidget(self.ram_vs_eeprom)
        page.body.addLayout(action_row)
        page.body.addWidget(post_card)
        return page

    # ------------------------------------------------------------------
    # Actions & Event Handlers
    # ------------------------------------------------------------------
    def _refresh_delay_skip(self) -> None:
        skip = self.skip_delay.isChecked()
        self.delay_page.setEnabled(not skip)
        self._update_step_badges()

    def _current_delay(self) -> int:
        if self._pending_delay is not None:
            return clamp_delay(self._pending_delay)
        if self._reading.delay_command is not None:
            return clamp_delay(self._reading.delay_command)
        return DEFAULT_RESOLVER_DELAY

    def _on_delay_spin_edited(self, _value: int) -> None:
        self._manual_delay_touched = True

    def _write_manual_delay(self) -> None:
        self._write_delay(self.delay_spin.value())

    def _nudge_delay(self, step: int) -> None:
        target = clamp_delay(self._current_delay() + step)
        self.delay_spin.blockSignals(True)
        self.delay_spin.setValue(target)
        self.delay_spin.blockSignals(False)
        self._write_delay(target)

    def _write_delay(self, value: int) -> None:
        delay = clamp_delay(value)
        self._pending_delay = delay
        self.ram_write_requested.emit(RESOLVER_DELAY_COMMAND_ADDRESS, encode_u16(delay))

    def _use_peak_delay(self) -> None:
        if self._peak_delay is None:
            self.write_status.setText("No peak recorded yet — rotate/sweep to capture a peak first.")
            set_tone(self.write_status, "warn")
            self.write_status.show()
            return
        self.delay_spin.blockSignals(True)
        self.delay_spin.setValue(self._peak_delay)
        self.delay_spin.blockSignals(False)
        self._write_delay(self._peak_delay)

    def _reset_peak(self) -> None:
        self._peak_cos = None
        self._peak_delay = None
        self.peak_label.setText("Peak cleared — hold shaft still and sweep delay.")

    def _reset_motion(self) -> None:
        self._motion.clear()
        self._update_direction(self._reading)

    def _forward_selected(self) -> bool:
        return self.forward_radio.isChecked()

    def _gamma_goal_changed(self) -> None:
        # A different goal is a different correction; a value staged under the
        # old goal must not be sendable.
        self._staged_gamma = self._staged_delta = self._staged_rpm = None
        self._refresh_gamma_proposal()

    def _target_rpm_changed(self) -> None:
        self._staged_gamma = self._staged_delta = self._staged_rpm = None
        self._refresh_gamma_proposal()

    def _on_manual_gamma_edited(self, value: int) -> None:
        self._manual_gamma_touched = True
        self.manual_gamma_deg.setText(f"({value / 10:.1f}°)")

    def _sync_manual_gamma_from_ram(self) -> None:
        if self._reading.gamma_adjust_x10 is None:
            return
        val = clamp_gamma_x10(self._reading.gamma_adjust_x10)
        self.manual_gamma_spin.blockSignals(True)
        self.manual_gamma_spin.setValue(val)
        self.manual_gamma_spin.blockSignals(False)
        self.manual_gamma_deg.setText(f"({val / 10:.1f}°)")
        self._manual_gamma_touched = False

    def _write_manual_gamma(self) -> None:
        self._send_gamma_value(clamp_gamma_x10(self.manual_gamma_spin.value()), manual=True)

    def _nudge_gamma(self, step: int) -> None:
        base = (
            self._reading.gamma_adjust_x10
            if self._reading.gamma_adjust_x10 is not None
            else self.manual_gamma_spin.value()
        )
        target = clamp_gamma_x10(base + step)
        self.manual_gamma_spin.blockSignals(True)
        self.manual_gamma_spin.setValue(target)
        self.manual_gamma_spin.blockSignals(False)
        self.manual_gamma_deg.setText(f"({target / 10:.1f}°)")
        self._send_gamma_value(target, manual=True)

    def _send_gamma_value(self, value: int, *, manual: bool) -> None:
        if not self._rs232:
            return
        if write_blocked_reason(
            self._reading.vsm, self._reading.enable, self._reading.inverter_mode
        ):
            return
        if not manual and self._cooldown_remaining() > 0.0:
            return
        if not manual:
            self._gamma_sent_at = time.monotonic()
        self._gamma_from = self._reading.gamma_adjust_x10
        self.ram_write_requested.emit(GAMMA_ADJUST_ADDRESS, encode_u16(value))
        self._refresh_gamma_proposal()

    def _revert_ram_to_eeprom(self) -> None:
        if not self._rs232:
            return
        if write_blocked_reason(
            self._reading.vsm, self._reading.enable, self._reading.inverter_mode
        ):
            return
        if self._reading.delay_eeprom is not None and self._reading.delay_matches_eeprom() is False:
            self._write_delay(self._reading.delay_eeprom)
        if (
            self._reading.gamma_eeprom_x10 is not None
            and self._reading.gamma_matches_eeprom() is False
        ):
            self._send_gamma_value(clamp_gamma_x10(self._reading.gamma_eeprom_x10), manual=True)

    def _fresh_gamma_reading(
        self, blocked: str | None
    ) -> tuple[int, int, int] | None:
        """(next Gamma, Delta, RPM) from a measurement Delta is valid for.

        Delta is only valid with the motor not enabled (Software User Manual),
        and the live Delta is only meaningful once the shaft turns. The write
        itself does not need the motor spinning, so the reading is staged here
        and can be sent later at rest.
        """
        reading = self._reading
        if blocked is not None:
            return None
        speed = reading.speed_rpm
        if speed is None or abs(speed) < DIRECTION_MIN_RPM:
            return None
        delta, _source = reading.delta_for_gamma(self.target_rpm.value())
        if delta is None or reading.gamma_adjust_x10 is None:
            return None
        goal = gamma_goal_x10(self._forward_selected())
        return next_gamma_adjust(reading.gamma_adjust_x10, delta, goal), delta, speed

    def _cooldown_remaining(self) -> float:
        if self._gamma_sent_at is None:
            return 0.0
        return max(0.0, GAMMA_RESEND_COOLDOWN_S - (time.monotonic() - self._gamma_sent_at))

    def _refresh_gamma_proposal(self) -> None:
        reading = self._reading
        blocked = write_blocked_reason(reading.vsm, reading.enable, reading.inverter_mode)
        fresh = self._fresh_gamma_reading(blocked)
        if fresh is not None:
            self._staged_gamma, self._staged_delta, self._staged_rpm = fresh
        goal = gamma_goal_x10(self._forward_selected())
        converged = self._staged_delta is not None and gamma_converged(self._staged_delta, goal)
        # At rest the staged value is the write; once the readback shows it,
        # sending it again would write the same number.
        applied = (
            fresh is None
            and self._staged_gamma is not None
            and reading.gamma_adjust_x10 == self._staged_gamma
        )
        cooldown = self._cooldown_remaining()
        self._next_gamma = self._staged_gamma

        # Error readout + visual convergence bar
        if self._staged_delta is not None:
            err = gamma_error_x10(self._staged_delta, goal)
            self.error_bar.set_error(err)
            self.gamma_error_label.setText(
                f"Target: {_signed_deg_x10(goal)}  ·  "
                f"Error: {_signed_deg_x10(err)}  ·  "
                f"Tolerance: ±{GAMMA_TOLERANCE_X10} (±{GAMMA_TOLERANCE_X10 / 10:.1f}°)"
            )
            if converged:
                self.gamma_converged_chip.set_badge("CONVERGED", "ok")
            elif abs(err) <= 60:
                self.gamma_converged_chip.set_badge(f"CLOSE ({err:+d})", "warn")
            else:
                self.gamma_converged_chip.set_badge(f"ERROR {err:+d}", "fault")
        else:
            self.error_bar.set_error(None)
            self.gamma_error_label.setText(
                f"Target: {_signed_deg_x10(goal)}  ·  "
                f"Tolerance: ±{GAMMA_TOLERANCE_X10} (±{GAMMA_TOLERANCE_X10 / 10:.1f}°)  ·  "
                f"Spin ≥ {DIRECTION_MIN_RPM} RPM to measure Delta"
            )
            self.gamma_converged_chip.set_badge("WAITING", "dim")

        # Direction vs selected goal guard
        dir_match = direction_matches_goal(reading.speed_rpm, self._forward_selected())
        if dir_match is False:
            actual = "Reverse (−RPM)" if (reading.speed_rpm or 0) < 0 else "Forward (+RPM)"
            expected = "Forward (+900)" if self._forward_selected() else "Reverse (−900)"
            self.direction_mismatch_banner.setText(
                f"Direction mismatch: shaft is spinning {actual} while {expected} is selected. "
                "Switch the radio button or spin the other way before applying Auto-Converge."
            )
            set_tone(self.direction_mismatch_banner, "warn")
            self.direction_mismatch_banner.show()
        else:
            self.direction_mismatch_banner.hide()

        # Primary Auto-Converge button + formula preview
        if converged:
            self.apply_gamma_btn.setText("Converged")
            self.gamma_formula_label.setText("Within ±7 (±0.7°) of target.")
        elif self._staged_gamma is None:
            self.apply_gamma_btn.setText("Apply Next")
            self.gamma_formula_label.setText("")
        elif fresh is None:
            self.apply_gamma_btn.setText(f"Send Staged  →  {self._staged_gamma}")
            self.gamma_formula_label.setText(
                f"From Delta {self._staged_delta} at {self._staged_rpm} RPM "
                f"({self._staged_gamma / 10:.1f}°)"
            )
        else:
            self.apply_gamma_btn.setText(f"Apply Next  →  {self._staged_gamma}")
            err = gamma_error_x10(self._staged_delta, goal) if self._staged_delta is not None else 0
            self.gamma_formula_label.setText(
                f"Gamma {reading.gamma_adjust_x10} + err {err:+d} → {self._staged_gamma} "
                f"({self._staged_gamma / 10:.1f}°)"
            )

        # A greyed button always says why.
        if blocked is not None:
            note = blocked
        elif not self._rs232:
            note = "Start RS232 — writes need it."
        elif converged:
            note = "Converged — nothing left to send (you can still tweak manually below or proceed to Step 5)."
        elif cooldown > 0.0:
            note = f"Sent. Next in {cooldown:.1f} s."
        elif self._staged_gamma is None:
            note = f"Spin near {self.target_rpm.value()} RPM (≥ {DIRECTION_MIN_RPM} RPM) to read Delta, or enter a manual Gamma below."
        elif applied:
            note = "Written — spin again to measure the new Delta."
        elif fresh is None:
            note = f"Measured at {self._staged_rpm} RPM — send it now at rest, or spin again."
        else:
            note = ""
        self.gamma_status.setText(note)
        self.gamma_status.setVisible(bool(note))
        self.apply_gamma_btn.setEnabled(
            self._rs232
            and blocked is None
            and not converged
            and not applied
            and cooldown <= 0.0
            and self._staged_gamma is not None
        )

        # Manual override controls remain usable whenever RS232 is up & safe to write
        manual_ok = self._rs232 and blocked is None
        for btn in self._gamma_manual_buttons:
            btn.setEnabled(manual_ok)
        self.sync_gamma_btn.setEnabled(reading.gamma_adjust_x10 is not None)

    def _apply_gamma(self) -> None:
        value = self._staged_gamma
        if value is None:
            return
        self._send_gamma_value(value, manual=False)

    def note_write(self, address: int, value: int) -> None:
        signed = value if value < 0x8000 else value - 0x10000
        if address == GAMMA_ADJUST_ADDRESS:
            old, self._gamma_from = self._gamma_from, None
            ctx_parts: list[str] = []
            if self._staged_rpm is not None:
                ctx_parts.append(f"{self._staged_rpm} RPM")
            if self._staged_delta is not None:
                ctx_parts.append(f"Delta {self._staged_delta}")
            ctx = f"  [{', '.join(ctx_parts)}]" if ctx_parts else ""
            if old is not None and old != signed:
                line = f"Gamma {old} → {signed} ({signed / 10:.1f}°){ctx}"
            else:
                line = f"Gamma ← {signed} ({signed / 10:.1f}°){ctx}"
        elif address == RESOLVER_DELAY_COMMAND_ADDRESS:
            line = f"Delay ← {value}"
        elif address == GAMMA_ADJUST_EEPROM_ADDRESS:
            line = f"EEPROM Gamma ← {signed} ({signed / 10:.1f}°)"
        elif address == RESOLVER_DELAY_EEPROM_ADDRESS:
            line = f"EEPROM Delay ← {value}"
        elif address == EEPROM_COMMIT_UNLOCK[0]:
            line = "EEPROM unlock (0x5A0F)"
        elif address == EEPROM_COMMIT_COMMAND[0]:
            line = "EEPROM program (0x0059)"
        else:
            line = f"Write 0x{address:04X} ← {value}"
        self._history.append(line)
        self.gamma_log.setPlainText("\n".join(self._history[-20:]))

    def set_write_status(self, error: str | None, ok: bool, *, kind: str = "ram") -> None:
        if error:
            self.write_status.setText(error)
            set_tone(self.write_status, "fault")
            self.write_status.show()
            return
        if ok and kind == "eeprom":
            self.write_status.setText("Programming EEPROM — wait for Recycle Power (15) before power-cycling.")
            set_tone(self.write_status, "ok")
            self.write_status.show()
            return
        if ok:
            last = self._history[-1] if self._history else "RAM value"
            self.write_status.setText(f"Written: {last}")
            set_tone(self.write_status, "ok")
            self.write_status.show()
            return
        self.write_status.hide()
        set_tone(self.write_status, None)

    # ------------------------------------------------------------------
    # Live Telemetry Updates
    # ------------------------------------------------------------------
    def update_from(self, snapshot: StoreSnapshot, source: str, rs232: bool) -> None:
        self._rs232 = rs232
        reading = read_calibration(snapshot)
        self._reading = reading

        blocked = write_blocked_reason(reading.vsm, reading.enable, reading.inverter_mode)
        self._update_setup(reading, source, rs232, blocked)
        self._update_delay_metrics(reading, rs232, blocked)
        self._update_direction(reading)
        self._update_gamma(reading)
        self._update_save(reading)
        self.session.update_from(reading, rs232=rs232, source=source, blocked=blocked)
        self._update_step_badges()

    def _update_setup(
        self,
        reading: CalibrationReading,
        source: str,
        rs232: bool,
        blocked: str | None,
    ) -> None:
        if source == "RS232" and rs232:
            self.check_rs232_badge.set_badge("CONNECTED", "ok")
            self.check_rs232_text.setText("RS232 Memory View is live.")
            self.source_banner.hide()
        elif source == "RS232":
            self.check_rs232_badge.set_badge("NOT STARTED", "warn")
            self.check_rs232_text.setText("Start RS232 in the top toolbar to begin.")
            self.source_banner.setText("Start RS232")
            set_tone(self.source_banner, "warn")
            self.source_banner.show()
        else:
            self.check_rs232_badge.set_badge("WRONG SOURCE", "warn")
            self.check_rs232_text.setText("Writes require RS232 Memory View.")
            self.source_banner.setText("Writes need RS232")
            set_tone(self.source_banner, "warn")
            self.source_banner.show()

        if blocked:
            self.check_safety_badge.set_badge("BLOCKED", "fault")
            self.check_safety_text.setText(blocked)
            self.state_banner.setText(blocked)
            set_tone(self.state_banner, "fault")
            self.state_banner.show()
        elif reading.vsm is None:
            self.check_safety_badge.set_badge("WAITING", "dim")
            self.check_safety_text.setText("Waiting for VSM & Enable state from inverter.")
            self.state_banner.hide()
        else:
            self.check_safety_badge.set_badge("SAFE", "ok")
            self.check_safety_text.setText(f"{_vsm_short(reading.vsm)}, Enable OFF — ready for RAM writes.")
            self.state_banner.hide()

        have_core = (
            reading.delay_command is not None
            and reading.gamma_adjust_x10 is not None
            and reading.speed_rpm is not None
        )
        if have_core:
            self.check_signals_badge.set_badge("LIVE", "ok")
            self.check_signals_text.setText(
                f"Delay {reading.delay_command}, Gamma {_deg_x10(reading.gamma_adjust_x10)}, "
                f"Speed {reading.speed_rpm} RPM."
            )
        else:
            self.check_signals_badge.set_badge("WAITING", "dim")
            self.check_signals_text.setText("Waiting for Delay, Gamma, and Feedback Speed readings.")

    def _update_delay_metrics(
        self, reading: CalibrationReading, rs232: bool, blocked: str | None
    ) -> None:
        self.cos_card.set_counts(reading.cos_corr_x100, "maximize this")
        self.sin_card.set_counts(reading.sin_corr_x100, "near 0 at Cos peak")
        self.delay_live.set_counts(reading.delay_command, "range 0–6250")

        if reading.delay_command is not None and not self._manual_delay_touched:
            self.delay_spin.blockSignals(True)
            self.delay_spin.setValue(clamp_delay(reading.delay_command))
            self.delay_spin.blockSignals(False)

        if self._pending_delay is not None and reading.delay_command == self._pending_delay:
            self._pending_delay = None
        if (
            reading.cos_corr_x100 is not None
            and reading.delay_command is not None
            and (self._peak_cos is None or reading.cos_corr_x100 > self._peak_cos)
        ):
            self._peak_cos = reading.cos_corr_x100
            self._peak_delay = reading.delay_command

        if self._peak_cos is None:
            self.peak_label.setText("No peak recorded yet — hold shaft at Cos peak, then sweep delay.")
        else:
            diff_note = ""
            if reading.cos_corr_x100 is not None:
                diff = reading.cos_corr_x100 - self._peak_cos
                diff_note = " (at peak)" if diff == 0 else f" (now {diff:+d} from peak)"
            self.peak_label.setText(
                f"Peak Cos corr: {self._peak_cos} at delay {self._peak_delay}{diff_note}"
            )

        can_write = rs232 and blocked is None
        for btn in self._delay_write_buttons:
            btn.setEnabled(can_write)
        if blocked:
            self.delay_status.setText(blocked)
            self.delay_status.show()
        elif not rs232:
            self.delay_status.setText("Start RS232 to adjust Resolver Delay.")
            self.delay_status.show()
        else:
            self.delay_status.hide()

    def _update_direction(self, reading: CalibrationReading) -> None:
        self.speed_card.set_counts(reading.speed_rpm, f"need ≥ {DIRECTION_MIN_RPM} RPM for drill check")
        self.voltage_speed_card.set_counts(reading.voltage_speed_rpm, "back-EMF derived")
        gamma_note = (
            f"{reading.gamma_resolver_x10 / 10:.1f}°"
            if reading.gamma_resolver_x10 is not None
            else ""
        )
        self.gamma_resolver_card.set_counts(reading.gamma_resolver_x10, gamma_note)

        forward = inferred_forward(reading.speed_rpm)
        if forward is True:
            self.forward_chip.set_badge("FORWARD (+)", "ok")
            self.forward_desc.setText(f"Spinning forward at {reading.speed_rpm} RPM.")
        elif forward is False:
            self.forward_chip.set_badge("REVERSE (−)", "blue")
            self.forward_desc.setText(f"Spinning reverse at {reading.speed_rpm} RPM.")
        else:
            self.forward_chip.set_badge("STOPPED", "dim")
            self.forward_desc.setText(f"Turn shaft by hand (≥ {HAND_TURN_RPM} RPM) to identify forward (+RPM).")

        if (
            reading.speed_rpm is not None
            and reading.gamma_resolver_x10 is not None
            and abs(reading.speed_rpm) >= 5
        ):
            self._motion.append((reading.speed_rpm, reading.gamma_resolver_x10))
        follows = gamma_follows_forward(list(self._motion))
        if follows is True:
            self.gamma_dir_chip.set_badge("FOLLOWS FORWARD", "ok")
            self.gamma_dir_desc.setText("Gamma Resolver increases with positive Feedback Speed.")
        elif follows is False:
            self.gamma_dir_chip.set_badge("REVERSED", "fault")
            self.gamma_dir_desc.setText("Gamma Resolver moves opposite to Feedback Speed — check resolver wiring/direction.")
        else:
            self.gamma_dir_chip.set_badge("WAITING", "dim")
            self.gamma_dir_desc.setText("Turn shaft steadily by hand to collect samples.")

        agreement = evaluate_speed_agreement(reading.speed_rpm, reading.voltage_speed_rpm)
        tone = {"ok": "ok", "fault": "fault"}.get(agreement.state, "dim")
        self.speed_match_chip.set_badge(agreement.badge, tone)
        self.speed_match_desc.setText(agreement.detail)

        bits: list[str] = []
        if agreement.state == "fault":
            bits.append(agreement.detail)
        if follows is False:
            bits.append("Gamma does not follow forward.")
        text = "  ".join(bits)
        self.direction_detail.setText(text)
        set_tone(self.direction_detail, "fault" if bits else None)
        self.direction_detail.setVisible(bool(text))

    def _update_gamma(self, reading: CalibrationReading) -> None:
        delta, source = reading.delta_for_gamma(self.target_rpm.value())
        stopped = reading.speed_rpm is None or abs(reading.speed_rpm) < DIRECTION_MIN_RPM
        if delta is not None:
            deg = f"{delta / 10:.1f}°"
            delta_note = f"{deg} · motor stopped (< {DIRECTION_MIN_RPM} RPM)" if stopped else f"{deg} · {source}"
        else:
            delta_note = ""
        self.delta_card.set_counts(delta, delta_note)

        gamma_note = (
            f"{reading.gamma_adjust_x10 / 10:.1f}°"
            if reading.gamma_adjust_x10 is not None
            else ""
        )
        self.gamma_card.set_counts(reading.gamma_adjust_x10, gamma_note)

        speed_note = ""
        if reading.speed_rpm is not None:
            if abs(reading.speed_rpm) >= self.target_rpm.value():
                speed_note = "at target RPM (latched Delta)"
            elif abs(reading.speed_rpm) >= DIRECTION_MIN_RPM:
                speed_note = "valid (live Delta)"
            else:
                speed_note = f"below {DIRECTION_MIN_RPM} RPM floor"
        self.gamma_speed_card.set_counts(reading.speed_rpm, speed_note)

        if reading.gamma_adjust_x10 is not None and not self._manual_gamma_touched:
            val = clamp_gamma_x10(reading.gamma_adjust_x10)
            self.manual_gamma_spin.blockSignals(True)
            self.manual_gamma_spin.setValue(val)
            self.manual_gamma_spin.blockSignals(False)
            self.manual_gamma_deg.setText(f"({val / 10:.1f}°)")

        self._refresh_gamma_proposal()

    def _update_save(self, reading: CalibrationReading) -> None:
        self.save_delay_ee.setText(_counts(reading.delay_eeprom))
        self.save_delay_ram.setText(_counts(reading.delay_command))
        _set_sync_badge(self.save_delay_badge, reading.delay_matches_eeprom())

        self.save_gamma_ee.setText(_deg_x10(reading.gamma_eeprom_x10))
        self.save_gamma_ram.setText(_deg_x10(reading.gamma_adjust_x10))
        _set_sync_badge(self.save_gamma_badge, reading.gamma_matches_eeprom())

        busy = reading.eeprom_state == EEPROM_STATE_BUSY
        eeprom_blocked = write_blocked_reason(
            reading.vsm, reading.enable, reading.inverter_mode, kind="eeprom"
        )
        have_ram = reading.delay_command is not None and reading.gamma_adjust_x10 is not None
        can_program = self._rs232 and eeprom_blocked is None and have_ram and not busy

        already_saved = (
            reading.delay_matches_eeprom() is True
            and reading.gamma_matches_eeprom() is True
        )
        if busy:
            status = "Programming EEPROM… do not power off."
            tone: str | None = "warn"
        elif reading.vsm == VSM_RECYCLE:
            status = "EEPROM programmed — VSM is in Recycle Power (15). Turn 12V OFF for 20–30 s, then back ON."
            tone = "ok"
        elif not self._rs232:
            status = "Start RS232 to commit calibration to EEPROM."
            tone = "warn"
        elif eeprom_blocked:
            status = eeprom_blocked
            tone = "fault"
        elif not have_ram:
            status = "Waiting for active Delay and Gamma readings."
            tone = "dim"
        elif already_saved:
            status = "Active RAM already matches saved EEPROM — no unsaved changes (you can still re-program if needed)."
            tone = "ok"
        else:
            status = "Ready to commit active RAM Delay and Gamma to EEPROM."
            tone = "warn"

        self.ram_vs_eeprom.setText(status)
        set_tone(self.ram_vs_eeprom, tone)
        self.ram_vs_eeprom.setVisible(bool(status))
        self.program_btn.setEnabled(can_program)
        self.program_btn.setToolTip(status)

    def _update_step_badges(self) -> None:
        reading = self._reading
        blocked = write_blocked_reason(reading.vsm, reading.enable, reading.inverter_mode)
        setup_ok = (
            self._rs232
            and blocked is None
            and reading.delay_command is not None
            and reading.gamma_adjust_x10 is not None
        )
        setup_suffix = "  ✓" if setup_ok else ("  !" if blocked else "")

        skip = self.skip_delay.isChecked()
        delay_suffix = " (skip)" if skip else ("  ✓" if self._peak_delay is not None else "")

        agreement = evaluate_speed_agreement(reading.speed_rpm, reading.voltage_speed_rpm)
        follows = gamma_follows_forward(list(self._motion))
        if agreement.state == "fault" or follows is False:
            dir_suffix = "  !"
        elif agreement.state == "ok" and follows is True:
            dir_suffix = "  ✓"
        else:
            dir_suffix = ""

        goal = gamma_goal_x10(self._forward_selected())
        converged = self._staged_delta is not None and gamma_converged(self._staged_delta, goal)
        gamma_suffix = "  ✓" if converged else ""

        saved = (
            reading.delay_matches_eeprom() is True
            and reading.gamma_matches_eeprom() is True
        )
        save_suffix = "  ✓" if saved else ""

        suffixes = (setup_suffix, delay_suffix, dir_suffix, gamma_suffix, save_suffix)
        for idx, (base, suffix) in enumerate(zip(self._STEP_LABELS, suffixes)):
            item = self.steps.item(idx)
            if item is not None:
                item.setText(f"{base}{suffix}")

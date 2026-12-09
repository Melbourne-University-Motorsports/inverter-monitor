import os
import types

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from inverter_monitor.catalog import load_catalog
from inverter_monitor.calibration import EEPROM_STATE_ADDRESS
from inverter_monitor.ui.calibration import GAMMA_RESEND_COOLDOWN_S
from inverter_monitor.cli import build_parser
from inverter_monitor.decode import Decoder
from inverter_monitor.memory_map import (
    CAN_ID_OFFSET_ADDRESS,
    CAN_STATUS_WATCH_ADDRESSES,
    DEFAULT_CAN_ID_OFFSET,
    DEFAULT_WATCH_ADDRESSES,
    DIN_ADDRESSES,
    RELOAD_WATCH_ADDRESSES,
    FEEDBACK_SPEED_ADDRESS,
    MEMORY_FRAME_ID,
    OVERVIEW_WATCH_ADDRESSES,
    STATUS_WATCH_ADDRESSES,
    VSM_STATE_ADDRESS,
    pack_memory_frame,
)
from inverter_monitor.ui.main_window import MainWindow
from inverter_monitor.ui.theme import apply_theme


def _visible_tree_names(tree) -> list[str]:
    names: list[str] = []
    for index in range(tree.topLevelItemCount()):
        heading = tree.topLevelItem(index)
        if heading is None or heading.isHidden():
            continue
        for child_index in range(heading.childCount()):
            child = heading.child(child_index)
            if child is not None and not child.isHidden():
                names.append(child.text(0))
    return names


def _tree_groups(tree) -> list[str]:
    return [
        tree.topLevelItem(index).text(0)
        for index in range(tree.topLevelItemCount())
        if tree.topLevelItem(index) is not None
    ]


def _select_tree_name(tree, name: str) -> None:
    for index in range(tree.topLevelItemCount()):
        heading = tree.topLevelItem(index)
        if heading is None:
            continue
        for child_index in range(heading.childCount()):
            child = heading.child(child_index)
            if child is not None and child.text(0) == name:
                tree.setCurrentItem(child)
                child.setSelected(True)
                return
    raise AssertionError(f"{name} not in tree")


def test_main_window_starts_and_paints():
    catalog = load_catalog()
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    window = MainWindow(catalog)
    window.show()
    app.processEvents()
    tabs = [window.tabs.tabText(index) for index in range(window.tabs.count())]
    assert tabs == ["Overview", "Faults", "Graphs", "Symbols", "EEPROM", "Calibration", "Raw", "States"]
    assert window.strip.vsm_name.text()
    assert window.strip.enable.text() == "ENABLE —"
    assert window.strip.faults.text() == "FAULTS —"
    assert window.strip.source.text() == "DISCONNECTED"
    labels = [window.source.itemText(i) for i in range(window.source.count())]
    assert labels == ["RS232"]
    assert window.source.isHidden()
    assert window.offset.value() == DEFAULT_CAN_ID_OFFSET
    assert window.offset.text() == "0x0A0"
    assert window.watch_list.addresses() == DEFAULT_WATCH_ADDRESSES
    assert RELOAD_WATCH_ADDRESSES  # “reload default” has a real set to install
    assert CAN_ID_OFFSET_ADDRESS not in window.watch_list.addresses()
    assert VSM_STATE_ADDRESS not in window.watch_list.addresses()
    assert VSM_STATE_ADDRESS in window.poller.poll_addresses()
    assert FEEDBACK_SPEED_ADDRESS in window.poller.poll_addresses()
    watch_headers = [
        window.symbols.watch_table.horizontalHeaderItem(index).text()
        for index in range(window.symbols.watch_table.columnCount())
    ]
    assert watch_headers == ["Address", "Name", "Value", "Raw"]
    watch_names = [
        window.symbols.watch_table.item(row, 1).text()
        for row in range(window.symbols.watch_table.rowCount())
    ]
    assert watch_names == []
    assert window.overview.flags["lockout"].isHidden()
    assert not window.overview.flags["discharge"].isHidden()
    assert "Accel analog 1" not in [card._title.text() for card in window.overview.cards]
    assert window.faults.auto_refresh.isChecked()
    assert window.faults.active.horizontalHeaderItem(0).text() != "Sev"
    headers = [
        window.faults.active.horizontalHeaderItem(index).text()
        for index in range(window.faults.active.columnCount())
    ]
    assert "Sev" not in headers
    assert window.faults.clear_btn.text() == "Clear faults"
    assert not window.faults.clear_btn.isEnabled()
    assert window.calibration.program_btn.text() == "Program EEPROM"
    assert not window.calibration.program_btn.isEnabled()
    assert window.calibration.steps.count() == 5
    assert "EEPROM" in window.calibration.steps.item(4).text()
    assert "Memory Values" in window.calibration.session.summary.text()
    assert "CAN" in _tree_groups(window.eeprom.tree)
    assert "Motor / Resolver" in _tree_groups(window.eeprom.tree)
    assert "Resolver" in _tree_groups(window.symbols.catalog_tree)
    assert "CAN_ID_Offset_EEPROM" in _visible_tree_names(window.eeprom.tree)
    assert "Serial_Number_EEPROM" in _visible_tree_names(window.eeprom.tree)
    assert "CAN_ID_Offset_EEPROM" not in _visible_tree_names(window.symbols.catalog_tree)
    assert window.source.currentText() == "RS232"
    assert not window.refresh_ports_btn.isHidden()
    assert not window.baud.isHidden()
    assert window.can_bitrate.isHidden()
    window.refresh_ports_btn.click()
    app.processEvents()
    assert window.tabs.isTabVisible(window.tabs.indexOf(window.eeprom))
    assert window.overview.flags["lockout"].isHidden()
    assert not window.refresh_ports_btn.isHidden()
    window.symbols.search.setText("vsm")
    app.processEvents()
    names = _visible_tree_names(window.symbols.catalog_tree)
    assert "VSM_State" in names
    _select_tree_name(window.symbols.catalog_tree, "VSM_State")
    window.symbols.add_btn.click()
    app.processEvents()
    assert 0x0093 in window.watch_list.addresses()
    assert window.symbols.reload_btn.isEnabled()
    parser = build_parser()
    assert parser.parse_args([]).id_offset == DEFAULT_CAN_ID_OFFSET
    assert parser.parse_args(["--id-offset", "0"]).id_offset == 0
    assert parser.parse_args(["--id-offset", "0xB0"]).id_offset == 0xB0
    assert parser.parse_args(["--serial", "COM3"]).serial == "COM3"
    assert parser.parse_args(["--memory-view", "COM3"]).memory_view == "COM3"
    window.close()
    app.processEvents()


def test_memory_view_vsm_fills_status_and_overview():
    catalog = load_catalog()
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    window = MainWindow(catalog)
    decoder = Decoder(catalog)
    payload = pack_memory_frame(VSM_STATE_ADDRESS, 4)
    updates = decoder.decode_frame(MEMORY_FRAME_ID, payload)
    window.store.apply_frame(MEMORY_FRAME_ID, payload, updates, now=1.0, name="Memory_View")
    snapshot = window.store.snapshot(now=1.0)
    window.strip.update_from(snapshot, "rs232:/dev/cu.test", True)
    window.overview.update_from(snapshot, "RS232")
    window.states.update_from(snapshot)
    assert window.strip.vsm_id.text() == "4"
    assert "Wait" in window.strip.vsm_name.text()
    assert "Waiting for M170" not in window.strip.vsm_desc.text()
    assert "Waiting for M170" not in window.overview.detail.toPlainText()
    assert "VSM_Wait" in window.overview.detail.toPlainText() or "Wait" in window.overview.detail.toPlainText()
    assert window.overview.flags["lockout"].isHidden()
    speed = pack_memory_frame(FEEDBACK_SPEED_ADDRESS, 1500)
    speed_updates = decoder.decode_frame(MEMORY_FRAME_ID, speed)
    window.store.apply_frame(MEMORY_FRAME_ID, speed, speed_updates, now=1.0, name="Memory_View")
    window.overview.update_from(window.store.snapshot(now=1.0), "RS232")
    assert window.overview.cards[0]._value.text() == "1500"
    window.close()
    app.processEvents()


def _tree_value(tree, name: str) -> str:
    for index in range(tree.topLevelItemCount()):
        heading = tree.topLevelItem(index)
        if heading is None:
            continue
        for child_index in range(heading.childCount()):
            child = heading.child(child_index)
            if child is not None and child.text(0) == name:
                return child.text(3) if tree.columnCount() == 5 else child.text(2)
    raise AssertionError(f"{name} not in tree")


def test_eeprom_snapshot_and_manual_offset():
    catalog = load_catalog()
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    window = MainWindow(catalog)
    decoder = Decoder(catalog)
    payload = pack_memory_frame(CAN_ID_OFFSET_ADDRESS, 0x00B0)
    updates = decoder.decode_frame(MEMORY_FRAME_ID, payload)
    window.store.apply_frame(MEMORY_FRAME_ID, payload, updates, now=1.0, name="Memory_View")
    window._drain()
    assert window.offset.value() == 0x0B0
    assert _tree_value(window.eeprom.tree, "CAN_ID_Offset_EEPROM") == "0x00B0"
    window.offset.setValue(0x0C0)
    later = pack_memory_frame(CAN_ID_OFFSET_ADDRESS, 0x00A0)
    later_updates = decoder.decode_frame(MEMORY_FRAME_ID, later)
    window.store.apply_frame(MEMORY_FRAME_ID, later, later_updates, now=2.0, name="Memory_View")
    window._drain()
    assert window.offset.value() == 0x0C0
    assert window.eeprom.pull_btn.text() == "Pull from inverter"
    assert window.tabs.isTabVisible(window.tabs.indexOf(window.eeprom))
    assert _tree_value(window.eeprom.tree, "CAN_ID_Offset_EEPROM") == "0x00A0"
    window.close()
    app.processEvents()


def test_tab_poll_set_preserves_symbols_watch_list():
    catalog = load_catalog()
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    window = MainWindow(catalog)
    window.show()
    app.processEvents()

    extra_name = "Commanded_Speed_(RPM)"
    extra_address = 0x0096
    status_poll = (*STATUS_WATCH_ADDRESSES, EEPROM_STATE_ADDRESS)
    overview_poll = (*status_poll, *OVERVIEW_WATCH_ADDRESSES)
    assert window.tabs.currentWidget() is window.overview
    assert window.poller.poll_addresses() == overview_poll
    assert window.watch_list.addresses() == ()
    assert extra_address not in window.watch_list.addresses()
    # List starts empty, so “reload default” is meaningful and enabled.
    assert window.symbols.reload_btn.isEnabled()

    window.tabs.setCurrentWidget(window.symbols)
    app.processEvents()
    assert window.poller.poll_addresses() == status_poll
    assert VSM_STATE_ADDRESS in window.poller.poll_addresses()
    window.symbols.search.setText("commanded_speed")
    app.processEvents()
    _select_tree_name(window.symbols.catalog_tree, extra_name)
    window.symbols.add_btn.click()
    app.processEvents()
    assert extra_address in window.watch_list.addresses()
    assert extra_address in window.poller.poll_addresses()
    assert VSM_STATE_ADDRESS in window.poller.poll_addresses()
    assert window.symbols.reload_btn.isEnabled()

    window.tabs.setCurrentWidget(window.overview)
    app.processEvents()
    assert extra_address in window.watch_list.addresses()
    assert extra_address not in window.poller.poll_addresses()
    assert window.poller.poll_addresses() == overview_poll
    assert DIN_ADDRESSES[0] in window.poller.poll_addresses()

    window.tabs.setCurrentWidget(window.graphs)
    app.processEvents()
    graph_poll = window.poller.poll_addresses()
    assert extra_address in window.watch_list.addresses()
    assert extra_address not in graph_poll
    assert FEEDBACK_SPEED_ADDRESS in graph_poll
    assert VSM_STATE_ADDRESS in graph_poll
    assert 0x00A4 not in graph_poll
    window.graphs.picker.chip("M160_Temperature_Set_1.D2_Module_B").setChecked(True)
    app.processEvents()
    assert 0x00A4 in window.poller.poll_addresses()
    assert extra_address in window.watch_list.addresses()
    assert extra_address not in window.poller.poll_addresses()

    window.tabs.setCurrentWidget(window.faults)
    app.processEvents()
    assert extra_address in window.watch_list.addresses()
    # Faults reads the POST/RUN words plus the CAN module's own status registers.
    assert window.poller.poll_addresses() == (
        *status_poll,
        *CAN_STATUS_WATCH_ADDRESSES,
    )

    window.tabs.setCurrentWidget(window.eeprom)
    app.processEvents()
    assert window.poller.poll_addresses() == status_poll

    window.tabs.setCurrentWidget(window.calibration)
    app.processEvents()
    cal_poll = window.poller.poll_addresses()
    assert extra_address in window.watch_list.addresses()
    assert extra_address not in cal_poll
    assert VSM_STATE_ADDRESS in cal_poll
    assert 0x0005 in cal_poll
    assert 0x0010 in cal_poll
    assert 0x0074 in cal_poll
    assert 0x0089 in cal_poll
    window.calibration.skip_delay.setChecked(True)
    app.processEvents()
    assert "skip" in window.calibration.steps.item(1).text().lower()
    assert not window.calibration.delay_page.isEnabled()

    window.tabs.setCurrentWidget(window.symbols)
    app.processEvents()
    watch_names = [
        window.symbols.watch_table.item(row, 1).text()
        for row in range(window.symbols.watch_table.rowCount())
    ]
    assert extra_name in watch_names
    assert extra_address in window.poller.poll_addresses()

    window.symbols.reload_btn.click()
    app.processEvents()
    assert extra_address not in window.watch_list.addresses()
    assert extra_name not in [
        window.symbols.watch_table.item(row, 1).text()
        for row in range(window.symbols.watch_table.rowCount())
    ]
    # Reload installs the starter set the home screen reads; it does not clear.
    assert window.watch_list.addresses() == RELOAD_WATCH_ADDRESSES
    assert window.poller.poll_addresses() == overview_poll
    assert not window.symbols.reload_btn.isEnabled()
    window.close()
    app.processEvents()


def test_calibration_proposes_next_gamma_from_ram_reads():
    catalog = load_catalog()
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    window = MainWindow(catalog)
    decoder = Decoder(catalog)
    now = 1.0
    for address, raw in ((0x0010, 100), (0x0089, 800), (0x0097, 1200)):
        payload = pack_memory_frame(address, raw)
        updates = decoder.decode_frame(MEMORY_FRAME_ID, payload)
        window.store.apply_frame(MEMORY_FRAME_ID, payload, updates, now=now, name="Memory_View")
    window.calibration.update_from(window.store.snapshot(now=now), "RS232", True)
    assert window.calibration.next_gamma == 0
    assert window.calibration.apply_gamma_btn.isEnabled()
    assert "0" in window.calibration.apply_gamma_btn.text()
    assert "CONVERGED ON" not in window.calibration.gamma_converged_chip.text()
    assert not window.calibration.program_btn.isEnabled()

    # Clicking Next sends, then rate-limits: greyed with a live countdown, and
    # enabled again once the window passes. Delta does not have to change.
    # Drive the real write path: MainWindow validates and enqueues, then logs.
    sent: list[tuple[int, int]] = []

    class _FakeSource:
        last_write_ok = False
        last_write_error = None
        last_write_address = None

        def enqueue_write(self, address, value) -> None:
            sent.append((address, value))
            _FakeSource.last_write_address = address

    fake = _FakeSource()
    window._timer.stop()
    window._pump = types.SimpleNamespace(source=fake, lost_reason=None, stop=lambda: None)
    window.source.setCurrentText("RS232")
    window.calibration.apply_gamma_btn.click()
    app.processEvents()
    assert sent and sent[-1][0] == 0x0010
    window.calibration.update_from(window.store.snapshot(now=now), "RS232", True)
    assert not window.calibration.apply_gamma_btn.isEnabled()
    assert "Next in" in window.calibration.gamma_status.text()
    assert "Keep spinning" not in window.calibration.gamma_status.text()

    # Once the cooldown elapses the button is live again on the same Delta.
    window.calibration._gamma_sent_at -= GAMMA_RESEND_COOLDOWN_S + 0.01
    window.calibration.update_from(window.store.snapshot(now=now), "RS232", True)
    assert window.calibration.apply_gamma_btn.isEnabled()
    window.calibration.apply_gamma_btn.click()
    app.processEvents()
    assert len(sent) == 2

    # The log names the change, not just the new value.
    assert "Gamma" in window.calibration.gamma_log.toPlainText()

    # When the write is not sendable the button says why instead of sitting grey.
    window.calibration.update_from(window.store.snapshot(now=now), "RS232", False)
    assert not window.calibration.apply_gamma_btn.isEnabled()
    assert "RS232" in window.calibration.gamma_status.text()

    # Motor Running (VSM 6): Next stays off even with RS232 up and no cooldown,
    # because Delta is only valid with the motor not enabled.
    window.calibration._gamma_sent_at = None
    payload = pack_memory_frame(0x0093, 6)
    updates = decoder.decode_frame(MEMORY_FRAME_ID, payload)
    window.store.apply_frame(MEMORY_FRAME_ID, payload, updates, now=now, name="Memory_View")
    window.calibration.update_from(window.store.snapshot(now=now), "RS232", True)
    assert not window.calibration.apply_gamma_btn.isEnabled()
    assert "Motor Running" in window.calibration.gamma_status.text()
    window.close()
    app.processEvents()


def test_calibration_gamma_send_at_rest_after_measurement():
    catalog = load_catalog()
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    window = MainWindow(catalog)
    decoder = Decoder(catalog)
    now = 1.0

    def feed(address: int, raw: int, at: float) -> None:
        payload = pack_memory_frame(address, raw)
        updates = decoder.decode_frame(MEMORY_FRAME_ID, payload)
        window.store.apply_frame(MEMORY_FRAME_ID, payload, updates, now=at, name="Memory_View")

    # Spinning at 1200 RPM, inverter disabled: Delta 800 is a usable measurement.
    for address, raw in (
        (0x0010, 100),
        (0x0089, 800),
        (0x0097, 1200),
        (0x0093, 4),
        (0x0094, 0),
        (0x0092, 1),
    ):
        feed(address, raw, now)
    window.calibration.update_from(window.store.snapshot(now=now), "RS232", True)
    assert window.calibration.next_gamma == 0
    assert "Next" in window.calibration.apply_gamma_btn.text()

    # Motor stops below the 300 RPM measurement floor: the staged correction
    # survives and Send stays live at rest, like the Delay writes.
    later = 2.0
    feed(0x0097, 0, later)
    window.calibration.update_from(window.store.snapshot(now=later), "RS232", True)
    assert window.calibration.next_gamma == 0
    assert "Send" in window.calibration.apply_gamma_btn.text()
    assert window.calibration.apply_gamma_btn.isEnabled()
    assert "1200 RPM" in window.calibration.gamma_status.text()

    sent: list[tuple[int, int]] = []

    class _FakeSource:
        last_write_ok = False
        last_write_error = None
        last_write_address = None

        def enqueue_write(self, address, value) -> None:
            sent.append((address, value))
            _FakeSource.last_write_address = address

    window._timer.stop()
    window._pump = types.SimpleNamespace(source=_FakeSource(), lost_reason=None, stop=lambda: None)
    window.source.setCurrentText("RS232")
    window.calibration.apply_gamma_btn.click()
    app.processEvents()
    assert sent == [(0x0010, 0)]

    # The readback closes the loop: same value on the wire and in RAM → nothing
    # left to send until the motor spins again.
    later = 2.5
    feed(0x0010, 0, later)
    window.calibration._gamma_sent_at = None
    window.calibration.update_from(window.store.snapshot(now=later), "RS232", True)
    assert window.calibration.next_gamma == 0
    assert not window.calibration.apply_gamma_btn.isEnabled()
    assert "Written" in window.calibration.gamma_status.text()

    # Motor Running still blocks the send, at rest or not.
    later = 3.0
    feed(0x0093, 6, later)
    window.calibration._gamma_sent_at = None
    window.calibration.update_from(window.store.snapshot(now=later), "RS232", True)
    assert not window.calibration.apply_gamma_btn.isEnabled()
    assert "Motor Running" in window.calibration.gamma_status.text()
    window.close()
    app.processEvents()


def test_calibration_eeprom_program_enabled_in_wait():
    catalog = load_catalog()
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    window = MainWindow(catalog)
    decoder = Decoder(catalog)
    now = 1.0
    for address, raw in (
        (0x0005, 50),
        (0x0010, 0xFFF8),
        (0x0118, 50),
        (0x011A, 0xFFF8),
        (0x0056, 5),
        (0x0092, 1),
        (VSM_STATE_ADDRESS, 4),
        (0x0094, 0),
    ):
        payload = pack_memory_frame(address, raw)
        updates = decoder.decode_frame(MEMORY_FRAME_ID, payload)
        window.store.apply_frame(MEMORY_FRAME_ID, payload, updates, now=now, name="Memory_View")
    window.calibration.update_from(window.store.snapshot(now=now), "RS232", True)
    assert window.calibration.program_btn.isEnabled()
    busy = pack_memory_frame(0x0056, 7)
    updates = decoder.decode_frame(MEMORY_FRAME_ID, busy)
    window.store.apply_frame(MEMORY_FRAME_ID, busy, updates, now=now, name="Memory_View")
    window.calibration.update_from(window.store.snapshot(now=now), "RS232", True)
    assert not window.calibration.program_btn.isEnabled()
    assert "programming" in window.calibration.ram_vs_eeprom.text().lower()
    window.close()
    app.processEvents()


def test_calibration_manual_overrides_direction_warning_and_step_nav():
    catalog = load_catalog()
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    window = MainWindow(catalog)
    decoder = Decoder(catalog)
    now = 1.0

    def feed(address: int, raw: int) -> None:
        payload = pack_memory_frame(address, raw)
        updates = decoder.decode_frame(MEMORY_FRAME_ID, payload)
        window.store.apply_frame(MEMORY_FRAME_ID, payload, updates, now=now, name="Memory_View")

    # Wait (4), enable off, RAM differs from EEPROM, spinning reverse while Forward selected
    for address, raw in (
        (0x0005, 1150),
        (0x0118, 1100),
        (0x0010, 0xFFF6),  # -10
        (0x011A, 0xFFF8),  # -8
        (0x0089, 895),
        (0x0097, 0xFD44),  # -700 RPM
        (0x0093, 4),
        (0x0094, 0),
        (0x0092, 1),
    ):
        feed(address, raw)

    sent: list[tuple[int, int]] = []

    class _FakeSource:
        last_write_ok = False
        last_write_error = None
        last_write_address = None

        def enqueue_write(self, address, value) -> None:
            sent.append((address, value))

    window._timer.stop()
    window._pump = types.SimpleNamespace(source=_FakeSource(), lost_reason=None, stop=lambda: None)
    window.source.setCurrentText("RS232")
    window.calibration.update_from(window.store.snapshot(now=now), "RS232", True)

    # Direction mismatch banner shows because shaft is -700 RPM with Forward selected
    assert not window.calibration.direction_mismatch_banner.isHidden()
    window.calibration.reverse_radio.setChecked(True)
    app.processEvents()
    assert window.calibration.direction_mismatch_banner.isHidden()

    # Manual Delay write
    window.calibration.delay_spin.setValue(1234)
    window.calibration.write_delay_btn.click()
    app.processEvents()
    assert (0x0005, 1234) in sent

    # Manual Gamma write (signed -25 -> 0xFFE7)
    window.calibration.manual_gamma_spin.setValue(-25)
    window.calibration.write_manual_gamma_btn.click()
    app.processEvents()
    assert (0x0010, (-25) & 0xFFFF) in sent

    # Revert RAM to EEPROM writes saved EEPROM Delay (1100) and Gamma (-8 -> 0xFFF8)
    sent.clear()
    assert window.calibration.session.revert_btn.isEnabled()
    window.calibration.session.revert_btn.click()
    app.processEvents()
    assert (0x0005, 1100) in sent
    assert (0x0010, (-8) & 0xFFFF) in sent

    # Step nav skips Step 2 when SIN/COS skip_delay is checked
    window.calibration.steps.setCurrentRow(0)
    window.calibration.skip_delay.setChecked(True)
    window.calibration.setup_page.next_btn.click()
    app.processEvents()
    assert window.calibration.steps.currentRow() == 2
    window.calibration.direction_page.prev_btn.click()
    app.processEvents()
    assert window.calibration.steps.currentRow() == 0

    window.close()
    app.processEvents()

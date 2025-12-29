import argparse
import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from PySide6 import QtCore, QtWidgets
import serial
import serial.tools.list_ports
from pynput import keyboard

PAGE_COMMAND = "PAGE"
MAX_SERIAL_LINE = 200


@dataclass
class Page:
    title: str = ""
    line1: str = ""
    line2: str = ""
    actions: list[str] = field(default_factory=lambda: [""] * 7)


@dataclass
class AppSettings:
    vid: str = ""
    pid: str = ""
    path_hint: str = ""
    autoconnect: bool = False
    match_mode: str = "vidpid"
    selected_port: str = ""


X11_MODIFIER_KEYS = {
    "Control_L",
    "Control_R",
    "Shift_L",
    "Shift_R",
    "Alt_L",
    "Alt_R",
    "Super_L",
    "Super_R",
    "ISO_Level3_Shift",
}

X11_SPECIAL_KEYS = {
    "Return",
    "Escape",
    "Tab",
    "BackSpace",
    "Insert",
    "Delete",
    "Home",
    "End",
    "Page_Up",
    "Page_Down",
    "Left",
    "Right",
    "Up",
    "Down",
    "space",
    "Caps_Lock",
    "Num_Lock",
    "Scroll_Lock",
    "Print",
    "Pause",
    "Menu",
    "Compose",
    "Select",
    "Help",
    "Clear",
    "minus",
    "equal",
    "bracketleft",
    "bracketright",
    "backslash",
    "semicolon",
    "apostrophe",
    "comma",
    "period",
    "slash",
    "grave",
}


def load_pages(path: Path) -> list[Page]:
    if not path.exists():
        return [
            Page(title="Page 1", line1="Key actions", line2="F13-F19"),
            Page(title="Page 2", line1="Rotate to", line2="change page"),
        ]
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    pages = []
    for item in data:
        actions = item.get("actions", [""] * 7)
        if len(actions) < 7:
            actions = actions + [""] * (7 - len(actions))
        pages.append(
            Page(
                title=item.get("title", ""),
                line1=item.get("line1", ""),
                line2=item.get("line2", ""),
                actions=actions[:7],
            )
        )
    return pages or [Page(title="Page 1")]


def save_pages(path: Path, pages: list[Page]) -> None:
    data = [
        {
            "title": page.title,
            "line1": page.line1,
            "line2": page.line2,
            "actions": page.actions,
        }
        for page in pages
    ]
    with path.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)


def load_settings(path: Path) -> AppSettings:
    if not path.exists():
        return AppSettings()
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return AppSettings()
    return AppSettings(
        vid=str(data.get("vid", "")),
        pid=str(data.get("pid", "")),
        path_hint=str(data.get("path_hint", "")),
        autoconnect=bool(data.get("autoconnect", False)),
        match_mode=str(data.get("match_mode", "vidpid")),
        selected_port=str(data.get("selected_port", "")),
    )


def save_settings(path: Path, settings: AppSettings) -> None:
    data = {
        "vid": settings.vid,
        "pid": settings.pid,
        "path_hint": settings.path_hint,
        "autoconnect": settings.autoconnect,
        "match_mode": settings.match_mode,
        "selected_port": settings.selected_port,
    }
    with path.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)


def sanitize_field(text: str) -> str:
    cleaned = text.replace("|", "/").replace("\n", " ").replace("\r", " ")
    cleaned = "".join(ch if 32 <= ord(ch) <= 126 else " " for ch in cleaned)
    return cleaned[:32]


class MainWindow(QtWidgets.QMainWindow):
    def __init__(self, pages_path: Path, settings_path: Path) -> None:
        super().__init__()
        self.pages_path = pages_path
        self.settings_path = settings_path
        self.pages = load_pages(pages_path)
        self.settings = load_settings(settings_path)
        self.serial_port = None
        self.serial_buffer = bytearray()
        self.current_page_index = None
        self._loading_fields = False
        self._loading_settings = False
        self._tray_quit = False
        self.startup_mode = False
        self.tray = None
        self.keyboard_controller = keyboard.Controller()
        self.xdotool_path = shutil.which("xdotool")
        self.capture_active = False
        self.capture_target = None
        self.last_focused_action = None

        self.setWindowTitle("MacroPad Controller")
        self.resize(820, 520)

        self._build_ui()
        self._connect_signals()
        if self.pages:
            self._loading_fields = True
            self.page_list.setCurrentRow(0)
            self._loading_fields = False
            self._load_page(0)
            self.current_page_index = 0
        self._apply_settings_to_ui()
        self._setup_tray()
        QtCore.QTimer.singleShot(0, self._maybe_auto_connect)

    def _build_ui(self) -> None:
        central = QtWidgets.QWidget()
        root = QtWidgets.QVBoxLayout(central)

        top_bar = QtWidgets.QHBoxLayout()
        self.port_combo = QtWidgets.QComboBox()
        self.refresh_button = QtWidgets.QPushButton("Refresh Ports")
        self.connect_button = QtWidgets.QPushButton("Connect")
        self.status_label = QtWidgets.QLabel("Disconnected")
        top_bar.addWidget(QtWidgets.QLabel("Serial"))
        top_bar.addWidget(self.port_combo, 1)
        top_bar.addWidget(self.refresh_button)
        top_bar.addWidget(self.connect_button)
        top_bar.addWidget(self.status_label)
        root.addLayout(top_bar)

        device_bar = QtWidgets.QHBoxLayout()
        self.device_autoconnect_check = QtWidgets.QCheckBox(
            "Auto-connect to this device"
        )
        self.match_vidpid_radio = QtWidgets.QRadioButton("Match by VID:PID")
        self.match_path_radio = QtWidgets.QRadioButton("Match by Path")
        self.match_group = QtWidgets.QButtonGroup(self)
        self.match_group.addButton(self.match_vidpid_radio)
        self.match_group.addButton(self.match_path_radio)
        device_bar.addWidget(self.device_autoconnect_check)
        device_bar.addWidget(self.match_vidpid_radio)
        device_bar.addWidget(self.match_path_radio)
        device_bar.addStretch(1)
        root.addLayout(device_bar)

        settings_bar = QtWidgets.QHBoxLayout()
        self.vid_label = QtWidgets.QLabel("VID")
        self.vid_edit = QtWidgets.QLineEdit()
        self.pid_label = QtWidgets.QLabel("PID")
        self.pid_edit = QtWidgets.QLineEdit()
        self.path_label = QtWidgets.QLabel("Path")
        self.path_edit = QtWidgets.QLineEdit()
        self.vid_edit.setPlaceholderText("VID hex (e.g. 303A)")
        self.pid_edit.setPlaceholderText("PID hex (e.g. 1001)")
        self.path_edit.setPlaceholderText("Path contains (optional)")
        settings_bar.addWidget(self.vid_label)
        settings_bar.addWidget(self.vid_edit)
        settings_bar.addWidget(self.pid_label)
        settings_bar.addWidget(self.pid_edit)
        settings_bar.addWidget(self.path_label)
        settings_bar.addWidget(self.path_edit, 1)
        root.addLayout(settings_bar)

        content = QtWidgets.QHBoxLayout()
        self.page_list = QtWidgets.QListWidget()
        for page in self.pages:
            self.page_list.addItem(page.title or "(untitled)")
        content.addWidget(self.page_list, 1)

        editor = QtWidgets.QVBoxLayout()
        form = QtWidgets.QFormLayout()
        self.title_edit = QtWidgets.QLineEdit()
        self.line1_edit = QtWidgets.QLineEdit()
        self.line2_edit = QtWidgets.QLineEdit()
        form.addRow("Title", self.title_edit)
        form.addRow("Line 1", self.line1_edit)
        form.addRow("Line 2", self.line2_edit)
        editor.addLayout(form)

        actions_label = QtWidgets.QLabel("Actions (F13-F19)")
        editor.addWidget(actions_label)
        self.action_edits = []
        actions_grid = QtWidgets.QGridLayout()
        for col in range(3):
            actions_grid.setColumnStretch(col, 1)
        for index in range(7):
            label = QtWidgets.QLabel(f"Key {index + 1}")
            edit = QtWidgets.QLineEdit()
            self.action_edits.append(edit)
            cell = QtWidgets.QVBoxLayout()
            cell.addWidget(label)
            cell.addWidget(edit)
            cell_widget = QtWidgets.QWidget()
            cell_widget.setLayout(cell)
            if index == 0:
                actions_grid.addWidget(cell_widget, 0, 0, 1, 3)
            elif index <= 3:
                actions_grid.addWidget(cell_widget, 1, index - 1)
            else:
                actions_grid.addWidget(cell_widget, 2, index - 4)
        editor.addLayout(actions_grid)
        action_help = QtWidgets.QLabel(
            "Use text:, keys:, or cmd:. Example: text:Hello | keys:Control_L+Page_Down | keys:XF86Forward"
        )
        action_help.setWordWrap(True)
        editor.addWidget(action_help)
        capture_row = QtWidgets.QHBoxLayout()
        self.capture_button = QtWidgets.QPushButton("Capture key")
        self.capture_button.setCheckable(True)
        self.capture_status = QtWidgets.QLabel("Ready")
        capture_row.addWidget(self.capture_button)
        capture_row.addWidget(self.capture_status)
        capture_row.addStretch(1)
        editor.addLayout(capture_row)

        controls = QtWidgets.QHBoxLayout()
        self.add_page_button = QtWidgets.QPushButton("Add Page")
        self.remove_page_button = QtWidgets.QPushButton("Remove Page")
        controls.addWidget(self.add_page_button)
        controls.addWidget(self.remove_page_button)
        controls.addStretch(1)
        editor.addLayout(controls)

        content.addLayout(editor, 2)
        root.addLayout(content)

        self.log = QtWidgets.QPlainTextEdit()
        self.log.setReadOnly(True)
        root.addWidget(self.log, 1)

        self.setCentralWidget(central)
        self._refresh_ports()

        self.send_timer = QtCore.QTimer(self)
        self.send_timer.setInterval(150)
        self.send_timer.setSingleShot(True)
        self.send_timer.timeout.connect(self._send_current_page)

        self.read_timer = QtCore.QTimer(self)
        self.read_timer.setInterval(20)
        self.read_timer.timeout.connect(self._poll_serial)

    def _connect_signals(self) -> None:
        self.refresh_button.clicked.connect(self._refresh_ports)
        self.connect_button.clicked.connect(self._toggle_connection)
        self.port_combo.currentTextChanged.connect(self._on_port_selected)
        self.device_autoconnect_check.toggled.connect(
            self._on_device_autoconnect_toggled
        )
        self.match_vidpid_radio.toggled.connect(self._on_settings_changed)
        self.match_path_radio.toggled.connect(self._on_settings_changed)
        self.vid_edit.textChanged.connect(self._on_settings_changed)
        self.pid_edit.textChanged.connect(self._on_settings_changed)
        self.path_edit.textChanged.connect(self._on_settings_changed)
        self.capture_button.toggled.connect(self._toggle_capture)
        self.page_list.currentRowChanged.connect(self._on_page_selected)
        self.add_page_button.clicked.connect(self._add_page)
        self.remove_page_button.clicked.connect(self._remove_page)
        self.title_edit.textChanged.connect(self._on_field_changed)
        self.line1_edit.textChanged.connect(self._on_field_changed)
        self.line2_edit.textChanged.connect(self._on_field_changed)
        for edit in self.action_edits:
            edit.textChanged.connect(lambda _, e=edit: self._on_action_changed(e))
            edit.installEventFilter(self)

    def _refresh_ports(self) -> None:
        ports = [port.device for port in serial.tools.list_ports.comports()]
        current = self.port_combo.currentText()
        self.port_combo.clear()
        self.port_combo.addItems(ports)
        if current in ports:
            self.port_combo.setCurrentText(current)
        elif self.settings.selected_port in ports:
            self.port_combo.setCurrentText(self.settings.selected_port)
        self._update_device_match_visibility()

    def _toggle_connection(self) -> None:
        if self.serial_port is None:
            self._connect_serial()
        else:
            self._disconnect_serial()

    def _connect_serial(self) -> None:
        port = self.port_combo.currentText().strip()
        if not port:
            self._log("No serial port selected")
            return
        try:
            self.serial_port = serial.Serial(port, 115200, timeout=0)
        except serial.SerialException as exc:
            self._log(f"Failed to open {port}: {exc}")
            self.serial_port = None
            return
        self.status_label.setText(f"Connected: {port}")
        self.connect_button.setText("Disconnect")
        self.read_timer.start()
        self._send_current_page()

    def _disconnect_serial(self) -> None:
        if self.serial_port is not None:
            self.serial_port.close()
        self.serial_port = None
        self.serial_buffer.clear()
        self.read_timer.stop()
        self.status_label.setText("Disconnected")
        self.connect_button.setText("Connect")

    def _log(self, message: str) -> None:
        self.log.appendPlainText(message)

    def _on_page_selected(self, index: int) -> None:
        if self._loading_fields:
            return
        if index < 0 or index >= len(self.pages):
            return
        if self.current_page_index is not None and self.current_page_index != index:
            self._save_page(self.current_page_index)
        self._load_page(index)
        self.current_page_index = index
        self._queue_send()

    def _add_page(self) -> None:
        if self.current_page_index is not None:
            self._save_page(self.current_page_index)
        page = Page(title=f"Page {len(self.pages) + 1}")
        self.pages.append(page)
        self.page_list.addItem(page.title)
        self.page_list.setCurrentRow(len(self.pages) - 1)
        save_pages(self.pages_path, self.pages)
        self._queue_send()

    def _remove_page(self) -> None:
        index = self.page_list.currentRow()
        if index < 0 or len(self.pages) <= 1:
            self._log("Cannot remove the last page")
            return
        self.current_page_index = None
        self.pages.pop(index)
        self.page_list.takeItem(index)
        new_index = max(0, index - 1)
        self.page_list.setCurrentRow(new_index)
        save_pages(self.pages_path, self.pages)
        self._queue_send()

    def _on_field_changed(self) -> None:
        if self._loading_fields:
            return
        if self.current_page_index is not None:
            self._save_page(self.current_page_index)
        self._queue_send()

    def _on_action_changed(self, edit: QtWidgets.QLineEdit) -> None:
        if self._loading_fields:
            return
        self._apply_action_style(edit)
        if self.current_page_index is not None:
            self._save_page(self.current_page_index)
        self._queue_send()

    def eventFilter(self, obj, event) -> bool:
        if obj in self.action_edits and event.type() == QtCore.QEvent.FocusIn:
            self.last_focused_action = obj
        if (
            self.capture_active
            and obj == self.capture_target
            and event.type() == QtCore.QEvent.KeyPress
        ):
            if hasattr(event, "isAutoRepeat") and event.isAutoRepeat():
                return True
            keys = self._qt_event_to_keysyms(event)
            if keys:
                self._apply_capture(keys)
            return True
        if (
            self.capture_active
            and obj == self.capture_target
            and event.type() == QtCore.QEvent.KeyRelease
        ):
            return True
        return super().eventFilter(obj, event)

    def _toggle_capture(self, checked: bool) -> None:
        if checked:
            self._start_capture()
        else:
            self._stop_capture()

    def _start_capture(self) -> None:
        target = self._get_capture_target()
        if target is None:
            self.capture_button.setChecked(False)
            self.capture_status.setText("Select an action field first")
            return
        self.capture_target = target
        self.capture_active = True
        self.capture_status.setText("Press key combo...")
        self.capture_target.setReadOnly(True)
        self.capture_target.setFocus(QtCore.Qt.OtherFocusReason)
        self._set_capture_style(self.capture_target, True)

    def _stop_capture(self) -> None:
        if self.capture_target is not None:
            self.capture_target.setReadOnly(False)
            self._set_capture_style(self.capture_target, False)
        self.capture_status.setText("Ready")
        self.capture_active = False
        self.capture_target = None
        if self.capture_button.isChecked():
            self.capture_button.setChecked(False)

    def _apply_capture(self, keys: list[str]) -> None:
        if self.capture_target is None:
            self._stop_capture()
            return
        combo = "+".join(keys)
        self.capture_target.setText(f"keys:{combo}")
        self._stop_capture()

    def _get_capture_target(self) -> QtWidgets.QLineEdit | None:
        focus = QtWidgets.QApplication.focusWidget()
        if isinstance(focus, QtWidgets.QLineEdit) and focus in self.action_edits:
            return focus
        if self.last_focused_action in self.action_edits:
            return self.last_focused_action
        if self.action_edits:
            return self.action_edits[0]
        return None

    def _save_page(self, index: int) -> None:
        if index < 0 or index >= len(self.pages):
            return
        page = self.pages[index]
        page.title = self.title_edit.text()
        page.line1 = self.line1_edit.text()
        page.line2 = self.line2_edit.text()
        page.actions = [edit.text() for edit in self.action_edits]
        item = self.page_list.item(index)
        if item is not None:
            item.setText(page.title or "(untitled)")
        save_pages(self.pages_path, self.pages)

    def _load_page(self, index: int) -> None:
        self._loading_fields = True
        page = self.pages[index]
        self.title_edit.setText(page.title)
        self.line1_edit.setText(page.line1)
        self.line2_edit.setText(page.line2)
        for edit, value in zip(self.action_edits, page.actions):
            edit.setText(value)
            self._apply_action_style(edit)
        self._loading_fields = False

    def _queue_send(self) -> None:
        if self.serial_port is not None:
            self.send_timer.start()

    def _send_current_page(self) -> None:
        if self.serial_port is None:
            return
        index = self.page_list.currentRow()
        if index < 0 or index >= len(self.pages):
            return
        page = self.pages[index]
        total = len(self.pages)
        current = index + 1
        line = "|".join(
            [
                PAGE_COMMAND,
                str(current),
                str(total),
                sanitize_field(page.title),
                sanitize_field(page.line1),
                sanitize_field(page.line2),
            ]
        )
        try:
            self.serial_port.write((line + "\n").encode("utf-8"))
        except serial.SerialException as exc:
            self._log(f"Serial write failed: {exc}")
            self._disconnect_serial()
            return
        self._log(f"Sent: {line}")

    def _poll_serial(self) -> None:
        if self.serial_port is None:
            return
        try:
            waiting = self.serial_port.in_waiting
        except serial.SerialException as exc:
            self._log(f"Serial read failed: {exc}")
            self._disconnect_serial()
            return
        if waiting <= 0:
            return
        try:
            data = self.serial_port.read(waiting)
        except serial.SerialException as exc:
            self._log(f"Serial read failed: {exc}")
            self._disconnect_serial()
            return
        if not data:
            return
        self.serial_buffer.extend(data)
        if len(self.serial_buffer) > MAX_SERIAL_LINE * 4:
            self.serial_buffer.clear()
            self._log("Serial buffer overflow; clearing")
            return
        while b"\n" in self.serial_buffer:
            line, _, remainder = self.serial_buffer.partition(b"\n")
            self.serial_buffer = bytearray(remainder)
            line = line.strip(b"\r")
            if not line:
                continue
            text = line.decode("utf-8", errors="replace")
            self._handle_serial_line(text)

    def _handle_serial_line(self, line: str) -> None:
        if len(line) > MAX_SERIAL_LINE:
            return
        if not all(32 <= ord(c) <= 126 for c in line):
            return
        if line.startswith("KEY|"):
            parts = line.split("|", 2)
            if len(parts) >= 2:
                self._handle_key_event(parts[1].strip())
            return
        if line.startswith("PAGE|"):
            return
        self._log(f"Device: {line}")

    def _handle_key_event(self, key_name: str) -> None:
        if not self._is_valid_keysym(key_name):
            self._log(f"Ignoring invalid key: {key_name}")
            return
        if key_name == "F21":
            self._change_page(-1)
            return
        if key_name == "F22":
            self._change_page(1)
            return
        if not key_name.startswith("F"):
            self._log(f"Unknown key: {key_name}")
            return
        try:
            key_number = int(key_name[1:])
        except ValueError:
            self._log(f"Unknown key: {key_name}")
            return
        if 13 <= key_number <= 19:
            index = key_number - 13
            page_index = self.page_list.currentRow()
            if page_index < 0 or page_index >= len(self.pages):
                return
            page = self.pages[page_index]
            action = page.actions[index] if index < len(page.actions) else ""
            message = f"Key {index + 1} ({key_name})"
            if action:
                message += f": {action}"
            self._log(message)
            if action:
                self._execute_action(action)
            return
        if key_number == 20:
            self._log("Reserved key received (F20)")
            return
        self._log(f"Unhandled key: {key_name}")

    def _apply_action_style(self, edit: QtWidgets.QLineEdit) -> None:
        if self.capture_active and edit == self.capture_target:
            return
        text = edit.text().strip()
        if text.lower().startswith("keys:"):
            sequence = text[5:].strip()
            valid = bool(self._parse_key_sequence(sequence))
            color = "#d6f5d6" if valid else "#f6d6d6"
            edit.setStyleSheet(f"QLineEdit {{ background-color: {color}; }}")
        else:
            edit.setStyleSheet("QLineEdit { background-color: #d6f5d6; }")

    def _set_capture_style(self, edit: QtWidgets.QLineEdit, active: bool) -> None:
        if active:
            edit.setStyleSheet("QLineEdit { background-color: #cfe8ff; }")
        else:
            self._apply_action_style(edit)

    def _execute_action(self, action: str) -> None:
        action = action.strip()
        if not action:
            return
        if action.startswith("text:"):
            self.keyboard_controller.type(action[5:])
            return
        if action.startswith("keys:"):
            keys = self._parse_key_sequence(action[5:])
            if not keys:
                self._log(f"Invalid key sequence: {action}")
                return
            if not self.xdotool_path:
                self._log("xdotool not found; key actions require X11 xdotool")
                return
            combo = "+".join(keys)
            try:
                subprocess.run(
                    [self.xdotool_path, "key", "--clearmodifiers", combo], check=False
                )
            except OSError as exc:
                self._log(f"Key action failed: {exc}")
            return
        if action.startswith("cmd:"):
            command = action[4:].strip()
            if not command:
                return
            try:
                subprocess.Popen(command, shell=True)
            except OSError as exc:
                self._log(f"Command failed: {exc}")
            return
        self.keyboard_controller.type(action)

    def _parse_key_sequence(self, sequence: str) -> list[str]:
        tokens = [token.strip() for token in re.split(r"[+,]", sequence) if token.strip()]
        if not tokens:
            return []
        parsed = []
        for token in tokens:
            if not self._is_valid_keysym(token):
                return []
            parsed.append(token)
        return parsed

    def _is_valid_keysym(self, token: str) -> bool:
        if not token:
            return False
        if len(token) == 1 and token.isprintable() and not token.isspace():
            return True
        if token in X11_MODIFIER_KEYS or token in X11_SPECIAL_KEYS:
            return True
        if re.fullmatch(r"F([1-9]|[12][0-9]|3[0-5])", token):
            return True
        if re.fullmatch(r"KP_[A-Za-z0-9_]+", token):
            return True
        if re.fullmatch(r"XF86[A-Za-z0-9_]+", token):
            return True
        return False

    def _qt_event_to_keysyms(self, event) -> list[str]:
        modifiers = []
        mods = event.modifiers()
        if mods & QtCore.Qt.ControlModifier:
            modifiers.append("Control_L")
        if mods & QtCore.Qt.ShiftModifier:
            modifiers.append("Shift_L")
        if mods & QtCore.Qt.AltModifier:
            modifiers.append("Alt_L")
        if mods & QtCore.Qt.MetaModifier:
            modifiers.append("Super_L")
        group_switch = getattr(QtCore.Qt, "GroupSwitchModifier", 0)
        if group_switch and mods & group_switch:
            modifiers.append("ISO_Level3_Shift")
        main = self._qt_key_to_keysym(event)
        if not main:
            return []
        if main in X11_MODIFIER_KEYS:
            return []
        return modifiers + [main]

    def _qt_key_to_keysym(self, event) -> str | None:
        key = event.key()
        key_map = {
            QtCore.Qt.Key_Return: "Return",
            QtCore.Qt.Key_Enter: "Return",
            QtCore.Qt.Key_Escape: "Escape",
            QtCore.Qt.Key_Tab: "Tab",
            QtCore.Qt.Key_Backspace: "BackSpace",
            QtCore.Qt.Key_Delete: "Delete",
            QtCore.Qt.Key_Insert: "Insert",
            QtCore.Qt.Key_Home: "Home",
            QtCore.Qt.Key_End: "End",
            QtCore.Qt.Key_PageUp: "Page_Up",
            QtCore.Qt.Key_PageDown: "Page_Down",
            QtCore.Qt.Key_Left: "Left",
            QtCore.Qt.Key_Right: "Right",
            QtCore.Qt.Key_Up: "Up",
            QtCore.Qt.Key_Down: "Down",
            QtCore.Qt.Key_Space: "space",
            QtCore.Qt.Key_CapsLock: "Caps_Lock",
            QtCore.Qt.Key_NumLock: "Num_Lock",
            QtCore.Qt.Key_ScrollLock: "Scroll_Lock",
            QtCore.Qt.Key_Print: "Print",
            QtCore.Qt.Key_Pause: "Pause",
            QtCore.Qt.Key_Menu: "Menu",
            QtCore.Qt.Key_Help: "Help",
            QtCore.Qt.Key_Select: "Select",
            QtCore.Qt.Key_Clear: "Clear",
        }
        extra_map = {
            "Key_Back": "XF86Back",
            "Key_Forward": "XF86Forward",
            "Key_HomePage": "XF86HomePage",
            "Key_MediaPlay": "XF86AudioPlay",
            "Key_MediaPause": "XF86AudioPause",
            "Key_MediaStop": "XF86AudioStop",
            "Key_MediaPrevious": "XF86AudioPrev",
            "Key_MediaNext": "XF86AudioNext",
            "Key_VolumeMute": "XF86AudioMute",
            "Key_VolumeUp": "XF86AudioRaiseVolume",
            "Key_VolumeDown": "XF86AudioLowerVolume",
        }
        for attr, name in extra_map.items():
            key_value = getattr(QtCore.Qt, attr, None)
            if key_value is not None:
                key_map[key_value] = name
        if key in key_map:
            return key_map[key]
        if QtCore.Qt.Key_F1 <= key <= QtCore.Qt.Key_F35:
            return f"F{key - QtCore.Qt.Key_F1 + 1}"
        if QtCore.Qt.Key_A <= key <= QtCore.Qt.Key_Z:
            return chr(key).lower()
        if QtCore.Qt.Key_0 <= key <= QtCore.Qt.Key_9:
            return chr(key)
        if key == QtCore.Qt.Key_Minus:
            return "minus"
        if key == QtCore.Qt.Key_Equal:
            return "equal"
        if key == QtCore.Qt.Key_BracketLeft:
            return "bracketleft"
        if key == QtCore.Qt.Key_BracketRight:
            return "bracketright"
        if key == QtCore.Qt.Key_Backslash:
            return "backslash"
        if key == QtCore.Qt.Key_Semicolon:
            return "semicolon"
        if key == QtCore.Qt.Key_Apostrophe:
            return "apostrophe"
        if key == QtCore.Qt.Key_Comma:
            return "comma"
        if key == QtCore.Qt.Key_Period:
            return "period"
        if key == QtCore.Qt.Key_Slash:
            return "slash"
        if key == QtCore.Qt.Key_QuoteLeft:
            return "grave"
        return None

    def _apply_settings_to_ui(self) -> None:
        self._loading_settings = True
        self.vid_edit.setText(self.settings.vid)
        self.pid_edit.setText(self.settings.pid)
        self.path_edit.setText(self.settings.path_hint)
        self.device_autoconnect_check.setChecked(self.settings.autoconnect)
        if self.settings.match_mode == "path":
            self.match_path_radio.setChecked(True)
        else:
            self.match_vidpid_radio.setChecked(True)
        if self.settings.selected_port:
            if self.port_combo.findText(self.settings.selected_port) != -1:
                self.port_combo.setCurrentText(self.settings.selected_port)
        self._loading_settings = False
        self._update_device_match_visibility()

    def _on_settings_changed(self) -> None:
        if self._loading_settings:
            return
        self.settings.vid = self.vid_edit.text().strip()
        self.settings.pid = self.pid_edit.text().strip()
        self.settings.path_hint = self.path_edit.text().strip()
        self.settings.autoconnect = self.device_autoconnect_check.isChecked()
        self.settings.match_mode = (
            "path" if self.match_path_radio.isChecked() else "vidpid"
        )
        self.settings.selected_port = self.port_combo.currentText().strip()
        save_settings(self.settings_path, self.settings)
        self._update_device_match_visibility()

    def _parse_hex(self, value: str) -> int | None:
        value = value.strip()
        if not value:
            return None
        if value.lower().startswith("0x"):
            value = value[2:]
        if not re.fullmatch(r"[0-9a-fA-F]{1,4}", value):
            return None
        return int(value, 16)

    def _update_device_match_visibility(self) -> None:
        has_port = bool(self.port_combo.currentText().strip())
        self.device_autoconnect_check.setEnabled(has_port)
        enabled = has_port and self.device_autoconnect_check.isChecked()
        for widget in (
            self.match_vidpid_radio,
            self.match_path_radio,
            self.vid_label,
            self.vid_edit,
            self.pid_label,
            self.pid_edit,
            self.path_label,
            self.path_edit,
        ):
            widget.setVisible(enabled)

    def _on_device_autoconnect_toggled(self, checked: bool) -> None:
        self._update_device_match_visibility()
        if self._loading_settings:
            return
        if checked:
            self._apply_selected_port_match()
        self._on_settings_changed()

    def _on_port_selected(self, _text: str) -> None:
        self._update_device_match_visibility()
        if self._loading_settings:
            return
        if self.device_autoconnect_check.isChecked():
            self._apply_selected_port_match()
        self._on_settings_changed()

    def _apply_selected_port_match(self) -> None:
        port = self._get_selected_port_info()
        if port is None:
            return
        if port.vid is not None:
            self.vid_edit.setText(f"{port.vid:04X}")
        if port.pid is not None:
            self.pid_edit.setText(f"{port.pid:04X}")
        if port.device:
            self.path_edit.setText(port.device)

    def _get_selected_port_info(self):
        selected = self.port_combo.currentText().strip()
        if not selected:
            return None
        for port in serial.tools.list_ports.comports():
            if port.device == selected:
                return port
        return None

    def _maybe_auto_connect(self) -> None:
        if not self.settings.autoconnect:
            return
        if self.serial_port is None:
            self._auto_connect()

    def _auto_connect(self) -> None:
        self._refresh_ports()
        match = self._find_matching_port()
        if match is None:
            self._log("Auto-connect: no matching device found")
            return
        if self.serial_port is not None:
            return
        if self.port_combo.findText(match.device) == -1:
            self.port_combo.addItem(match.device)
        self.port_combo.setCurrentText(match.device)
        self._connect_serial()

    def _find_matching_port(self):
        vid = self._parse_hex(self.vid_edit.text())
        pid = self._parse_hex(self.pid_edit.text())
        path_hint = self.path_edit.text().strip().lower()
        mode = self.settings.match_mode
        if mode == "path":
            if not path_hint:
                return None
        else:
            if vid is None or pid is None:
                return None
        for port in serial.tools.list_ports.comports():
            if mode == "vidpid":
                if port.vid == vid and port.pid == pid:
                    return port
            else:
                haystack = " ".join(
                    filter(
                        None,
                        [
                            port.device,
                            port.hwid,
                            port.location,
                            port.description,
                            port.serial_number,
                        ],
                    )
                ).lower()
                if path_hint in haystack:
                    return port
        return None

    def _setup_tray(self) -> None:
        if not QtWidgets.QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = None
            return
        icon = self.style().standardIcon(QtWidgets.QStyle.SP_ComputerIcon)
        self.tray = QtWidgets.QSystemTrayIcon(icon, self)
        menu = QtWidgets.QMenu()
        show_action = menu.addAction("Show")
        hide_action = menu.addAction("Hide")
        quit_action = menu.addAction("Quit")
        show_action.triggered.connect(self._show_window)
        hide_action.triggered.connect(self.hide)
        quit_action.triggered.connect(self._quit_from_tray)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _show_window(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()

    def _on_tray_activated(
        self, reason: QtWidgets.QSystemTrayIcon.ActivationReason
    ) -> None:
        if reason == QtWidgets.QSystemTrayIcon.Trigger:
            if self.isVisible():
                self.hide()
            else:
                self._show_window()

    def _quit_from_tray(self) -> None:
        self._tray_quit = True
        self.close()
        app = QtWidgets.QApplication.instance()
        if app is not None:
            app.quit()

    def _shutdown(self) -> None:
        self.send_timer.stop()
        self.read_timer.stop()
        if self.serial_port is not None:
            self.serial_port.close()
            self.serial_port = None
        if self.tray is not None:
            self.tray.hide()
            self.tray.deleteLater()
            self.tray = None

    def start_in_tray(self) -> None:
        self.startup_mode = True
        self.hide()

    def _change_page(self, step: int) -> None:
        if not self.pages:
            return
        current = self.page_list.currentRow()
        if current < 0:
            current = 0
        next_index = (current + step) % len(self.pages)
        self.page_list.setCurrentRow(next_index)
        self._queue_send()

    def closeEvent(self, event) -> None:
        if self.tray is not None and not self._tray_quit:
            self.hide()
            event.ignore()
            return
        if self.current_page_index is not None:
            self._save_page(self.current_page_index)
        save_pages(self.pages_path, self.pages)
        self._shutdown()
        super().closeEvent(event)


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--startup", action="store_true")
    args, _ = parser.parse_known_args()
    qt_args = [arg for arg in sys.argv if arg != "--startup"]
    app = QtWidgets.QApplication(qt_args)
    app.setQuitOnLastWindowClosed(False)
    pages_path = Path(__file__).with_name("pages.json")
    settings_path = Path(__file__).with_name("settings.json")
    window = MainWindow(pages_path, settings_path)
    app.aboutToQuit.connect(window._shutdown)
    if args.startup:
        window.start_in_tray()
    else:
        window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())

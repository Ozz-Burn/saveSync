import os
import sys
import subprocess
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QTableWidget, QTableWidgetItem, QHeaderView, QLineEdit, QMessageBox
)

class AutostartManager:
    @staticmethod
    def _win_shortcut_path() -> Path:
        appdata = os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))
        return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "SaveSync.lnk"

    @staticmethod
    def _linux_service_path() -> Path:
        return Path.home() / ".config" / "systemd" / "user" / "savesync-daemon.service"

    @classmethod
    def is_enabled(cls) -> bool:
        if sys.platform == "win32":
            return cls._win_shortcut_path().exists()
        else:
            svc = cls._linux_service_path()
            if not svc.exists():
                return False
            res = subprocess.run(
                ["systemctl", "--user", "is-enabled", "savesync-daemon.service"],
                capture_output=True, text=True
            )
            return res.returncode == 0

    @classmethod
    def set_enabled(cls, enable: bool) -> tuple[bool, str]:
        try:
            if sys.platform == "win32":
                lnk = cls._win_shortcut_path()
                if not enable:
                    lnk.unlink(missing_ok=True)
                    return True, "Автозапуск отключён."

                lnk.parent.mkdir(parents=True, exist_ok=True)
                if getattr(sys, "frozen", False):
                    target = sys.executable
                    args = ""
                    workdir = str(Path(sys.executable).parent)
                else:
                    pythonw = Path(sys.executable).parent / "pythonw.exe"
                    target = str(pythonw if pythonw.exists() else sys.executable)
                    script = str(Path(sys.argv[0]).resolve())
                    args = f'"{script}"'
                    workdir = str(Path(script).parent)

                ps_cmd = (
                    f'$ws = New-Object -ComObject WScript.Shell; '
                    f'$s = $ws.CreateShortcut("{lnk}"); '
                    f'$s.TargetPath = "{target}"; '
                    f'$s.Arguments = \'{args}\'; '
                    f'$s.WorkingDirectory = "{workdir}"; '
                    f'$s.Save()'
                )
                res = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", ps_cmd],
                    capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW
                )
                if res.returncode != 0:
                    return False, res.stderr.strip() or "Не удалось создать ярлык."
                return True, "Ярлык добавлен в автозагрузку Windows."
            else:
                svc = cls._linux_service_path()
                if not enable:
                    subprocess.run(["systemctl", "--user", "disable", "--now", "savesync-daemon.service"], check=False)
                    svc.unlink(missing_ok=True)
                    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
                    return True, "Фоновый сервис systemd отключён."

                svc.parent.mkdir(parents=True, exist_ok=True)
                if getattr(sys, "frozen", False):
                    exec_cmd = f"{sys.executable} --headless"
                else:
                    exec_cmd = f"{sys.executable} {Path(sys.argv[0]).resolve()} --headless"

                content = (
                    "[Unit]\n"
                    "Description=SaveSync Background Daemon\n"
                    "After=network.target\n\n"
                    "[Service]\n"
                    f"ExecStart={exec_cmd}\n"
                    "Restart=always\n"
                    "RestartSec=5\n\n"
                    "[Install]\n"
                    "WantedBy=default.target\n"
                )
                svc.write_text(content, encoding="utf-8")
                subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
                subprocess.run(["systemctl", "--user", "enable", "savesync-daemon.service"], check=True)
                return True, "Автозапуск фонового демона включён (savesync-daemon.service)."
        except Exception as e:
            return False, str(e)
IGNORED_DIRS = {
    "microsoft", "windows", "common files", "internet explorer", "temp",
    "application data", "local settings", "steam", "valve", "openvr",
    "nvidia", "amd", "intel", "directx", "dotnet", "default", "public"
}

def scan_proton_prefixes() -> list[dict]:
    """Сканирует compatdata на внутреннем SSD и SD-картах Steam Deck."""
    roots = [
        Path.home() / ".local" / "share" / "Steam" / "steamapps" / "compatdata",
        Path.home() / ".steam" / "steam" / "steamapps" / "compatdata",
    ]
    media_dir = Path("/run/media")
    if media_dir.exists():
        for mount in media_dir.iterdir():
            if mount.is_dir():
                roots.append(mount / "steamapps" / "compatdata")
                for sub in mount.iterdir():
                    if sub.is_dir():
                        roots.append(sub / "steamapps" / "compatdata")

    seen_prefixes = set()
    results = []

    sub_locations = [
        ("Documents", Path("drive_c/users/steamuser/Documents")),
        ("My Games", Path("drive_c/users/steamuser/Documents/My Games")),
        ("AppData/Local", Path("drive_c/users/steamuser/AppData/Local")),
        ("AppData/Roaming", Path("drive_c/users/steamuser/AppData/Roaming")),
        ("Saved Games", Path("drive_c/users/steamuser/Saved Games")),
    ]

    for root in roots:
        if not root.exists():
            continue
        for prefix_dir in root.iterdir():
            if not prefix_dir.is_dir() or not prefix_dir.name.isdigit():
                continue
            pfx = prefix_dir / "pfx"
            if not pfx.exists():
                continue
            real_pfx = str(pfx.resolve())
            if real_pfx in seen_prefixes:
                continue
            seen_prefixes.add(real_pfx)

            appid = prefix_dir.name
            for loc_label, rel_path in sub_locations:
                target_base = pfx / rel_path
                if not target_base.exists():
                    continue
                try:
                    for item in target_base.iterdir():
                        if not item.is_dir():
                            continue
                        low = item.name.lower()
                        if low in IGNORED_DIRS or low.startswith("."):
                            continue
                        results.append({
                            "appid": appid,
                            "guess_name": item.name,
                            "location": loc_label,
                            "full_path": str(item)
                        })
                except PermissionError:
                    continue

    results.sort(key=lambda x: (x["guess_name"].lower(), x["appid"]))
    return results

class ProtonScannerDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Поиск сохранений в префиксах Proton (Steam Deck)")
        self.resize(840, 460)
        self.selected_item = None

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(
            "Найдены пользовательские папки внутри префиксов Proton (compatdata).\n"
            "Выберите нужную папку и нажмите «Подставить путь»:"
        ))

        self.filter_input = QLineEdit()
        self.filter_input.setPlaceholderText("Фильтр по названию папки или AppID...")
        self.filter_input.textChanged.connect(self._apply_filter)
        layout.addWidget(self.filter_input)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["AppID", "Папка (предполож. игра)", "Раздел", "Полный путь"])
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.Stretch)
        self.table.doubleClicked.connect(self._on_choose)
        layout.addWidget(self.table)

        btn_row = QHBoxLayout()
        btn_choose = QPushButton("Подставить путь")
        btn_choose.setStyleSheet("font-weight: bold; padding: 6px 14px;")
        btn_choose.clicked.connect(self._on_choose)

        btn_cancel = QPushButton("Отмена")
        btn_cancel.clicked.connect(self.reject)

        btn_row.addStretch()
        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(btn_choose)
        layout.addLayout(btn_row)

        self.all_items = scan_proton_prefixes()
        self._populate(self.all_items)

    def _populate(self, items: list[dict]):
        self.table.setRowCount(len(items))
        for row, it in enumerate(items):
            self.table.setItem(row, 0, QTableWidgetItem(it["appid"]))
            self.table.setItem(row, 1, QTableWidgetItem(it["guess_name"]))
            self.table.setItem(row, 2, QTableWidgetItem(it["location"]))
            self.table.setItem(row, 3, QTableWidgetItem(it["full_path"]))

    def _apply_filter(self, text: str):
        q = text.strip().lower()
        if not q:
            self._populate(self.all_items)
            return
        filtered = [
            it for it in self.all_items
            if q in it["guess_name"].lower() or q in it["appid"] or q in it["full_path"].lower()
        ]
        self._populate(filtered)

    def _on_choose(self):
        row = self.table.currentRow()
        if row < 0:
            QMessageBox.information(self, "Выбор папки", "Сначала выделите строку в таблице.")
            return
        self.selected_item = {
            "appid": self.table.item(row, 0).text(),
            "guess_name": self.table.item(row, 1).text(),
            "full_path": self.table.item(row, 3).text(),
        }
        self.accept()

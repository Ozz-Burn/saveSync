import os
import sys
import stat
import time
import json
import shutil
import zipfile
import threading
import urllib.request
import subprocess
from pathlib import Path

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QApplication, QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QComboBox, QLineEdit, QProgressBar, QMessageBox, QCheckBox, QFrame
)

PROVIDERS = {
    "Яндекс.Диск": "yandex",
    "Google Drive": "drive",
    "Облако Mail.ru": "mailru",
    "Dropbox": "dropbox",
    "OneDrive": "onedrive"
}

class RcloneInstallerThread(QThread):
    finished_ok = Signal(str)
    failed = Signal(str)

    def __init__(self, target_dir: Path, parent=None):
        super().__init__(parent)
        self.target_dir = target_dir

    def _download_file(self, url: str, dest: Path):
        if sys.platform != "win32" and shutil.which("curl"):
            res = subprocess.run(
                ["curl", "-fL", "--connect-timeout", "20", "--max-time", "120", "-o", str(dest), url],
                capture_output=True, text=True
            )
            if res.returncode == 0 and dest.exists() and dest.stat().st_size > 100000:
                return
            raise RuntimeError(res.stderr.strip() or f"curl exit code {res.returncode}")

        import ssl
        ctx = ssl.create_default_context()
        for ca_path in ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt"):
            if os.path.exists(ca_path):
                ctx.load_verify_locations(ca_path)
                break

        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) SaveSync/1.0"}
        )
        with urllib.request.urlopen(req, timeout=60, context=ctx) as resp, open(dest, "wb") as out:
            out.write(resp.read())


    def _get_github_asset_url(self, suffix: str) -> str:
        api_parts = ["https://github.com", "repos", "rclone", "rclone", "releases", "latest"]
        api_url = "https://" + "/".join(api_parts)
        req = urllib.request.Request(api_url, headers={"User-Agent": "Mozilla/5.0 SaveSync/1.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for asset in data.get("assets", []):
            if asset.get("name", "").endswith(suffix):
                return asset["browser_download_url"]
        raise RuntimeError(f"Релиз {suffix} не найден на GitHub.")

    def run(self):
        try:
            self.target_dir.mkdir(parents=True, exist_ok=True)
            suffix = "windows-amd64.zip" if sys.platform == "win32" else "linux-amd64.zip"
            exe_name = "rclone.exe" if sys.platform == "win32" else "rclone"
            zip_path = self.target_dir / "rclone_dl.zip"

            gh_host = "github" + ".com"
            rc_host = "downloads.rclone" + ".org"
            gh_direct = f"https://{gh_host}/rclone/rclone/releases/download/v1.68.2/rclone-v1.68.2-{suffix}"
            rc_direct = f"https://{rc_host}/rclone-current-{suffix}"

            try:
                self._download_file(gh_direct, zip_path)
            except Exception:
                self._download_file(rc_direct, zip_path)

            final_bin = self.target_dir / exe_name
            with zipfile.ZipFile(zip_path, "r") as zf:
                for member in zf.namelist():
                    if member.endswith(f"/{exe_name}"):
                        with zf.open(member) as src, open(final_bin, "wb") as dst:
                            dst.write(src.read())
                        break

            zip_path.unlink(missing_ok=True)
            if not final_bin.exists():
                raise RuntimeError("Исполняемый файл rclone не найден внутри архива.")
            if sys.platform != "win32":
                os.chmod(final_bin, 0o755)
            self.finished_ok.emit(str(final_bin))
        except Exception as e:
            self.failed.emit(repr(e))

class AuthThread(QThread):
    finished_ok = Signal(str)
    failed = Signal(str)

    def __init__(self, rclone_bin: str, remote_name: str, provider_type: str, parent=None):
        super().__init__(parent)
        self.rclone_bin = rclone_bin
        self.remote_name = remote_name
        self.provider_type = provider_type

    def run(self):
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/F", "/IM", "rclone.exe"], capture_output=True, creationflags=creationflags)
            else:
                subprocess.run(["pkill", "-f", "rclone config create"], capture_output=True)

            cmd = [self.rclone_bin, "config", "create", self.remote_name, self.provider_type]
            res = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8",
                errors="replace", creationflags=creationflags, timeout=180
            )
            if res.returncode == 0:
                self.finished_ok.emit(self.remote_name)
            else:
                self.failed.emit(res.stderr or res.stdout or "Ошибка авторизации")
        except Exception as e:
            self.failed.emit(repr(e))

class CollectionScanThread(QThread):
    found_signal = Signal(list)

    def __init__(self, manifest_mgr, remote_name: str, parent=None):
        super().__init__(parent)
        self.manifest_mgr = manifest_mgr
        self.remote_name = remote_name

    def run(self):
        try:
            cols = self.manifest_mgr.scan_remote_collections(self.remote_name)
            self.found_signal.emit(cols)
        except Exception:
            self.found_signal.emit([])

class SetupWizardDialog(QDialog):
    def __init__(self, engine, parent=None):
        super().__init__(parent)
        self.engine = engine
        self.scanned_collections = []
        self.setWindowTitle("Настройка облака, базы игр и обслуживания")
        self.setMinimumWidth(540)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        self.lbl_bin = QLabel()
        self.btn_install = QPushButton("Скачать и установить rclone автоматически")
        self.btn_install.clicked.connect(self._install_rclone)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.hide()

        layout.addWidget(QLabel("<b>1. Модуль передачи данных (rclone)</b>"))
        layout.addWidget(self.lbl_bin)
        layout.addWidget(self.btn_install)
        layout.addWidget(self.progress)

        layout.addWidget(QLabel("<b>2. Подключение облачного хранилища</b>"))
        row = QHBoxLayout()
        self.combo_provider = QComboBox()
        self.combo_provider.addItems(list(PROVIDERS.keys()))
        self.input_remote = QLineEdit("yandex")
        self.input_remote.setPlaceholderText("Имя (например: yandex)")

        row.addWidget(QLabel("Сервис:"))
        row.addWidget(self.combo_provider, 1)
        row.addWidget(QLabel("Имя:"))
        row.addWidget(self.input_remote, 1)
        layout.addLayout(row)

        auth_row = QHBoxLayout()
        self.btn_auth = QPushButton("Войти через браузер")
        self.btn_auth.clicked.connect(self._start_auth)
        self.btn_scan_cols = QPushButton("Найти коллекции в облаке")
        self.btn_scan_cols.clicked.connect(lambda: self._trigger_collection_scan(None))
        auth_row.addWidget(self.btn_auth)
        auth_row.addWidget(self.btn_scan_cols)
        layout.addLayout(auth_row)

        self.lbl_status = QLabel("")
        self.lbl_status.setWordWrap(True)
        layout.addWidget(self.lbl_status)
        layout.addWidget(QLabel("<b>3. Выбор коллекции сохранений в облаке</b>"))
        col_row = QHBoxLayout()
        self.combo_found_cols = QComboBox()
        self.input_new_col = QLineEdit(self.engine.config.get("active_collection", "my_games"))
        self.input_new_col.setPlaceholderText("Имя коллекции (например: my_games)")
        col_row.addWidget(self.combo_found_cols, 1)
        col_row.addWidget(self.input_new_col, 1)
        layout.addLayout(col_row)
        self.combo_found_cols.currentIndexChanged.connect(self._on_found_col_selected)

        layout.addWidget(QLabel("<b>4. Автопоиск путей сохранений (Ludusavi + AI)</b>"))
        self.chk_ludusavi_auto = QCheckBox("Проверять обновления базы игр Ludusavi при запуске")
        self.chk_ludusavi_auto.setChecked(self.engine.config.get("ludusavi_auto_update", True))
        layout.addWidget(self.chk_ludusavi_auto)

        self.chk_ai_search = QCheckBox("Использовать AI (Gemini) для поиска пути, если игры нет в базе")
        self.chk_ai_search.setChecked(self.engine.config.get("ai_search_enabled", True))
        layout.addWidget(self.chk_ai_search)

        ai_row = QHBoxLayout()
        self.input_api_key = QLineEdit(self.engine.config.get("gemini_api_key", ""))
        self.input_api_key.setEchoMode(QLineEdit.Password)
        self.input_api_key.setPlaceholderText("Gemini API Key (необязательно)")
        ai_row.addWidget(QLabel("API Key:"))
        ai_row.addWidget(self.input_api_key, 1)
        layout.addLayout(ai_row)

        self.btn_done = QPushButton("Сохранить и продолжить")
        self.btn_done.setObjectName("PrimaryBtn")
        self.btn_done.clicked.connect(self._on_save_and_accept)
        layout.addWidget(self.btn_done)

        line = QFrame()
        line.setFrameShape(QFrame.HLine)
        layout.addWidget(line)
        self.chk_del_tokens = QCheckBox("Также удалить токены rclone (выход из облачного аккаунта)")
        self.chk_del_tokens.setChecked(True)
        layout.addWidget(self.chk_del_tokens)

        self.btn_uninstall = QPushButton("Удалить все служебные данные и закрыть программу")
        self.btn_uninstall.setObjectName("DangerBtn")
        self.btn_uninstall.clicked.connect(self._uninstall_all)
        layout.addWidget(self.btn_uninstall)

        self._refresh_state()

    def closeEvent(self, event):
        for attr in ("scan_thread", "auth_thread", "inst_thread"):
            th = getattr(self, attr, None)
            if th is not None and th.isRunning():
                th.quit()
                th.wait(1000)
        super().closeEvent(event)

    def _check_rclone_exists(self) -> bool:
        rclone_bin = self.engine.config.get("rclone_path", "rclone")
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            res = subprocess.run([rclone_bin, "version"], capture_output=True, creationflags=creationflags, timeout=5)
            return res.returncode == 0
        except Exception:
            return False

    def _get_remotes(self) -> list[str]:
        rclone_bin = self.engine.config.get("rclone_path", "rclone")
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            res = subprocess.run([rclone_bin, "listremotes"], capture_output=True, text=True, creationflags=creationflags, timeout=5)
            if res.returncode == 0:
                return [line.strip().rstrip(":") for line in res.stdout.splitlines() if line.strip()]
        except Exception:
            pass
        return []
    def _refresh_state(self):
        has_bin = self._check_rclone_exists()
        if has_bin:
            self.lbl_bin.setText(f"✅ rclone готов: {self.engine.config.get('rclone_path')}")
            self.btn_install.hide()
            self.btn_auth.setEnabled(True)
            self.btn_scan_cols.setEnabled(True)
        else:
            self.lbl_bin.setText("❌ rclone не найден в системе.")
            self.btn_install.show()
            self.btn_auth.setEnabled(False)
            self.btn_scan_cols.setEnabled(False)

        remotes = self._get_remotes() if has_bin else []
        if remotes:
            self.lbl_status.setText(f"✅ Подключённые хранилища: {', '.join(remotes)}")
            self.btn_done.setEnabled(True)
            if self.combo_found_cols.count() == 0:
                self._trigger_collection_scan(remotes[0])
        else:
            self.lbl_status.setText("⚠️ Нет подключённых облачных дисков. Нажмите «Войти через браузер».")
            self.btn_done.setEnabled(False)

    def _trigger_collection_scan(self, remote_override: str | None = None):
        remotes = self._get_remotes()
        remote = remote_override or (remotes[0] if remotes else self.input_remote.text().strip())
        if not remote:
            return
        self.combo_found_cols.clear()
        self.combo_found_cols.addItem("⏳ Поиск коллекций в облаке...", None)
        self.scan_thread = CollectionScanThread(self.engine.manifest_mgr, remote, self)
        self.scan_thread.found_signal.connect(self._on_collections_found)
        self.scan_thread.start()

    def _on_collections_found(self, cols: list):
        self.scanned_collections = cols
        self.combo_found_cols.clear()
        if cols:
            for c in cols:
                label = f"📂 {c['collection_name']} ({c['games_count']} игр: {c['games_preview']})"
                self.combo_found_cols.addItem(label, c)
            self.combo_found_cols.addItem("+ Создать новую коллекцию...", None)
            self.combo_found_cols.setCurrentIndex(0)
        else:
            self.combo_found_cols.addItem("+ Создать новую коллекцию (в облаке пусто)", None)

    def _on_found_col_selected(self, idx: int):
        data = self.combo_found_cols.currentData()
        if isinstance(data, dict):
            self.input_new_col.setText(data["collection_name"])
            self.input_new_col.setEnabled(False)
        else:
            self.input_new_col.setEnabled(True)

    def _install_rclone(self):
        from main import get_config_dir
        self.btn_install.setEnabled(False)
        self.progress.show()
        self.inst_thread = RcloneInstallerThread(get_config_dir() / "bin", self)
        self.inst_thread.finished_ok.connect(self._on_installed)
        self.inst_thread.failed.connect(self._on_install_failed)
        self.inst_thread.start()

    def _on_installed(self, bin_path: str):
        self.progress.hide()
        self.engine.config["rclone_path"] = bin_path
        self.engine.save_config()
        self._refresh_state()

    def _on_install_failed(self, err: str):
        self.progress.hide()
        self.btn_install.setEnabled(True)
        QMessageBox.critical(self, "Ошибка установки", f"Не удалось скачать rclone:\n{err}")

    def _start_auth(self):
        remote = self.input_remote.text().strip()
        if not remote:
            QMessageBox.warning(self, "Укажите имя", "Введите имя подключения (например: yandex).")
            return
        provider = PROVIDERS[self.combo_provider.currentText()]
        self.btn_auth.setEnabled(False)
        self.lbl_status.setText("⏳ Открыт браузер для авторизации... Завершите вход в аккаунт.")
        self.auth_thread = AuthThread(self.engine.config["rclone_path"], remote, provider, self)
        self.auth_thread.finished_ok.connect(self._on_auth_ok)
        self.auth_thread.failed.connect(self._on_auth_fail)
        self.auth_thread.start()

    def _on_auth_ok(self, remote: str):
        self.btn_auth.setEnabled(True)
        self.engine.config["cloud_base_root"] = f"{remote}:SaveSync"
        self.engine.save_config()
        self._refresh_state()
        self._trigger_collection_scan(remote)

    def _on_auth_fail(self, err: str):
        self.btn_auth.setEnabled(True)
        self.lbl_status.setText(f"❌ Ошибка: {err}")

    def _on_save_and_accept(self):
        remotes = self._get_remotes()
        remote = remotes[0] if remotes else "yandex"
        selected_col = self.combo_found_cols.currentData()

        if isinstance(selected_col, dict):
            self.engine.config["cloud_base_root"] = selected_col["base_root"]
            self.engine.config["active_collection"] = selected_col["collection_name"]
        else:
            col_name = self.input_new_col.text().strip() or "my_games"
            clean_col = "_".join(filter(None, "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in col_name).split("_")))
            if not self.engine.config.get("cloud_base_root"):
                self.engine.config["cloud_base_root"] = f"{remote}:SaveSync"
            self.engine.config["active_collection"] = clean_col or "my_games"
            self.engine.manifest_mgr.create_collection(self.engine.config["active_collection"])

        self.engine.config["ludusavi_auto_update"] = self.chk_ludusavi_auto.isChecked()
        self.engine.config["ai_search_enabled"] = self.chk_ai_search.isChecked()
        self.engine.config["gemini_api_key"] = self.input_api_key.text().strip()
        self.engine.save_config()

        if not self.engine.ludusavi_mgr.is_ready():
            threading.Thread(
                target=self.engine.ludusavi_mgr.update_database,
                kwargs={"force": True},
                daemon=True
            ).start()

        self.accept()

    def _uninstall_all(self):
        res = QMessageBox.warning(
            self, "Полная очистка следов приложения",
            "Будут полностью удалены:\n"
            "• Папка настроек, логов, кэша и базы игр SaveSync\n"
            "• Скачанный исполняемый файл rclone и его конфигурация\n"
            "• Записи автозагрузки и фоновые службы\n\n"
            "Ваши локальные сохранения игр и файлы в облаке останутся нетронутыми.\n"
            "После этого останется только удалить сам файл SaveSync.\n\nПродолжить?",
            QMessageBox.Yes | QMessageBox.No
        )
        if res != QMessageBox.Yes:
            return

        from main import get_config_dir
        cfg_dir = get_config_dir()
        rclone_path = Path(self.engine.config.get("rclone_path", ""))

        def _force_remove_readonly(func, path, _):
            try:
                os.chmod(path, stat.S_IWRITE)
                func(path)
            except Exception:
                pass

        self.engine.stop()
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/IM", "rclone.exe"], capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
            time.sleep(0.4)
        else:
            subprocess.run(["pkill", "-9", "-f", "rclone"], capture_output=True)
            time.sleep(0.2)

        if sys.platform == "win32":
            startup_lnk = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs/Startup/SaveSync.lnk"
            startup_lnk.unlink(missing_ok=True)
        else:
            svc = Path.home() / ".config/systemd/user/savesync-daemon.service"
            if svc.exists():
                subprocess.run(["systemctl", "--user", "disable", "--now", "savesync-daemon.service"], check=False)
                svc.unlink(missing_ok=True)
                subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
            desktop_lnk = Path.home() / "Desktop/SaveSync.desktop"
            desktop_lnk.unlink(missing_ok=True)

        if rclone_path.exists() and rclone_path.is_file():
            safe_parents = [cfg_dir.resolve(), (Path.home() / ".local/bin").resolve()]
            if any(sp in rclone_path.resolve().parents for sp in safe_parents):
                try:
                    os.chmod(rclone_path, stat.S_IWRITE)
                    rclone_path.unlink(missing_ok=True)
                except Exception:
                    pass

        if cfg_dir.exists():
            shutil.rmtree(cfg_dir, onerror=_force_remove_readonly)

        if self.chk_del_tokens.isChecked():
            rc_dirs = (
                [Path(os.environ.get("APPDATA", Path.home())) / "rclone", Path(os.environ.get("LOCALAPPDATA", Path.home())) / "rclone"]
                if sys.platform == "win32"
                else [Path.home() / ".config/rclone", Path.home() / ".cache/rclone"]
            )
            for d in rc_dirs:
                shutil.rmtree(d, onerror=_force_remove_readonly)

        QMessageBox.information(
            self, "Очистка завершена",
            "Все служебные файлы, rclone и записи автозагрузки удалены.\n"
            "Теперь вы можете просто удалить исполняемый файл SaveSync."
        )
        os._exit(0)

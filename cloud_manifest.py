import os
import sys
import json
import socket
import tempfile
import subprocess
from pathlib import Path
from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QTableWidget, QTableWidgetItem, QHeaderView, QCheckBox,
    QLineEdit, QFileDialog, QMessageBox, QComboBox, QWidget
)

from game_scanner import find_local_game_match

def normalize_default_path(path_str: str) -> str:
    p = str(Path(path_str))
    home = str(Path.home())
    if sys.platform == "win32":
        userprofile = os.environ.get("USERPROFILE", home)
        if p.lower().startswith(userprofile.lower()):
            return "%USERPROFILE%" + p[len(userprofile):]
    else:
        if p.startswith(home):
            return "~" + p[len(home):]
    return p

def expand_default_path(template_str: str) -> str:
    if not template_str:
        return ""
    return os.path.expanduser(os.path.expandvars(template_str))

def _get_local_latest_info(folder_str: str) -> tuple[float, int]:
    """Возвращает (timestamp самого нового файла, количество файлов) в локальной папке."""
    p = Path(folder_str)
    if not p.exists() or not p.is_dir():
        return 0.0, 0
    latest_ts = 0.0
    count = 0
    try:
        for f in p.rglob("*"):
            if f.is_file():
                count += 1
                mt = f.stat().st_mtime
                if mt > latest_ts:
                    latest_ts = mt
    except Exception:
        pass
    return latest_ts, count

class CloudManifestManager:
    def __init__(self, engine):
        self.engine = engine

    def _base_root(self) -> str:
        return self.engine.config.get("cloud_base_root", "yandex:SaveSync").rstrip("/")

    def active_collection_path(self) -> str:
        col = self.engine.config.get("active_collection", "my_games").strip("/")
        return f"{self._base_root()}/{col}"

    def _manifest_remote_path(self, collection_path: str | None = None) -> str:
        target = (collection_path or self.active_collection_path()).rstrip("/")
        return f"{target}/manifest.json"

    def get_remote_latest_info(self, cloud_dir: str) -> tuple[float, int]:
        """Возвращает (timestamp самого нового файла, количество файлов) в облачной папке."""
        rclone_bin = self.engine.config.get("rclone_path", "rclone")
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        latest_ts = 0.0
        count = 0
        try:
            res = subprocess.run(
                [rclone_bin, "lsl", cloud_dir],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                creationflags=creationflags, timeout=25
            )
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    parts = line.strip().split(maxsplit=3)
                    if len(parts) >= 3:
                        count += 1
                        dt_str = f"{parts[1]} {parts[2].split('.')[0]}"
                        try:
                            ts = datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S").timestamp()
                            if ts > latest_ts:
                                latest_ts = ts
                        except Exception:
                            pass
        except Exception:
            pass
        return latest_ts, count
    def scan_remote_collections(self, remote_name: str) -> list[dict]:
        rclone_bin = self.engine.config.get("rclone_path", "rclone")
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        found = []
        try:
            res = subprocess.run(
                [rclone_bin, "lsf", "-R", "--include", "manifest.json", "--max-depth", "3", f"{remote_name}:"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                creationflags=creationflags, timeout=30
            )
            if res.returncode != 0:
                return []
            for rel in res.stdout.splitlines():
                rel = rel.strip().strip("/")
                if not rel.endswith("manifest.json"):
                    continue
                folder_rel = rel[:-len("manifest.json")].strip("/")
                full_col_path = f"{remote_name}:{folder_rel}" if folder_rel else f"{remote_name}:"
                manifest = self.fetch_manifest(full_col_path)
                games_names = [g.get("label") or g.get("name", k) for k, g in manifest.get("games", {}).items()]
                parts = folder_rel.split("/")
                col_name = parts[-1] if parts and parts[-1] else "SaveSync"
                base_root = f"{remote_name}:{'/'.join(parts[:-1])}" if len(parts) > 1 else f"{remote_name}:SaveSync"
                found.append({
                    "base_root": base_root,
                    "collection_name": col_name,
                    "full_path": full_col_path,
                    "games_count": len(games_names),
                    "games_preview": ", ".join(games_names[:5]) or "пусто"
                })
        except Exception:
            pass
        return found

    def list_collections_in_base(self) -> list[str]:
        rclone_bin = self.engine.config.get("rclone_path", "rclone")
        base = self._base_root()
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        cols = []
        try:
            res = subprocess.run(
                [rclone_bin, "lsd", base],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                creationflags=creationflags, timeout=20
            )
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    parts = line.split()
                    if parts and not parts[-1].strip("/").startswith("_"):
                        cols.append(parts[-1].strip("/"))
        except Exception:
            pass
        cur = self.engine.config.get("active_collection", "my_games")
        if cur and cur not in cols:
            cols.insert(0, cur)
        return sorted(set(cols))

    def create_collection(self, collection_name: str) -> tuple[bool, str]:
        clean = "_".join(filter(None, "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in collection_name.strip()).split("_")))
        if not clean:
            return False, "Некорректное имя коллекции."
        col_path = f"{self._base_root()}/{clean}"
        if self._save_manifest_to_cloud(self.fetch_manifest(col_path), col_path):
            return True, clean
        return False, "Не удалось создать коллекцию в облаке."

    def fetch_manifest(self, collection_path: str | None = None) -> dict:
        rclone_bin = self.engine.config.get("rclone_path", "rclone")
        remote_file = self._manifest_remote_path(collection_path)
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            res = subprocess.run(
                [rclone_bin, "cat", remote_file],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                creationflags=creationflags, timeout=30
            )
            if res.returncode == 0 and res.stdout.strip():
                data = json.loads(res.stdout)
                if isinstance(data, dict) and isinstance(data.get("games"), dict):
                    return data
        except Exception:
            pass
        return {"version": 4, "updated_at": "", "games": {}}

    def _save_manifest_to_cloud(self, manifest: dict, collection_path: str | None = None) -> bool:
        rclone_bin = self.engine.config.get("rclone_path", "rclone")
        remote_file = self._manifest_remote_path(collection_path)
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        manifest["updated_at"] = datetime.now().isoformat(timespec="seconds")
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".json", delete=False) as tf:
                json.dump(manifest, tf, ensure_ascii=False, indent=2)
                tmp_path = tf.name
            res = subprocess.run([rclone_bin, "copyto", tmp_path, remote_file], capture_output=True, creationflags=creationflags, timeout=30)
            Path(tmp_path).unlink(missing_ok=True)
            return res.returncode == 0
        except Exception as e:
            self.engine.log(f"[Манифест] Ошибка сохранения: {e}")
            return False
    def create_cloud_profile(
        self,
        label: str,
        folder_name: str,
        canonical_name: str = "",
        steam_appid: str = ""
    ) -> tuple[bool, str]:
        rclone_bin = self.engine.config.get("rclone_path", "rclone")
        col_path = self.active_collection_path()
        clean_folder = "_".join(filter(None, "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in folder_name.strip()).split("_")))
        if not clean_folder:
            return False, "Некорректное имя папки в облаке."
        cloud_path = f"{col_path}/{clean_folder}"
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            res = subprocess.run([rclone_bin, "mkdir", cloud_path], capture_output=True, text=True, creationflags=creationflags, timeout=30)
            if res.returncode != 0:
                return False, res.stderr.strip() or "Не удалось создать папку в облаке."
        except Exception as e:
            return False, str(e)

        manifest = self.fetch_manifest(col_path)
        entry = manifest.setdefault("games", {}).get(clean_folder, {"default_paths": {}, "device_paths": {}, "aliases": []})
        disp = label.strip() or clean_folder
        canon = canonical_name.strip() or disp
        entry["label"] = disp
        entry["name"] = disp
        entry["canonical_name"] = canon
        if steam_appid:
            entry["steam_appid"] = str(steam_appid)
        aliases = set(entry.get("aliases", []))
        aliases.update({disp.lower(), canon.lower(), clean_folder.lower()})
        entry["aliases"] = sorted(a for a in aliases if a)
        entry["folder_name"] = clean_folder
        entry["cloud_path"] = cloud_path
        entry["created_by"] = socket.gethostname()
        manifest["games"][clean_folder] = entry

        if self._save_manifest_to_cloud(manifest, col_path):
            return True, cloud_path
        return False, "Папка создана, но не удалось обновить manifest.json."

    def delete_cloud_profile(self, folder_key: str, purge_files: bool = False) -> tuple[bool, str]:
        col_path = self.active_collection_path()
        manifest = self.fetch_manifest(col_path)
        entry = manifest.get("games", {}).pop(folder_key, None)
        if not entry:
            return False, "Профиль не найден в манифесте."
        if not self._save_manifest_to_cloud(manifest, col_path):
            return False, "Не удалось обновить manifest.json в облаке."
        if purge_files and entry.get("cloud_path"):
            self.engine.purge_cloud_folder(entry["cloud_path"])
        return True, "Облачный профиль удалён."

    def push_manifest_update(self, games_list: list[dict]):
        hostname = socket.gethostname()
        platform_key = "win32" if sys.platform == "win32" else "linux"
        by_col = {}
        for g in games_list:
            c_path = g["cloud_path"].rstrip("/")
            col_path = "/".join(c_path.split("/")[:-1]) if "/" in c_path else self.active_collection_path()
            by_col.setdefault(col_path, []).append(g)

        for col_path, col_games in by_col.items():
            manifest = self.fetch_manifest(col_path)
            games_map = manifest.setdefault("games", {})
            for g in col_games:
                c_path = g["cloud_path"].rstrip("/")
                key = c_path.split("/")[-1]
                tpl = normalize_default_path(g["local_path"])
                entry = games_map.get(key, {"default_paths": {}, "device_paths": {}, "aliases": []})
                disp = g["name"]
                canon = g.get("canonical_name") or entry.get("canonical_name") or disp
                appid = g.get("steam_appid") or entry.get("steam_appid") or ""
                entry["label"] = disp
                entry["name"] = disp
                entry["canonical_name"] = canon
                if appid:
                    entry["steam_appid"] = str(appid)
                aliases = set(entry.get("aliases", []))
                aliases.update({disp.lower(), canon.lower(), key.lower()})
                entry["aliases"] = sorted(a for a in aliases if a)
                entry["folder_name"] = key
                entry["cloud_path"] = c_path
                entry.setdefault("default_paths", {})[platform_key] = tpl
                entry.setdefault("device_paths", {})[hostname] = tpl
                entry["last_device"] = hostname
                games_map[key] = entry
            self._save_manifest_to_cloud(manifest, col_path)
    def get_all_profiles(self, collection_path: str | None = None) -> list[dict]:
        manifest = self.fetch_manifest(collection_path)
        platform_key = "win32" if sys.platform == "win32" else "linux"
        hostname = socket.gethostname()
        profiles = []
        for key, info in manifest.get("games", {}).items():
            c_path = info.get("cloud_path", "").rstrip("/")
            if not c_path:
                continue
            label = info.get("label") or info.get("name") or key
            canon = info.get("canonical_name") or label
            appid = info.get("steam_appid", "")
            aliases = info.get("aliases", [])

            dev_tpl = info.get("device_paths", {}).get(hostname, "")
            os_tpl = info.get("default_paths", {}).get(platform_key, "")
            suggested = expand_default_path(dev_tpl or os_tpl)

            if not suggested or not Path(suggested).exists():
                detected = find_local_game_match(self.engine.ludusavi_mgr, canon, appid, aliases)
                if detected:
                    suggested = detected

            profiles.append({
                "key": key,
                "name": label,
                "canonical_name": canon,
                "steam_appid": appid,
                "folder_name": info.get("folder_name", key),
                "cloud_path": c_path,
                "suggested_local": suggested,
                "last_device": info.get("last_device") or info.get("created_by", "—")
            })
        profiles.sort(key=lambda x: x["name"].lower())
        return profiles

    def find_unconfigured_games(self, collection_path: str | None = None) -> list[dict]:
        all_profiles = self.get_all_profiles(collection_path)
        existing_clouds = {g["cloud_path"].rstrip("/").lower() for g in self.engine.config.get("games", [])}
        missing = []
        for p in all_profiles:
            if p["cloud_path"].lower() in existing_clouds:
                continue
            rem_ts, rem_cnt = self.get_remote_latest_info(p["cloud_path"])
            loc_ts, loc_cnt = _get_local_latest_info(p["suggested_local"]) if p["suggested_local"] else (0.0, 0)
            p["remote_ts"], p["remote_count"] = rem_ts, rem_cnt
            p["local_ts"], p["local_count"] = loc_ts, loc_cnt
            missing.append(p)
        return missing

def _fmt_ts(ts: float, cnt: int) -> str:
    if ts <= 0 or cnt == 0:
        return "пусто"
    return f"{datetime.fromtimestamp(ts).strftime('%d.%m.%Y %H:%M')} ({cnt} ф.)"

class CloudDiscoveryDialog(QDialog):
    def __init__(self, engine, discovered_games: list[dict], parent=None):
        super().__init__(parent)
        self.engine = engine
        self.setWindowTitle("Найдены сохранения игр в облаке")
        self.resize(960, 460)
        self.setModal(True)

        layout = QVBoxLayout(self)
        info_lbl = QLabel(
            "В облачной коллекции обнаружены игры. Программа проверила их наличие на этом устройстве и сравнила даты файлов.\n"
            "Отметьте игры для подключения и выберите, какую версию сохранений использовать при первой синхронизации:"
        )
        info_lbl.setWordWrap(True)
        layout.addWidget(info_lbl)

        self.table = QTableWidget(len(discovered_games), 6)
        self.table.setHorizontalHeaderLabels([
            "Вкл", "Игра (ярлык и база)", "Локальная папка", "", "Даты (Лок. vs Обл.)", "Выбор версии"
        ])
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeToContents)

        self.row_widgets = []
        for row, item in enumerate(discovered_games):
            loc_exists = bool(item["suggested_local"] and Path(item["suggested_local"]).exists())
            chk_wrap = QWidget()
            chk_lay = QHBoxLayout(chk_wrap)
            chk_lay.setContentsMargins(0, 0, 0, 0)
            chk_lay.setAlignment(Qt.AlignCenter)
            chk = QCheckBox()
            chk.setChecked(loc_exists)
            chk_lay.addWidget(chk)
            self.table.setCellWidget(row, 0, chk_wrap)

            title_text = item["name"]
            if item["canonical_name"] and item["canonical_name"] != item["name"]:
                title_text += f"\n({item['canonical_name']})"
            self.table.setItem(row, 1, QTableWidgetItem(title_text))

            path_edit = QLineEdit(item["suggested_local"])
            path_edit.setPlaceholderText("Не найдена на ПК — выберите вручную...")
            self.table.setCellWidget(row, 2, path_edit)

            btn_browse = QPushButton("Обзор...")
            btn_browse.clicked.connect(lambda _, ed=path_edit: self._browse_for_edit(ed))
            self.table.setCellWidget(row, 3, btn_browse)

            loc_str = _fmt_ts(item.get("local_ts", 0), item.get("local_count", 0))
            rem_str = _fmt_ts(item.get("remote_ts", 0), item.get("remote_count", 0))
            self.table.setItem(row, 4, QTableWidgetItem(f"Лок: {loc_str}\nОбл: {rem_str}"))

            combo_ver = QComboBox()
            combo_ver.addItem("☁ Облачные (Remote)", "download")
            combo_ver.addItem("💻 Локальные (Local)", "upload")
            combo_ver.addItem("🔄 Новейшие (Обе)", "both")
            if item.get("local_ts", 0) > item.get("remote_ts", 0) and item.get("remote_ts", 0) > 0:
                combo_ver.setCurrentIndex(1)
            self.table.setCellWidget(row, 5, combo_ver)

            self.row_widgets.append((chk, item, path_edit, combo_ver))

        layout.addWidget(self.table)
        btn_row = QHBoxLayout()
        btn_apply = QPushButton("Применить для выбранных")
        btn_apply.setObjectName("PrimaryBtn")
        btn_apply.clicked.connect(self._on_apply)
        btn_skip = QPushButton("Пропустить")
        btn_skip.clicked.connect(self.reject)
        btn_row.addStretch()
        btn_row.addWidget(btn_skip)
        btn_row.addWidget(btn_apply)
        layout.addLayout(btn_row)

    def _browse_for_edit(self, line_edit: QLineEdit):
        options = QFileDialog.Options()
        if sys.platform != "win32":
            options |= QFileDialog.DontUseNativeDialog
        start_dir = line_edit.text() if Path(line_edit.text()).exists() else str(Path.home())
        folder = QFileDialog.getExistingDirectory(self, "Выберите папку сохранений", start_dir, options)
        if folder:
            line_edit.setText(folder)

    def _on_apply(self):
        to_add = []
        for chk, item, path_edit, combo_ver in self.row_widgets:
            if not chk.isChecked():
                continue
            local_p = path_edit.text().strip()
            if not local_p:
                QMessageBox.warning(self, "Не указан путь", f"Укажите локальную папку для «{item['name']}».")
                return
            p_obj = Path(local_p)
            if not p_obj.exists():
                p_obj.mkdir(parents=True, exist_ok=True)
            to_add.append((item, local_p, combo_ver.currentData()))

        for item, local_p, initial_mode in to_add:
            self.engine.add_game(
                item["name"], local_p, item["cloud_path"],
                canonical_name=item.get("canonical_name", ""),
                steam_appid=item.get("steam_appid", ""),
                update_manifest=False,
                initial_sync_mode=initial_mode
            )
        if to_add:
            self.engine.sync_manifest_async()
        self.accept()

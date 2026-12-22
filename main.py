import sys
import os
import json
import time
import uuid
import shutil
import threading
import subprocess
from pathlib import Path
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

from PySide6.QtCore import Qt, QObject, Signal, QUrl, QSize
from PySide6.QtGui import QAction, QDesktopServices
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QLabel, QLineEdit, QPushButton, QTableWidget, QStyle,
    QHeaderView, QTextEdit, QSystemTrayIcon, QTabWidget, QComboBox,
    QMenu, QMessageBox, QFrame, QCheckBox, QSpinBox, QAbstractItemView, QInputDialog
)

from setup_wizard import SetupWizardDialog
from cloud_manifest import CloudManifestManager, CloudDiscoveryDialog
from system_tools import AutostartManager
from ludusavi_db import LudusaviManager
from game_scanner import InstalledGamesDialog
from theme import APP_STYLESHEET, create_tray_icon, create_status_pill, create_two_line_cell

GENERIC_DIR_NAMES = {
    "saves", "save", "saved", "savedata", "savegames", "gamesaves", "save_games",
    "profiles", "profile", "slots", "slot1", "slot0", "user", "users", "steamuser",
    "data", "files", "config", "configs", "settings", "backup", "backups",
    "documents", "my games", "saved games", "appdata", "local", "locallow",
    "roaming", "drive_c", "pfx", "common", "steamapps", "steam", "home", "deck"
}

def guess_game_name_from_path(path_str: str) -> str:
    p = Path(path_str)
    for part in reversed(p.parts):
        clean = part.strip("\\/:")
        if not clean or clean.isdigit():
            continue
        if clean.lower() not in GENERIC_DIR_NAMES:
            return clean
    return p.name or "Game"

def get_config_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home()))
    else:
        base = Path.home() / ".config"
    cfg_dir = base / "SaveSyncManager"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    return cfg_dir

CONFIG_FILE = get_config_dir() / "config.json"
API_PORT = 8765

def find_rclone() -> str:
    exe = "rclone.exe" if sys.platform == "win32" else "rclone"
    local_bin = get_config_dir() / "bin" / exe
    if local_bin.exists():
        return str(local_bin)
    deck_bin = Path.home() / ".local" / "bin" / exe
    if deck_bin.exists():
        return str(deck_bin)
    found = shutil.which("rclone")
    return found if found else exe

DEFAULT_CONFIG = {
    "rclone_path": find_rclone(),
    "poll_interval_sec": 180,
    "backup_retention_days": 14,
    "notifications_enabled": True,
    "ludusavi_auto_update": True,
    "ai_search_enabled": True,
    "gemini_api_key": "",
    "cloud_base_root": "yandex:SaveSync",
    "active_collection": "my_games",
    "games": []
}

class SyncSignals(QObject):
    log_message = Signal(str)
    status_updated = Signal(str, str, str)
    tray_state = Signal(str)
    notify = Signal(str, str, bool)
    games_reloaded = Signal()
    cloud_games_found = Signal(list)
    profiles_loaded = Signal(list)
    collections_loaded = Signal(list)
class GameFolderHandler(FileSystemEventHandler):
    def __init__(self, game_id: str, trigger_upload_cb):
        super().__init__()
        self.game_id = game_id
        self.trigger_upload_cb = trigger_upload_cb
        self._timer = None
        self._lock = threading.Lock()

    def _schedule(self):
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(3.0, self.trigger_upload_cb, args=(self.game_id,))
            self._timer.daemon = True
            self._timer.start()

    def on_modified(self, event):
        if not event.is_directory:
            self._schedule()

    def on_created(self, event):
        if not event.is_directory:
            self._schedule()

    def on_moved(self, event):
        if not event.is_directory:
            self._schedule()

class SyncEngine:
    def __init__(self, signals: SyncSignals):
        self.signals = signals
        self.config = self.load_config()
        self.manifest_mgr = CloudManifestManager(self)
        self.ludusavi_mgr = LudusaviManager(get_config_dir(), self.config)
        self.observer = Observer()
        self.watches = {}
        self.sync_locks = {}
        self.statuses = {}
        self._stop_event = threading.Event()
        self._last_cleanup_ts = 0.0

    def load_config(self) -> dict:
        if CONFIG_FILE.exists():
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    for k, v in DEFAULT_CONFIG.items():
                        data.setdefault(k, v)
                    if not Path(data["rclone_path"]).exists() and not shutil.which(data["rclone_path"]):
                        data["rclone_path"] = find_rclone()
                    return data
            except Exception as e:
                self.signals.log_message.emit(f"[Ошибка конфига] {e}")
        self.save_config(DEFAULT_CONFIG)
        return json.loads(json.dumps(DEFAULT_CONFIG))

    def save_config(self, cfg: dict | None = None):
        if cfg is not None:
            self.config = cfg
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(self.config, f, ensure_ascii=False, indent=2)

    def log(self, text: str):
        ts = datetime.now().strftime("%H:%M:%S")
        msg = f"[{ts}] {text}"
        print(msg, flush=True)
        self.signals.log_message.emit(msg)

    def send_notification(self, title: str, message: str, is_error: bool = False):
        if self.config.get("notifications_enabled", True):
            self.signals.notify.emit(title, message, is_error)

    def start(self, check_cloud_manifest: bool = True):
        self.observer.start()
        self.reload_watchers()
        threading.Thread(target=self._poll_loop, daemon=True).start()
        threading.Timer(2.0, self.sync_all, args=("both",)).start()
        if self.config["games"]:
            self.sync_manifest_async()
        self.refresh_collections_and_profiles_async(open_discovery=check_cloud_manifest)
        if not self.ludusavi_mgr.is_ready() or self.config.get("ludusavi_auto_update", True):
            threading.Timer(1.5, self._update_ludusavi_bg).start()

    def _update_ludusavi_bg(self):
        if not self.ludusavi_mgr.is_ready():
            self.log("Загрузка базы игр Ludusavi в фоновом режиме...")
        ok, msg = self.ludusavi_mgr.update_database(force=not self.ludusavi_mgr.is_ready())
        if ok and ("обновлена" in msg or not self.ludusavi_mgr.is_ready()):
            self.log(msg)


    def stop(self):
        self._stop_event.set()
        self.observer.stop()
        self.observer.join(timeout=2)
    def sync_manifest_async(self):
        games_copy = json.loads(json.dumps(self.config["games"]))
        threading.Thread(target=self.manifest_mgr.push_manifest_update, args=(games_copy,), daemon=True).start()

    def refresh_collections_and_profiles_async(self, open_discovery: bool = False):
        def _worker():
            cols = self.manifest_mgr.list_collections_in_base()
            self.signals.collections_loaded.emit(cols)
            profiles = self.manifest_mgr.get_all_profiles()
            self.signals.profiles_loaded.emit(profiles)
            if open_discovery:
                missing = self.manifest_mgr.find_unconfigured_games()
                if missing:
                    self.signals.cloud_games_found.emit(missing)
        threading.Thread(target=_worker, daemon=True).start()


    def reload_watchers(self):
        self.observer.unschedule_all()
        self.watches.clear()

        for game in self.config["games"]:
            gid = game["id"]
            self.sync_locks.setdefault(gid, threading.Lock())
            self.statuses.setdefault(gid, {"status": "Ожидание", "last_sync": "—"})

            if not game.get("enabled", True):
                self._update_status(gid, "Отключено")
                continue

            local_path = Path(game["local_path"])
            if not local_path.exists():
                self._update_status(gid, "Папка не найдена")
                self.log(f"[{game['name']}] Локальная папка не найдена: {local_path}")
                continue

            handler = GameFolderHandler(gid, self.upload_game)
            watch = self.observer.schedule(handler, str(local_path), recursive=True)
            self.watches[gid] = watch
            self._update_status(gid, "Отслеживается")

    def _update_status(self, game_id: str, status: str, update_time: bool = False):
        now_str = (
            datetime.now().strftime("%d.%m %H:%M")
            if update_time
            else self.statuses.get(game_id, {}).get("last_sync", "—")
        )
        self.statuses[game_id] = {"status": status, "last_sync": now_str}
        self.signals.status_updated.emit(game_id, status, now_str)

    def _wait_until_files_unlocked(self, folder: Path, max_wait_sec: float = 10.0) -> bool:
        """Ждёт завершения записи файлов игрой (проверка блокировки и стабильности размера)."""
        deadline = time.time() + max_wait_sec
        while time.time() < deadline:
            locked = False
            try:
                for p in folder.rglob("*"):
                    if not p.is_file():
                        continue
                    try:
                        if sys.platform == "win32":
                            with open(p, "r+b"):
                                pass
                        else:
                            s1 = p.stat().st_size
                            time.sleep(0.15)
                            if p.exists() and p.stat().st_size != s1:
                                locked = True
                                break
                    except (OSError, PermissionError):
                        locked = True
                        break
            except Exception:
                locked = True

            if not locked:
                return True
            time.sleep(0.5)
        return False
    def _run_rclone(
        self,
        src: str,
        dst: str,
        backup_dir: str | None = None,
        excludes: list[str] | None = None
    ) -> tuple[bool, str]:
        rclone_bin = self.config.get("rclone_path", "rclone")
        cmd = [rclone_bin, "copy", src, dst, "--update", "--stats-one-line", "-v"]
        if backup_dir:
            cmd.extend(["--backup-dir", backup_dir])
        if excludes:
            for pattern in excludes:
                clean_pat = pattern.strip()
                if clean_pat:
                    cmd.extend(["--exclude", clean_pat])

        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            res = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8",
                errors="replace", creationflags=creationflags, timeout=120
            )
            output = (res.stdout + "\n" + res.stderr).strip()
            return res.returncode == 0, output
        except FileNotFoundError:
            return False, f"Не найден исполняемый файл rclone: {rclone_bin}"
        except Exception as e:
            return False, str(e)

    def _cleanup_old_backups_if_needed(self):
        days = int(self.config.get("backup_retention_days", 14))
        if days <= 0 or (time.time() - self._last_cleanup_ts < 86400):
            return
        self._last_cleanup_ts = time.time()

        rclone_bin = self.config.get("rclone_path", "rclone")
        backups_root = f"{self.manifest_mgr._base_root()}/_backups"
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

        def _clean():
            try:
                subprocess.run([rclone_bin, "delete", backups_root, "--min-age", f"{days}d"], capture_output=True, creationflags=creationflags, timeout=120)
                subprocess.run([rclone_bin, "rmdirs", backups_root, "--leave-root"], capture_output=True, creationflags=creationflags, timeout=60)
            except Exception:
                pass
        threading.Thread(target=_clean, daemon=True).start()

    def purge_cloud_folder(self, cloud_dir: str):
        rclone_bin = self.config.get("rclone_path", "rclone")
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            res = subprocess.run([rclone_bin, "purge", cloud_dir], capture_output=True, text=True, creationflags=creationflags, timeout=60)
            if res.returncode == 0:
                self.log(f"Папка в облаке удалена: {cloud_dir}")
        except Exception as e:
            self.log(f"Ошибка при очистке облака: {e}")

    def sync_game(self, game_id: str, mode: str = "both"):
        game = next((g for g in self.config["games"] if g["id"] == game_id), None)
        if not game or not game.get("enabled", True):
            return
        lock = self.sync_locks.setdefault(game_id, threading.Lock())
        if not lock.acquire(blocking=False):
            return
        try:
            local_dir, cloud_dir, name = game["local_path"], game["cloud_path"].rstrip("/"), game["name"]
            excludes = game.get("excludes", [])
            local_p = Path(local_dir)
            if not local_p.exists():
                self._update_status(game_id, "Папка не найдена")
                return

            self.signals.tray_state.emit("syncing")
            self._update_status(game_id, "Синхронизация...")
            ok_all, uploaded_files, downloaded_files = True, False, False

            if mode in ("upload", "both"):
                if not self._wait_until_files_unlocked(local_p):
                    self.log(f"[{name}] Файл сохранения занят игрой, выгрузка отложена.")
                    self._update_status(game_id, "Файл занят игрой")
                    self.signals.tray_state.emit("idle")
                    return
                base = self.manifest_mgr._base_root()
                backup_dir = f"{base}/_backups/{cloud_dir.split('/')[-1]}/{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}"
                ok, out = self._run_rclone(local_dir, cloud_dir, backup_dir=backup_dir, excludes=excludes)
                if not ok:
                    ok_all = False
                    self.log(f"[{name}] Ошибка выгрузки: {out}")
                    self.send_notification(f"{name}: ошибка выгрузки", "Не удалось отправить сохранения.", True)
                elif "Copied" in out:
                    uploaded_files = True
                    self.log(f"[{name}] Новые сохранения выгружены в облако.")
                    self._cleanup_old_backups_if_needed()

            if mode in ("download", "both") and ok_all:
                ok, out = self._run_rclone(cloud_dir, local_dir, backup_dir=None, excludes=excludes)
                if not ok:
                    ok_all = False
                    self.log(f"[{name}] Ошибка скачивания: {out}")
                    self.send_notification(f"{name}: ошибка скачивания", "Не удалось загрузить сохранения.", True)
                elif "Copied" in out:
                    downloaded_files = True
                    self.log(f"[{name}] Скачаны свежие сохранения из облака.")

            if ok_all:
                self._update_status(game_id, "Актуально", update_time=True)
                self.signals.tray_state.emit("idle")
                if uploaded_files and downloaded_files:
                    self.send_notification(f"{name}: синхронизировано", "Сохранения обновлены в обе стороны.", False)
                elif uploaded_files:
                    self.send_notification(f"{name}: выгружено в облако", "Новые сохранения отправлены.", False)
                elif downloaded_files:
                    self.send_notification(f"{name}: скачано из облака", "Локальные сохранения обновлены.", False)
            else:
                self._update_status(game_id, "Ошибка rclone")
                self.signals.tray_state.emit("error")
        finally:
            lock.release()
    def upload_game(self, game_id: str):
        threading.Thread(target=self.sync_game, args=(game_id, "upload"), daemon=True).start()

    def sync_all(self, mode: str = "both"):
        for game in self.config["games"]:
            if game.get("enabled", True):
                threading.Thread(target=self.sync_game, args=(game["id"], mode), daemon=True).start()

    def _poll_loop(self):
        while not self._stop_event.is_set():
            interval = max(30, int(self.config.get("poll_interval_sec", 180)))
            if self._stop_event.wait(interval):
                break
            self.sync_all("download")

    def add_game(
        self,
        name: str,
        local_path: str,
        cloud_path: str,
        excludes: list[str] | None = None,
        canonical_name: str = "",
        steam_appid: str = "",
        update_manifest: bool = True,
        initial_sync_mode: str = "both"
    ):
        new_game = {
            "id": str(uuid.uuid4())[:8],
            "name": name.strip(),
            "canonical_name": (canonical_name or name).strip(),
            "steam_appid": str(steam_appid or ""),
            "enabled": True,
            "local_path": local_path.strip(),
            "cloud_path": cloud_path.strip(),
            "excludes": excludes or []
        }
        self.config["games"].append(new_game)
        self.save_config()
        self.reload_watchers()
        self.signals.games_reloaded.emit()
        self.log(f"Добавлена игра: {new_game['name']} (режим: {initial_sync_mode})")
        if update_manifest:
            self.sync_manifest_async()
        threading.Thread(target=self.sync_game, args=(new_game["id"], initial_sync_mode), daemon=True).start()


    def remove_game(self, game_id: str, delete_cloud: bool = False):
        game = next((g for g in self.config["games"] if g["id"] == game_id), None)
        self.config["games"] = [g for g in self.config["games"] if g["id"] != game_id]
        self.save_config()
        self.reload_watchers()
        self.signals.games_reloaded.emit()
        if game:
            self.log(f"Игра убрана из локального списка: {game['name']}")
            if delete_cloud:
                threading.Thread(target=self.purge_cloud_folder, args=(game["cloud_path"],), daemon=True).start()

    def toggle_game(self, game_id: str, enabled: bool):
        for g in self.config["games"]:
            if g["id"] == game_id:
                g["enabled"] = enabled
                break
        self.save_config()
        self.reload_watchers()

        def _find_prefix_candidates(self, appid: str) -> list[str]:
        """Сканирует пользовательские папки внутри конкретного префикса Proton (compatdata/<appid>)."""
        if not appid or sys.platform == "win32":
            return []
        roots = [
            Path.home() / ".local/share/Steam/steamapps/compatdata" / appid / "pfx",
            Path.home() / ".steam/steam/steamapps/compatdata" / appid / "pfx",
        ]
        media_dir = Path("/run/media")
        if media_dir.exists():
            for m in media_dir.iterdir():
                if m.is_dir():
                    roots.append(m / "steamapps/compatdata" / appid / "pfx")
                    for sub in m.iterdir():
                        if sub.is_dir():
                            roots.append(sub / "steamapps/compatdata" / appid / "pfx")

        ignored = {"microsoft", "windows", "common files", "temp", "steam", "valve", "nvidia", "amd", "intel", "directx", "dotnet", "default", "public"}
        sub_locs = [
            Path("drive_c/users/steamuser/Documents/My Games"),
            Path("drive_c/users/steamuser/Documents"),
            Path("drive_c/users/steamuser/AppData/Local"),
            Path("drive_c/users/steamuser/AppData/Roaming"),
            Path("drive_c/users/steamuser/Saved Games"),
        ]
        found = []
        for pfx in roots:
            if not pfx.exists():
                continue
            for rel in sub_locs:
                base = pfx / rel
                if not base.exists():
                    continue
                for item in base.iterdir():
                    if item.is_dir() and item.name.lower() not in ignored and not item.name.startswith("."):
                        if item.name.lower() == "my games":
                            continue
                        p_str = str(item.resolve())
                        if p_str not in found:
                            found.append(p_str)
        return found

    def auto_add_from_decky(self, name: str, appid: str = "", collection: str = "", chosen_path: str = "") -> dict:
        """Автоматически находит сохранения игры в Gaming Mode и привязывает её к облаку."""
        clean_name = name.strip() or f"Game_{appid}"
        col = collection.strip() or self.config.get("active_collection", "my_games")

        # 1. Если путь уже выбран пользователем из предложенных кандидатов
        target_path = chosen_path.strip()

        # 2. Иначе ищем в базе Ludusavi (по AppID или названию) с подстановкой префикса Proton
        if not target_path:
            pfx_dir = ""
            if appid and sys.platform != "win32":
                cand_pfx = Path.home() / ".local/share/Steam/steamapps/compatdata" / str(appid) / "pfx"
                if cand_pfx.exists():
                    pfx_dir = str(cand_pfx)

            db_rec = self.ludusavi_mgr.lookup_game(clean_name, appid)
            if db_rec:
                resolved = self.ludusavi_mgr.resolve_templates(db_rec.get("paths", []), prefix_dir=pfx_dir)
                if resolved:
                    target_path = resolved[0]

        # 3. Проверяем OpenMW (если это Morrowind / OpenMW)
        if not target_path and any(w in clean_name.lower() for w in ("morrowind", "openmw")):
            for omw in (Path.home() / ".var/app/org.openmw.OpenMW/data/openmw/saves", Path.home() / ".local/share/openmw/saves"):
                if omw.exists():
                    target_path = str(omw.resolve())
                    break

        # 4. Сканируем папки внутри префикса Proton этой игры
        if not target_path and appid:
            candidates = self._find_prefix_candidates(str(appid))
            if len(candidates) == 1:
                target_path = candidates[0]
            elif len(candidates) > 1:
                return {"ok": False, "need_choice": True, "candidates": candidates}

        if not target_path or not Path(target_path).exists():
            return {"ok": False, "error": "Папка сохранений не найдена автоматически. Добавьте игру в Desktop Mode."}

        # Проверяем, не добавлена ли уже эта папка
        if any(Path(g["local_path"]).resolve() == Path(target_path).resolve() for g in self.config["games"] if Path(g["local_path"]).exists()):
            return {"ok": False, "error": "Эта игра уже добавлена в SaveSync."}

        clean_folder = "_".join(filter(None, "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in clean_name).split("_"))) or "Game_Saves"
        cloud_path = f"{self.manifest_mgr._base_root()}/{col}/{clean_folder}"
        self.add_game(clean_name, target_path, cloud_path, steam_appid=str(appid or ""))
        return {"ok": True, "local_path": target_path, "cloud_path": cloud_path}

def start_local_api(engine: SyncEngine):
    class ApiHandler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, payload: dict):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", 0))
            if length <= 0:
                return {}
            try:
                return json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception:
                return {}

        def do_GET(self):
            if self.path == "/status":
                games_info = []
                for g in engine.config["games"]:
                    st = engine.statuses.get(g["id"], {"status": "—", "last_sync": "—"})
                    games_info.append({**g, **st})
                self._send_json(200, {
                    "ok": True,
                    "active_collection": engine.config.get("active_collection", "my_games"),
                    "games": games_info
                })
            elif self.path == "/collections":
                cols = engine.manifest_mgr.list_collections_in_base()
                self._send_json(200, {
                    "ok": True,
                    "active": engine.config.get("active_collection", "my_games"),
                    "collections": cols
                })
            else:
                self._send_json(404, {"ok": False, "error": "Not found"})

        def do_POST(self):
            if self.path == "/sync-all":
                engine.sync_all("both")
                self._send_json(200, {"ok": True})
            elif self.path == "/auto-add":
                data = self._read_json()
                res = engine.auto_add_from_decky(
                    name=data.get("name", ""),
                    appid=str(data.get("appid", "")),
                    collection=data.get("collection", ""),
                    chosen_path=data.get("chosen_path", "")
                )
                self._send_json(200, res)
            elif self.path.startswith("/sync/"):
                gid = self.path.split("/sync/", 1)[1]
                threading.Thread(target=engine.sync_game, args=(gid, "both"), daemon=True).start()
                self._send_json(200, {"ok": True})
            elif self.path.startswith("/toggle/"):
                gid = self.path.split("/toggle/", 1)[1]
                game = next((g for g in engine.config["games"] if g["id"] == gid), None)
                if game:
                    engine.toggle_game(gid, not game.get("enabled", True))
                    self._send_json(200, {"ok": True})
                else:
                    self._send_json(404, {"ok": False, "error": "Game not found"})
            else:
                self._send_json(404, {"ok": False, "error": "Not found"})

        def log_message(self, format, *args):
            pass

    try:
        server = ThreadingHTTPServer(("127.0.0.1", API_PORT), ApiHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        engine.log(f"Локальный API запущен на http://127.0.0.1:{API_PORT}")
    except Exception as e:
        engine.log(f"[Внимание] Не удалось запустить локальный API: {e}")


class MainWindow(QMainWindow):
    def __init__(self, engine: SyncEngine, signals: SyncSignals):
        super().__init__()
        self.engine = engine
        self.signals = signals
        self.setWindowTitle("SaveSync")
        self.resize(980, 680)

        self.icons = {
            "idle": create_tray_icon("idle"),
            "syncing": create_tray_icon("syncing"),
            "error": create_tray_icon("error")
        }
        self.setWindowIcon(self.icons["idle"])

        self._init_ui()
        self._init_tray()
        self._connect_signals()
        self.refresh_table()
        self._picked_canonical_name = ""
        self._picked_steam_appid = ""

    def _init_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(12)

        # 1. Верхняя шапка
        top_bar = QHBoxLayout()
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        lbl_title = QLabel("SaveSync")
        lbl_title.setObjectName("TitleLabel")
        self.lbl_subtitle = QLabel("Облачный буфер сохранений")
        self.lbl_subtitle.setObjectName("SubLabel")
        title_box.addWidget(lbl_title)
        title_box.addWidget(self.lbl_subtitle)

        btn_sync_all = QPushButton("Синхронизировать все")
        btn_sync_all.setObjectName("PrimaryBtn")
        btn_sync_all.clicked.connect(lambda: self.engine.sync_all("both"))

        btn_discover = QPushButton("Найти в облаке")
        btn_discover.clicked.connect(self._manual_discover_cloud)

        btn_cloud_setup = QPushButton("Настройки")
        btn_cloud_setup.clicked.connect(self._open_setup_wizard)

        top_bar.addLayout(title_box)
        top_bar.addStretch()
        top_bar.addWidget(btn_sync_all)
        top_bar.addWidget(btn_discover)
        top_bar.addWidget(btn_cloud_setup)
        layout.addLayout(top_bar)

        # 2. Карточка добавления игры (Папка -> Название -> Коллекция)
        add_card = QFrame()
        add_card.setObjectName("Card")
        grid = QGridLayout(add_card)
        grid.setContentsMargins(14, 12, 14, 12)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)

        self.input_local = QLineEdit()
        self.input_local.setPlaceholderText("Выберите игру из списка или укажите папку сохранений...")

        btn_pick_game = QPushButton("Выбрать игру / папку...")
        btn_pick_game.setObjectName("AccentOutlineBtn")
        btn_pick_game.clicked.connect(self._open_game_picker)

        local_row = QHBoxLayout()
        local_row.setContentsMargins(0, 0, 0, 0)
        local_row.setSpacing(6)
        local_row.addWidget(self.input_local, 1)
        local_row.addWidget(btn_pick_game)

        self.input_name = QLineEdit()
        self.input_name.setPlaceholderText("Название игры (имя папки в коллекции)")

        self.combo_collection = QComboBox()
        self.combo_collection.setMinimumWidth(160)
        self.combo_collection.addItem(self.engine.config.get("active_collection", "my_games"))
        self.combo_collection.currentTextChanged.connect(self._on_collection_changed)

        btn_new_col = QPushButton("+")
        btn_new_col.setToolTip("Создать новую коллекцию в облаке (например: old_games)")
        btn_new_col.setFixedSize(32, 32)
        btn_new_col.clicked.connect(self._on_create_collection_clicked)

        col_row = QHBoxLayout()
        col_row.setContentsMargins(0, 0, 0, 0)
        col_row.setSpacing(6)
        col_row.addWidget(self.combo_collection, 1)
        col_row.addWidget(btn_new_col)

        self.input_excludes = QLineEdit()
        self.input_excludes.setPlaceholderText("Исключения (необязательно): *.tmp, *.bak, cache/**")

        btn_add = QPushButton("Добавить игру")
        btn_add.setObjectName("PrimaryBtn")
        btn_add.clicked.connect(self._on_add_clicked)

        grid.addWidget(QLabel("Папка:"), 0, 0)
        grid.addLayout(local_row, 0, 1, 1, 3)
        grid.addWidget(QLabel("Игра:"), 1, 0)
        grid.addWidget(self.input_name, 1, 1)
        grid.addWidget(QLabel("Коллекция:"), 1, 2)
        grid.addLayout(col_row, 1, 3)
        grid.addWidget(QLabel("Фильтр:"), 2, 0)
        grid.addWidget(self.input_excludes, 2, 1, 1, 2)
        grid.addWidget(btn_add, 2, 3)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        layout.addWidget(add_card)

        # 3. Таблица привязанных игр
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Вкл", "Игра и фильтры", "Локальный путь и облако", "Статус", "Действия"])
        self.table.setSelectionMode(QAbstractItemView.NoSelection)
        self.table.setFocusPolicy(Qt.NoFocus)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        layout.addWidget(self.table, 2)

        # 4. Нижняя панель параметров и журнал
        ctrl_card = QFrame()
        ctrl_card.setObjectName("Card")
        ctrl_layout = QHBoxLayout(ctrl_card)
        ctrl_layout.setContentsMargins(12, 8, 12, 8)
        ctrl_layout.setSpacing(14)

        self.chk_autostart = QCheckBox("Автозапуск")
        self.chk_autostart.setChecked(AutostartManager.is_enabled())
        self.chk_autostart.stateChanged.connect(self._on_autostart_toggled)

        self.chk_notify = QCheckBox("Уведомления")
        self.chk_notify.setChecked(self.engine.config.get("notifications_enabled", True))
        self.chk_notify.stateChanged.connect(self._on_notify_toggled)

        self.spin_interval = QSpinBox()
        self.spin_interval.setRange(30, 3600)
        self.spin_interval.setValue(self.engine.config.get("poll_interval_sec", 180))
        self.spin_interval.setSuffix(" с")
        self.spin_interval.valueChanged.connect(self._on_interval_changed)

        self.spin_retention = QSpinBox()
        self.spin_retention.setRange(0, 365)
        self.spin_retention.setValue(self.engine.config.get("backup_retention_days", 14))
        self.spin_retention.setSuffix(" дн")
        self.spin_retention.valueChanged.connect(self._on_retention_changed)

        self.btn_toggle_log = QPushButton("Журнал ▲")
        self.btn_toggle_log.clicked.connect(self._toggle_log_visibility)

        ctrl_layout.addWidget(self.chk_autostart)
        ctrl_layout.addWidget(self.chk_notify)
        ctrl_layout.addWidget(QLabel("Опрос:"))
        ctrl_layout.addWidget(self.spin_interval)
        ctrl_layout.addWidget(QLabel("Бэкапы:"))
        ctrl_layout.addWidget(self.spin_retention)
        ctrl_layout.addStretch()
        ctrl_layout.addWidget(self.btn_toggle_log)
        layout.addWidget(ctrl_card)

        self.log_box = QTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setMaximumHeight(130)
        layout.addWidget(self.log_box)


    def _build_games_tab(self) -> QWidget:
        tab = QWidget()
        vlay = QVBoxLayout(tab)
        vlay.setContentsMargins(0, 8, 0, 0)
        vlay.setSpacing(10)

        card = QFrame()
        card.setObjectName("Card")
        grid = QGridLayout(card)
        grid.setContentsMargins(14, 12, 14, 12)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)

        self.input_local = QLineEdit()
        self.input_local.setPlaceholderText("Выберите игру из списка или укажите папку сохранений...")

        btn_pick_game = QPushButton("Выбрать игру / папку...")
        btn_pick_game.setObjectName("AccentOutlineBtn")
        btn_pick_game.clicked.connect(self._open_game_picker)

        local_row = QHBoxLayout()
        local_row.setContentsMargins(0, 0, 0, 0)
        local_row.setSpacing(6)
        local_row.addWidget(self.input_local, 1)
        local_row.addWidget(btn_pick_game)

        self.input_name = QLineEdit()
        self.input_name.setPlaceholderText("Название игры (подставится автоматически)")

        self.combo_cloud_profile = QComboBox()
        self.combo_cloud_profile.setMinimumWidth(220)

        btn_new_prof_shortcut = QPushButton("+ Папка")
        btn_new_prof_shortcut.setToolTip("Создать новую облачную папку в текущей коллекции")
        btn_new_prof_shortcut.clicked.connect(lambda: self.tabs.setCurrentIndex(1))

        cloud_row = QHBoxLayout()
        cloud_row.setContentsMargins(0, 0, 0, 0)
        cloud_row.setSpacing(6)
        cloud_row.addWidget(self.combo_cloud_profile, 1)
        cloud_row.addWidget(btn_new_prof_shortcut)

        self.input_excludes = QLineEdit()
        self.input_excludes.setPlaceholderText("Исключения (необязательно): *.tmp, *.bak, cache/**")

        btn_add = QPushButton("Привязать игру")
        btn_add.setObjectName("PrimaryBtn")
        btn_add.clicked.connect(self._on_add_clicked)

        grid.addWidget(QLabel("Папка:"), 0, 0)
        grid.addLayout(local_row, 0, 1, 1, 3)
        grid.addWidget(QLabel("Игра:"), 1, 0)
        grid.addWidget(self.input_name, 1, 1)
        grid.addWidget(QLabel("Облако:"), 1, 2)
        grid.addLayout(cloud_row, 1, 3)
        grid.addWidget(QLabel("Фильтр:"), 2, 0)
        grid.addWidget(self.input_excludes, 2, 1, 1, 2)
        grid.addWidget(btn_add, 2, 3)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        vlay.addWidget(card)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Вкл", "Игра и фильтры", "Локальный путь и облако", "Статус", "Действия"])
        self.table.setSelectionMode(QAbstractItemView.NoSelection)
        self.table.setFocusPolicy(Qt.NoFocus)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        vlay.addWidget(self.table, 1)
        return tab

    def _build_profiles_tab(self) -> QWidget:
        tab = QWidget()
        vlay = QVBoxLayout(tab)
        vlay.setContentsMargins(0, 8, 0, 0)
        vlay.setSpacing(10)

        card = QFrame()
        card.setObjectName("Card")
        grid = QGridLayout(card)
        grid.setContentsMargins(14, 12, 14, 12)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)

        self.prof_name_input = QLineEdit()
        self.prof_name_input.setPlaceholderText("Название игры (например: Morrowind MFR)")
        self.prof_name_input.textChanged.connect(self._auto_fill_profile_folder)

        self.prof_folder_input = QLineEdit()
        self.prof_folder_input.setPlaceholderText("Имя папки в облаке (например: Morrowind_Saves)")

        btn_create_prof = QPushButton("+ Создать папку в облаке")
        btn_create_prof.setObjectName("PrimaryBtn")
        btn_create_prof.clicked.connect(self._on_create_profile_clicked)

        btn_reload_prof = QPushButton("Обновить из облака")
        btn_reload_prof.clicked.connect(lambda: self.engine.refresh_collections_and_profiles_async(open_discovery=False))

        grid.addWidget(QLabel("Название игры:"), 0, 0)
        grid.addWidget(self.prof_name_input, 0, 1)
        grid.addWidget(QLabel("Папка в облаке:"), 0, 2)
        grid.addWidget(self.prof_folder_input, 0, 3)
        grid.addWidget(btn_reload_prof, 1, 2)
        grid.addWidget(btn_create_prof, 1, 3)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        vlay.addWidget(card)

        self.profiles_table = QTableWidget(0, 4)
        self.profiles_table.setHorizontalHeaderLabels(["Профиль игры", "Путь в облаке", "Устройство", "Действия"])
        self.profiles_table.setSelectionMode(QAbstractItemView.NoSelection)
        self.profiles_table.setFocusPolicy(Qt.NoFocus)
        self.profiles_table.verticalHeader().setVisible(False)
        self.profiles_table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        ph = self.profiles_table.horizontalHeader()
        ph.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        ph.setSectionResizeMode(1, QHeaderView.Stretch)
        ph.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        ph.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        vlay.addWidget(self.profiles_table, 1)
        return tab

    def _toggle_log_visibility(self):
        visible = not self.log_box.isVisible()
        self.log_box.setVisible(visible)
        self.btn_toggle_log.setText("Журнал ▲" if visible else "Журнал ▼")

    def _init_tray(self):
        self.tray = QSystemTrayIcon(self.icons["idle"], self)
        self.tray.setToolTip("SaveSync — Синхронизация сохранений")
        menu = QMenu()
        act_open = QAction("Открыть окно управления", self)
        act_open.triggered.connect(self.show_normal)
        act_sync = QAction("Синхронизировать все сейчас", self)
        act_sync.triggered.connect(lambda: self.engine.sync_all("both"))
        act_discover = QAction("Найти игры в облаке", self)
        act_discover.triggered.connect(self._manual_discover_cloud)
        act_setup = QAction("Настройки / Удаление", self)
        act_setup.triggered.connect(self._open_setup_wizard)
        act_quit = QAction("Выход", self)
        act_quit.triggered.connect(self._quit_app)
        menu.addAction(act_open)
        menu.addAction(act_sync)
        menu.addAction(act_discover)
        menu.addAction(act_setup)
        menu.addSeparator()
        menu.addAction(act_quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _connect_signals(self):
        self.signals.log_message.connect(self.log_box.append)
        self.signals.status_updated.connect(self._update_row_status)
        self.signals.tray_state.connect(self._update_tray_icon)
        self.signals.notify.connect(self._show_system_notification)
        self.signals.games_reloaded.connect(self.refresh_table)
        self.signals.cloud_games_found.connect(self._show_discovery_dialog)
        self.signals.collections_loaded.connect(self._on_collections_loaded)

    def _on_collections_loaded(self, cols: list):
        cur = self.engine.config.get("active_collection", "my_games")
        self.combo_collection.blockSignals(True)
        self.combo_collection.clear()
        for c in cols:
            self.combo_collection.addItem(c)
        idx = self.combo_collection.findText(cur)
        if idx >= 0:
            self.combo_collection.setCurrentIndex(idx)
        self.combo_collection.blockSignals(False)

    def _on_collection_changed(self, text: str):
        clean = text.strip()
        if not clean or clean == self.engine.config.get("active_collection"):
            return
        self.engine.config["active_collection"] = clean
        self.engine.save_config()
        self.engine.log(f"Переключена активная коллекция: {clean}")
        self.engine.refresh_collections_and_profiles_async(open_discovery=False)

    def _on_create_collection_clicked(self):
        name, ok = QInputDialog.getText(
            self, "Новая коллекция",
            "Введите имя новой коллекции в облаке (например: old_games):"
        )
        if not ok or not name.strip():
            return
        success, res = self.engine.manifest_mgr.create_collection(name.strip())
        if success:
            self.engine.config["active_collection"] = res
            self.engine.save_config()
            self.engine.log(f"Создана и выбрана коллекция: {res}")
            self.engine.refresh_collections_and_profiles_async(open_discovery=False)
        else:
            QMessageBox.critical(self, "Ошибка", res)

    def _show_system_notification(self, title: str, message: str, is_error: bool):
        icon_type = QSystemTrayIcon.Critical if is_error else QSystemTrayIcon.Information
        self.tray.showMessage(title, message, icon_type, 3500)

    def _on_autostart_toggled(self, state: int):
        enable = (state == Qt.Checked.value)
        ok, msg = AutostartManager.set_enabled(enable)
        self.engine.log(msg)
        if not ok:
            QMessageBox.warning(self, "Ошибка автозапуска", msg)
            self.chk_autostart.blockSignals(True)
            self.chk_autostart.setChecked(not enable)
            self.chk_autostart.blockSignals(False)

    def _open_game_picker(self):
        dlg = InstalledGamesDialog(self.engine.ludusavi_mgr, self)
        if dlg.exec() == InstalledGamesDialog.Accepted and dlg.selected_result:
            res = dlg.selected_result
            self.input_local.setText(res["local_path"])
            detected_name = res["name"].strip() or guess_game_name_from_path(res["local_path"])
            self.input_name.setText(detected_name)
            self._picked_canonical_name = res.get("canonical_name") or detected_name
            self._picked_steam_appid = res.get("appid", "")

    def _manual_discover_cloud(self):
        missing = self.engine.manifest_mgr.find_unconfigured_games()
        if not missing:
            QMessageBox.information(self, "Поиск в облаке", "Новых неподключённых профилей в текущей коллекции не найдено.")
        else:
            self._show_discovery_dialog(missing)

    def _show_discovery_dialog(self, missing_games: list):
        self.show_normal()
        CloudDiscoveryDialog(self.engine, missing_games, self).exec()

    def _on_notify_toggled(self, state: int):
        self.engine.config["notifications_enabled"] = (state == Qt.Checked.value)
        self.engine.save_config()

    def _open_setup_wizard(self):
        SetupWizardDialog(self.engine, self).exec()

    def _on_add_clicked(self):
        name = self.input_name.text().strip()
        local_path = self.input_local.text().strip()
        collection = self.combo_collection.currentText().strip() or "my_games"
        raw_ex = self.input_excludes.text().strip()
        excludes = [x.strip() for x in raw_ex.split(",") if x.strip()] if raw_ex else []

        if not name or not local_path:
            QMessageBox.warning(self, "Заполните поля", "Укажите название игры и локальную папку.")
            return
        if not Path(local_path).exists():
            QMessageBox.warning(self, "Папка не найдена", f"Локальная папка не существует:\n{local_path}")
            return

        # Превращаем название игры в безопасное имя папки внутри выбранной коллекции
        clean_folder = "_".join(
            filter(None, "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in name).split("_"))
        ) or "Game_Saves"
        base_root = self.engine.manifest_mgr._base_root()
        cloud_path = f"{base_root}/{collection}/{clean_folder}"

        canon = getattr(self, "_picked_canonical_name", "") or name
        appid = getattr(self, "_picked_steam_appid", "")
        self.engine.add_game(
            name, local_path, cloud_path,
            excludes=excludes,
            canonical_name=canon,
            steam_appid=appid
        )
        self.input_name.clear()
        self.input_local.clear()
        self.input_excludes.clear()
        self._picked_canonical_name = ""
        self._picked_steam_appid = ""

    def _on_interval_changed(self, val: int):
        self.engine.config["poll_interval_sec"] = val
        self.engine.save_config()

    def _on_retention_changed(self, val: int):
        self.engine.config["backup_retention_days"] = val
        self.engine.save_config()

    def _open_local_folder(self, path_str: str):
        p = Path(path_str)
        if p.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))
        else:
            QMessageBox.warning(self, "Папка не найдена", f"Директория не существует:\n{path_str}")

    def refresh_table(self):
        games = self.engine.config["games"]
        self.table.setRowCount(len(games))
        self.lbl_subtitle.setText(f"Облачный буфер сохранений • Игр на устройстве: {len(games)}")
        for row, game in enumerate(games):
            gid = game["id"]
            st = self.engine.statuses.get(gid, {"status": "Ожидание", "last_sync": "—"})
            ex_list = game.get("excludes", [])
            ex_str = f"Исключения: {', '.join(ex_list)}" if ex_list else "Все файлы в папке"

            chk_widget = QWidget()
            chk_layout = QHBoxLayout(chk_widget)
            chk_layout.setContentsMargins(10, 0, 10, 0)
            chk_layout.setAlignment(Qt.AlignCenter)
            chk = QCheckBox()
            chk.setChecked(game.get("enabled", True))
            chk.stateChanged.connect(lambda state, g=gid: self.engine.toggle_game(g, state == Qt.Checked.value))
            chk_layout.addWidget(chk)
            self.table.setCellWidget(row, 0, chk_widget)

            self.table.setCellWidget(row, 1, create_two_line_cell(game["name"], ex_str, primary_bold=True))
            self.table.setCellWidget(row, 2, create_two_line_cell(game["local_path"], f"☁ {game['cloud_path']}", primary_bold=False))
            self.table.setCellWidget(row, 3, create_status_pill(st["status"], st["last_sync"]))

            act_widget = QWidget()
            act_layout = QHBoxLayout(act_widget)
            act_layout.setContentsMargins(8, 6, 8, 6)
            act_layout.setSpacing(6)

            btn_sync = QPushButton()
            btn_sync.setIcon(self.style().standardIcon(QStyle.SP_BrowserReload))
            btn_sync.setToolTip("Синхронизировать сейчас")
            btn_sync.setFixedSize(32, 32)
            btn_sync.clicked.connect(lambda _, g=gid: threading.Thread(target=self.engine.sync_game, args=(g, "both"), daemon=True).start())

            btn_open = QPushButton()
            btn_open.setIcon(self.style().standardIcon(QStyle.SP_DirOpenIcon))
            btn_open.setToolTip("Открыть локальную папку сохранений")
            btn_open.setFixedSize(32, 32)
            btn_open.clicked.connect(lambda _, p=game["local_path"]: self._open_local_folder(p))

            btn_del = QPushButton()
            btn_del.setObjectName("DangerBtn")
            btn_del.setIcon(self.style().standardIcon(QStyle.SP_TrashIcon))
            btn_del.setToolTip("Удалить игру")
            btn_del.setFixedSize(32, 32)
            btn_del.clicked.connect(lambda _, g=gid: self._confirm_delete(g))

            act_layout.addWidget(btn_sync)
            act_layout.addWidget(btn_open)
            act_layout.addWidget(btn_del)
            self.table.setCellWidget(row, 4, act_widget)

    def _confirm_delete(self, game_id: str):
        box = QMessageBox(self)
        box.setWindowTitle("Удаление игры")
        box.setText("Как удалить игру из SaveSync?")
        box.setInformativeText("Локальные файлы на вашем диске в любом случае останутся нетронутыми.")
        btn_list_only = box.addButton("Только из списка", QMessageBox.AcceptRole)
        btn_with_cloud = box.addButton("Из списка и из облака", QMessageBox.DestructiveRole)
        box.addButton("Отмена", QMessageBox.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        if clicked == btn_list_only:
            self.engine.remove_game(game_id, delete_cloud=False)
        elif clicked == btn_with_cloud:
            self.engine.remove_game(game_id, delete_cloud=True)

    def _update_row_status(self, game_id: str, status: str, last_sync: str):
        for row, game in enumerate(self.engine.config["games"]):
            if game["id"] == game_id:
                self.table.setCellWidget(row, 3, create_status_pill(status, last_sync))
                break

    def _update_tray_icon(self, state: str):
        icon = self.icons.get(state, self.icons["idle"])
        self.tray.setIcon(icon)
        self.setWindowIcon(icon)

    def _on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.Trigger:
            self.hide() if self.isVisible() else self.show_normal()

    def show_normal(self):
        self.show()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event):
        event.ignore()
        self.hide()
        self.tray.showMessage("SaveSync работает в фоне", "Приложение свёрнуто в трей.", QSystemTrayIcon.Information, 2000)

    def _quit_app(self):
        self.engine.stop()
        self.tray.hide()
        QApplication.quit()

if __name__ == "__main__":
    import traceback

    def _log_crash(exc_type, exc_value, exc_tb):
        crash_file = get_config_dir() / "crash.log"
        err_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        with open(crash_file, "a", encoding="utf-8") as f:
            f.write(f"\n--- {datetime.now().isoformat()} ---\n{err_text}")
        print(err_text, file=sys.stderr, flush=True)

    sys.excepthook = _log_crash
    threading.excepthook = lambda args: _log_crash(args.exc_type, args.exc_value, args.exc_traceback)

    if "--headless" in sys.argv:
        signals = SyncSignals()
        engine = SyncEngine(signals)
        start_local_api(engine)
        engine.start(check_cloud_manifest=False)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            engine.stop()
        sys.exit(0)

    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(APP_STYLESHEET)
    app.setQuitOnLastWindowClosed(False)

    signals = SyncSignals()
    engine = SyncEngine(signals)

    wizard = SetupWizardDialog(engine)
    if not wizard._check_rclone_exists() or not wizard._get_remotes():
        if wizard.exec() != SetupWizardDialog.Accepted:
            sys.exit(0)

    start_local_api(engine)
    window = MainWindow(engine, signals)
    engine.start(check_cloud_manifest=True)
    window.show()
    sys.exit(app.exec())

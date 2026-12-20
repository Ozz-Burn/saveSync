import re
import sys
import threading
from pathlib import Path

from PySide6.QtCore import Qt, Signal, QObject
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QTableWidget, QTableWidgetItem, QHeaderView, QLineEdit,
    QFileDialog, QMessageBox, QFrame
)

def _get_steam_library_paths() -> list[Path]:
    candidates = []
    if sys.platform == "win32":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
                steam_path, _ = winreg.QueryValueEx(key, "SteamPath")
                if steam_path:
                    candidates.append(Path(steam_path))
        except Exception:
            pass
        candidates.extend([
            Path("C:/Program Files (x86)/Steam"),
            Path("C:/Program Files/Steam"),
            Path("D:/Steam"),
            Path("D:/SteamLibrary"),
            Path("E:/SteamLibrary"),
        ])
    else:
        candidates.extend([
            Path.home() / ".local/share/Steam",
            Path.home() / ".steam/steam",
        ])

    libs = []
    for base in candidates:
        steamapps = base / "steamapps"
        if steamapps.exists() and steamapps not in libs:
            libs.append(steamapps)
        vdf = steamapps / "libraryfolders.vdf"
        if vdf.exists():
            try:
                content = vdf.read_text(encoding="utf-8", errors="replace")
                for match in re.findall(r'"path"\s+"([^"]+)"', content):
                    p = Path(match.replace("\\\\", "/")) / "steamapps"
                    if p.exists() and p not in libs:
                        libs.append(p)
            except Exception:
                pass
    return libs

def _scan_standalone_engines(ludusavi_mgr) -> list[dict]:
    """Находит популярные движки и игры вне Steam (например OpenMW / Morrowind MFR)."""
    extra = []
    openmw_candidates = []
    if sys.platform == "win32":
        openmw_candidates.append(Path.home() / "Documents/My Games/OpenMW/saves")
    else:
        openmw_candidates.extend([
            Path.home() / ".var/app/org.openmw.OpenMW/data/openmw/saves",
            Path.home() / ".local/share/openmw/saves",
        ])
    for p in openmw_candidates:
        if p.exists() and p.is_dir():
            extra.append({
                "appid": "22320",
                "name": "The Elder Scrolls III: Morrowind (OpenMW)",
                "canonical_name": "The Elder Scrolls III: Morrowind",
                "install_dir": str(p.parent),
                "prefix_dir": "",
                "resolved_paths": [str(p.resolve())],
                "steam_cloud": False,
                "unportable": False,
                "note": "Обнаружены сохранения OpenMW (Morrowind / MFR).",
                "in_db": True
            })
    return extra

def scan_installed_games(ludusavi_mgr) -> list[dict]:
    games = _scan_standalone_engines(ludusavi_mgr)
    seen_ids = {g["appid"] for g in games if g.get("appid")}

    for steamapps in _get_steam_library_paths():
        for acf in steamapps.glob("appmanifest_*.acf"):
            try:
                text = acf.read_text(encoding="utf-8", errors="replace")
                m_id = re.search(r'"appid"\s+"(\d+)"', text)
                m_name = re.search(r'"name"\s+"([^"]+)"', text)
                m_dir = re.search(r'"installdir"\s+"([^"]+)"', text)
                if not m_id or not m_name:
                    continue
                appid, name = m_id.group(1), m_name.group(1)
                if appid in seen_ids or "Proton" in name or "Steamworks" in name or "Steam Linux Runtime" in name:
                    continue
                seen_ids.add(appid)

                install_dir = str(steamapps / "common" / m_dir.group(1)) if m_dir else ""
                prefix_dir = str(steamapps / "compatdata" / appid / "pfx") if sys.platform != "win32" else ""
                if prefix_dir and not Path(prefix_dir).exists():
                    prefix_dir = ""

                db_rec = ludusavi_mgr.lookup_game(name, appid)
                resolved = ludusavi_mgr.resolve_templates(db_rec.get("paths", []), install_dir, prefix_dir) if db_rec else []
                games.append({
                    "appid": appid,
                    "name": name,
                    "canonical_name": db_rec["name"] if db_rec else name,
                    "install_dir": install_dir,
                    "prefix_dir": prefix_dir,
                    "resolved_paths": resolved,
                    "steam_cloud": db_rec.get("steam_cloud", False) if db_rec else False,
                    "unportable": db_rec.get("unportable", False) if db_rec else False,
                    "note": db_rec.get("note", "") if db_rec else "",
                    "in_db": bool(db_rec)
                })
            except Exception:
                continue

    games.sort(key=lambda x: x["name"].lower())
    return games

def find_local_game_match(ludusavi_mgr, canonical_name: str, appid: str = "", aliases: list[str] | None = None) -> str:
    """Ищет установленную игру на текущем ПК по AppID, каноническому имени или алиасам."""
    installed = scan_installed_games(ludusavi_mgr)
    targets = {canonical_name.lower().strip()} | {a.lower().strip() for a in (aliases or []) if a}

    for g in installed:
        if appid and g.get("appid") == str(appid) and g.get("resolved_paths"):
            return g["resolved_paths"][0]
        if g["name"].lower() in targets or g.get("canonical_name", "").lower() in targets:
            if g.get("resolved_paths"):
                return g["resolved_paths"][0]

    db_rec = ludusavi_mgr.lookup_game(canonical_name, appid)
    if db_rec:
        paths = ludusavi_mgr.resolve_templates(db_rec.get("paths", []))
        if paths:
            return paths[0]
    return ""

class _AiLookupSignals(QObject):
    done = Signal(dict)

class InstalledGamesDialog(QDialog):
    def __init__(self, ludusavi_mgr, parent=None):
        super().__init__(parent)
        self.ludusavi_mgr = ludusavi_mgr
        self.selected_result = None
        self._ai_signals = _AiLookupSignals()
        self._ai_signals.done.connect(self._on_ai_finished)

        self.setWindowTitle("Выбор игры для синхронизации")
        self.resize(860, 520)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        lbl_top = QLabel("Выберите установленную игру из списка или укажите папку сохранений вручную:")
        layout.addWidget(lbl_top)

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Поиск по названию установленной игры...")
        self.search_edit.textChanged.connect(self._filter_table)
        layout.addWidget(self.search_edit)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Игра", "Статус облака / переноса", "Найденная папка сохранений"])
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.itemSelectionChanged.connect(self._on_row_selected)
        self.table.doubleClicked.connect(self._on_confirm_selected)
        layout.addWidget(self.table, 1)

        self.info_banner = QFrame()
        self.info_banner.setObjectName("Card")
        banner_lay = QVBoxLayout(self.info_banner)
        banner_lay.setContentsMargins(10, 8, 10, 8)
        self.lbl_banner = QLabel("Выберите игру в списке выше, чтобы проверить путь к её сохранениям.")
        self.lbl_banner.setWordWrap(True)
        banner_lay.addWidget(self.lbl_banner)
        layout.addWidget(self.info_banner)

        btn_row = QHBoxLayout()
        btn_manual = QPushButton("Добавить свои сохранения (выбрать папку)...")
        btn_manual.clicked.connect(self._on_manual_folder)

        self.btn_select = QPushButton("Выбрать игру")
        self.btn_select.setObjectName("PrimaryBtn")
        self.btn_select.clicked.connect(self._on_confirm_selected)

        btn_cancel = QPushButton("Отмена")
        btn_cancel.clicked.connect(self.reject)

        btn_row.addWidget(btn_manual)
        btn_row.addStretch()
        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(self.btn_select)
        layout.addLayout(btn_row)

        self.all_games = scan_installed_games(self.ludusavi_mgr)
        self.visible_games = list(self.all_games)
        self._populate_table(self.visible_games)

    def _populate_table(self, games: list[dict]):
        self.table.setRowCount(len(games))
        for row, g in enumerate(games):
            self.table.setItem(row, 0, QTableWidgetItem(g["name"]))

            badges = []
            if g.get("unportable"):
                badges.append("⚠️ Ограничение переноса")
            if g.get("steam_cloud"):
                badges.append("☁ Есть Steam Cloud")
            if not badges:
                badges.append("Локальные сохранения")
            self.table.setItem(row, 1, QTableWidgetItem(" • ".join(badges)))

            paths = g.get("resolved_paths", [])
            path_text = paths[0] if paths else ("Не найдено в базе" if not g.get("in_db") else "Папка ещё не создана")
            self.table.setItem(row, 2, QTableWidgetItem(path_text))

    def _filter_table(self, text: str):
        q = text.strip().lower()
        self.visible_games = [g for g in self.all_games if q in g["name"].lower()] if q else list(self.all_games)
        self._populate_table(self.visible_games)

    def _on_row_selected(self):
        row = self.table.currentRow()
        if row < 0 or row >= len(self.visible_games):
            return
        g = self.visible_games[row]
        self._update_banner(g)

        if not g.get("resolved_paths") and not g.get("_ai_checked"):
            g["_ai_checked"] = True
            if self.ludusavi_mgr.config.get("ai_search_enabled", True) and self.ludusavi_mgr.config.get("gemini_api_key"):
                self.lbl_banner.setText(f"⏳ «{g['name']}» не найдена в локальной базе — выполняем поиск пути через AI...")
                threading.Thread(target=self._run_ai_lookup, args=(row, g), daemon=True).start()

    def _run_ai_lookup(self, row: int, game_dict: dict):
        res = self.ludusavi_mgr.query_ai_for_save_paths(
            game_dict["name"],
            game_dict["appid"],
            game_dict["install_dir"],
            game_dict["prefix_dir"]
        )
        self._ai_signals.done.emit({"row": row, "game": game_dict, "ai": res})

    def _on_ai_finished(self, payload: dict):
        g = payload["game"]
        ai = payload["ai"]
        if ai:
            if ai.get("resolved_paths"):
                g["resolved_paths"] = ai["resolved_paths"]
            g["steam_cloud"] = g["steam_cloud"] or ai.get("steam_cloud", False)
            g["unportable"] = g["unportable"] or ai.get("unportable", False)
            if ai.get("note"):
                g["note"] = f"[AI] {ai['note']}"
            self._populate_table(self.visible_games)
            cur = self.table.currentRow()
            if 0 <= cur < len(self.visible_games) and self.visible_games[cur] is g:
                self._update_banner(g)

    def _update_banner(self, g: dict):
        lines = []
        if g.get("unportable"):
            lines.append("⚠️ Внимание: сохранения этой игры могут быть привязаны к аккаунту или защищены античитом.")
        if g.get("steam_cloud"):
            lines.append("☁ У игры уже есть Steam Cloud, но через SaveSync вы получаете историю версий и полный контроль.")
        if g.get("note"):
            lines.append(f"Примечание: {g['note']}")
        if not lines:
            lines.append(f"Выбрана игра: {g['name']}. Если путь не определился автоматически, его можно указать вручную.")
        self.lbl_banner.setText("\n".join(lines))

    def _on_manual_folder(self):
        options = QFileDialog.Options()
        if sys.platform != "win32":
            options |= QFileDialog.DontUseNativeDialog
        folder = QFileDialog.getExistingDirectory(self, "Выберите папку с сохранениями", str(Path.home()), options)
        if folder:
            self.selected_result = {
                "name": "",
                "canonical_name": "",
                "appid": "",
                "local_path": folder,
                "steam_cloud": False,
                "unportable": False
            }
            self.accept()

    def _on_confirm_selected(self):
        row = self.table.currentRow()
        if row < 0 or row >= len(self.visible_games):
            QMessageBox.information(self, "Выбор игры", "Выберите игру из списка или нажмите «Добавить свои сохранения...».")
            return
        g = self.visible_games[row]
        paths = g.get("resolved_paths", [])
        chosen_path = paths[0] if paths else ""

        if not chosen_path:
            ans = QMessageBox.question(
                self, "Папка не найдена автоматически",
                f"Не удалось автоматически найти папку сохранений для «{g['name']}» на диске.\nУказать папку вручную?"
            )
            if ans != QMessageBox.Yes:
                return
            options = QFileDialog.Options()
            if sys.platform != "win32":
                options |= QFileDialog.DontUseNativeDialog
            chosen_path = QFileDialog.getExistingDirectory(self, f"Папка сохранений: {g['name']}", str(Path.home()), options)
            if not chosen_path:
                return

        self.selected_result = {
            "name": g["name"],
            "canonical_name": g.get("canonical_name", g["name"]),
            "appid": g.get("appid", ""),
            "local_path": chosen_path,
            "steam_cloud": g.get("steam_cloud", False),
            "unportable": g.get("unportable", False)
        }
        self.accept()

        row = self.table.currentRow()
        if row < 0 or row >= len(self.visible_games):
            QMessageBox.information(self, "Выбор игры", "Выберите игру из списка или нажмите «Добавить свои сохранения...».")
            return
        g = self.visible_games[row]
        paths = g.get("resolved_paths", [])
        chosen_path = paths[0] if paths else ""

        if not chosen_path:
            ans = QMessageBox.question(
                self,
                "Папка не найдена автоматически",
                f"Не удалось автоматически найти папку сохранений для «{g['name']}» на диске.\n"
                "Указать папку вручную?"
            )
            if ans != QMessageBox.Yes:
                return
            options = QFileDialog.Options()
            if sys.platform != "win32":
                options |= QFileDialog.DontUseNativeDialog
            chosen_path = QFileDialog.getExistingDirectory(self, f"Папка сохранений: {g['name']}", str(Path.home()), options)
            if not chosen_path:
                return

        self.selected_result = {
            "name": g["name"],
            "local_path": chosen_path,
            "steam_cloud": g.get("steam_cloud", False),
            "unportable": g.get("unportable", False)
        }
        self.accept()


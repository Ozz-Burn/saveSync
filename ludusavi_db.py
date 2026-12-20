import os
import re
import sys
import json
import yaml
import urllib.request
from pathlib import Path

_RAW_HOST = "raw." + "githubusercontent.com"
MANIFEST_RAW_URL = f"https://{_RAW_HOST}/mtkennerly/ludusavi-manifest/master/data/manifest.yaml"

class LudusaviManager:
    def __init__(self, config_dir: Path, config: dict):
        self.config_dir = config_dir
        self.config = config
        self.index_file = config_dir / "ludusavi_index.json"
        self.meta_file = config_dir / "ludusavi_meta.json"
        self.ai_cache_file = config_dir / "ai_paths_cache.json"
        self._index_data = None

    def is_ready(self) -> bool:
        return self.index_file.exists()

    def _get_meta(self) -> dict:
        if self.meta_file.exists():
            try:
                return json.loads(self.meta_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {}

    def _save_meta(self, meta: dict):
        self.meta_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    def update_database(self, force: bool = False) -> tuple[bool, str]:
        meta = self._get_meta()
        headers = {"User-Agent": "Mozilla/5.0 SaveSync/1.0"}
        if not force and self.index_file.exists() and meta.get("etag"):
            headers["If-None-Match"] = meta["etag"]

        req = urllib.request.Request(MANIFEST_RAW_URL, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw_yaml = resp.read().decode("utf-8", errors="replace")
                new_etag = resp.headers.get("ETag", "")
        except urllib.error.HTTPError as e:
            if e.code == 304:
                return True, "База Ludusavi актуальна (обновлений нет)."
            return False, f"HTTP ошибка при загрузке Ludusavi: {e.code}"
        except Exception as e:
            return False, f"Ошибка сети при загрузке Ludusavi: {e}"

        try:
            parsed = yaml.safe_load(raw_yaml) or {}
            by_steam_id = {}
            by_name = {}

            for game_name, entry in parsed.items():
                if not isinstance(entry, dict):
                    continue
                files_map = entry.get("files") or {}
                save_paths = []
                for path_tpl, f_info in files_map.items():
                    if not isinstance(f_info, dict):
                        continue
                    tags = f_info.get("tags") or []
                    if "save" in tags or not tags:
                        save_paths.append(path_tpl)

                if not save_paths:
                    continue
                steam_id = None
                steam_block = entry.get("steam")
                if isinstance(steam_block, dict) and steam_block.get("id"):
                    steam_id = str(steam_block["id"])

                notes = entry.get("notes") or []
                note_texts = [n.get("message", "") for n in notes if isinstance(n, dict)]
                joined_notes = " ".join(note_texts).lower()

                has_steam_cloud = "steam cloud" in joined_notes or any("<storeuserid>" in p.lower() for p in save_paths)
                unportable = any(w in joined_notes for w in ("account-bound", "server-side", "cannot be transferred", "not portable"))

                record = {
                    "name": game_name,
                    "paths": save_paths[:8],
                    "steam_cloud": has_steam_cloud,
                    "unportable": unportable,
                    "note": note_texts[0] if note_texts else ""
                }
                if steam_id:
                    by_steam_id[steam_id] = record
                norm_key = re.sub(r"[^a-z0-9]", "", game_name.lower())
                if norm_key:
                    by_name[norm_key] = record

            compiled = {"by_id": by_steam_id, "by_name": by_name}
            self.index_file.write_text(json.dumps(compiled, ensure_ascii=False), encoding="utf-8")
            self._index_data = compiled
            self._save_meta({"etag": new_etag})
            return True, f"База Ludusavi обновлена ({len(by_name)} игр)."
        except Exception as e:
            return False, f"Ошибка индексации Ludusavi: {e}"

    def _load_index(self) -> dict:
        if self._index_data is not None:
            return self._index_data
        if self.index_file.exists():
            try:
                self._index_data = json.loads(self.index_file.read_text(encoding="utf-8"))
                return self._index_data
            except Exception:
                pass
        return {"by_id": {}, "by_name": {}}

    def lookup_game(self, name: str, appid: str | None = None) -> dict | None:
        idx = self._load_index()
        if appid and str(appid) in idx.get("by_id", {}):
            return idx["by_id"][str(appid)]
        norm = re.sub(r"[^a-z0-9]", "", name.lower())
        return idx.get("by_name", {}).get(norm)

    def _find_steam_user_ids(self) -> list[str]:
        candidates = []
        if sys.platform == "win32":
            roots = [Path("C:/Program Files (x86)/Steam/userdata"), Path("D:/Steam/userdata")]
        else:
            roots = [Path.home() / ".local/share/Steam/userdata", Path.home() / ".steam/steam/userdata"]
        for r in roots:
            if r.exists():
                for sub in r.iterdir():
                    if sub.is_dir() and sub.name.isdigit() and sub.name != "0":
                        candidates.append(sub.name)
        return candidates or ["*"]
    def resolve_templates(self, templates: list[str], install_dir: str = "", prefix_dir: str = "") -> list[str]:
        home = str(Path.home())
        user_ids = self._find_steam_user_ids()

        if sys.platform == "win32":
            userprofile = os.environ.get("USERPROFILE", home)
            appdata = os.environ.get("APPDATA", str(Path(userprofile) / "AppData/Roaming"))
            localappdata = os.environ.get("LOCALAPPDATA", str(Path(userprofile) / "AppData/Local"))
            mapping = {
                "<winDocuments>": str(Path(userprofile) / "Documents"),
                "<winAppData>": appdata,
                "<winLocalAppData>": localappdata,
                "<winLocalAppDataLow>": str(Path(userprofile) / "AppData/LocalLow"),
                "<winSavedGames>": str(Path(userprofile) / "Saved Games"),
                "<winPublic>": os.environ.get("PUBLIC", "C:/Users/Public"),
                "<winProgramData>": os.environ.get("PROGRAMDATA", "C:/ProgramData"),
                "<home>": userprofile,
                "<game>": install_dir,
            }
        else:
            pfx_user = str(Path(prefix_dir) / "drive_c/users/steamuser") if prefix_dir else home
            mapping = {
                "<home>": home,
                "<xdgData>": str(Path(home) / ".local/share"),
                "<xdgConfig>": str(Path(home) / ".config"),
                "<winDocuments>": str(Path(pfx_user) / "Documents"),
                "<winAppData>": str(Path(pfx_user) / "AppData/Roaming"),
                "<winLocalAppData>": str(Path(pfx_user) / "AppData/Local"),
                "<winLocalAppDataLow>": str(Path(pfx_user) / "AppData/LocalLow"),
                "<winSavedGames>": str(Path(pfx_user) / "Saved Games"),
                "<game>": install_dir,
            }

        found_dirs = []
        for tpl in templates:
            clean = re.sub(r"/\*.*$", "", tpl.replace("\\", "/"))
            for k, v in mapping.items():
                if v:
                    clean = clean.replace(k, v)
            if "<" in clean and "<storeUserId>" not in clean:
                continue

            variants = [clean.replace("<storeUserId>", uid) for uid in user_ids] if "<storeUserId>" in clean else [clean]
            for var in variants:
                p = Path(var)
                if p.exists() and p.is_dir():
                    norm_p = str(p.resolve())
                    if norm_p not in found_dirs:
                        found_dirs.append(norm_p)
                elif p.parent.exists() and p.parent.is_dir() and p.suffix:
                    norm_p = str(p.parent.resolve())
                    if norm_p not in found_dirs:
                        found_dirs.append(norm_p)
        return found_dirs

    def query_ai_for_save_paths(self, game_name: str, appid: str = "", install_dir: str = "", prefix_dir: str = "") -> dict:
        if not self.config.get("ai_search_enabled", True):
            return {}
        api_key = self.config.get("gemini_api_key", "").strip()
        if not api_key:
            return {}

        cache = {}
        if self.ai_cache_file.exists():
            try:
                cache = json.loads(self.ai_cache_file.read_text(encoding="utf-8"))
            except Exception:
                pass

        cache_key = f"{sys.platform}:{appid or game_name.lower()}"
        if cache_key in cache:
            return cache[cache_key]

        os_desc = "Windows 11" if sys.platform == "win32" else f"SteamOS / Linux (Proton prefix: {prefix_dir or 'none'})"
        prompt = (
            f"Find the exact save game directory paths for '{game_name}' (AppID: {appid or 'unknown'}) on {os_desc}. "
            f"Install dir: '{install_dir or 'unknown'}'. "
            "Respond ONLY with valid JSON without markdown in this exact schema: "
            '{"paths": ["<winDocuments>/My Games/Example/Saves"], "steam_cloud": true, "unportable": false, "note": "short tip"}. '
            "Allowed placeholders: <winDocuments>, <winAppData>, <winLocalAppData>, <winSavedGames>, <home>, <xdgData>, <game>."
        )

        _api_host = "generativelanguage." + "googleapis.com"
        endpoint = f"https://{_api_host}/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
        payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")
        req = urllib.request.Request(endpoint, data=payload, headers={"Content-Type": "application/json"})

        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            text = body["candidates"][0]["content"]["parts"][0]["text"].strip()
            text = re.sub(r"^```json|```$", "", text, flags=re.MULTILINE).strip()
            data = json.loads(text)
            resolved = self.resolve_templates(data.get("paths", []), install_dir, prefix_dir)
            result = {
                "resolved_paths": resolved,
                "steam_cloud": bool(data.get("steam_cloud", False)),
                "unportable": bool(data.get("unportable", False)),
                "note": str(data.get("note", "")),
                "source": "ai"
            }
            cache[cache_key] = result
            self.ai_cache_file.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
            return result
        except Exception:
            return {}

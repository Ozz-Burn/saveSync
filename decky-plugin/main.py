import os
import json
import subprocess
import urllib.request
import decky

API_BASE = "http://127.0.0.1:8765"

class Plugin:
    async def _main(self):
        decky.logger.info("SaveSync Decky plugin loaded.")

    async def _unload(self):
        decky.logger.info("SaveSync Decky plugin unloaded.")

    def _http_req(self, path: str, method: str = "GET", payload: dict | None = None) -> dict:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data else {}
        req = urllib.request.Request(f"{API_BASE}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            return {"ok": False, "error": str(e)}

    async def get_status(self) -> dict:
        res = self._http_req("/status", "GET")
        if res.get("ok"):
            return {
                "daemon_running": True,
                "active_collection": res.get("active_collection", "my_games"),
                "games": res.get("games", [])
            }
        return {"daemon_running": False, "games": [], "error": res.get("error", "")}

    async def get_collections(self) -> dict:
        return self._http_req("/collections", "GET")

    async def auto_add_game(self, name: str, appid: str = "", collection: str = "", chosen_path: str = "") -> dict:
        return self._http_req(
            "/auto-add",
            "POST",
            {"name": name, "appid": appid, "collection": collection, "chosen_path": chosen_path}
        )

    async def sync_all(self) -> dict:
        return self._http_req("/sync-all", "POST")

    async def sync_game(self, game_id: str) -> dict:
        return self._http_req(f"/sync/{game_id}", "POST")

    async def toggle_game(self, game_id: str) -> dict:
        return self._http_req(f"/toggle/{game_id}", "POST")

    async def start_daemon(self) -> dict:
        try:
            uid = os.stat("/home/deck").st_uid if os.path.exists("/home/deck") else 1000
            env = os.environ.copy()
            env["XDG_RUNTIME_DIR"] = f"/run/user/{uid}"
            subprocess.run(
                ["sudo", "-u", "deck", "systemctl", "--user", "start", "savesync-daemon.service"],
                env=env,
                capture_output=True,
                timeout=10
            )
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

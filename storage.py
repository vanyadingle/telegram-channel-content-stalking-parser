import json
import os
from pathlib import Path
from typing import Any

from config import DATA_FILE


class Storage:
    def __init__(self, path: Path = DATA_FILE):
        self.path = path
        self._data: dict[str, Any] = {"users": {}}
        self._load()

    def _load(self) -> None:
        if self.path.exists():
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, dict) and "users" in loaded:
                        self._data = loaded
            except Exception:
                self._data = {"users": {}}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".json.tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, self.path)

    def _user_bucket(self, user_id: int) -> dict[str, Any]:
        uid = str(user_id)
        if uid not in self._data["users"]:
            self._data["users"][uid] = {"channels": []}
        return self._data["users"][uid]

    def get_channels(self, user_id: int) -> list[dict[str, Any]]:
        return list(self._user_bucket(user_id)["channels"])

    def has_channel(self, user_id: int, username: str) -> dict[str, Any] | None:
        uname = username.lower()
        for ch in self._user_bucket(user_id)["channels"]:
            if ch["username"].lower() == uname:
                return ch
        return None

    def add_channel(
        self,
        user_id: int,
        username: str,
        custom_name: str,
        last_post_id: int | None = None,
    ) -> dict[str, Any]:
        bucket = self._user_bucket(user_id)
        entry = {
            "username": username.lower(),
            "custom_name": custom_name.strip(),
            "last_post_id": last_post_id,
        }
        bucket["channels"].append(entry)
        self._save()
        return entry

    def remove_channel(self, user_id: int, username: str) -> dict[str, Any] | None:
        bucket = self._user_bucket(user_id)
        uname = username.lower()
        for idx, ch in enumerate(bucket["channels"]):
            if ch["username"].lower() == uname:
                removed = bucket["channels"].pop(idx)
                self._save()
                return removed
        return None

    def rename_channel(self, user_id: int, username: str, new_name: str) -> bool:
        bucket = self._user_bucket(user_id)
        uname = username.lower()
        for ch in bucket["channels"]:
            if ch["username"].lower() == uname:
                ch["custom_name"] = new_name.strip()
                self._save()
                return True
        return False

    def update_last_post_id(self, user_id: int, username: str, post_id: int) -> None:
        bucket = self._user_bucket(user_id)
        uname = username.lower()
        for ch in bucket["channels"]:
            if ch["username"].lower() == uname:
                current = ch.get("last_post_id")
                if current is None or post_id > current:
                    ch["last_post_id"] = post_id
                    self._save()
                return

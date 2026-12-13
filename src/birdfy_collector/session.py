"""The saved Birdfy session: device id, token and where to send requests."""

import hashlib
import json
import os
import re
import secrets
import tempfile
from pathlib import Path

FILE_NAME = "session.json"
_UDID = re.compile(r"[0-9a-f]{32}")
_TEXT_FIELDS = ("token", "user_id", "region", "local_endpoint")


def email_hash(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()


class SessionStore:
    """`session.json` in the data folder. The device id is made once and kept for good."""

    def __init__(self, data_dir, email: str):
        self.path = Path(data_dir) / FILE_NAME
        self._email_hash = email_hash(email)
        self.udid: str = ""
        self.token: str | None = None
        self.user_id: str | None = None
        self.region: str | None = None
        self.local_endpoint: str | None = None
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict) or not _UDID.fullmatch(str(data.get("udid"))):
            self.udid = secrets.token_hex(16)
            self.save()
            return
        self.udid = data["udid"]
        values = {k: data.get(k) for k in _TEXT_FIELDS}
        if data.get("email_sha256") != self._email_hash or not all(
            isinstance(v, str) and v for v in (values["token"], values["user_id"])
        ):
            self.save()
            return
        for key, value in values.items():
            setattr(self, key, value if isinstance(value, str) and value else None)

    def save(self) -> None:
        data = {"udid": self.udid, "email_sha256": self._email_hash}
        data.update({k: getattr(self, k) for k in _TEXT_FIELDS})
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".session-")
        try:
            with os.fdopen(fd, "w") as f:
                os.fchmod(f.fileno(), 0o600)
                json.dump(data, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def set_login(self, token: str, user_id: str, region: str, local_endpoint: str) -> None:
        self.token, self.user_id = token, user_id
        self.region, self.local_endpoint = region, local_endpoint
        self.save()

    def clear_token(self) -> None:
        self.token = self.user_id = None
        self.save()

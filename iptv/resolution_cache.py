"""仅保存线路身份摘要、探测时间和编码信息，不存播放地址或视频数据。"""

from __future__ import annotations

from contextlib import suppress
import hashlib
import json
import re
import tempfile
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlsplit

from .dedup import _canonicalize_url
from .resolution_probe import VideoInfo, video_info

_TEMPORARY = {"token", "access_token", "signature", "sig", "sign", "auth_key", "expires", "timestamp"}


def cache_key(station: str, url: str) -> str:
    parsed = urlsplit(_canonicalize_url(url))
    params = [
        part for part in parsed.query.split("&")
        if "=" not in part or part.partition("=")[0].lower() not in _TEMPORARY
    ]
    identity = parsed._replace(query="&".join(params)).geturl()
    return hashlib.sha256(f"{station}\0{identity}".encode()).hexdigest()


def _valid_time(value: object, now: float, max_age: float) -> bool:
    return type(value) in (int, float) and 0 < value <= now and now - value < max_age


class ResolutionCache:
    def __init__(self, path: Path | None, now: float, max_age: float):
        self.path = path
        self.rows = {}
        if path is None or not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("缓存应为 JSON 对象")
        except (OSError, ValueError) as exc:
            print(f"[WARN] 分辨率缓存读取失败，将重新积累 ({exc})")
            return
        for key, row in data.items():
            if not re.fullmatch("[a-f0-9]{64}", key) or not isinstance(row, dict):
                continue
            if _valid_time(row.get("checked_at"), now, max_age) and (info := video_info(row)):
                self.store(key, info, row["checked_at"])
            if _valid_time(row.get("attempted_at"), now, max_age):
                self.rows.setdefault(key, {})["attempted_at"] = row["attempted_at"]

    def store(self, key: str, info: VideoInfo | None, now: float) -> None:
        row = self.rows.setdefault(key, {})
        row["attempted_at"] = now
        if info:
            row.update(asdict(info), quality=info.quality, source="ffprobe", checked_at=now)

    def save(self) -> None:
        if self.path is None:
            return
        tmp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile("w", dir=self.path.parent, delete=False, encoding="utf-8") as stream:
                tmp = Path(stream.name)
                json.dump(self.rows, stream, sort_keys=True, separators=(",", ":"))
            tmp.replace(self.path)
        except OSError as exc:
            print(f"[WARN] 分辨率缓存保存失败 ({exc})")
            if tmp:
                with suppress(OSError):
                    tmp.unlink(missing_ok=True)

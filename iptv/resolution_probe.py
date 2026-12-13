"""读取视频编码尺寸。采样数据仅从标准输入读取，网络探测限制协议和耗时。"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from urllib.parse import urlsplit

from .models import USER_AGENT


def quality_label(height: int, field_order: str = "") -> str:
    if height >= 4320:
        return "8K"
    if height >= 2160:
        return "4K"
    if height <= 0:
        return ""
    suffix = "i" if field_order in {"tt", "bb", "tb", "bt"} else "P"
    return f"{height}{suffix}"


@dataclass(frozen=True)
class VideoInfo:
    width: int
    height: int
    codec: str = ""
    field_order: str = ""

    @property
    def quality(self) -> str:
        return quality_label(self.height, self.field_order)

    @property
    def dimensions(self) -> str:
        return f"{self.width}x{self.height}"


def video_info(row: object) -> VideoInfo | None:
    if not isinstance(row, dict):
        return None
    width, height = row.get("width"), row.get("height")
    if not all(type(n) is int and 0 < n <= 32768 for n in (width, height)):
        return None
    codec = row.get("codec_name", row.get("codec", ""))
    order = row.get("field_order", "")
    if not isinstance(codec, str) or not isinstance(order, str):
        return None
    return VideoInfo(width, height, codec, order)


def probe_video(source: str | bytes, timeout: float) -> VideoInfo | None:
    binary = shutil.which("ffprobe")
    if not binary or timeout <= 0:
        return None
    cmd = [binary, "-v", "error"]
    if isinstance(source, bytes):
        cmd += ["-protocol_whitelist", "pipe", "-format_whitelist", "mpegts,mov,flv,h264,hevc,matroska"]
        target = "pipe:0"
        sample = source
    else:
        try:
            scheme = urlsplit(source).scheme
        except ValueError:
            return None
        if scheme not in {"http", "https"}:
            return None
        cmd += ["-protocol_whitelist", "http,https,tcp,tls,crypto,httpproxy",
                "-rw_timeout", str(int(timeout * 1_000_000)), "-user_agent", USER_AGENT]
        target = source
        sample = None
    cmd += ["-select_streams", "V:0", "-show_entries",
            "stream=width,height,codec_name,field_order", "-of", "json", target]
    try:
        proc = subprocess.run(cmd, input=sample, capture_output=True, timeout=timeout, check=False)
        if proc.returncode:
            return None
        streams = json.loads(proc.stdout).get("streams")
        return video_info(streams[0]) if isinstance(streams, list) and streams else None
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        return None

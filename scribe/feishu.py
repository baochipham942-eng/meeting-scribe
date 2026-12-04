"""飞书妙记：按录音时间找到那条妙记，取逐字稿当比对来源。走已登录的 lark-cli，只读。"""
import json
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from .pipeline import Meeting

SENT = re.compile(r"^(.+?) (\d+):(\d\d):(\d\d)(?:\.\d+)?\s*$")
INFO = re.compile(r"开始时间: (\d{4}\.\d\d\.\d\d \d\d:\d\d:\d\d) 时长: (?:(\d+) 小时 ?)?(?:(\d+) 分 ?)?(?:(\d+) 秒)?")
HEAD = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")


def is_feishu(m: Meeting) -> bool:
    return any(k in (m.meta.get("appName") or "") for k in ("飞书", "Lark", "Feishu"))


def _cli(*args: str, cwd: str | None = None) -> dict:
    exe = shutil.which("lark-cli") or str(Path.home() / ".npm-global/bin/lark-cli")
    r = subprocess.run([exe, *args], capture_output=True, text=True, timeout=120, cwd=cwd)
    if r.returncode:
        raise RuntimeError(r.stderr.strip()[-300:] or r.stdout[-300:])
    return json.loads(r.stdout)


def find(m: Meeting) -> str | None:
    """录音时间段和哪条妙记重叠最多就是哪条。"""
    a = m.start
    b = datetime.fromisoformat(m.meta["stoppedAt"].replace("Z", "+00:00")).astimezone()
    d = _cli("minutes", "+search", "--as", "user", "--start", (a - timedelta(hours=3)).isoformat(timespec="seconds"),
             "--end", (b + timedelta(hours=3)).isoformat(timespec="seconds"), "--page-size", "30")
    best, best_ov = None, 0.0
    for x in d.get("data", {}).get("items", []):
        hit = INFO.search(x.get("meta_data", {}).get("description", ""))
        if not hit:
            continue
        s = datetime.strptime(hit.group(1), "%Y.%m.%d %H:%M:%S").astimezone()
        e = s + timedelta(hours=int(hit.group(2) or 0), minutes=int(hit.group(3) or 0), seconds=int(hit.group(4) or 0))
        ov = (min(b, e) - max(a, s)).total_seconds()
        if ov > best_ov:
            best, best_ov = x["token"], ov
    return best


def parse(text: str, start: datetime) -> list[dict]:
    """transcript.txt：首行开始时间，之后「说话人 hh:mm:ss.fff」一行、正文若干行。t 换算到录音时间轴。"""
    head = HEAD.match(text)
    t0 = (datetime.strptime(head.group(1), "%Y-%m-%d %H:%M:%S").astimezone() - start).total_seconds() if head else 0
    out: list[dict] = []
    for line in text.splitlines()[1:]:
        if (s := SENT.match(line)):
            out.append({"t": round(t0 + int(s[2]) * 3600 + int(s[3]) * 60 + int(s[4])), "who": s[1], "text": ""})
        elif out and line.strip():
            out[-1]["text"] += line.strip()
    return [x for x in out if x["text"]]


def transcript(m: Meeting) -> list[dict]:
    token = find(m)
    if not token:
        return []
    with tempfile.TemporaryDirectory() as d:
        _cli("minutes", "+detail", "--as", "user", "--minute-tokens", token, "--transcript", "--overwrite", "--output-dir", ".", cwd=d)  # 输出目录只收当前目录下的相对路径
        f = next(Path(d).rglob("transcript.txt"), None)
        return parse(f.read_text(), m.start) if f else []

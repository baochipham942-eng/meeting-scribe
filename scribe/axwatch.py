"""录音进行中，定时记下会议 App 窗口里显示的文字（参会人磁贴、谁在说话），存成 <base>_ax.jsonl。

只读、不开任何面板。现在是探针：先攒真实会议里的窗口结构，再据此写「按说话时段给句子标名」。
借鉴 Granola speaker tags / Deino ADR-0045 的做法。
"""
import hashlib
import json
import re
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from . import config
from .pipeline import NOT_MEETING

SRC = Path(__file__).with_name("axsnap.swift")
BIN = config.CONF.parent / "bin/axsnap"
SHOT_SRC = Path(__file__).with_name("winshot.swift")
SHOT_BIN = config.CONF.parent / "bin/winshot"
SHOT_DIR = Path.home() / "MeetingScribe/autoshots"  # shots.collect 从这里按录音时段拷进附件
SHOT_EVERY = 30  # 秒。ponytail: 固定间隔+画面没变就丢；翻页快的演示可能漏页，要更细再改成探针内容一变就截
MARKERS = Path.home() / "Library/Application Support/MeetingTranscriber/recordings"
# ponytail: 进程名按已知的写，飞书/腾讯会议真机上叫什么见到再补
APPS = ["MSTeams", "Feishu", "Lark", "TencentMeeting", "腾讯会议", "WeMeet", "wemeetapp"]
CLOCK = re.compile(r"^\d{1,2}:\d{2}(:\d{2})?$")  # 会议计时每秒都变，不算窗口变化

status = {"state": "idle", "error": "", "wake": "", "shot": ""}


def binary(src: Path = SRC, out: Path = BIN) -> Path:
    if not out.exists() or out.stat().st_mtime < src.stat().st_mtime:
        out.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["swiftc", "-O", str(src), "-o", str(out)], check=True, capture_output=True)
    return out


def shared_window(wins: list[dict]) -> str:
    """有人在共享屏幕时，返回显示共享内容的会议窗口标题（压缩小窗也算）；没在共享返回空。"""
    for w in wins:
        if any(i[1].startswith("Content shared by ") or i[1] == "Shared content view" for i in w["items"]):
            return w["title"]
    return ""


def same_frame(a: bytes, b: bytes) -> bool:
    """16x16 灰度缩略图平均每像素差 <6（满分 255）算同一画面。"""
    return bool(a) and len(a) == len(b) and sum(abs(x - y) for x, y in zip(a, b)) / len(a) < 6


def autoshot(pid: int, title: str, last: dict) -> None:
    """会中有人共享屏幕就每 SHOT_EVERY 秒截一次会议窗口，画面没变/纯色（窗口最小化、黑屏）就不留。
    10-29 黑客松会共享了 Confluence 赛事主页，用户切去小窗干别的，只剩开场手动截的一张。
    要屏幕录制权限（授给跑管理页的 python）；没给就记进 status 不再试。"""
    if time.time() - last.get("shot_at", 0) < SHOT_EVERY or last.get("shot_off"):
        return
    last["shot_at"] = time.time()
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    f = SHOT_DIR / f"Screenshot auto {datetime.now():%Y-%m-%d at %H.%M.%S}.png"
    r = subprocess.run([str(binary(SHOT_SRC, SHOT_BIN)), str(pid), title, str(f)], capture_output=True, text=True, timeout=20)
    if r.returncode == 2:
        last["shot_off"] = True
        status["shot"] = "自动截共享屏幕要屏幕录制权限：系统设置 → 隐私与安全性 → 屏幕录制，勾上管理页服务的 python"
        return
    thumb = bytes.fromhex(r.stdout.strip()) if r.returncode == 0 else b""
    if not thumb or max(thumb) - min(thumb) < 10 or same_frame(thumb, last.get("thumb", b"")):
        f.unlink(missing_ok=True)
        return
    last["thumb"] = thumb


def snap(pid: int) -> list[dict]:
    r = subprocess.run([str(binary()), str(pid)], capture_output=True, text=True, timeout=10)
    if r.returncode == 2:
        raise PermissionError("辅助功能权限没给 axsnap")
    r.check_returncode()
    # 只留会议窗口：主窗口（聊天/日历页签）和入会前的预览窗口一直在变，实测 8 分钟就写了 10MB
    wins = [w for w in json.loads(r.stdout)
            if (w["title"].split("|")[0].strip().lower() not in NOT_MEETING) and not w["title"].startswith("Meeting join")]
    for w in wins:
        w["items"] = [i for i in w["items"] if not CLOCK.match(i[1].strip())]
    return wins


def running() -> dict[str, int]:
    out = {}
    for name in APPS:
        r = subprocess.run(["pgrep", "-x", name], capture_output=True, text=True)
        if r.stdout.strip():
            out[name] = int(r.stdout.split()[0])
    return out


VO_APP = "/System/Library/CoreServices/VoiceOver.app"


def _osa(script: str) -> str:
    return subprocess.run(["osascript", "-e", script], capture_output=True, text=True).stdout.strip()


def _items(pid: int) -> list[int]:
    r = subprocess.run([str(binary()), str(pid)], capture_output=True, text=True, timeout=10)
    return [len(w["items"]) for w in json.loads(r.stdout)] if r.returncode == 0 else []


def _vo_running() -> bool:
    return subprocess.run(["pgrep", "-x", "VoiceOver"], capture_output=True).returncode == 0


def wake(pid: int) -> str:
    """新版 Teams（WebView2）只对 VoiceOver 暴露网页内容，第三方读不到；VoiceOver 开过一次，
    这个 Teams 进程就一直暴露到它退出（10-27 实测：2 项 → 652 项，关掉 VoiceOver 后保持）。
    静音 → 开 VoiceOver → 等内容出来 → 结束 VoiceOver → 确认关掉才恢复声音（没关掉就保持静音，免得读屏出声）。"""
    was_muted = _osa("output muted of (get volume settings)") == "true"
    _osa("set volume with output muted")
    subprocess.run(["open", "-g", "-a", VO_APP])
    opened = False
    try:
        deadline = time.time() + 30
        while time.time() < deadline and max(_safe_items(pid)) <= 5:
            time.sleep(0.5)
        opened = max(_safe_items(pid)) > 5
        time.sleep(2)
    finally:  # 11-02：等内容这段抛异常就跳过了关 VoiceOver，一直开着还静音
        return _vo_off(was_muted, opened)


def _safe_items(pid: int) -> list[int]:
    try:
        return _items(pid) or [0]
    except Exception:  # VoiceOver 刚起时 Teams AX 慢，超时别打断唤醒
        return [0]


def _vo_off(was_muted: bool, opened: bool) -> str:
    # 直接结束进程：10-27 实测 axsnap 发的 ⌘F5（CGEvent）VoiceOver 不认，kill 后不会自己重启，Teams 内容照样保持
    # ponytail: axsnap.swift 里的 --vo-toggle 留着没删——改源码会重编，签名一变又要用户重新授权辅助功能
    # 杀完再等 5 秒复查：开关还是 1 时 launchd 会把它重新拉起来
    for _ in range(3):
        if not _vo_running():
            time.sleep(5)
            if not _vo_running():
                break
        subprocess.run(["pkill", "-x", "VoiceOver"])
        for _ in range(16):
            if not _vo_running():
                break
            time.sleep(0.5)
    # pkill 不会清系统开关：10-28 开机登录时 VoiceOver 被系统自己拉起来，一直开着
    # 10-28 实测：VoiceOver 退出过程中会把它写回 1，紧接着写一次不够，读回确认
    for _ in range(5):
        subprocess.run(["defaults", "write", "com.apple.universalaccess", "voiceOverOnOffKey", "-bool", "false"])
        time.sleep(2)
        if _osa('do shell script "defaults read com.apple.universalaccess voiceOverOnOffKey"') == "0":
            break
    if _vo_running():
        return "VoiceOver 没关掉，声音保持静音：按 ⌘F5 关掉后再取消静音"
    if not was_muted:
        _osa("set volume without output muted")
    return "" if opened else "开过 VoiceOver 但会议窗口内容还是读不到"


def ensure_teams(cfg: dict, woken: set) -> None:
    """每个 Teams 进程（重启电脑、Teams 更新或崩溃重开都会换）只唤醒一次。"""
    if not cfg.get("ax", {}).get("wake_teams", True):
        return
    pid = running().get("MSTeams")
    if not pid or pid in woken:
        return
    counts = _items(pid)
    if not counts:  # 还没开出窗口，下次再看
        return
    if max(counts) > 5:  # 内容已经暴露（VoiceOver 唤醒过、或系统别处开着读屏）
        woken.add(pid)
        return
    if max(counts) > 2:  # 刚启动还在加载：10-29 重启 Teams 后这一刻被记成「已唤醒」，之后一直只有 2 项、没再唤醒
        return
    woken.add(pid)
    if max(counts) <= 2:  # 只有窗口和空网页容器
        if err := wake(pid):
            status["wake"] = err


def tick(cfg: dict, last: dict) -> None:
    markers = list(MARKERS.glob("*_recording.marker"))
    if not markers:
        status["state"] = "idle"
        return
    base = markers[0].name.removesuffix("_recording.marker")
    out = config.path(cfg, "recordings_dir") / f"{base}_ax.jsonl"
    for app, pid in running().items():
        wins = snap(pid)
        if cfg.get("ax", {}).get("autoshot", True) and (t := shared_window(wins)):
            autoshot(pid, t, last)
        h = hashlib.md5(json.dumps(wins, ensure_ascii=False).encode()).hexdigest()
        if last.get(app) == h:  # 只记变化，安静的时段不重复写
            continue
        last[app] = h
        with out.open("a") as f:
            f.write(json.dumps({"t": time.time(), "app": app, "windows": wins}, ensure_ascii=False) + "\n")
    status["state"] = f"recording {base}"


def loop(interval: float = 1.0) -> None:
    last: dict = {}
    woken: set = set()
    n = 0
    while True:
        try:
            cfg = config.load()
            if n % 15 == 0:
                ensure_teams(cfg, woken)
            n += 1
            tick(cfg, last)
            status["error"] = ""
        except Exception as e:  # 探针挂了不影响录音和转写，记下原因供 doctor 看
            status["error"] = str(e)[:200]
            time.sleep(10)
        time.sleep(interval)


def start() -> None:
    threading.Thread(target=loop, daemon=True).start()

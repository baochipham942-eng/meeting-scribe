"""手动录音，一键开始/结束。

macOS：会议软件之外的会（会议室、面对面）。用 ffmpeg 录系统默认麦克风，产出和 MeetingTranscriber 一样的
「<时间>_mic.wav + _meta.json」，落进录音文件夹后由 launchd 自动转写。线下会整条麦克风里是所有人，靠声纹认人。
Windows：没有 MeetingTranscriber，线上线下都靠这个按钮。wrec 同时录麦克风和系统声音（对方），
结束后直接起 scribe pending 转写；对方轨没声音时 pipeline 自动按线下会处理。
"""
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from . import config

STATE = config.CONF.parent / "recording.json"  # 正在录：{pid, base, started}


def current() -> dict | None:
    if not STATE.exists():
        return None
    st = json.loads(STATE.read_text())
    if alive(st["pid"]):
        return st
    STATE.unlink(missing_ok=True)  # 录音进程已经不在了（崩了/被杀），状态作废
    return None


def alive(pid: int) -> bool:
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
    # Windows 上 os.kill(pid, 0) 是发 Ctrl+C，不能拿来探活
    import ctypes
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = ctypes.c_ulong()
    k.GetExitCodeProcess(h, ctypes.byref(code))
    k.CloseHandle(h)
    return code.value == 259  # STILL_ACTIVE


def start(title: str = "线下会议") -> dict:
    if st := current():
        return st
    rec = config.path(config.load(), "recordings_dir")
    rec.mkdir(parents=True, exist_ok=True)
    base = datetime.now().strftime("%Y%m%d_%H%M%S")
    wav = rec / f"{base}_offline_mic.wav"  # 不叫 _mic.wav：结束前别让 launchd 当成一场完整的会
    STATE.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        p = subprocess.Popen([sys.executable, "-X", "utf8", "-m", "scribe.wrec", str(wav),
                              str(rec / f"{base}_app.wav"), str(rec / f"{base}_mix.wav")],
                             stdout=subprocess.DEVNULL, stderr=open(config.CONF.parent / "wrec.log", "a"),
                             creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW)
    else:
        p = subprocess.Popen([config.ffmpeg(), "-loglevel", "error", "-y", "-f", "avfoundation", "-i", ":default",
                              "-ac", "1", "-ar", "16000", str(wav)],
                             stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)  # 网页/命令行退出也不影响录音
    st = {"pid": p.pid, "base": base, "title": title, "wav": str(wav),
          "started": datetime.now(timezone.utc).isoformat()}
    STATE.write_text(json.dumps(st, ensure_ascii=False))
    return st


def stop() -> Path | None:
    """结束录音并写 meta；meta 落盘后 launchd 会接手转写。返回 meta 路径。"""
    st = current()
    if not st:
        return None
    wav = Path(st["wav"])
    if sys.platform == "win32":
        Path(str(wav) + ".stop").touch()  # wrec 看到就收尾：写完 wav 头、合混音轨
    else:
        os.kill(st["pid"], signal.SIGINT)  # ffmpeg 收到 SIGINT 会把 wav 头写完整再退出
    for _ in range(300):  # 混音要几秒
        if not alive(st["pid"]):
            break
        time.sleep(0.1)
    STATE.unlink(missing_ok=True)
    app, mix = wav.with_name(f"{st['base']}_app.wav"), wav.with_name(f"{st['base']}_mix.wav")
    if not wav.exists() or wav.stat().st_size < 16000 * 2:  # 不到 1 秒，当误触
        for f in (wav, app, mix):
            f.unlink(missing_ok=True)
        return None
    final = wav.with_name(f"{st['base']}_mic.wav")
    wav.rename(final)
    two = app.exists()  # Windows：两条轨，线上线下交给 pipeline 按对方轨有没有声音判断
    files = {"app": app.name, "mic": final.name, "mix": mix.name if mix.exists() else final.name} if two \
        else {"mic": final.name, "mix": final.name}
    meta = wav.with_name(f"{st['base']}_meta.json")
    meta.write_text(json.dumps({
        "title": st["title"], "appName": "手动录音" if two else "线下", "trigger": "manual",
        **({} if two else {"offline": True}),
        "startedAt": st["started"].replace("+00:00", "Z"),
        "stoppedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "files": files, "micDelaySeconds": 0, "participants": [], "version": 2,
    }, ensure_ascii=False, indent=2))
    if sys.platform != "darwin":  # 没有 launchd 盯文件夹，自己起转写
        subprocess.Popen([sys.executable, "-X", "utf8", "-m", "scribe.cli", "pending"],
                         stdout=subprocess.DEVNULL, stderr=open(config.CONF.parent / "pending.log", "a"),
                         **({"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}))
    return meta


def toggle(title: str = "线下会议") -> str:
    if current():
        m = stop()
        return f"已结束线下录音{'，正在转写' if m else '（太短，已丢弃）'}"
    start(title)
    return "已开始线下录音，再按一次结束"

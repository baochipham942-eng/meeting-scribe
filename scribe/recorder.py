"""录音端（MeetingTranscriber）的开关：一键「自动录制所有会议」。

它的设置存在 macOS defaults（app.meetingtranscriber），改完要重启 App 才生效。
"""
import subprocess
import sys
import time
from pathlib import Path

DOMAIN = "app.meetingtranscriber"
APP = Path("/Applications/MeetingTranscriber.app")
# 内置识别（看窗口标题）：默认就开
NATIVE = ["watchTeams", "watchZoom", "watchWebex"]
# 不在内置名单里的会议软件，按 bundle ID 加成自定义 App（同样靠麦克风识别）
CUSTOM = {"com.electron.lark": "飞书"}  # 别的 App 先核实 bundle ID 再加
RECORDING = Path.home() / "Library/Application Support/MeetingTranscriber/recordings"


def _read(key: str) -> str:
    r = subprocess.run(["defaults", "read", DOMAIN, key], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def _bool(key: str, default: bool) -> bool:
    v = _read(key)
    return default if v == "" else v == "1"


def _installed_custom() -> dict[str, str]:
    """只加本机装了的，免得名单里一堆不存在的 App。"""
    out = {}
    for bid, name in CUSTOM.items():
        r = subprocess.run(["mdfind", f"kMDItemCFBundleIdentifier == '{bid}'"], capture_output=True, text=True)
        if r.stdout.strip():
            out[bid] = name
    return out


def _login_item() -> bool:
    r = subprocess.run(["osascript", "-e", 'tell application "System Events" to get the name of every login item'],
                       capture_output=True, text=True)
    return "MeetingTranscriber" in r.stdout


def status() -> dict:
    if sys.platform != "darwin":  # MeetingTranscriber 只有 Mac 版
        return {"installed": False, "auto_watch": False, "login_item": False, "native": False, "tencent": False,
                "wechat": False, "custom": [], "available_custom": []}
    custom = _read("watchCustomApps")
    return {
        "installed": APP.exists(),
        "auto_watch": _bool("autoWatch", False),
        "login_item": _login_item(),
        "native": all(_bool(k, True) for k in NATIVE),
        "tencent": _bool("watchTencentMeeting", False),
        "wechat": _bool("watchWeChat", False),
        "custom": [n for b, n in _installed_custom().items() if b in custom],
        "available_custom": list(_installed_custom().values()),
    }


def set_auto(on: bool, wechat: bool = False) -> dict:
    """开：开机自启 + 启动就监听 + Teams/Zoom/Webex/腾讯会议/飞书（装了的）全开；微信单独控制。
    关：关掉开机自启和启动就监听，各 App 的勾选保持不动，手动点开始监听还能用。"""
    if sys.platform != "darwin":
        raise RuntimeError("自动录会要 Mac 上的 MeetingTranscriber；Windows 用「开始录音」按钮手动录")
    if recording_now():
        raise RuntimeError("正在录会，现在改设置要重启录音 App，会把这场切断；会开完再切换")
    w = lambda k, v: subprocess.run(["defaults", "write", DOMAIN, k, "-bool", "true" if v else "false"], check=True)  # noqa: E731
    w("autoWatch", on)
    w("recordOnly", True)  # 转写交给 scribe，录音端只管录
    if on:
        for k in NATIVE + ["watchTencentMeeting"]:
            w(k, True)
        w("watchWeChat", wechat)
        subprocess.run(["defaults", "write", DOMAIN, "watchCustomApps", "-array", *_installed_custom()], check=True)
        if not _login_item():
            subprocess.run(["osascript", "-e", 'tell application "System Events" to make login item at end '
                            f'with properties {{path:"{APP}", hidden:true}}'], capture_output=True)
    else:
        subprocess.run(["osascript", "-e", 'tell application "System Events" to delete login item "MeetingTranscriber"'],
                       capture_output=True)
    restart()
    return status()


def recording_now() -> bool:
    return any(RECORDING.glob("*_recording.marker"))


def restart() -> None:
    """设置存在 defaults 里，App 只在启动时读，改完要重启。正在录就不重启，免得把会切断。"""
    if sys.platform != "darwin":
        raise RuntimeError("自动录会要 Mac 上的 MeetingTranscriber；Windows 用「开始录音」按钮手动录")
    if recording_now():
        raise RuntimeError("正在录会，现在重启录音 App 会把这场切断；会开完再切换开关")
    subprocess.run(["osascript", "-e", 'quit app "MeetingTranscriber"'], capture_output=True)
    for _ in range(20):
        if subprocess.run(["pgrep", "-x", "MeetingTranscriber"], capture_output=True).returncode != 0:
            break
        time.sleep(0.3)
    subprocess.run(["open", "-g", "-a", str(APP)])

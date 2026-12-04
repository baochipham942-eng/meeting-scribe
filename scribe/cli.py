"""scribe 命令行。"""
import argparse
import getpass
import json
import os
import sys
from pathlib import Path

from . import config, doctor, pipeline


def _pending(cfg: dict) -> None:
    todo: dict[str, pipeline.Meeting] = {}
    for m in reversed(pipeline.meetings(cfg)):  # 从早到晚：断线续录的几段依次拼到第一段上，最后整场只转写一次
        if m.status() == "失败" and m.retryable():  # 网络抖动挂的自动重试一次（11-23 上传断线挂了 11 天没人发现）
            m.f("retried").write_text(m.f("error.txt").read_text(errors="ignore"))
            todo[m.base] = m
            continue
        if m.status() != "待处理":  # 其他失败不自动重试，免得每次文件夹变动都重烧钱；网页里手动重跑
            continue
        try:
            parts = pipeline.split(cfg, m)
        except Exception as e:  # 切不开就按整段处理
            print(f"✗ 切分 {m.base}: {e}", file=sys.stderr)
            parts = [m]
        if len(parts) > 1:
            print(f"✂ {m.base} 录进了 {len(parts)} 场会，已切开")
            todo.update({p.base: p for p in parts[1:]})
        m = parts[0]  # 尾巴切掉后 meta 换了音轨文件
        if (o := pipeline.resumed_from(cfg, m)):
            if o.status() == "处理中":  # 上一段处理完写 meta.done，文件夹变动会再触发一轮
                continue
            try:
                m = pipeline.join(cfg, o, m)
                print(f"⚡ {m.base} 断线续录，已拼成一场")
            except Exception as e:
                print(f"✗ 拼接 {m.base}: {e}", file=sys.stderr)
                continue
        todo[m.base] = m
    for m in todo.values():
        if (m.stop - m.start).total_seconds() < 60:  # ponytail: 误触发/秒退的录音不转写，留「待处理」，要的话网页里手动点
            print(f"· {m.base} 不到 1 分钟，跳过自动处理")
            continue
        try:
            print(f"✓ {m.base} → {pipeline.process(cfg, m)}")
        except Exception as e:  # 一场失败不挡后面的
            print(f"✗ {m.base}: {e}", file=sys.stderr)
    pipeline.sweep(cfg)  # 搬录音走网络、几百 MB 要很久，放在转写之后，别让新会议干等（11-12 卡了一小时）


def _launch_agent(label: str, args: list[str], apply: bool, **extra) -> None:
    """生成 launchd 配置。apply=True 直接装上并启动（安装脚本用）；否则只打印命令让人自己贴。"""
    import plistlib
    import subprocess
    exe = Path(sys.argv[0]).resolve()
    log = Path.home() / f"Library/Logs/{label}.log"
    body = plistlib.dumps({"Label": label, "ProgramArguments": [str(exe), *args],
                           "EnvironmentVariables": {"PATH": f"{exe.parent}:/opt/homebrew/bin:/usr/bin:/bin"},
                           "StandardOutPath": str(log), "StandardErrorPath": str(log), **extra})
    plist = Path.home() / f"Library/LaunchAgents/{label}.plist"
    domain = f"gui/{os.getuid()}"
    if apply:
        plist.parent.mkdir(parents=True, exist_ok=True)
        import time
        subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], capture_output=True)  # 装过就先卸，重装
        plist.write_bytes(body)
        for i in range(10):  # 卸载是异步的，没退干净就 bootstrap 会报 5: Input/output error
            r = subprocess.run(["launchctl", "bootstrap", domain, str(plist)], capture_output=True, text=True)
            if r.returncode == 0:
                break
            time.sleep(1)
        else:
            raise SystemExit(f"装 {label} 失败：{r.stderr.strip()}")
        print(f"✓ 已装上 {label}")
        return
    tmp = Path(os.environ.get("TMPDIR", "/tmp")) / f"{label}.plist"
    tmp.write_bytes(body)
    print(f"plist 已生成：{tmp}\n在终端执行这一行装上（或者用 scribe install-agent --apply 直接装）：\n")
    print(f"cp '{tmp}' '{plist}' && launchctl bootstrap {domain} '{plist}'")


def _install_web_agent(apply: bool = False) -> None:
    """管理页常驻：开机自启、挂了自动拉起（KeepAlive）；MCP 也挂在它上面。"""
    if apply:  # 手动起着的管理页占着端口，launchd 那份会起不来
        import subprocess
        subprocess.run("lsof -ti tcp:8767 -sTCP:LISTEN | xargs kill", shell=True, capture_output=True)
    _launch_agent("com.meeting-scribe.web", ["web"], apply, RunAtLoad=True, KeepAlive=True)


def _install_agent(apply: bool = False) -> None:
    """录音文件夹一有新会议就自动处理。"""
    rec = config.path(config.load(), "recordings_dir")
    rec.mkdir(parents=True, exist_ok=True)
    _launch_agent("com.meeting-scribe", ["pending"], apply, WatchPaths=[str(rec)])


def _install_windows() -> None:
    """Windows：开机自启管理页（录音结束后管理页这边直接起转写，不需要盯文件夹的服务）。"""
    bat = Path(os.environ["APPDATA"]) / r"Microsoft\Windows\Start Menu\Programs\Startup\meeting-scribe.bat"
    log = config.CONF.parent / "web.log"
    log.parent.mkdir(parents=True, exist_ok=True)  # 新机器上还没有，cmd 重定向到不存在的目录会整行不跑
    bat.write_text(f'@echo off\r\nstart "" /min "{sys.executable}" -X utf8 -m scribe.cli web >> "{log}" 2>&1\r\n',
                   encoding="utf-8")
    print(f"✓ 已加到开机启动：{bat}\n现在双击它或重新登录就会在后台起管理页 http://127.0.0.1:8767")


def main() -> None:
    if sys.platform == "win32" and not sys.flags.utf8_mode:
        # Windows 默认按 GBK 读写文件，逐字稿/配置会乱码；整个进程切到 UTF-8 再跑
        import subprocess
        sys.exit(subprocess.run([sys.executable, "-X", "utf8", "-m", "scribe.cli", *sys.argv[1:]]).returncode)
    argv = ["pending" if a == "--pending" else a for a in sys.argv[1:]]  # 兼容旧 meeting-transcribe --pending
    ap = argparse.ArgumentParser(prog="scribe", description="会议录音 → 带人名的逐字稿")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("pending", help="处理录音文件夹里还没处理的会议（launchd 调这个）")
    p = sub.add_parser("process", help="处理/重新处理一场会")
    p.add_argument("meta", help="xxx_meta.json")
    p = sub.add_parser("offline", help="补线下参会人（会议室里没登会议软件的人），认人时可从中选，纪要参会人里也列出")
    p.add_argument("meta")
    p.add_argument("names", nargs="+")
    p = sub.add_parser("compare", help="和会议软件的转录比对：腾讯/飞书自动取，Teams 给录制页链接或下载的 .vtt；补断音段、列可能漏掉的话，并重出逐字稿")
    p.add_argument("meta")
    p.add_argument("source", nargs="?", help="Teams 录制页链接（SharePoint Stream）或 .vtt 文件")
    p = sub.add_parser("analyze", help="对一场会做 AI 分析（认人校对、统一词、纪要、校验）")
    p.add_argument("meta")
    p.add_argument("--premium", action="store_true", help="重要的会：用贵模型（llm.premium_models），并记住这场一直用")
    p = sub.add_parser("enroll", help="纠正一次就记住：把某标签的声音存成某人声纹并重出逐字稿")
    p.add_argument("meta")
    p.add_argument("tag", help="如 对方A")
    p.add_argument("name", help="人员名单里的写法，如 Kevin（产品）")
    p = sub.add_parser("restore", help="录音和结果丢了、只剩纪要的会，从纪要补回网页列表（只补做过 AI 分析的）")
    p.add_argument("--dry", action="store_true", help="只列出会补哪些，不写")
    sub.add_parser("doctor", help="状态自检")
    p = sub.add_parser("record", help="线下会议录音：start / stop / toggle（适合绑快捷键）")
    p.add_argument("action", choices=["start", "stop", "toggle"], nargs="?", default="toggle")
    p.add_argument("--title", default="线下会议")
    p = sub.add_parser("web", help="打开本地管理页")
    p.add_argument("--port", type=int, default=8767)
    p = sub.add_parser("set-key", help="把 key 存进钥匙串")
    p.add_argument("which", choices=list(config.KEY_NAMES))
    sub.add_parser("axsnap", help="现在读一次会议 App 窗口里的文字（排查参会人读取用）")
    sub.add_parser("fetch-model", help="下载声纹模型（约 28MB）和本机转写模型（约 840MB）")
    p = sub.add_parser("install-agent", help="开机自启：录完自动处理；--web 管理页常驻；--apply 直接装上（macOS 默认只打印命令）")
    p.add_argument("--web", action="store_true")
    p.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)
    cfg = config.load()

    if a.cmd == "pending":
        _pending(cfg)
    elif a.cmd == "process":
        print(pipeline.process(cfg, pipeline.Meeting(Path(a.meta))))
    elif a.cmd == "offline":
        m = pipeline.Meeting(Path(a.meta))
        m.meta["offline_attendees"] = list(dict.fromkeys((m.meta.get("offline_attendees") or []) + a.names))
        m.meta_path.write_text(json.dumps(m.meta, ensure_ascii=False, indent=2))
        print(pipeline.process(cfg, m))  # 只重出（沿用上次 AI 结果），要按新名单重新认人再跑 analyze
    elif a.cmd == "restore":
        from . import restore
        print("\n".join(restore.run(cfg, a.dry)) or "没有要补的会")
    elif a.cmd == "analyze":
        if a.premium:
            m = pipeline.Meeting(Path(a.meta))
            m.meta["premium"] = True
            m.meta_path.write_text(json.dumps(m.meta, ensure_ascii=False, indent=2))
        print(pipeline.process(cfg, pipeline.Meeting(Path(a.meta)), ai=True))
    elif a.cmd == "compare":
        m = pipeline.Meeting(Path(a.meta))
        if a.source and a.source.startswith("http"):
            from . import stream
            got = stream.fetch(a.source)
            print(f"取到转录：{got['name']}（{got['language']}，{got['vtt'].count('-->')} 条）")
            m.f("teams.vtt").write_text(got["vtt"])
        elif a.source:
            m.f("teams.vtt").write_text(Path(a.source).read_text())
        m.f("compare.json").unlink(missing_ok=True)  # 转录可能会后才出全，重新取
        print(pipeline.process(cfg, m))
    elif a.cmd == "enroll":
        m = pipeline.Meeting(Path(a.meta))
        pipeline.enroll_tag(cfg, m, a.tag, a.name)
        print(f"✓ 已存为「{a.name}」的声纹，重出逐字稿 → {pipeline.process(cfg, m)}")
    elif a.cmd == "record":
        from . import record
        msg = {"start": lambda: (record.start(a.title), "已开始线下录音")[1],
               "stop": lambda: "已结束，正在转写" if record.stop() else "没有在录（或太短已丢弃）",
               "toggle": lambda: record.toggle(a.title)}[a.action]()
        print(msg)
        pipeline.notify(cfg, "线下录音", msg)
    elif a.cmd == "doctor":
        for c in doctor.run(cfg):
            icon = {"ok": "✅", "warn": "⚠️", "bad": "❌"}[c["level"]]
            print(f"{icon} {c['name']}：{c['detail']}" + (f"\n   {'说明' if c['level'] == 'warn' else '修法'}：{c['fix']}" if c["fix"] else ""))
    elif a.cmd == "web":
        import uvicorn
        from . import web
        from .web import app
        web.PORT = a.port
        if sys.platform == "darwin":  # 两个都靠 MeetingTranscriber 和 macOS 辅助功能
            from . import axwatch, live
            axwatch.start()  # 管理页常驻，顺带在录音时记会议窗口文字
            live.start()  # 会中：每 2 分钟转写一段、找 @我的问题，写 _当前会议.md
        print(f"管理页：http://127.0.0.1:{a.port}")
        uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")
    elif a.cmd == "set-key":
        config.set_key(a.which, getpass.getpass(f"{config.KEY_NAMES[a.which]} key（输入不显示）："))
        print("✓ 已存进" + ("钥匙串" if sys.platform == "darwin" else "系统凭据管理器"))
    elif a.cmd == "axsnap":
        from . import axwatch
        for app_name, pid in axwatch.running().items():
            try:
                wins = axwatch.snap(pid)
            except PermissionError as e:
                sys.exit(f"{e}：系统设置 → 隐私与安全性 → 辅助功能，点 + 加入 {axwatch.BIN}")
            for w in wins:
                print(f"== {app_name} · {w['title']}（{len(w['items'])} 项）")
                for role, text in w["items"][:60]:
                    print(f"   {role:16} {text[:100]}")
    elif a.cmd == "fetch-model":
        from . import local_asr
        local_asr.fetch(cfg)
        for x in local_asr.items(cfg):
            print(f"{'✓' if x['ok'] else '✗'} {x['name']}：{x['dest']}")
    elif a.cmd == "install-agent":
        if sys.platform == "win32":
            _install_windows()
        else:
            _install_web_agent(a.apply) if a.web else _install_agent(a.apply)


if __name__ == "__main__":
    main()

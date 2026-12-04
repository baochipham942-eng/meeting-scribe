"""状态自检：每项给 ok / 说明 / 修法。网页「状态」页和 scribe doctor 共用。"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import config, pipeline, recorder

APP = Path("/Applications/MeetingTranscriber.app")


def _check(name: str, ok: bool, detail: str, fix: str = "", warn: bool = False) -> dict:
    """warn：还没法判断对错（比如权限刚开、要等下一场会验证），不算故障。"""
    level = "ok" if ok else ("warn" if warn else "bad")
    return {"name": name, "ok": ok, "level": level, "detail": detail, "fix": "" if ok else fix}


def _key(cfg: dict, name: str, url: str, params: dict | None = None) -> dict:
    title = config.KEY_NAMES[name]
    key = config.get_key(name)
    if not key:
        return _check(title, False, "未配置", "「开始使用」页填公司 WorkBuddy 密钥；或在「设置」页填其他兼容 OpenAI 的接口 key"
                      if name == "llm" else "「设置」页填入 key")
    try:
        r = pipeline.http(cfg).get(url, params=params, headers={"Authorization": f"Bearer {key}"}, timeout=15)
    except Exception as e:
        return _check(title, False, f"连不上：{e}", "检查网络；国内服务默认直连，不走系统代理")
    ok = r.status_code == 200
    return _check(title, ok, f"可用（…{key[-4:]}）" if ok else f"HTTP {r.status_code}",
                  "key 失效或欠费，去控制台换一把填进「设置」")


def _deepseek_balance(cfg: dict) -> dict:
    """会中提问和 @我 走 DeepSeek flash，余额见底就全挂（10-27 出过 402）。"""
    key = config.get_key("llm")
    if not key or "deepseek" not in cfg["llm"]["base_url"]:
        return _check("DeepSeek 余额（会中用）", False, "没配 DeepSeek key", "「设置」页填 AI 校对 key", warn=True)
    try:
        r = pipeline.http(cfg).get("https://api.deepseek.com/user/balance", headers={"Authorization": f"Bearer {key}"}, timeout=15)
        bal = float(r.json()["balance_infos"][0]["total_balance"])
    except Exception as e:
        return _check("DeepSeek 余额（会中用）", False, f"查不到：{str(e)[:80]}", "检查 key 和网络", warn=True)
    return _check("DeepSeek 余额（会中用）", bal >= 2, f"¥{bal:.2f}", "低于 2 元，去 platform.deepseek.com 充值")


def _latest_teams(cfg: dict):
    for m in pipeline.meetings(cfg):
        if "Teams" in m.meta.get("appName", ""):
            return m
    return None


def _windows_checks() -> list[dict]:
    out = []
    try:
        import soundcard as sc
        mic, spk = sc.default_microphone(), sc.default_speaker()
        out.append(_check("录音设备", True, f"麦克风：{mic.name}；系统声音：{spk.name}"))
    except Exception as e:
        out.append(_check("录音设备", False, f"读不到：{str(e)[:100]}",
                          "插好耳机/麦克风；设置 → 隐私和安全性 → 麦克风，允许桌面应用访问"))
    bat = Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs\Startup\meeting-scribe.bat"
    out.append(_check("开机启动管理页", bat.exists(), "已安装" if bat.exists() else "未安装",
                      "终端执行 scribe install-agent", warn=True))
    return out


def run(cfg: dict) -> list[dict]:
    out = [
    ]
    if pipeline.local_engine(cfg):
        from . import local_asr
        miss = local_asr.missing(cfg, cfg["asr"].get("local_model", "qwen3-asr"))
        out.append(_check("本机转写模型", not miss, f"{cfg['asr'].get('local_model', 'qwen3-asr')}，录音不出电脑" if not miss
                          else "未下载：" + "、".join(Path(x).name for x in miss), "scribe fetch-model（约 840MB）"))
    else:
        out.append(_key(cfg, "asr", f"{pipeline.DASHSCOPE}/uploads", {"action": "getPolicy", "model": cfg["asr"]["model"]}))
    if pipeline.company(cfg):
        out.append(_check("AI 分析", True, "公司模式：只走公司 WorkBuddy（会中截图不读）"))
    elif cfg["llm"]["enabled"]:
        out.append(_key(cfg, "llm", f"{cfg['llm']['base_url'].rstrip('/')}/models"))
    try:
        ff = config.ffmpeg()
        out.append(_check("ffmpeg", True, ff))
    except Exception as e:
        out.append(_check("ffmpeg", False, str(e)[:100], "重新安装：uv sync"))

    if cfg["asr"]["hotwords"]:
        st = config.hotwords_state()
        n = len(pipeline.hotword_list(cfg))
        synced = json.loads(st.read_text()).get("count") if st.exists() else None
        out.append(_check("热词表", True, f"{n} 个（人员名单 + 词表的标准写法）"
                          + (f"，上次同步 {synced} 个" if synced is not None else "，下次转写时自动同步")))

    if cfg["voice"]["enabled"]:
        mp = pipeline.voice_model(cfg)
        out.append(_check("声纹模型", mp.exists(),
                          f"{mp}（{mp.stat().st_size // 2**20} MB）" if mp.exists() else "未下载",
                          f"scribe fetch-model（或手动下载 {pipeline.VOICE_MODEL_URL} 到 {mp}）"))
    else:
        out.append(_check("声纹识别", True, "已关闭（「设置」可开启）"))

    if sys.platform == "darwin":
        out.append(_check("录音 App（MeetingTranscriber）", APP.exists(), "已安装" if APP.exists() else "未安装",
                          "brew tap pasrom/meeting-transcriber && brew install --cask meeting-transcriber"))
        running = subprocess.run(["pgrep", "-x", "MeetingTranscriber"], capture_output=True).returncode == 0
        out.append(_check("录音 App 运行中", running, "运行中" if running else "没在运行",
                          "open -a MeetingTranscriber（建议加进登录项）"))
        rs = recorder.status()
        auto = rs["auto_watch"] and rs["login_item"]
        out.append(_check("自动录制所有会议", auto, "已开：开机自启、自动监听" if auto else
                          ("没有开机自启" if not rs["login_item"] else "") + ("；" if not rs["login_item"] and not rs["auto_watch"] else "")
                          + ("启动后不会自动监听" if not rs["auto_watch"] else ""),
                          "「设置 → 录音」打开「自动录制所有会议」，不然重启电脑后会议不会被录", warn=True))
        ro = subprocess.run(["defaults", "read", "app.meetingtranscriber", "recordOnly"],
                            capture_output=True, text=True).stdout.strip() == "1"
        out.append(_check("只录音模式", ro, "已开启" if ro else "未开启（App 会自己转写，和本工具重复）",
                          "defaults write app.meetingtranscriber recordOnly -bool true，然后重启录音 App"))

        m = _latest_teams(cfg)
        if m is None:
            out.append(_check("Teams 参会人读取", True, "还没录过 Teams 会，录一场后再看"))
        else:
            n = len(m.meta.get("participants") or [])
            # 每次自检都看最近一场 Teams 会：开了权限后，下一场会录完这里自动变绿
            out.append(_check("Teams 参会人读取", n > 0, f"最近一场 Teams 会读到 {n} 人（{m.start:%m-%d %H:%M}）",
                              "录音 App 只在会议开始那一刻读一次、且要开着「参与者」面板才读得到，基本拿不到；"
                              "改由下面的「会议窗口读取」在会中记名字", warn=True))
        from . import axwatch
        err = axwatch.status["error"] or axwatch.status["wake"] or axwatch.status["shot"]  # 唤醒失败时窗口照样在写，只是全空
        out.append(_check("会议窗口读取（参会人/谁在说话）", not err, err or f"正常（{axwatch.status['state']}）",
                          f"系统设置 → 隐私与安全性 → 辅助功能，点 + 加入 {axwatch.BIN} 和管理页服务用的 Python（{sys.executable}），"
                          "再执行 launchctl kickstart -k gui/$(id -u)/com.meeting-scribe.web", warn=True))

    else:
        out += _windows_checks()
    rec = config.path(cfg, "recordings_dir")
    out.append(_check("录音文件夹", rec.exists(), str(rec), "先用录音 App 录一场，或在「设置」改路径"))
    od = config.out_dir(cfg)
    writable = os.access(od if od.exists() else od.parent, os.W_OK)
    out.append(_check("逐字稿输出文件夹", writable, str(od), "在「设置」换一个有写权限的文件夹"))

    if sys.platform == "darwin":
        # 标签名由安装方式决定（install-agent 是 com.meeting-scribe），按关键字认
        jobs = subprocess.run(["launchctl", "list"], capture_output=True, text=True).stdout.splitlines()
        loaded = [ln.split()[-1] for ln in jobs if "meeting-scribe" in ln or "meeting-transcribe" in ln]
        out.append(_check("录完自动处理（launchd）", bool(loaded), f"已加载 {loaded[0]}" if loaded else "未安装",
                          "终端执行 scribe install-agent，按提示装一次"))

    if not pipeline.company(cfg):
        out.append(_deepseek_balance(cfg))

    failed = [x.base for x in pipeline.meetings(cfg) if x.status() == "失败"]
    out.append(_check("处理失败的会议", not failed, "无" if not failed else f"{len(failed)} 场：{'、'.join(failed[:3])}",
                      "「会议」页点开看错误，修好后点「重新处理」"))
    return out


"""配置：~/.config/meeting-scribe/config.json；key 存系统凭据库（macOS 钥匙串 / Windows 凭据管理器），不落盘。"""
import copy
import json
import os
import subprocess
import sys
from pathlib import Path

CONF = Path.home() / ".config/meeting-scribe/config.json"
KEYCHAIN = "meeting-scribe"
KEY_NAMES = {"asr": "转写 key（阿里云百炼）", "llm": "AI 校对 key（DeepSeek 等）",
             "workbuddy": "公司 WorkBuddy 访问密钥（ck_ 开头，AI 分析走公司账号；不填就用本机 codebuddy 登录态）",
             "tencent": "腾讯会议令牌（meeting.tencent.com/ai-skill.html，拿元宝纪要里的发言人）"}

DEFAULTS = {
    "me_name": "我",  # 你自己的名字，麦克风主讲人
    "context": "",  # 团队/业务背景，帮 AI 认人，例：「XX 公司数字化团队，常聊订单、会员」
    "recordings_dir": "~/Downloads/MeetingTranscriber/recordings",
    "output_dir": "~/MeetingScribe/会议逐字稿",  # 别放 ~/Documents、~/Desktop：开了 iCloud 同步会被换成占位文件，后台服务读到 EDEADLK
    # engine：local=本机转写（默认，录音不出电脑，一小时会约 10 分钟出结果）；bailian=阿里云百炼（快，带热词，录音要上传）
    "asr": {"engine": "local", "local_model": "qwen3-asr", "model": "paraformer-v2", "languages": ["zh", "en"], "hotwords": True},
    # 领域词库（输出目录 _词库/ 下的 md），按顺序排热词优先级；热词总共 500 个名额，人名和确认过的名词永远排最前
    "wordbanks": [],  # 启用的领域词库（_词库/<名字>.md）
    # 组织规则（都可空）：Teams 名字带 (extern) 的算哪家公司；参会人分组时哪几家排前面；纪要里替哪些人推测「负责产品」
    "extern_company": "",
    "company_order": [],
    "owner_scope": "",
    # auto=False：默认只转写（声纹认人照跑，本机算不花钱），重要会议在网页上点「AI 分析」才调 AI
    "llm": {"enabled": True, "auto": False, "base_url": "https://api.deepseek.com", "model": "deepseek-v4-pro",
            "vision_model": "deepseek-flash",
            # 走 CodeBuddy/公司 WorkBuddy 时按顺序试的模型：免费的在前（12-04 公司密钥实测 hy4flash-free 积分 0）
            "models": ["hy4flash-free", "deepseek-v4.1-flash"]},  # 读截图：v4-pro 不收图，flash 要原图才抄得准
    # 声纹默认关：属于敏感个人信息（生物识别），要用的人自己在设置里打开并取得被收录人同意
    "voice": {"enabled": False, "dir": "~/.meeting-voice", "strong": 0.6, "weak": 0.45,  # 逐句中位数尺度，见 pipeline.seg_sim：同设备两人实测 0.55~0.56，同一人跨场 0.61~0.83
              "same": 0.6, "keep": 10, "auto_enroll": True,
              # 同场声音很像的标签并成一个人（ASR 常把一个人拆成几个标签，实测 0.75~0.85）；
              # 几个人共用一台会议室设备时可能误并，那种会在设置里关掉
              "merge": True, "merge_at": 0.6},
    # 录音存储：转写完把 wav 压成 m4a（约 1/10 大小）；超过 keep_days 天的录音删掉（逐字稿、纪要、声纹都保留）
    # archive：rsync 目标（host:/path 或本地路径），配了就把到期录音搬过去而不是删
    "storage": {"compress": True, "keep_days": 30, "archive": ""},
    "notify": True,  # 转写完 / AI 分析完 / 失败时发 macOS 系统通知
    # 会议提炼：结论/议题/已定/待办/待确认/需求点/分歧 + 对照之前几场会的未完事项
    "summary": {"enabled": True, "history": 5, "history_days": 30},
    # 百炼/DeepSeek 都在国内，默认直连；经本机代理传大文件会被 reset
    "use_system_proxy": False,
}


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load() -> dict:
    user = json.loads(CONF.read_text()) if CONF.exists() else {}
    return _merge(DEFAULTS, user)


def save(cfg: dict) -> None:
    CONF.parent.mkdir(parents=True, exist_ok=True)
    CONF.write_text(json.dumps(cfg, ensure_ascii=False, indent=2))


def path(cfg: dict, key: str) -> Path:
    return Path(os.path.expanduser(cfg[key]))


def out_dir(cfg: dict) -> Path:
    return path(cfg, "output_dir")


def people_file(cfg: dict) -> Path:
    return out_dir(cfg) / "_人名.md"


def org_file(cfg: dict) -> Path:
    return out_dir(cfg) / "_组织.md"


def wordbank_dir(cfg: dict) -> Path:
    return out_dir(cfg) / "_词库"


def terms_file(cfg: dict) -> Path:
    return out_dir(cfg) / "_名词.md"


def glossary_file(cfg: dict) -> Path:
    return out_dir(cfg) / "_词表.md"


def hotwords_state() -> Path:
    return CONF.parent / "hotwords.json"


def voice_dir(cfg: dict) -> Path:
    return Path(os.path.expanduser(cfg["voice"]["dir"]))


def ffmpeg() -> str:
    """系统装了 ffmpeg 就用系统的，没装用 imageio-ffmpeg 自带的（装库时一起下来，用户不用单独装）。"""
    import shutil
    if exe := shutil.which("ffmpeg"):
        return exe
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def get_key(name: str) -> str:
    """环境变量 MEETING_SCRIBE_<NAME>_KEY 优先，其次钥匙串。"""
    if k := os.environ.get(f"MEETING_SCRIBE_{name.upper()}_KEY"):
        return k
    if sys.platform != "darwin":
        import keyring
        return keyring.get_password(KEYCHAIN, name) or ""
    r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN, "-a", name, "-w"],
                       capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def set_key(name: str, value: str) -> None:
    if sys.platform != "darwin":
        import keyring
        return keyring.set_password(KEYCHAIN, name, value)
    # ponytail: key 会短暂出现在 security 的进程参数里，本机单用户可接受；多用户机器改走 stdin 方案
    subprocess.run(["security", "add-generic-password", "-U", "-s", KEYCHAIN, "-a", name, "-w", value],
                   check=True, capture_output=True)

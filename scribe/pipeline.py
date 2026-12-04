"""一场会的处理流水线：两条音轨转写 → 声纹比对 → AI 认人 + 同词归一 → Markdown 逐字稿。"""
import hashlib
import shutil
import json
import re
import os
import subprocess
import sys
import tempfile
import time
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import numpy as np
import requests
from urllib3.util.retry import Retry

from . import config, store

DASHSCOPE = "https://dashscope.aliyuncs.com/api/v1"


def http(cfg: dict) -> requests.Session:
    s = requests.Session()
    s.trust_env = cfg["use_system_proxy"]
    # 网络抖一下别整场挂（10-28 早会：轮询转写结果时读超时 30 秒就判失败，失败的又不自动重试）
    # ponytail: 只重试 GET（urllib3 默认不重试 POST），提交转写任务的 POST 重发会重复扣费
    s.mount("https://", requests.adapters.HTTPAdapter(max_retries=Retry(
        total=5, backoff_factor=2, status_forcelist=[429, 500, 502, 503, 504])))
    return s


# ---------- 一场会的文件 ----------

class Meeting:
    """录音目录里以 <base>_meta.json 为准的一场会，其余产物按同一个 base 命名。"""

    def __init__(self, meta_path: Path):
        self.meta_path = Path(meta_path)
        self.dir = self.meta_path.parent
        self.base = self.meta_path.name.removesuffix("_meta.json")
        self.meta = json.loads(self.meta_path.read_text())
        t = clean_title(self.meta.get("title", ""), self.meta.get("appName", ""))
        if t != self.meta.get("title"):  # 原窗口名留在 raw_title，compact 回写 meta 时一起落盘
            self.meta.setdefault("raw_title", self.meta.get("title", ""))
            self.meta["title"] = t

    def f(self, suffix: str) -> Path:
        return self.dir / f"{self.base}_{suffix}"

    @property
    def start(self) -> datetime:
        return datetime.fromisoformat(self.meta["startedAt"].replace("Z", "+00:00")).astimezone()

    @property
    def attendees(self) -> list[str]:
        """会议软件给的名单 + 手动补的线下参会人（meta.offline_attendees，在会议室里没登会议软件的人）。
        别用 meta.offline：那是「线下会议」标记，会跳过去漏音。"""
        on = self.meta.get("participants") or []
        return on + [x for x in self.meta.get("offline_attendees") or [] if x not in on]

    @property
    def stop(self) -> datetime:
        return datetime.fromisoformat(self.meta["stoppedAt"].replace("Z", "+00:00")).astimezone()

    @property
    def minutes(self) -> int:
        return round((self.stop - self.start).total_seconds() / 60)

    def wav(self, track: str) -> Path | None:
        name = self.meta.get("files", {}).get(track)
        if not name:
            return None
        p = self.dir / name
        # 10-29：处理刚写完 .done 还在压缩时点分析，分析拿着旧 meta 写回，wav 名盖掉了 m4a 名
        return p if p.exists() or not p.with_suffix(".m4a").exists() else p.with_suffix(".m4a")

    def status(self) -> str:
        if self.f("meta.running").exists():
            return "处理中"
        if self.f("meta.done").exists():
            return "已完成"
        if self.f("error.txt").exists():
            return "失败"
        return "待处理"

    def retryable(self) -> bool:
        """失败原因是网络抖动（断线、超时、网关错误）且没自动重试过：值得再跑一次。只试一次，别反复烧钱。"""
        err = self.f("error.txt")
        return (err.exists() and not self.f("retried").exists()
                and bool(re.search(r"connection|broken pipe|timed? ?out|remote ?disconnected|max retries|"
                                   r"temporar|\b50[234]\b|network|ssl", err.read_text(errors="ignore"), re.I)))

    def transcript_path(self) -> Path | None:
        d = self.f("meta.done")
        return Path(d.read_text().strip()) if d.exists() else None


# Teams 窗口名不一定是会议名：会中切到别的页签就抓成「SharePoint」之类
# ponytail: 已知页签名单，见到新的再补
NOT_MEETING = {"sharepoint", "microsoft teams", "teams", "chat", "calendar", "activity", "files", "apps",
               "聊天", "日历", "活动", "文件", "应用", "团队",
               "腾讯会议", "tencent meeting", "voov meeting", "全部会议"}  # 腾讯会议主窗口（首页/日程卡）标题就是 App 名，11-05 被当成会议名


CHROME = {"meeting compact view"}


def clean_title(title: str, app: str = "") -> str:
    """「会议名 | 公司名 | 邮箱」只留会议名；抓到的是页签名就退回「<App> 会议」。"""
    parts = [p.strip() for p in title.split("|")]
    if parts and parts[0].lower() in CHROME:  # 会议小窗：「Meeting compact view | Team DSU | …」
        parts = parts[1:]
    if len(parts) > 1 and any("@" in p for p in parts):
        parts = [parts[0]]
    if parts and parts[0].lower() == "meeting join":  # 入会预览窗口：「Meeting join | Microsoft Teams meeting」
        parts = []
    t = " | ".join(p for p in parts if p)
    if t.lower() in NOT_MEETING or not t:
        return f"{app or '线上'} 会议"
    return t


def meetings(cfg: dict) -> list[Meeting]:
    return [Meeting(p) for p in sorted(config.path(cfg, "recordings_dir").glob("*_meta.json"), reverse=True)]


# ---------- 断线重连：录音 App 每断一次就另起一段录音 ----------

# ponytail: 断线重连多在几十秒内（10-28 活动预算 Review 两次是 13 秒、93 秒）；同软件同会议名 5 分钟内续上才算同一场
JOIN_GAP = 300


def _title(m: Meeting) -> str:
    from . import tiles
    return clean_title(tiles.title(m) or m.meta.get("title", ""), m.meta.get("appName", ""))


def resumed_from(cfg: dict, m: Meeting) -> Meeting | None:
    """m 是哪一段的断线续录：同一会议软件、同一会议名、上一段停录后 JOIN_GAP 秒内又开录。"""
    t = _title(m)
    for o in meetings(cfg):
        gap = (m.start - o.stop).total_seconds()
        if (o.base != m.base and o.start < m.start and -5 <= gap <= JOIN_GAP
                and o.meta.get("appName") == m.meta.get("appName") and _title(o) == t):
            return o
    return None


def join(cfg: dict, o: Meeting, m: Meeting) -> Meeting:
    """把续录的 m 拼到 o 后面，之后按一整场重新转写、认人、出一份纪要。

    音轨按真实时间对齐（断线那段补静音），会议窗口探针、截图都按绝对时间，拼上就能用。
    m 的 meta 改名 _meta.joined.json（列表里不再出现）；各段原录音留着，记在 meta.segments。"""
    off = (m.start - o.start).total_seconds()
    d0 = o.meta.get("micDelaySeconds", 0.0)
    segs = o.meta.setdefault("segments", [{"base": o.base, "at": 0, "files": dict(o.meta["files"])}])
    segs.append({"base": m.base, "at": round(off), "gap": round((m.start - o.stop).total_seconds()),
                 "files": dict(m.meta["files"])})
    files = {}
    for track in ("app", "mic", "mix"):
        a, b = o.wav(track), m.wav(track)
        if not (a and a.exists()):
            continue
        pa = pcm16k(a)
        pb = pcm16k(b) if b and b.exists() else np.zeros(0, np.int16)
        # mic 轨的时间轴是 app + micDelaySeconds，两段的延迟不同，按第一段的延迟对齐
        i = int(16000 * (off + (m.meta.get("micDelaySeconds", 0.0) - d0 if track == "mic" else 0)))
        out = np.zeros(max(len(pa), i + len(pb)), np.int16)
        out[:len(pa)] = pa
        out[i:i + len(pb)] = pb
        files[track] = f"{o.base}_{track}_all.wav"
        with wave.open(str(o.dir / files[track]), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)  # noqa: E702
            w.writeframes(out.tobytes())
    o.meta["files"] = files
    o.meta["stoppedAt"] = m.meta["stoppedAt"]
    o.meta["participants"] = (o.meta.get("participants") or []) + [
        p for p in m.meta.get("participants") or [] if p not in (o.meta.get("participants") or [])]
    o.meta_path.write_text(json.dumps(o.meta, ensure_ascii=False, indent=2))

    if m.f("ax.jsonl").exists():
        with o.f("ax.jsonl").open("a") as fh:
            fh.write(m.f("ax.jsonl").read_text())
    # 拼完说话人标签全变了：旧的转写/声纹/认人结果作废（改名留底，不删）
    for suf in ("asr.json", "voice.json", "tencent.json", "result.json", "manual.json", "manual_lines.json"):
        if o.f(suf).exists():
            o.f(suf).rename(o.f(suf.replace(".json", ".before-join.json")))
    from . import shots
    src, dst = shots.folder(cfg, m), shots.folder(cfg, o)
    if src.exists():
        dst.mkdir(parents=True, exist_ok=True)
        for p in src.iterdir():
            p.rename(dst / p.name)
        src.rmdir()
    if (t := m.transcript_path()) and t.exists():
        t.unlink()
    m.f("meta.done").unlink(missing_ok=True)
    m.meta["joined_into"] = o.base
    m.meta_path.rename(m.f("meta.joined.json")).write_text(json.dumps(m.meta, ensure_ascii=False, indent=2))
    return Meeting(o.meta_path)


# ---------- 一段录音里录了不止一场：散会后入会预览窗口让录音 App 接着录 ----------

MIN_SPAN = 60  # 秒。短于这个的窗口段当闪烁，不单独成会
TAIL_PAD = 10  # 秒。会议窗口消失后多留一点，散会道别不被切掉


def meeting_spans(m: Meeting) -> list[list]:
    """会议窗口探针里每场会出现的时段：[[会议名, 起秒, 止秒], …]（相对录音开始）。
    探针只在窗口变化时记一行，某一行里没有这场的窗口 = 它从这一刻起消失；入会预览窗口探针本来就不记。"""
    f = m.f("ax.jsonl")
    if not f.exists():
        return []
    t0, app, spans, cur = m.start.timestamp(), m.meta.get("appName", ""), [], None
    for line in f.open():
        r = json.loads(line)
        t = r["t"] - t0
        names = {clean_title(w["title"], app) for w in r["windows"]} - {f"{app or '线上'} 会议"}
        if cur and cur[0] not in names:
            cur[2], cur = t, None
        if not cur and names:
            name = next(iter(names))  # ponytail: 同一时刻开着两场会的窗口不考虑
            if spans and spans[-1][0] == name and t - spans[-1][2] <= JOIN_GAP:  # 窗口一闪又回来（切小窗、重连）
                cur = spans[-1]
            else:
                cur = [name, t, t]
                spans.append(cur)
    if cur:
        cur[2] = (m.stop - m.start).total_seconds()
    # 窗口来回闪的短段不算一场会（11-05 腾讯会议两个窗口名交替，一场切成 652 段 2 秒的会）：并进相邻段，同名相邻再合并
    keep = [s for s in spans if s[2] - s[1] >= MIN_SPAN] or spans[:1]
    out = []
    for s in keep:
        if out and out[-1][0] == s[0]:
            out[-1][2] = s[2]
        else:
            out.append(s)
    return out


def split(cfg: dict, m: Meeting) -> list[Meeting]:
    """10-29 Pre-refinement 散会后 Teams 弹出下一场会的入会预览，录音 App 当成还在开会接着录：
    - 最后一场会的窗口消失后还录了 1 分钟以上 → 尾巴切掉；
    - 录音里出现第二场会（换了会议名）→ 从前一场散会处切开，后面另起一场（新 base），各出各的纪要。
    只在转写前做，原录音留着（meta.uncut，到期跟着清）。返回切完的各场。"""
    if m.meta.get("segments") or m.meta.get("uncut") or m.f("asr.json").exists():
        return [m]
    spans = meeting_spans(m)
    total = (m.stop - m.start).total_seconds()
    if not spans or (len(spans) == 1 and total - spans[0][2] <= 60):
        return [m]
    cuts = [min(total, s[2] + TAIL_PAD) for s in spans]  # 每场从上一场散会处开始，到自己散会 + TAIL_PAD
    starts = [0.0] + cuts[:-1]
    pcm = {tr: pcm16k(p) for tr in ("app", "mic", "mix") if (p := m.wav(tr)) and p.exists()}
    ax = [json.loads(x) for x in m.f("ax.jsonl").open()]
    out = []
    for i, ((name, _, _), a, b) in enumerate(zip(spans, starts, cuts)):
        base = m.base if i == 0 else (m.start + timedelta(seconds=a)).strftime("%Y%m%d_%H%M%S")
        meta = dict(m.meta)
        meta.update(startedAt=(m.start + timedelta(seconds=a)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    stoppedAt=(m.start + timedelta(seconds=b)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    title=name, files={})
        if i == 0:
            meta["uncut"] = list(m.meta["files"].values())
        else:
            meta.update(split_from=m.base, participants=[])
        for tr, x in pcm.items():
            meta["files"][tr] = f"{base}_{tr}_cut.wav"
            with wave.open(str(m.dir / meta["files"][tr]), "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)  # noqa: E702
                w.writeframes(x[int(a * 16000):int(b * 16000)].tobytes())
        t0, t1 = m.start.timestamp() + a, m.start.timestamp() + b
        rows = [r for r in ax if t0 <= r["t"] < t1]
        mp = m.dir / f"{base}_meta.json"
        if i:
            (m.dir / f"{base}_ax.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
        mp.write_text(json.dumps(meta, ensure_ascii=False, indent=2))
        out.append(Meeting(mp))
    m.f("ax.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in ax if r["t"] < m.start.timestamp() + cuts[0]))
    return out


# ---------- 转写（百炼 Paraformer 录音文件识别） ----------

def _compress(wav: Path, tmp: Path) -> Path:
    # ponytail: 16k 单声道 32kbps mp3，一小时约 14MB；wav 原样传要 115MB
    out = tmp / (wav.stem + ".mp3")
    subprocess.run([config.ffmpeg(), "-loglevel", "error", "-y", "-i", str(wav),
                    "-ac", "1", "-ar", "16000", "-b:a", "32k", str(out)], check=True)
    return out


def _upload(cfg: dict, key: str, path: Path) -> str:
    # 百炼临时存储，48 小时后自动清理
    s = http(cfg)
    r = s.get(f"{DASHSCOPE}/uploads", params={"action": "getPolicy", "model": cfg["asr"]["model"]},
              headers={"Authorization": f"Bearer {key}"}, timeout=30)
    r.raise_for_status()
    p = r.json()["data"]
    obj = f"{p['upload_dir']}/{path.name}"
    with path.open("rb") as fh:
        r = s.post(p["upload_host"], timeout=600, files={
            "OSSAccessKeyId": (None, p["oss_access_key_id"]),
            "Signature": (None, p["signature"]),
            "policy": (None, p["policy"]),
            "x-oss-object-acl": (None, p["x_oss_object_acl"]),
            "x-oss-forbid-overwrite": (None, p["x_oss_forbid_overwrite"]),
            "key": (None, obj),
            "success_action_status": (None, "200"),
            "file": (path.name, fh),
        })
    r.raise_for_status()
    return f"oss://{obj}"


def _transcribe(cfg: dict, key: str, url: str, vocab: str | None = None) -> list[dict]:
    s = http(cfg)
    h = {"Authorization": f"Bearer {key}", "Content-Type": "application/json",
         "X-DashScope-Async": "enable", "X-DashScope-OssResourceResolve": "enable"}
    r = s.post(f"{DASHSCOPE}/services/audio/asr/transcription", headers=h, timeout=30, json={
        "model": cfg["asr"]["model"], "input": {"file_urls": [url]},
        "parameters": {"language_hints": cfg["asr"]["languages"], "diarization_enabled": True,
                       **({"vocabulary_id": vocab} if vocab else {})}})
    r.raise_for_status()
    task = r.json()["output"]["task_id"]
    while True:
        time.sleep(5)
        out = s.get(f"{DASHSCOPE}/tasks/{task}", headers={"Authorization": f"Bearer {key}"},
                    timeout=30).json()["output"]
        if out["task_status"] in ("SUCCEEDED", "FAILED"):
            break
    if out.get("code") == "SUCCESS_WITH_NO_VALID_FRAGMENT":  # 整段没人说话（静音/误触），不算失败
        return []
    res = out.get("results", [{}])[0]
    if res.get("subtask_status") != "SUCCEEDED":
        raise RuntimeError(f"转写失败: {json.dumps(out, ensure_ascii=False)[:500]}")
    data = s.get(res["transcription_url"], timeout=60).json()
    return data["transcripts"][0]["sentences"] if data.get("transcripts") else []


# ---------- 热词：人员名单 + 词表的标准写法，同步成百炼热词表，从源头少转错 ----------

HOTWORD_CAP = 500  # 百炼 Paraformer 单个热词表上限


def hotword_list(cfg: dict) -> list[dict]:
    """只收标准写法，别名/误写是要纠正的对象，不能拿来加权。
    优先级：人名 → 确认过的名词 → 会上统一过的词（权重 4）→ 领域词库按设置顺序（权重 3，泛一些，压低防误伤）。"""
    _, rows = store.people(cfg)
    words = [(r[0].split("（")[0].strip(), 4) for r in rows if r and r[0]]
    words += [(w, 4) for w in store.glossary(cfg)]
    words += [(w, 4) for w in store.known_terms(cfg)]
    banks = store.wordbanks(cfg)
    for name in cfg.get("wordbanks", []):
        words += [(w, 3) for w in banks.get(name, [])]
    out, seen = [], set()
    for w, weight in words:
        ascii_ = w.isascii()
        # 百炼限制：含中文 ≤15 字；纯英文 ≤7 个词
        if not w or w in seen or (len(w) > 15 if not ascii_ else len(w.split()) > 7) or w in ("?", "—"):
            continue
        seen.add(w)
        out.append({"text": w, "weight": weight, "lang": "en" if ascii_ else "zh"})
    return out[:HOTWORD_CAP]


def sync_hotwords(cfg: dict, key: str) -> str | None:
    """热词有变化才调接口；返回 vocabulary_id。失败不挡转写。"""
    words = hotword_list(cfg)
    if not words or not cfg["asr"]["hotwords"]:
        return None
    st_path = config.hotwords_state()
    st = json.loads(st_path.read_text()) if st_path.exists() else {}
    # 热词表绑定转写模型（target_model），换模型要重建；hash() 每进程随机，不能用
    digest = hashlib.sha1(json.dumps([cfg["asr"]["model"], words], ensure_ascii=False).encode()).hexdigest()
    if st.get("vocabulary_id") and st.get("digest") == digest:
        return st["vocabulary_id"]
    same_model = st.get("model") == cfg["asr"]["model"]
    inp = ({"action": "update_vocabulary", "vocabulary_id": st["vocabulary_id"]} if st.get("vocabulary_id") and same_model
           else {"action": "create_vocabulary", "target_model": cfg["asr"]["model"], "prefix": "scribe"})
    r = http(cfg).post(f"{DASHSCOPE}/services/audio/asr/customization", timeout=30,
                       headers={"Authorization": f"Bearer {key}"},
                       json={"model": "speech-biasing", "input": {**inp, "vocabulary": words}})
    r.raise_for_status()
    vid = r.json()["output"].get("vocabulary_id") or st["vocabulary_id"]  # update 不回 id，沿用原来的
    if st.get("vocabulary_id") and vid != st["vocabulary_id"]:  # 换模型新建了表：删旧表（账号最多 10 张）
        http(cfg).post(f"{DASHSCOPE}/services/audio/asr/customization", timeout=30,
                       headers={"Authorization": f"Bearer {key}"},
                       json={"model": "speech-biasing", "input": {"action": "delete_vocabulary",
                                                                  "vocabulary_id": st["vocabulary_id"]}})
    st_path.parent.mkdir(parents=True, exist_ok=True)
    st_path.write_text(json.dumps({"vocabulary_id": vid, "digest": digest, "count": len(words), "model": cfg["asr"]["model"]}))
    return vid


MUMBLE = "听不清"
MIN_PERSON_MS = 30000  # ponytail: 一个说话人整场合计不到 30 秒就不当一个人（10-27 MA 会「现场同事B」9 句零碎共 28 秒）；真有人只说了一两句会被并进「听不清」，手标可救回


def label(sentences: list[dict], track: str, prefix: str, main: str | None) -> list[dict]:
    """speaker_id → 标签。麦克风音轨里说话最多的是「我」，其余是现场同事。"""
    dur: dict[int, int] = {}
    for s in sentences:
        sid = s.get("speaker_id", 0)
        dur[sid] = dur.get(sid, 0) + s["end_time"] - s["begin_time"]
    total = sum(dur.values()) or 1
    names: dict[int, str] = {}
    for i, sid in enumerate(sorted(dur, key=dur.get, reverse=True)):
        if main and (i == 0 or dur[sid] / total < 0.15):
            # ponytail: 「嗯/好的」这类短附和常被拆成别人，占比 <15% 的并回「我」；
            # 身边同事真插话很少时也会被并进来，靠声纹兜
            names[sid] = main
        elif dur[sid] < MIN_PERSON_MS:  # 转写把几句零碎（「石头石头画」「这还有个还有」）单聚一类，不算一个人
            names[sid] = MUMBLE
        else:
            names[sid] = f"{prefix}{chr(65 + len(set(names.values()) - {main, MUMBLE}))}"
    return [{"t": s["begin_time"] / 1000, "who": names[s.get("speaker_id", 0)], "text": s["text"],
             "track": track, "a": s["begin_time"] / 1000, "b": s["end_time"] / 1000}
            for s in sentences]


def _level(x: np.ndarray) -> float:
    return float(20 * np.log10(np.sqrt(np.mean(x.astype(np.float64) ** 2)) / 32768 + 1e-12)) if len(x) else -120.0


def _env(x: np.ndarray) -> np.ndarray:
    n = len(x) // 160  # 10ms 一格的音量包络
    e = np.sqrt((x[:n * 160].astype(np.float64).reshape(n, 160) ** 2).mean(1))
    return (e - e.mean()) / (e.std() + 1e-9)


def leak_score(mic: np.ndarray, app: np.ndarray) -> float:
    """麦克风这段的音量起伏和对方轨（前后各放宽 1 秒）最像的程度，0~1。耳机漏音/外放回声会很像。"""
    if len(mic) < 1600 or len(app) < len(mic):
        return 0.0
    e1, e2 = _env(mic), _env(app)
    return max(float(np.dot(e1, e2[k:k + len(e1)]) / len(e1)) for k in range(0, len(e2) - len(e1) + 1, 2))


def _overlap_chars(a: str, b: str) -> float:
    a, b = re.sub(r"\W", "", a), re.sub(r"\W", "", b)
    from difflib import SequenceMatcher
    same = sum(k.size for k in SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks() if k.size >= 3)  # 零散单字（「对」「的」）不算
    return same / min(len(a), len(b)) if same >= 6 else 0.0  # ponytail: 「对对对」「不知道全」这类短句会误配，6 个连续字以下不判


def drop_cross_echo(lines: list[dict]) -> list[dict]:
    """同一句话两条轨各转了一遍，只留一条。

    10-29 两场会：用户和会议室设备在同一间屋，用户说的话 Teams 会议室账号又播了一遍（「赵六 设备上的某人F」
    和「张三」句句重复）；同屋的人（Mia）说话被用户的麦收进来成了「现场同事」，和 Teams 里她本人那句重复。
    规则：时间重叠、字面大半相同的一对 mic/app 句子——麦克风是「我」就删 app 那句，否则删麦克风那句（app 有人名）。
    """
    mic = [x for x in lines if x["track"] == "mic"]
    drop = set()
    for y in (x for x in lines if x["track"] == "app"):
        for x in mic:
            if x["a"] < y["b"] + 1 and y["a"] < x["b"] + 1 and _overlap_chars(x["text"], y["text"]) >= 0.5:
                drop.add(id(y) if x["who"] == "我" else id(x))
    return [x for x in lines if id(x) not in drop]


def drop_mic_leaks(m: Meeting, lines: list[dict], fix: dict | None = None) -> list[dict]:
    """去掉麦克风轨里漏进来的对方声音，再按剩下的重新认「我」。

    10-26 FlowHub 会：用户一人戴耳机只说了 9 句，麦克风却转出 52 句——另外 40 多句是耳机漏音，
    比本人说话轻 20dB 左右（-40~-57 vs -19~-26dB），音量起伏和同时刻对方轨相关 0.3~0.6，转出来是乱码。
    这些混进「我」，声纹就对不上本人（0.30）。规则：太轻的，或明显比本人轻又和对方轨同起伏的，算漏音。
    """
    if fix is not None and "mic_leaks" in fix:  # 网页详情页：按处理时的结果还原，不再解音频
        leak_t = set(fix["mic_leaks"])
        kept = [x for x in lines if not (x["track"] == "mic" and round(x["t"], 2) in leak_t)]
        for x in kept:
            if x["track"] == "mic":
                x["who"] = fix["mic_rename"].get(x["who"], x["who"])
        return kept
    mic_lines = [x for x in lines if x["track"] == "mic"]
    app_w, mic_w = m.wav("app"), m.wav("mic")
    if len(mic_lines) < 3 or not app_w or not mic_w or not app_w.exists() or not mic_w.exists():
        return lines
    app, mic = pcm16k(app_w), pcm16k(mic_w)
    lv = {id(x): _level(mic[int(x["a"] * 16000):int(x["b"] * 16000)]) for x in mic_lines}
    ref = float(np.percentile(list(lv.values()), 90))  # 本人说话的音量（漏音再多，最响的那批也是自己）
    leaks = set()
    for x in mic_lines:
        lvl = lv[id(x)]
        if lvl < -40 or lvl < ref - 12:
            leaks.add(id(x))
        elif lvl < max(ref - 6, -30):
            # 整场没开口时最响的也是漏音，ref 失效（10-26 站会），所以和对方轨同起伏的一律看 -30dB 这条线；
            # ponytail: -30 按耳机麦实测（本人 -19~-26dB），用笔记本自带麦本人声音偏轻时可能误删，到时按设备调
            seg = mic[int(x["a"] * 16000):int(x["b"] * 16000)]
            ref_app = app[int((x["t"] - 1) * 16000):int((x["t"] + x["b"] - x["a"] + 1) * 16000)]
            if leak_score(seg, ref_app) >= 0.35:
                leaks.add(id(x))
    kept = [x for x in lines if id(x) not in leaks]
    # 重新认「我」：剩下的麦克风标签里说得最多的是我，占比 <15% 的短附和并进来（同 label 的规则）
    dur: dict[str, float] = {}
    for x in kept:
        if x["track"] == "mic":
            dur[x["who"]] = dur.get(x["who"], 0) + x["b"] - x["a"]
    total = sum(dur.values()) or 1
    order = sorted(dur, key=dur.get, reverse=True)
    rename, n = {}, 0
    for i, who in enumerate(order):
        if i == 0 or dur[who] / total < 0.15:
            rename[who] = "我"
        else:
            rename[who] = f"现场同事{chr(65 + n)}"
            n += 1
    for x in kept:
        if x["track"] == "mic":
            x["who"] = rename[x["who"]]
    if fix is not None:
        fix.update({"mic_leaks": sorted(round(x["t"], 2) for x in mic_lines if id(x) in leaks), "mic_rename": rename})
    return kept


def local_engine(cfg: dict) -> bool:
    return cfg["asr"].get("engine", "local") == "local"


def hotwords_vocab(cfg: dict) -> str | None:
    """百炼热词表 id；本机转写不用（Qwen3/FunASR 给了热词会把词表念进逐字稿，12-04 实测）。"""
    if local_engine(cfg):
        return None
    key = config.get_key("asr")
    if not key:
        raise RuntimeError("没配百炼 key：网页「设置」里填，或 scribe set-key asr；不想传录音就把转写方式改成本机")
    try:
        return sync_hotwords(cfg, key)
    except Exception:  # 热词挂了照样转
        return None


def transcribe_file(cfg: dict, wav: Path, tmp: Path, vocab: str | None = None) -> list[dict]:
    """一条音轨 → 句子（百炼格式）。asr.engine=local（默认）本机转，录音不出电脑；bailian 传百炼。"""
    if local_engine(cfg):
        from . import local_asr
        return local_asr.sentences(cfg, pcm16k(wav), log=lambda x: None)
    key = config.get_key("asr")
    return _transcribe(cfg, key, _upload(cfg, key, _compress(wav, tmp)), vocab)


def asr(cfg: dict, m: Meeting) -> list[dict]:
    vocab = hotwords_vocab(cfg)
    lines: list[dict] = []
    with tempfile.TemporaryDirectory() as tmp:
        tracks = [("app", "对方", None, 0.0),
                  # mic 比 app 晚开 micDelaySeconds 秒，时间轴要往后挪
                  ("mic", "现场同事", "我", m.meta.get("micDelaySeconds", 0.0))]
        if not m.meta.get("offline") and silent(m.wav("app")):
            # 开着 Teams 但人在会议室当面聊（10-26 onboarding）：对方轨没声音，按线下会处理
            m.meta["offline"] = True
            m.meta_path.write_text(json.dumps(m.meta, ensure_ascii=False, indent=2))
        if m.meta.get("offline"):  # 线下会：麦克风里是一屋子人，不按「说最多的=我」，交给声纹认
            tracks = [("mic", "现场", None, 0.0)]
        for track, prefix, main, offset in tracks:
            if not (w := m.wav(track)) or silent(w):  # 空轨/全程静音不送转写（11-19 切片麦克风轨 0 采样，云端解码失败整场挂掉）
                continue
            for line in label(transcribe_file(cfg, w, Path(tmp), vocab), track, prefix, main):
                line["t"] += offset
                lines.append(line)
    return lines


# ---------- 声纹 ----------

def voice_model(cfg: dict) -> Path:
    return config.voice_dir(cfg) / "models/campplus_zh.onnx"


VOICE_MODEL_URL = ("https://github.com/k2-fsa/sherpa-onnx/releases/download/"
                   "speaker-recongition-models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx")


_PCM: dict[str, np.ndarray] = {}


def pcm16k(path: Path) -> np.ndarray:
    """整条音轨解成 16k 单声道 int16（wav 直接读，压缩过的 m4a 用 ffmpeg 解）。同一进程内缓存。"""
    key = f"{path}:{path.stat().st_mtime}"
    if key not in _PCM:
        if path.suffix == ".wav":
            with wave.open(str(path)) as w:
                _PCM[key] = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        else:
            raw = subprocess.run([config.ffmpeg(), "-loglevel", "error", "-i", str(path), "-f", "s16le", "-ac", "1",
                                  "-ar", "16000", "-"], capture_output=True, check=True).stdout
            _PCM[key] = np.frombuffer(raw, dtype=np.int16)
        while len(_PCM) > 6:  # ponytail: 只留最近几条，一小时一条约 115MB
            _PCM.pop(next(iter(_PCM)))
    return _PCM[key]


def dead_air(path: Path | None, min_sec: int = 10) -> list[list[int]]:
    """对方轨会中连续 ≥min_sec 秒一个采样都没有（纯零，不是安静）的时段，[[起秒, 止秒]]。
    10-29 黑客松会摘 AirPods 切了输出设备，对方轨纯零 13 分钟，纪要看不出丢了一段；11-04 月会摘耳机丢 95 秒，原来 120 秒的门槛也放过了。
    开头入会前、散会后本来就是纯零（12 场实测开头 6~331 秒、结尾 13~16 秒），只算第一个有声秒之后、最后一个有声秒之前；
    会中没人说话也可能纯零（10-29 跟人跟车会 130 秒），所以只说「没录到声音」不断言是故障。"""
    if not path or not path.exists():
        return []
    pcm = pcm16k(path)
    sec = len(pcm) // 16000
    loud = np.flatnonzero(pcm[:sec * 16000].reshape(sec, 16000).any(axis=1)) if sec else np.array([], int)
    if len(loud) < 2:
        return []
    # 现场会：对方轨整场本来就几乎没声（远程没人说话），空白不是断音。10-29 双周会被报了三段「没录到」
    if len(loud) < 0.3 * (loud[-1] - loud[0] + 1):
        return []
    gaps = np.flatnonzero(np.diff(loud) > min_sec)
    return [[int(loud[i]) + 1, int(loud[i + 1])] for i in gaps]


def silent(path: Path | None, db: float = -50) -> bool:
    """整条音轨的平均音量（RMS dBFS）低于 db 算没声音。实测正常对方轨约 -21，当面聊时 -59。"""
    if not path or not path.exists():
        return False
    pcm = pcm16k(path).astype(np.float64)
    if not len(pcm):
        return True
    return 20 * np.log10(np.sqrt(np.mean(pcm ** 2)) / 32768 + 1e-12) < db


def compact(m: Meeting) -> int:
    """转写完把三条 wav 压成 m4a（AAC 24kbps，一小时约 11MB），回写 meta 里的文件名。返回省下的字节数。"""
    saved, files, done = 0, m.meta.get("files", {}), {}
    for track, name in list(files.items()):
        if name in done:  # 线下会 mic 和 mix 是同一个文件
            files[track] = done[name]
            continue
        src = m.dir / name
        if not name.endswith(".wav") or not src.exists():
            continue
        with wave.open(str(src)) as w:
            if not w.getnframes():  # 空轨（只有文件头）：压出来的 m4a 解不开，原样留着，本来也只有 44 字节
                continue
        dst = src.with_suffix(".m4a")
        subprocess.run([config.ffmpeg(), "-loglevel", "error", "-y", "-i", str(src), "-ac", "1", "-ar", "16000",
                        "-c:a", "aac", "-b:a", "24k", str(dst)], check=True)
        # 时长对得上才删原文件，防止压坏了丢录音
        dur = len(pcm16k(dst)) / 16000  # 解一遍压好的文件量时长（自带的 ffmpeg 没有 ffprobe）
        with wave.open(str(src)) as w:
            if abs(dur - w.getnframes() / w.getframerate()) > 1:
                dst.unlink(missing_ok=True)
                continue
        saved += src.stat().st_size - dst.stat().st_size
        src.unlink()
        files[track] = done[name] = dst.name
    m.meta["files"] = files
    m.meta_path.write_text(json.dumps(m.meta, ensure_ascii=False, indent=2))
    return saved


def archive(dest: str, d: Path, names: list[str]) -> bool:
    """rsync 到 dest（如 nas:/backup/...），每个文件校验传完才删本机那份；目标不可达返回 False、什么都不删。"""
    host, _, path = dest.rpartition(":")
    if len(host) <= 1:  # 本地路径（含 Windows 盘符 C:\...）：直接搬，Windows 没有 rsync
        to = Path(dest)
        if not to.parent.exists():  # 移动硬盘没插：别在系统盘上凭空建一个同名目录
            return False
        to.mkdir(exist_ok=True)
        for x in names:
            shutil.move(d / x, to / x)
        return True
    if subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", host, f"mkdir -p '{path}'"],
                               capture_output=True).returncode:
        return False
    r = subprocess.run(["rsync", "-a", "--timeout=120", "--remove-source-files", *[str(d / x) for x in names], dest.rstrip("/") + "/"],
                       capture_output=True)
    return r.returncode == 0 and not any((d / x).exists() for x in names)


def sweep(cfg: dict) -> int:
    """录音清理，返回处理掉的文件数。逐字稿/纪要/声纹/处理结果都留着，顺带清试听缓存。
    配了 storage.archive：已完成的会，切开/拼接前的原始整段录音（uncut、segments，已有处理后的音轨，冗余）立刻搬过去；
    超过 keep_days 天的全部录音也搬过去，搬不过去就留在本机等下次。没配：超过 keep_days 天直接删（老行为）。"""
    n, keep, dest = 0, cfg["storage"]["keep_days"], cfg["storage"].get("archive")
    for m in meetings(cfg):
        old = keep and (datetime.now().astimezone() - m.start).days > keep
        for p in m.dir.glob(f"{m.base}_clip_*.wav"):
            if time.time() - p.stat().st_mtime > 86400:
                p.unlink(); n += 1  # noqa: E702
        if m.status() != "已完成":
            continue
        raw = [*[x for s in m.meta.get("segments", []) for x in s["files"].values()], *m.meta.get("uncut", [])]
        names = [x for x in [*m.meta.get("files", {}).values(), *raw] if old or x in raw]
        names = [x for x in dict.fromkeys(names) if (m.dir / x).exists()]
        if not names:
            continue
        if dest:
            if archive(dest, m.dir, names):
                n += len(names)
        elif old:
            for x in names:
                (m.dir / x).unlink(); n += 1  # noqa: E702
    return n


def clip_lines(lines: list[dict], who: str, max_s: float = 30, min_seg: float = 1) -> list[dict]:
    """试听/声纹挑哪几句：字多的优先（「嗯嗯，对，然后」这种串场话认不出人，10-27 PO Sync 对方K），按时间顺序返回。"""
    mine = [x for x in lines if x["who"] == who]
    segs = [x for x in mine if x["b"] - x["a"] >= min_seg] or [x for x in mine if x["b"] - x["a"] >= 0.5]
    segs.sort(key=lambda x: -len(x["text"].replace("嗯", "").replace("，", "")))
    out, total = [], 0.0
    for x in segs:
        if total >= max_s:
            break
        out.append(x)
        total += x["b"] - x["a"]
    return sorted(out, key=lambda x: x["t"])


def clip(m: Meeting, lines: list[dict], who: str, max_s: float = 30, min_seg: float = 1) -> np.ndarray:
    """clip_lines 挑的句子拼起来（int16），声纹和网页试听共用。"""
    chunks = [pcm16k(m.wav(x["track"]))[int(x["a"] * 16000):int(x["b"] * 16000)] for x in clip_lines(lines, who, max_s, min_seg)]
    return np.concatenate(chunks)[:int(max_s * 16000)] if chunks else np.zeros(0, dtype=np.int16)


def extractor(cfg: dict):
    import sherpa_onnx
    return sherpa_onnx.SpeakerEmbeddingExtractor(
        sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(voice_model(cfg)), num_threads=2))


def emb1(ex, pcm: np.ndarray) -> list[float]:
    st = ex.create_stream()
    st.accept_waveform(16000, pcm.astype(np.float32) / 32768)
    st.input_finished()
    e = np.array(ex.compute(st))
    return (e / np.linalg.norm(e)).tolist()


def segs_of(v) -> list[list[float]]:
    """一组逐句声纹；兼容旧格式（一条拼接片段算出的向量）。"""
    if isinstance(v, dict):
        return v.get("segs") or [v["emb"]]
    return v if v and isinstance(v[0], list) else [v]


def seg_sim(a, b) -> float:
    """两组逐句声纹两两相似度的中位数。

    不用「拼 30 秒算一个向量」：同一会议室设备上的两个人，拼接后相似 0.74，逐句只有 0.49
    （10-26 FlowHub 会 Alice / Tom），拼接会把设备和房间的音色当成人。
    逐句尺度（10-26 校准，库里每人存 20 句）：同一人跨场 0.61~0.83；同设备两人 0.55~0.56；不同人 <0.4。
    """
    A, B = np.array(segs_of(a)), np.array(segs_of(b))
    return float(np.median(A @ B.T))


def split_plan(lines: list[dict], scores: dict[int, dict[str, float]], strong: float,
               margin: float = 0.25, min_lines: int = 2) -> dict[int, str]:
    """一个 ASR 标签混了两个人时，哪些句子该拆出去：{句子下标: 新标签}。

    标签的主人 = 句子里最常排第一的库中人；某句明显更像另一个人（过 strong，且比主人高 margin）才拆，
    同一个人至少 min_lines 句才成立，零星一句当噪声。10-27 站会对方A：孙七 5 句 0.68~0.74（像老周 ~0.3），
    其余 100 句像老周 0.5~0.67。
    """
    from collections import Counter
    out: dict[int, str] = {}
    for tag in {lines[i]["who"] for i in scores}:
        idx = [i for i in scores if lines[i]["who"] == tag]
        main = Counter(max(scores[i], key=scores[i].get) for i in idx).most_common(1)[0][0]
        moved: dict[str, list[int]] = {}
        for i in idx:
            sc = scores[i]
            n = max(sc, key=sc.get)
            if n != main and sc[n] >= strong and sc[n] - sc.get(main, 0) >= margin:
                moved.setdefault(n, []).append(i)
        for n, ii in moved.items():  # 子标签按人名，重跑也稳定（10-27：按序号命名，用户手标的「对方A·Amy Ho」重跑后变成「对方A·4」对不上）
            if len(ii) >= min_lines:
                out.update({i: f"{tag}·{n}" for i in ii})
    return out


def outlier_clusters(embs: dict[int, np.ndarray], main_sc: dict[int, float], link_at: float = 0.5,
                     min_lines: int = 4) -> list[list[int]]:
    """标签里不像主人的句子，彼此像的聚成一簇：库里没收过的人也能拆出来，再交给 AI 按内容认。

    10-27 卡券对账单会：Alice 标签里 Ava 讲红冲/蓝票的 17 句，像 Alice 只有 0.33~0.48（她本人 0.6~0.75），
    平均连接 0.5 正好聚成一簇、一句不多；散落的短句（「我觉也可以」）各自成团，不够 min_lines 不拆。"""
    med = float(np.median(list(main_sc.values())))
    out = [i for i, sc in main_sc.items() if sc < min(med - 0.15, 0.5)]
    if len(out) < min_lines:
        return []
    S = {(a, b): float(embs[a] @ embs[b]) for a in out for b in out}
    groups = [[i] for i in out]
    while True:  # ponytail: 平均连接朴素实现 O(n³)，离群句通常几十句，够用
        best = None
        for x in range(len(groups)):
            for y in range(x + 1, len(groups)):
                v = float(np.mean([S[a, b] for a in groups[x] for b in groups[y]]))
                if v >= link_at and (best is None or v > best[0]):
                    best = (v, x, y)
        if not best:
            break
        groups[best[1]] += groups.pop(best[2])
    return [sorted(g) for g in groups if len(g) >= min_lines]


def split_me(cfg: dict, m: Meeting, lines: list[dict], lib: dict, ex, min_seg: float = 1.5) -> list[dict]:
    """麦克风轨的「我」里混着身边的人（10-28 早会后半场：旁边有人说话，-23~-28dB，不是漏音剔不掉，
    整个「我」的声纹被拉到 0.34 像小风，试听也播成别人）。逐句比本人声纹：本人确实在说（≥strong 的句子 ≥3 句）时，
    明显不是本人（<weak）的句子拆成「现场同事」，交给后面按声纹/开麦照常认人。"""
    me = lib.get(cfg["me_name"])
    if me is None:
        return lines
    pcm = pcm16k(m.wav("mic"))
    sc = {}
    for i, x in enumerate(lines):
        if x["who"] == "我" and x["b"] - x["a"] >= min_seg:
            sc[i] = float(np.median(me @ np.array(emb1(ex, pcm[int(x["a"] * 16000):int(x["b"] * 16000)]))))
    if sum(v >= cfg["voice"]["strong"] for v in sc.values()) < 3:
        return lines  # 本人声纹都对不上：多半是设备/音频问题，别乱拆
    for i, v in sc.items():
        if v < cfg["voice"]["weak"]:
            lines[i]["who"] = "现场同事"
    return lines


def split_by_voice(cfg: dict, m: Meeting, lines: list[dict], tiers: dict[str, str] | None = None,
                   min_seg: float = 1.5) -> list[dict]:
    """逐句比对声纹库，把混在一个标签里的另一个人拆成新标签（之后照常按标签认人）。"""
    db, tiers = store.voiceprints(cfg), tiers or {}
    if not db:
        return lines
    lib = {n: np.array([v for e in es for v in segs_of(e)]) for n, es in db.items()}
    ex, pcms, scores, embs = extractor(cfg), {}, {}, {}
    lines = split_me(cfg, m, lines, lib, ex, min_seg)
    for i, x in enumerate(lines):
        if x["who"] == "我" or x["b"] - x["a"] < min_seg:
            continue
        pcm = pcms.get(x["track"])
        if pcm is None:
            pcm = pcms[x["track"]] = pcm16k(m.wav(x["track"]))
        e = np.array(emb1(ex, pcm[int(x["a"] * 16000):int(x["b"] * 16000)]))
        embs[i] = e
        scores[i] = {n: float(np.median(v @ e)) - TIER_PEN.get(tiers.get(n, ""), 0) for n, v in lib.items()}
    for i, tag in split_plan(lines, scores, cfg["voice"]["strong"]).items():
        lines[i]["who"] = tag
    from collections import Counter
    for tag in {lines[i]["who"] for i in scores}:  # 主人认得出的标签里，再找库里没有的另一个人
        idx = [i for i in scores if lines[i]["who"] == tag]
        main = Counter(max(scores[i], key=scores[i].get) for i in idx).most_common(1)[0][0]
        main_sc = {i: scores[i][main] for i in idx}
        if np.median(list(main_sc.values())) < cfg["voice"]["strong"]:  # 主人本身都不确定，离群无从谈起
            continue
        for k, g in enumerate(outlier_clusters({i: embs[i] for i in idx}, main_sc), 1):
            for i in g:
                lines[i]["who"] = f"{tag}·?{k}"
    return lines


def embed(cfg: dict, m: Meeting, lines: list[dict], per_label: int = 40, min_seg: float = 1.5) -> dict[str, list]:
    """每个标签取最长的 per_label 句，逐句算声纹。合计不到 3 秒的不认。"""
    ex = extractor(cfg)
    out = {}
    for who in {x["who"] for x in lines}:
        segs = sorted((x for x in lines if x["who"] == who and x["b"] - x["a"] >= min_seg),
                      key=lambda x: x["a"] - x["b"])[:per_label]
        if sum(x["b"] - x["a"] for x in segs) < 3:
            continue
        out[who] = [emb1(ex, pcm16k(m.wav(x["track"]))[int(x["a"] * 16000):int(x["b"] * 16000)]) for x in segs]
    return out


TIER_PEN = {"参会": 0.0, "会上提到": 0.08, "未上会": 0.15}  # ponytail: 拍脑袋的档差，同人跨场 0.61~0.83、异人 <0.4，未上会的要高出 0.15 才压过参会人


def voice_tiers(cfg: dict, m: Meeting, lines: list[dict]) -> dict[str, str]:
    """声纹库里每个人对这场会的档：参会（会议软件名单）> 会上提到（逐字稿里出现名字/别名）> 未上会。
    10-27 卡券对账单会：对方C 最像周八 0.35，可他根本不在这场会。没有参会名单时全按「会上提到/未上会」排。"""
    _, rows = store.people(cfg)
    alias = {r[0]: [r[0], r[0].split("（")[0]] + [a for a in re.split(r"[、,，/（）()\s—]+", r[1] if len(r) > 1 else "") if len(a) >= 2]
             for r in rows if r and r[0]}
    parts = [store.canonical(cfg, p) for p in m.attendees]
    text = "".join(x["text"] for x in lines).casefold()
    out = {}
    for n in store.voiceprints(cfg):
        keys = [k.casefold() for k in alias.get(n, [n, n.split("（")[0]])]
        # 记录者本人一定在场：10-29 线下会 Teams 名单只有「Zhang San (extern)」，张三被判未上会，0.6 减档差没过线
        if n == cfg["me_name"] or n in parts or any(re.search(rf"\b{re.escape(k)}\b", p.casefold()) for k in keys if k.isascii() for p in parts):
            out[n] = "参会"
        elif any(k in text for k in keys if len(k) >= 2):
            out[n] = "会上提到"
        else:
            out[n] = "未上会"
    return out


def match(cfg: dict, embs: dict[str, list], tiers: dict[str, str] | None = None) -> dict:
    """{标签: [(名字, 相似度) ×2], "_same": [(标签a, 标签b, 相似度)], "_tier": {名字: 档}}，都是逐句中位数。
    排序按「相似度 − 档差」，显示的仍是原始相似度。"""
    db, tiers = store.voiceprints(cfg), tiers or {}
    res: dict = {"_tier": tiers}
    for tag, e in embs.items():
        scores = sorted(((n, max(seg_sim(e, v) for v in vs)) for n, vs in db.items() if vs),
                        key=lambda x: -(x[1] - TIER_PEN.get(tiers.get(x[0], ""), 0)))
        res[tag] = [(n, round(sc, 2)) for n, sc in scores[:2]]
    # 同场标签互比：ASR 聚类常把一个人拆成几个标签
    tags = [t for t in embs if t != "我"]
    for i, a in enumerate(tags):
        for b in tags[i + 1:]:
            sc = round(seg_sim(embs[a], embs[b]), 2)
            if sc >= cfg["voice"]["same"]:
                res.setdefault("_same", []).append((a, b, sc))
    return res


# ---------- AI 校对：认人 + 同词归一 ----------

PROMPT = """你在校对一份会议 ASR 逐字稿。每行格式「L行号 [时间] 说话人标签：内容」。
「我」固定是{me}（会议记录者本人）。「对方X」是线上与会者，「现场同事X」是{me}身边的人；标签是声纹聚类出来的，人名未知。
{context}
任务一：判断每个非「我」标签是谁。证据只能来自：有人点名、介绍、自称、被回应、职责对得上人员名单、声纹比对、参会人名单。
不许凭空猜，没证据就 name=null。标签是每场重新编号的，别的会议里的「对方B」和本场无关。
注意「A 说：我把老周叫上来了」说明老周是 A 之外的人。
有参会人名单时，name 只能从名单里选，并对应到人员名单里的条目。
人员名单里有重名（如「Kevin（产品）」「Kevin（售后）」）时，name 必须写带区分词的完整写法，靠话题、团队、会议标题区分并在 evidence 说明；
区分不了就写「Kevin（产品/售后待定）」，confidence 不得高于 medium。
声纹相似度 ≥{strong} 是强证据，没有语义佐证也可判 high；{weak}–{strong} 是弱证据，要有语义佐证；
声纹和语义冲突时以有点名的语义为准，confidence 降为 medium 并在 evidence 说明。
任务二：找出逐字稿里指同一个东西但写法不同的词（专有名词、系统名、人名、缩写，含 ASR 同音错字），给出标准写法。
variants 里每个写法必须在逐字稿里原样出现；标准写法优先用人员名单/已有词表里的写法。
普通词、只出现一种写法的词不要列；同音的常用词（如「凌晨」）只在本场上下文确实指那个专名时才列。
只收「把同一个词听成了别的字」，不收「意思相关的另一个词」：人名、组织名、赛制名不是活动名的误写
（例：把「张卫东」（人名误听）、「六战联赛」（赛制）、「action」都并成了「黑客马拉松」）；
两个字母以内的英文碎片（如「ha」）只在逐字稿里单独成词出现时才列。
任务三（校验）：挑出可能被 ASR 听错的句子——语义不通、前后接不上、像同音错字但任务二没法确定标准写法的。
只挑真可疑的，口语重复、语气词、正常的半截话不算；每条说清哪里不通、可能原本是什么。
任务四（抢麦拆分）：一个标签明显混了几个人时（多人抢麦、会议室共用设备：同一标签里自称不同、被点名后接话的不是先前那人、自问自答对不上），
按内容逐行判断归属，只给有把握的行，写进 line_speakers：{{"行号": "名字"}}；名字从参会人名单里选。整个标签能判成一个人就别填。

只输出 JSON：
{{"speakers": {{"对方A": {{"name": "老周或null", "confidence": "high|medium|low", "evidence": "L12 ……（简述）"}}}},
 "terms": [{{"canonical": "KFT", "variants": ["kft", "可夫特"], "evidence": "简述为何是同一个词"}}],
 "new_people": [{{"name": "人名", "evidence": "L行号 简述"}}],
 "suspects": [{{"line": 行号数字, "reason": "哪里不通，可能原本是什么"}}],
 "line_speakers": {{"35": "Nora"}}}}
new_people 只列人员名单里没有、但逐字稿里明确出现的人名。

## 会议
标题：{title}
参会人（会议软件给的名单，可能为空）：{participants}

## 声纹比对
{voice}

## 会议软件的纪要（有就当认人证据：按时间和内容把标签对到发言人）
{notes}

## 屏幕共享时段（共享人一般就是那段在演示、讲解的人）
{sharing}

## 人员名单
{people}

## 已有词表
{glossary}

## 逐字稿
{transcript}"""


def pct(sc: float) -> str:
    """声纹相似度给人看时写百分比（用户 10-27：0.24 → 24%）。"""
    return f"{round(sc * 100)}%"


def _voice_text(voice: dict) -> str:
    tier = voice.get("_tier", {})
    rows = [f"{t}：" + ("、".join(f"{n} {pct(sc)}" + (f"（{tier[n]}）" if n in tier else "") for n, sc in mm) or "声纹库无匹配")
            for t, mm in voice.items() if not t.startswith("_") and t != "我"]
    rows += [f"{a} 与 {b} 声音相似度 {pct(sc)}：可能是同一人被拆成两个标签，也可能是同一会议室共用设备；"
             "按语义判断，是同一人就给同一个 name" for a, b, sc in voice.get("_same", [])]
    return "\n".join(rows) or "（无）"


def _chat_codebuddy(cfg: dict, prompt: str) -> tuple[dict, dict]:
    """走 CodeBuddy 官方命令行（配了公司 WorkBuddy 密钥就用公司账号，否则用本机腾讯账号登录态）。按 _model_order 挨个试：
    模型繁忙、超时、回的不是 JSON 都换下一个，不死磕一个（用户 10-27 定）。"""
    errors = []
    order = _model_order(cfg["llm"])
    if not order:
        raise RuntimeError("便宜模型这周都扣过积分了，没跑；重要的会用 scribe analyze --premium 走贵模型")
    for model in order:
        try:
            return _codebuddy_once(cfg, prompt, model)
        except Exception as e:  # noqa: BLE001 —— 任何失败都换模型，全挂才报
            errors.append(f"{model}：{str(e)[-200:]}")
    raise RuntimeError("CodeBuddy 便宜模型都失败（不自动升级到贵模型）：" + " | ".join(errors))


def codebuddy_cmd(cfg: dict) -> list[str] | None:
    """CodeBuddy 命令行怎么起；没装返回 None。默认装在 ~/.npm-global（node 直接跑 js）；Windows 上是 codebuddy.cmd，直接跑。"""
    cli = Path(cfg["llm"].get("cli", "~/.npm-global/bin/codebuddy")).expanduser().resolve()
    if cli.exists():
        return [shutil.which("node") or "/opt/homebrew/bin/node", str(cli)]  # launchd 起的管理页 PATH 里没有 node
    return [w] if (w := shutil.which("codebuddy")) else None


def _codebuddy_once(cfg: dict, prompt: str, model: str) -> tuple[dict, dict]:
    """长 prompt 从 stdin 进；命令行自带约 6k token 的系统提示，--tools "" 关掉工具只让它答题。"""
    llm = cfg["llm"]
    if not (cmd := codebuddy_cmd(cfg)):
        raise RuntimeError("没装 CodeBuddy 命令行：npm install -g @tencent-ai/codebuddy-code")
    env = None
    if key := config.get_key("workbuddy"):  # 公司 WorkBuddy 密钥：国内站（copilot.tencent.com），走国际站会 401
        env = {**os.environ, "CODEBUDDY_API_KEY": key, "CODEBUDDY_INTERNET_ENVIRONMENT": "internal"}
    run_dir = config.out_dir(cfg).parent / ".codebuddy-run"  # 命令行按 cwd 记会话，别落在逐字稿目录里
    run_dir.mkdir(parents=True, exist_ok=True)
    # 输出写文件不走管道：json 输出会把整份 prompt 原样带回，>128KB 时 node 来不及冲完管道就退出，截成半截（10-27 实测）
    with tempfile.TemporaryFile(dir=run_dir) as out:
        p = subprocess.run([*cmd, "-p", "--output-format", "json", "--model", model, "--tools", "",
                            "--max-turns", "1", "严格按上面的要求，只输出一个 JSON 对象，不要任何其他文字。"],
                           input=prompt.encode(), stdout=out, stderr=subprocess.PIPE, timeout=900, cwd=run_dir, env=env)
        out.seek(0)
        stdout = out.read().decode("utf-8", "replace")
    try:
        events = json.loads(stdout)
    except ValueError:
        raise RuntimeError(f"没返回 JSON（rc={p.returncode}）：{(stdout or p.stderr.decode('utf-8', 'replace'))[-300:]}")
    res = next((e for e in reversed(events) if e.get("type") == "result"), {})
    if res.get("is_error") or not res.get("result"):
        raise RuntimeError(f"调用失败：{str(res.get('result') or p.stderr.decode('utf-8', 'replace'))[-300:]}")
    text = res["result"]
    out = json.loads(text[text.find("{"):text.rfind("}") + 1])  # 模型偶尔包一层 ```json
    raw = [e["providerData"]["rawUsage"] for e in events
           if e.get("role") == "assistant" and (e.get("providerData") or {}).get("rawUsage")]
    credit = round(sum(u.get("credit", 0) or 0 for u in raw), 2)
    if credit > 0:  # 这个模型开始收费了，下次排到后面
        _mark_paid(model)
    return out, {"model": f"codebuddy:{model}", "in": sum(u.get("prompt_tokens", 0) for u in raw),
                 "out": sum(u.get("completion_tokens", 0) for u in raw), "credit": credit}


PAID_STATE = Path.home() / ".config" / "meeting-scribe" / "codebuddy_paid.json"
PAID_RECHECK_DAYS = 7  # 免费是动态的（这周免费下周收费），收过费的模型隔一周再试


def _model_order(llm: dict) -> list[str]:
    """llm.models 原顺序，去掉最近扣过积分的（一周后再试）。10-27 实测：小请求 credit=0 的 deepseek-v4.1-flash，
    整场会一跑扣 2.1，只能按真实调用记账。用户定：便宜的都不行就报错，贵模型只给 --premium 的会用。
    premium 会走 llm.premium_models，不过滤扣分。"""
    if llm.get("premium"):
        return list(llm.get("premium_models") or ["deepseek-v4-pro"])
    models = llm.get("models") or [llm["model"]]
    paid = json.loads(PAID_STATE.read_text()) if PAID_STATE.exists() else {}
    today = datetime.now().date()
    return [m for m in models
            if m not in paid or (today - datetime.fromisoformat(paid[m]).date()).days >= PAID_RECHECK_DAYS]


def _mark_paid(model: str) -> None:
    paid = json.loads(PAID_STATE.read_text()) if PAID_STATE.exists() else {}
    paid[model] = datetime.now().date().isoformat()
    PAID_STATE.parent.mkdir(parents=True, exist_ok=True)
    PAID_STATE.write_text(json.dumps(paid, indent=2))


def company(cfg: dict) -> bool:
    """配了公司 WorkBuddy 密钥 = 公司模式：所有 AI 调用只走公司 WorkBuddy，不直连 DeepSeek 等外部接口。"""
    return bool(config.get_key("workbuddy"))


def _chat(cfg: dict, prompt: str) -> tuple[dict, dict]:
    """调兼容 OpenAI 的接口，要 JSON 输出；返回 (结果, 用量)。用量记进 result.json，方便对账。"""
    if cfg["llm"].get("provider") == "codebuddy" or company(cfg):
        return _chat_codebuddy(cfg, prompt)
    key = config.get_key("llm")
    if not key:
        raise RuntimeError("没配 AI 校对 key：网页「设置」里填，或 scribe set-key llm")
    llm = cfg["llm"]
    r = http(cfg).post(f"{llm['base_url'].rstrip('/')}/chat/completions", timeout=600,
                       headers={"Authorization": f"Bearer {key}"},
                       json={"model": llm["model"], "response_format": {"type": "json_object"},
                             "messages": [{"role": "user", "content": prompt}]})
    r.raise_for_status()
    body = r.json()
    u = body.get("usage", {})
    return json.loads(body["choices"][0]["message"]["content"]), {
        "model": llm["model"], "in": u.get("prompt_tokens", 0), "out": u.get("completion_tokens", 0)}


def _numbered(lines: list[dict]) -> str:
    return "\n".join(f"L{i} [{int(x['t']) // 60:02d}:{int(x['t']) % 60:02d}] {x['who']}：{x['text']}"
                     for i, x in enumerate(lines))


def _app_notes(m: Meeting) -> str:
    from . import tiles
    out = []
    if m.f("tencent.json").exists():
        from . import tencent
        out.append(tencent.prompt_text(json.loads(m.f("tencent.json").read_text())))
    names, on = tiles.timeline(m)
    if names:
        out.append(tiles.prompt_text(names, on))
    return "\n\n".join(out) or "（无）"


def _sharing_text(m: Meeting) -> str:
    from . import shots
    spans, rows = shots.sharing(m), []
    for i, (at, who) in enumerate(spans):
        if who:
            end = spans[i + 1][0] if i + 1 < len(spans) else m.minutes * 60
            rows.append(f"{int(at) // 60:02d}:{int(at) % 60:02d}–{int(end) // 60:02d}:{int(end) % 60:02d} {who}")
    return "\n".join(rows) or "（无记录）"


def refine(cfg: dict, m: Meeting, lines: list[dict], voice: dict) -> dict:
    """返回 {"speakers", "terms", "new_people", "usage"}。只换标签和词，不改写原话。"""
    header, rows = store.people(cfg)
    people = "\n".join(" | ".join(r) for r in [header] + rows) if rows else "（暂无）"
    g = store.glossary(cfg)
    transcript = _numbered(lines)
    prompt = PROMPT.format(
        me=cfg["me_name"], context=f"背景：{cfg['context']}\n" if cfg["context"] else "",
        strong=pct(cfg["voice"]["strong"]), weak=pct(cfg["voice"]["weak"]),
        title=m.meta.get("title", ""), participants="、".join(m.attendees) or "未知",
        voice=_voice_text(voice), people=people, notes=_app_notes(m), sharing=_sharing_text(m),
        glossary="\n".join(f"{k}：{'、'.join(v)}" for k, v in g.items()) or "（暂无）",
        transcript=transcript)
    res, usage = _chat(cfg, prompt)
    return {**res, "usage": [{"step": "认人+归一", **usage}]}


# ---------- 会议提炼 ----------

SUMMARY_PROMPT = """你在给一份会议逐字稿做工作纪要。记录者是{me}。{context}
会议日期：{date}（{weekday}）。
每行格式「L行号 [mm:ss] 说话人：内容」。只依据逐字稿，不补充、不推测；没有就给空数组。
每条都要带 ts（mm:ss，取最能佐证这条的那句话的时间）和说话人，方便回原文核对。

输出 JSON：
{{"types": ["从清单里选 1~3 个，只写类型名，要符合括号里的定义：{types}"],
 "title": "按内容起的会议标题，20 字以内，说清聊了什么、落到哪，例：Gift Center 范围与 gift service 改名对齐",
 "tldr": ["三条以内，每条一句话，写结论不写过程"],
 "topics": [{{"title": "议题", "start": "mm:ss", "end": "mm:ss", "summary": "讲了什么、落到哪"}}],
 "decisions": [{{"text": "定了什么", "by": "谁拍板/谁同意", "ts": "mm:ss"}}],
 "todos": [{{"text": "做什么", "owner": "谁（没说就写待定）", "due": "原话里的时间（没说就空）", "due_date": "换算成的日期 YYYY-MM-DD，或一周范围 YYYY-MM-DD~YYYY-MM-DD，换算不了就空", "kind": "明确待办|口头承诺", "mine": true或false, "ts": "mm:ss"}}],
 "open_questions": [{{"text": "没定/待确认的问题", "who": "谁去确认（没说就空）", "ts": "mm:ss"}}],
 "requirements": [{{"text": "需求是什么", "raised_by": "谁提的", "system": "涉及系统（没说就空）", "signal": "优先级/紧急程度信号（原话或空）", "ts": "mm:ss"}}],
 "stakes": {{"parties": [{{"party": "一方：默认按参会人清单的「公司 团队」写（如 甲公司 售后、甲公司 IT、乙公司 研发）；同一团队里的人利益不一致时拆开，写「团队·人名」", "people": "代表这方说话的人", "wants": "这方要争取或要保护的利益（工作量、预算、上线时间、合规、权责、体验…）", "stance": "在会上的主张", "bottom_line": "明说或明显守住的底线（没有就空）", "logic": "站得住|有漏洞|不成立：一句话说为什么", "clout": "推动力：凭什么能推（拍板权、资源、汇报对象、时间压力、业务方身份…），会上实际推成了没有", "fallback": "谈不拢时这方的退路，以及退路好不好（退路越好越硬）", "tactics": "用了什么推法：摆道理/拉人/施压/搬上级/拿时间压/交换/先征询再引导…，带一句原话", "ts": "mm:ss"}}],
   "decision_rights": [{{"item": "要定的事", "decider": "真正有权拍板的人/方", "veto": "能否决或卡住的人/方（没有就空）", "announced_by": "会上说「定了」的人", "settled": "定了|没权定、要回去问|没定", "ts": "mm:ss"}}],
   "shifts": [{{"from": "谁", "to": "推给谁", "what": "推出去的活、风险、工作量或责任", "response": "接了|拒了|没回应|推回去", "ts": "mm:ss"}}],
   "moves": [{{"issue": "围绕什么事", "type": "妥协|让步|对齐|搁置|僵持", "what": "谁让了什么、换来什么；或怎么把几方利益拼进一个方案", "result": "最后落到哪", "ts": "mm:ss"}}]}},
 "disagreements": [{{"topic": "争什么", "positions": [{{"who": "谁", "stance": "主张", "reason": "理由"}}], "others": [{{"who": "其他在这个议题上开过口的人", "side": "客观上帮了 positions 里的哪个人（填那个 who 原样）；中立或看不出写空", "lean": "怎么表态：直接支持|追问|拉回定义|提新顾虑|中立", "note": "他说了什么、客观上帮了哪边，带一句原话", "ts": "mm:ss"}}], "ts": "mm:ss"}}],
 "followups": [{{"from": "之前哪场会（标题 日期）", "item": "那场的待办/待确认原文", "status": "有进展|已完成|有变化|本场未提", "detail": "本场说了什么", "ts": "mm:ss或空"}}],
 "conflicts": [{{"now": "本场的说法", "before": "之前会议「已定」的原文", "from": "之前哪场会（标题 日期）", "ts": "mm:ss"}}],
 "new_terms": [{{"term": "名词/缩写", "guess": "按上下文推测的含义", "evidence": "依据（简述上下文）", "ts": "mm:ss"}}],
 "background": "会议目的与背景，一两句：为什么开、要解决什么问题；例行站会/进度同步给空字符串",
 "current_state": [{{"step": "现状的一个环节：现在是怎么做的", "system": "在哪个系统/工具/文件（没说就空）", "actor": "谁来做（没说就空）", "manual": true或false, "pain": "这个环节的问题（没提就空）", "ts": "mm:ss"}}],
 "systems_data": [{{"system": "系统/模板/报表/文件", "item": "字段、规则、指标或口径的名字", "detail": "具体内容：列名、算法、阈值、取数来源", "ts": "mm:ss"}}],
 "next_steps": {{"plan": "会后整体怎么推进，一两句（没有就空）", "impact_on_me": [{{"text": "对{me}及其负责的产品的影响", "ts": "mm:ss"}}]}},
 "progress": [{{"who": "团队或人", "done": "做完/进展到哪", "next": "接下来做什么", "risk": "阻塞/风险（没有就空）", "dates": "提到的时间节点（没有就空）", "ts": "mm:ss"}}],
 "owners": [{{"name": "参会人（用下面参会人清单里的写法）", "product": "他负责/代表的产品或系统", "evidence": "依据：会议主题+他讲了什么", "ts": "mm:ss"}}],
 "milestones": [{{"date": "原话里的日期/时间", "date_iso": "换算成 YYYY-MM-DD（换算不了就空）", "what": "那天发生什么（上线/提测/截止/评审…）", "who": "谁（没说就空）", "ts": "mm:ss"}}],
 "asides": [{{"from": "mm:ss", "to": "mm:ss", "topic": "旁聊在聊什么，一句话"}}]}}

规则：
- asides：{me}的麦克风会录进和本会无关的旁聊（和身边同事聊别的工作、接电话），判据：内容和本会主题无关，且会上没有人接话。
  旁聊时段里的话不许写进其他任何字段（结论、待办、对我方影响、待确认、议题、和之前会议的连接都不行）；同事和{me}当面讨论本会内容不算旁聊。
  （10-29 黑客松动员会：{me}在工位聊卡券对账，被写成了本场的待办和对我方影响。）
- mine：负责人是{me}、或明确要{me}去做/去确认的，标 true。
- 「已定」只收会上明确同意/拍板的，讨论过但没结论的放 open_questions；举例、假设、「比如说」不算已定（10-27 把 Nora 举例的「三七开」写成了已定）。
- 数字之间的对应关系（哪个税率对应哪种票、哪个金额对应哪个门槛）必须是原话里说出来的，不许自己配对；没说清就写「6% 和 13% 两种，对应关系待确认」。
- 有「记录者会后更正」时以它为准，覆盖逐字稿里的说法。
- 「需求点」只收业务/用户提出的要做的功能或改动，不收会议安排类杂事。
- due_date：按会议日期换算口头时间。「下午」「今天」=当天；「明天」+1 天；「下周三」算到具体日期；只说「下周」没说哪天就给下周一到周五的范围。
- kind：会上明说要做的是「明确待办」；随口答应的（「我回头看一下」「这个我来对」「我问问」）是「口头承诺」，也要列出来。
  客套话不算（「好的」「没问题」后面没有具体动作的不算）。
- conflicts：本场的说法和下面「之前会议已定」里的某条意思相反或改了口径，才列；只是补充细节不算。
- new_terms：会上出现、但「已知名词」和人员名单里都没有、外人看不懂的缩写/系统名/黑话，按上下文推测含义；常识词不列，人名不列。
  财务、报销、开票、结算、税务类的专业说法也要列（如红冲、蓝字发票、税率口径、payment 流程）；
  会中截图里出现的列名、枚举值、缩写（如 ETAT、TEQ、PL、「非 SRV 开头」）同样算，ts 填截图时间。
- current_state：需求沟通、方案沟通、系统演示这类会才填，按先后写「现在」的做法（不是要改成什么），每个环节一条；manual 指这一步是否靠人手工；站会、进度同步给空数组。
- systems_data：同上，只收会上讲到的具体口径（列名、计算规则、阈值、指标、文件位置）；讲到「这一列」「这个页面」时可借会中截图补全指代。
- stakes：只有会上出现两方以上利益不一致（抢资源/排期、推谁来做谁出钱、范围大小、合规 vs 效率、要不要扩范围…）才填，信息同步、没有张力的会给 {{"parties": [], "moves": []}}。
  parties 默认按部门/团队归；同部门/同团队的人利益点也可能冲突（比如一个要压工作量、一个要做全），这时按人拆开；wants 写的是「为什么这么主张」，要能从原话或行为看出来（比如反复压范围、强调没人力、坚持要端到端），
  看不出来的不要替人编动机，实在要推就在句尾标「（推测）」。moves 记立场怎么变：谁让了步、谁妥协换了什么、
  有人怎么把几方的利益点理成一个能共同推进的方案；没谈拢就写僵持或搁置。
  party 必须用参会人清单里这个人的「公司 团队」（如 甲公司 售后、乙公司 研发），不许自造部门名，一个人只能在一方；
  会上提到但没参会的人（如被引用的负责人）不单列一方。
  logic 和 clout 分开判：logic 只看论据本身（前提对不对、推理成不成立、和事实/之前已定冲不冲突）；
  clout 只看推动力和实际结果——论据站不住的一方照样可能把事推成（职位高、业务方、时间压人、声音大），这正是要记下来的。
  fallback：从会上能看出的退路（继续手工、明年才有资源、找别的系统、上升到领导…），看不出就空。
  tactics：每方主要用的推法，带一句最典型的原话；论据弱却推成了的，多半要靠这一栏解释。
  decision_rights：会上「定下来」的事各记一条：真正有权拍板的是谁、谁能卡住；说「定了」的人没有决定权（还得回去问业务/领导/财务）就写「没权定、要回去问」。
  shifts：有人把活/风险/工作量/责任推给别人（「这个不算我的」「这是业务的事」「你们去找财务」）才记，正常分工不算。disagreements 只记具体议题上的观点分歧，和 stakes 不重复抄。
  disagreements.others：分歧双方以外、在这个议题上开过口的人都要列，别只记吵的两个人。很多人不会直说「我站谁」，
  而是用追问（「还有谁有这个需求？」）、拉回定义（「先确定是 A 还是 B」）、提新顾虑（「这样会重复提醒」）来表态——
  按他的话客观上帮了哪一边判 lean；真没倾向的写中立。（例：一人追问、一人拉回范围、一人提重复提醒，其实都在帮「先缩范围」，第一版全漏了）
- progress：站会、进度同步、PO/PI 同步这类会才填，每个汇报的团队或人一行；需求沟通、演示类会给空数组。
- milestones：会上提到的所有具体时间节点（发版、提测、截止、评审、上线），按时间排；没有就空数组。
- impact_on_me：按背景里{me}负责的产品判断：会上讨论到这些产品（含它们的数据、接口、工作量），就算{me}一句话没说也要写——
  要{me}这边出数据、改系统、报工作量、配合确认、或会被影响的；写清影响，不要照抄 todos。只有完全没涉及{me}的产品才给空数组。
  （反例：要估的是{me}负责的平台的工作量，{me}没发言就被判成无关。）
- owners：只判下面参会人清单里{owner_scope}「负责产品」为空或带 ? 的人：按会议主题和他在会上讲的内容，判断他负责或代表哪个产品/系统
  （如 CRM、会员中心、订单系统）。product 只写系统/产品的短名（2~8 字，用会上的叫法），不写职责描述；
  只是来开会、没体现负责什么的不列，没把握不列。
- followups：逐条对照下面「之前会议的未完事项」，本场提到了就写进展；没提到的写「本场未提」但只列和本场主题相关的，无关的不列。

## 会议
标题：{title}

## 参会人（公司 / 团队 / 已知负责产品）
{attendees}

## 之前会议的未完事项
{history}

## 之前会议已定
{decided}

## 已知名词（不用再列进 new_terms）
{known}

## 逐字稿
{transcript}"""


def history(cfg: dict, m: Meeting) -> list[dict]:
    """之前几场会（已处理、在时间窗内）的待办和待确认，给提炼对照进展。"""
    out = []
    for o in meetings(cfg):
        if len(out) >= cfg["summary"]["history"] or o.base == m.base:
            continue
        if not (0 < (m.start - o.start).total_seconds() <= cfg["summary"]["history_days"] * 86400):
            continue
        s = json.loads(o.f("result.json").read_text()).get("summary", {}) if o.f("result.json").exists() else {}
        items = [f"[待办] {t['text']}（{t.get('owner', '')}）" for t in s.get("todos", [])]
        items += [f"[待确认] {q['text']}" for q in s.get("open_questions", [])]
        decided = [d["text"] for d in s.get("decisions", [])]
        if items or decided:
            out.append({"from": f"{s.get('title') or o.meta.get('title', '')} {o.start:%m-%d}",
                        "items": items, "decided": decided})
    return out


# 会议类型标签：后面不同类型可以开不同的分析策略（现状/口径这类模块只在需求、方案、演示类会里有内容）
MEETING_TYPES = {
    "站会": "每人轮流报昨天/今天/阻塞，十几分钟到半小时",
    "进度同步": "对齐项目或任务进展，没有新需求",
    "需求沟通": "业务提出要做什么，和产品/技术对齐范围、字段、规则、工作量",
    "方案评审": "有一份成型方案（文档/设计稿/架构）拿出来让大家挑问题、拍板；只是边聊边定范围不算",
    "系统演示": "有人共享屏幕走一遍系统或流程给大家看",
    "跨团队对接": "两个以上团队/部门对接口、流程、职责边界",
    "问题排查": "围绕线上问题/缺陷定位原因、定修复",
    "决策拍板": "主要目的是在几个选项里做决定",
    "培训分享": "单向讲解知识或经验",
    "宣讲动员": "组织方宣布活动/制度/规则并动员大家参与，带答疑（如黑客松启动会、制度宣贯）",
    "访谈": "一方提问了解另一方的情况或需求",
    "其他": "以上都不像",
}


def attendee_lines(cfg: dict, m: Meeting) -> str:
    """部门要拿 Teams 原名查（「(ABC-AO2)」这类代码在原名里），先换成称呼就查不到了（10-27 Nora/Oscar 全成「?」）。"""
    table, out, seen = store.org(cfg), [], set()
    for raw in [cfg["me_name"]] + m.attendees:  # Teams 名单不含自己
        name = store.canonical(cfg, raw)
        if name in seen:
            continue
        seen.add(name)
        company, team = store.dept(cfg, raw, table)
        out.append(f"- {name}：{company or '?'} / {team or '?'} / {store.product(cfg, raw, table) or '?'}")
    return "\n".join(out)


def summarize(cfg: dict, m: Meeting, lines: list[dict], shots: str = "", dead: list = ()) -> tuple[dict, dict]:
    hist = history(cfg, m)
    prompt = SUMMARY_PROMPT.format(types="；".join(f"{k}（{v}）" for k, v in MEETING_TYPES.items()),
        me=cfg["me_name"], context=f"背景：{cfg['context']}" if cfg["context"] else "",
        owner_scope=f"{cfg['owner_scope']}、且" if cfg.get("owner_scope") else "",
        title=m.meta.get("title", ""), attendees=attendee_lines(cfg, m) or "（无名单）",
        date=f"{m.start:%Y-%m-%d}", weekday="周" + "一二三四五六日"[m.start.weekday()],
        history="\n".join(f"### {h['from']}\n" + "\n".join(h["items"]) for h in hist if h["items"]) or "（无）",
        decided="\n".join(f"### {h['from']}\n" + "\n".join(h["decided"]) for h in hist if h["decided"]) or "（无）",
        known="\n".join(f"{t}：{m_}" for t, m_ in store.known_terms(cfg).items()) or "（无）",
        transcript=_numbered([{**x, "who": cfg["me_name"] if x["who"] == "我" else x["who"]} for x in lines]))
    if m.f("notes.md").exists() and (notes := m.f("notes.md").read_text().strip()):  # 用户会后补的更正，重跑不丢
        prompt += "\n\n## 记录者会后更正（优先于逐字稿）\n" + notes
    if m.f("live.json").exists():  # ponytail: 拆会 / 续录后速记时间按录音起点算，可能和本场逐字稿差几分钟
        from . import live
        if jot := live.notes_text(json.loads(m.f("live.json").read_text())):
            prompt += ("\n\n## 记录者会中速记（[mm:ss] 是记下的时间，比说话时间晚几秒到几分钟）\n"
                       "这是记录者当时觉得要紧的点：tldr、结论、待办要覆盖到它们；内容仍以逐字稿为准，"
                       "速记和逐字稿对不上的放 open_questions，不要按速记编。\n" + jot)
    if shots:  # 共享屏幕上的系统页面、表格，逐字稿里只有「这个」「这里」
        prompt += ("\n\n## 会中截图（看图模型读出的画面，[mm:ss] 对应逐字稿时间）\n"
                   "讲到「这个页面」「这一列」时可用它补全指代；结论仍以逐字稿为准，ts 填逐字稿里的时间。\n" + shots)
    if dead:
        prompt += ("\n\n## 对方声音没录到的时段\n" + "、".join(f"{mmss(a)}–{mmss(b)}" for a, b in dead)
                   + "\n这些时段会上说的话逐字稿里没有（可能是答疑、讨论）。tldr 最后加一条点明，"
                   "并在 open_questions 里提醒去会议录像/找人补；不要把这段当成「没人说话」去推结论。")
    return _chat(cfg, prompt)


def mmss(sec: float) -> str:
    return f"{int(sec) // 60:02d}:{int(sec) % 60:02d}"


def secs(ts: str | None) -> int:
    """「mm:ss」→ 秒；AI 偶尔给空或乱写，当 0。"""
    try:
        mm, ss = str(ts).split(":")[-2:]
        return int(mm) * 60 + int(ss)
    except ValueError:
        return 0


def apply_terms(lines: list[dict], terms: list[dict]) -> list[tuple[str, str]]:
    """只替换本场 LLM 按上下文确认过的写法；历史词表只给 LLM 当参考，不盲换——
    「凌晨」这场是人名，下场可能真是凌晨三点。长的先换，免得短词截断长词；
    单字会误伤正文，误写是标准写法子串（KF→KFT）会越换越长，都跳过。"""
    swaps = [(v, t["canonical"]) for t in terms for v in t["variants"]
             if v != t["canonical"] and len(v) >= 2 and v not in t["canonical"]]
    swaps.sort(key=lambda x: -len(x[0]))
    # 英文写法只换整词：10-29 黑客松会「ha」把 SharePoint/chapter 换成「S黑客马拉松rePoint」「c黑客马拉松pter」
    pats = [(re.compile(rf"(?<![A-Za-z0-9]){re.escape(v)}(?![A-Za-z0-9])") if v[0].isascii() or v[-1].isascii()
             else re.compile(re.escape(v)), k) for v, k in swaps]
    for x in lines:
        for p, k in pats:
            x["text"] = p.sub(lambda _: k, x["text"])
    return swaps


def rename_map(speakers: dict) -> dict[str, str]:
    """high/medium 直接改名，low 只标疑似。"""
    out = {}
    for tag, sp in speakers.items():
        if (name := sp.get("name")) and str(name).strip().lower() not in ("null", "none", "未知"):  # AI 偶尔把 null 写成字符串
            out[tag] = name if sp.get("confidence") in ("high", "medium") else f"{tag}（疑似{name}）"
    return out


def merge_same(names: dict[str, str], same: list, at: float) -> dict[str, str]:
    """声音很像的标签连成组（A~C、C~D ⇒ A/C/D 一组）：
    组里没人认出 → 都叫字母最前的那个标签；只认出一个名字 → 全组跟着叫它；
    认出了两个以上不同名字 → 不动，以 AI 判断为准。"""
    parent: dict[str, str] = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            x = parent[x]
        return x

    for a, b, sc in same:
        if sc >= at:
            parent[find(a)] = find(b)
    groups: dict[str, list[str]] = {}
    for t in parent:
        groups.setdefault(find(t), []).append(t)
    names = dict(names)
    for tags in groups.values():
        known = {names[t] for t in tags if t in names}
        if len(known) > 1:
            continue
        target = known.pop() if known else min(tags)
        for t in tags:
            if t != target:
                names[t] = target
    return names


# ---------- 输出 ----------

def paragraphs(cfg: dict, lines: list[dict]) -> list[dict]:
    """同一人连续发言并成一段；每段一个块 ID（^t0327），Obsidian 里 [[#^t0327]] 能跳过去。"""
    me, paras, used = cfg["me_name"], [], set()
    for x in lines:
        who = me if x["who"] == "我" else x["who"]
        if paras and paras[-1]["who"] == who:
            paras[-1]["text"] += x["text"]
            continue
        mm, ss = divmod(int(x["t"]), 60)
        bid = f"t{mm:02d}{ss:02d}"
        while bid in used:
            bid += "b"
        used.add(bid)
        paras.append({"t": int(x["t"]), "ts": f"{mm:02d}:{ss:02d}", "who": who, "text": x["text"], "id": bid})
    return paras


def anchor(paras: list[dict], ts: str) -> str:
    """mm:ss → 不晚于它的最近一段的块 ID。"""
    try:
        mm, ss = (int(p) for p in ts.split(":"))
    except (ValueError, AttributeError):
        return ""
    sec, best = mm * 60 + ss, paras[0]["id"] if paras else ""
    for p in paras:
        if p["t"] > sec:
            break
        best = p["id"]
    return best


def render_summary(s: dict, paras: list[dict], suspects: list[dict] = ()) -> list[str]:
    def ref(ts):
        bid = anchor(paras, ts)
        return f" [[#^{bid}|{ts}]]" if bid else ""

    def due(t):
        if t.get("due_date"):
            return f"（{t.get('due') or ''} → {t['due_date']}）".replace("（ → ", "（")
        return f"（{t['due']}）" if t.get("due") else ""

    def oral(t):
        return " `口头`" if t.get("kind") == "口头承诺" else ""

    # 楼层：先看要做什么，再看依据，核对类（可能听错）放最后；和之前已定不一致少见但要紧，紧跟结论
    out = []
    if s.get("tldr"):
        out += ["## 一句话结论", ""] + [f"- {t}" for t in s["tldr"]] + [""]
    if s.get("background"):
        out += ["## 背景", "", s["background"], ""]
    if s.get("conflicts"):
        out += [f"> ⚠️ **和之前已定不一致**：{c['now']}{ref(c.get('ts'))}；之前（{c.get('from', '')}）：{c['before']}"
                for c in s["conflicts"]] + [""]
    st = s.get("stakes") or {}
    if st.get("parties") or st.get("moves"):
        out += ["## 各方立场与利益", ""]
        if st.get("parties"):
            out += ["| 一方 | 代表 | 要什么 | 主张 | 底线 | 论据 | 推动力 | 原文 |", "|---|---|---|---|---|---|---|---|"]
            out += [f"| {x.get('party', '')} | {x.get('people', '')} | {x.get('wants', '')} | {x.get('stance', '')} | {x.get('bottom_line', '')} | {x.get('logic', '')} | {x.get('clout', '')} |{ref(x.get('ts')).replace('|', chr(92) + '|')} |"
                    for x in st["parties"]] + [""]
        if any(x.get("fallback") or x.get("tactics") for x in st.get("parties") or []):
            out += ["| 一方 | 退路 | 推法 |", "|---|---|---|"] + [
                f"| {x.get('party', '')} | {x.get('fallback', '')} | {x.get('tactics', '')} |" for x in st["parties"]] + [""]
        out += [f"- **{x.get('type', '')}**：{x.get('issue', '')} —— {x.get('what', '')}" + (f" → {x['result']}" if x.get("result") else "") + ref(x.get("ts"))
                for x in st.get("moves") or []] + [""]
    if st.get("decision_rights"):
        out += ["## 谁说了算", "", "| 事 | 有权拍板 | 能卡住 | 会上谁说定了 | 状态 | 原文 |", "|---|---|---|---|---|---|"]
        out += [f"| {x.get('item', '')} | {x.get('decider', '')} | {x.get('veto', '')} | {x.get('announced_by', '')} | {x.get('settled', '')} |{ref(x.get('ts')).replace('|', chr(92) + '|')} |"
                for x in st["decision_rights"]] + [""]
    if st.get("shifts"):
        out += ["## 推出去的活与责任", ""] + [
            f"- {x.get('from', '')} → {x.get('to', '')}：{x.get('what', '')}（{x.get('response', '')}）{ref(x.get('ts'))}" for x in st["shifts"]] + [""]
    ns = s.get("next_steps") or {}
    if ns.get("plan") or ns.get("impact_on_me"):
        out += ["## 下一步", ""] + ([ns["plan"], ""] if ns.get("plan") else [])
        if ns.get("impact_on_me"):
            out += ["**对我方的影响**", ""] + [f"- {x['text']}{ref(x.get('ts'))}" for x in ns["impact_on_me"]]
        out.append("")
    if s.get("progress"):
        out += ["## 进度", "", "| 团队/人 | 进展 | 下一步 | 阻塞/风险 | 时间节点 | 原文 |", "|---|---|---|---|---|---|"]
        out += [f"| {x.get('who', '')} | {x.get('done', '')} | {x.get('next', '')} | {x.get('risk', '')} | {x.get('dates', '')} |{ref(x.get('ts')).replace('|', chr(92) + '|')} |"
                for x in s["progress"]] + [""]
    if s.get("milestones"):
        out += ["## 时间节点", ""] + [f"- **{x.get('date_iso') or x.get('date', '')}** {x.get('what', '')}" + (f"（{x['who']}）" if x.get("who") else "") + ref(x.get("ts"))
                                    for x in s["milestones"]] + [""]
    mine = [t for t in s.get("todos", []) if t.get("mine")]
    if mine:
        out += ["## 我的待办", ""] + [
            f"- [ ] {t['text']}{oral(t)}{due(t)}{ref(t.get('ts'))}" for t in mine] + [""]
    if s.get("topics"):
        out += ["## 议题", ""] + [f"- **{t['title']}**{ref(t.get('start'))}：{t.get('summary', '')}" for t in s["topics"]] + [""]
    if s.get("decisions"):
        out += ["## 已定", ""] + [f"- {d['text']}" + (f"（{d['by']}）" if d.get("by") else "") + ref(d.get("ts"))
                                   for d in s["decisions"]] + [""]
    others = [t for t in s.get("todos", []) if not t.get("mine")]
    if others:
        out += ["## 待办", ""] + [f"- [ ] {t['text']} —— {t.get('owner') or '待定'}{oral(t)}{due(t)}{ref(t.get('ts'))}"
                                   for t in others] + [""]
    if s.get("open_questions"):
        out += ["## 没定 / 待确认", ""] + [f"- {q['text']}" + (f" —— {q['who']} 确认" if q.get("who") else "")
                                         + ref(q.get("ts")) for q in s["open_questions"]] + [""]
    if s.get("requirements"):
        out += ["## 需求点", "", "| 需求 | 提出人 | 涉及系统 | 优先级信号 | 原文 |", "|---|---|---|---|---|"]
        # 表格里链接别名的 | 要转义，不然会把列切乱
        out += [f"| {q['text']} | {q.get('raised_by', '')} | {q.get('system', '')} | {q.get('signal', '')} |{ref(q.get('ts')).replace('|', chr(92) + '|')} |"
                for q in s["requirements"]] + [""]
    if s.get("current_state"):
        out += ["## 现状", ""]
        for i, c in enumerate(s["current_state"], 1):
            who = "、".join(x for x in (c.get("system"), c.get("actor")) if x)
            out.append(f"{i}. {c['step']}" + (f"（{who}）" if who else "") + (" `人工`" if c.get("manual") else "")
                       + ref(c.get("ts")) + (f"\n   - ⚠️ {c['pain']}" if c.get("pain") else ""))
        out.append("")
    if s.get("systems_data"):
        out += ["## 系统与数据口径", "", "| 系统/文件 | 字段/规则 | 内容 | 原文 |", "|---|---|---|---|"]
        out += [f"| {d.get('system', '')} | {d.get('item', '')} | {d.get('detail', '')} |{ref(d.get('ts')).replace('|', chr(92) + '|')} |"
                for d in s["systems_data"]] + [""]
    if s.get("disagreements"):
        out += ["## 分歧与立场", ""]
        for d in s["disagreements"]:
            out.append(f"- **{d['topic']}**{ref(d.get('ts'))}")
            out += [f"  - {p['who']}：{p['stance']}" + (f"（{p['reason']}）" if p.get("reason") else "")
                    for p in d.get("positions", [])]
            out += [f"  - ↳ {o.get('who', '')}【{o.get('lean', '')}" + (f" → 偏 {o['side']}" if o.get("side") else "") + f"】{o.get('note', '')}{ref(o.get('ts'))}"
                    for o in d.get("others") or []]
        out.append("")
    if s.get("new_terms"):
        out += ["## 新名词（AI 推测，确认后进名词表）", ""] + [
            f"- **{n['term']}**：{n.get('guess', '')}（{n.get('evidence', '')}）{ref(n.get('ts'))}" for n in s["new_terms"]] + [""]
    if s.get("followups"):
        out += ["## 和之前会议的连接", ""] + [
            f"- 【{f['status']}】{f['item']}（{f['from']}）" + (f"：{f['detail']}" if f.get("detail") else "")
            + (ref(f["ts"]) if f.get("ts") else "") for f in s["followups"]] + [""]
    if suspects:  # Obsidian 折叠块，默认收起
        out += [f"> [!note]- 可能听错（{len(suspects)} 处）"] + [
            f"> - 「{x['text'][:40]}」{ref(x['ts'])} —— {x['reason']}" for x in suspects] + [""]
    return out


def attendee_groups(cfg: dict, m: Meeting, result: dict) -> dict:
    """参会人按 公司 → 团队 分组（归属查 _组织.md）。会议软件没给名单就用认出的说话人。
    返回 {"count", "note", "groups": [{"company", "teams": [{"team", "people": [{"name", "product"}]}]}]}，纪要和网页头部共用。"""
    raw = m.attendees
    note = ""
    if not raw:
        raw = list(dict.fromkeys(s["name"] for s in (result.get("speakers") or {}).values()
                                 if s.get("name") and s.get("confidence") != "low"))
        note = "会议软件没给名单，按认出的说话人"
    if not raw:
        return {"count": 0, "note": note, "groups": []}
    if cfg["me_name"] not in {store.canonical(cfg, x) for x in raw}:  # Teams 名单不含自己
        raw = [cfg["me_name"]] + raw
    table, groups, seen = store.org(cfg), {}, set()
    here = {store.canonical(cfg, o.get("name", "")): o.get("product", "")
            for o in (result.get("summary") or {}).get("owners") or []}  # 本场 AI 判的负责产品
    for p in raw:
        name = store.canonical(cfg, p).split(" 设备上的某人")[0]
        if name in seen:  # 线下补的「Rachel」和 Teams 的「Li, Rachel (ABC-XT)」是同一人
            continue
        seen.add(name)
        company, team = store.dept(cfg, p, table)
        prod = store.product(cfg, p, table) or here.get(name, "")
        prod = "" if prod == "无" else prod  # 「无」= 用户确认不对应具体产品，只用来挡住 AI 再猜
        groups.setdefault(company, {}).setdefault(team, []).append({"name": name, "product": prod})
    order = cfg.get("company_order") or []
    rank = lambda c: (order.index(c) if c in order else len(order) + (0 if c else 1), c)  # noqa: E731
    return {"count": len(seen), "note": note, "groups": [
        {"company": c, "teams": [{"team": t, "people": ps} for t, ps in sorted(groups[c].items(), key=lambda x: (not x[0], x[0]))]}
        for c in sorted(groups, key=rank)]}


def render_attendees(cfg: dict, m: Meeting, result: dict) -> list[str]:
    g = attendee_groups(cfg, m, result)
    if not g["count"]:
        return []
    who = lambda p: f"{p['name']}（{p['product']}）" if p["product"] else p["name"]  # noqa: E731
    out = [f"## 参会人（{g['count']}）" + (f"（{g['note']}）" if g["note"] else ""), ""]
    for c in g["groups"]:
        out.append(f"- **{c['company'] or '公司待补'}**（{sum(len(t['people']) for t in c['teams'])}）")
        out += [f"  - {t['team'] or '团队待补'}：{'、'.join(map(who, t['people']))}" for t in c["teams"]]
    return out + [""]


def talk_stats(lines: list[dict], attendees: list[str]) -> dict:
    """发言分布：每人说了多久、占比、句数、打断别人几次；参会却一句没说的人。不调 AI。
    打断 = 别人这句还没说完（重叠 >0.5s）就开口。"""
    per: dict[str, dict] = {}
    for x in lines:
        d = per.setdefault(x["who"], {"name": x["who"], "sec": 0.0, "lines": 0, "interrupts": 0})
        d["sec"] += x.get("b", x["t"]) - x.get("a", x["t"])
        d["lines"] += 1
    seq = sorted((x for x in lines if "a" in x and "b" in x), key=lambda x: x["a"])
    for prev, cur in zip(seq, seq[1:]):
        if cur["who"] != prev["who"] and prev["b"] - cur["a"] > 0.5:
            per[cur["who"]]["interrupts"] += 1
    total = sum(d["sec"] for d in per.values()) or 1
    rows = sorted(per.values(), key=lambda d: -d["sec"])
    for d in rows:
        d["share"] = round(d["sec"] / total * 100)
        d["sec"] = round(d["sec"])
    spoke = {d["name"] for d in rows}
    return {"rows": rows, "silent": [a for a in dict.fromkeys(attendees) if a not in spoke]}


def render_talk(t: dict) -> list[str]:
    if not t.get("rows"):
        return []
    out = ["## 发言分布", "", "| 人 | 时长 | 占比 | 句数 | 打断别人 |", "|---|---|---|---|---|"]
    out += [f"| {d['name']} | {d['sec'] // 60}分{d['sec'] % 60:02d}秒 | {d['share']}% | {d['lines']} | {d['interrupts']} |" for d in t["rows"]]
    if t.get("silent"):
        out += ["", f"没发言：{'、'.join(t['silent'])}（线下的人可能算在别人设备上）"]
    return out + [""]


def meeting_types(m: Meeting, result: dict) -> list[str]:
    """AI 判的类型；标题就写着 Demo/演示的不等 AI 分析（ponytail: 只按标题认演示会，别的类型要靠内容判）。"""
    types = list(result.get("summary", {}).get("types", []))
    if re.search(r"\bdemo\b|演示", m.meta.get("title", ""), re.I) and "系统演示" not in types:
        types.insert(0, "系统演示")
    return types


def render(cfg: dict, m: Meeting, lines: list[dict], result: dict, voice: dict) -> str:
    out = ["---", f"title: \"{m.meta.get('title', '')}\"", f"date: {m.start:%Y-%m-%d %H:%M}",
           f"app: {m.meta.get('appName', '')}", f"duration_min: {m.minutes}",
           "participants: " + json.dumps(m.meta.get("participants") or [], ensure_ascii=False),  # Teams 名字带逗号（Smith, Tom），要加引号
           "tags: " + json.dumps(["会议逐字稿"] + [f"会议类型/{t}" for t in meeting_types(m, result)], ensure_ascii=False),
           "---", ""]
    ai_title = result.get("summary", {}).get("title")
    out += [f"# {ai_title or m.meta.get('title', '')} · {m.start:%Y-%m-%d %H:%M}", ""]
    if ai_title:
        out += [f"> 原标题：{m.meta.get('title', '')}", ""]
    if m.f("notes.md").exists() and (notes := m.f("notes.md").read_text().strip()):
        out += [f"> 会后备注：{x}" for x in notes.splitlines() if x.strip()] + [""]
    if m.f("live.json").exists() and (jot := json.loads(m.f("live.json").read_text()).get("notes")):
        out += [f"> 会中速记 [{x['at']}]：{x['text']}" for x in jot] + [""]
    out += render_attendees(cfg, m, result)
    paras = paragraphs(cfg, lines)
    if result.get("summary_error"):
        out += [f"> ⚠️ 会议提炼失败：{result['summary_error']}", ""]
    dead = result.get("dead_air") or []
    if dead:
        out += ["> ⚠️ 对方声音可能没录到：" + "、".join(f"{mmss(a)}–{mmss(b)}（{b - a} 秒）" for a, b in dead)
                + "。也可能是这段没人说话；如有发言，不在逐字稿里，可用会议转录比对（scribe compare）或录像补", ""]
    out += render_summary(result.get("summary", {}), paras, result.get("suspects", []))
    asides = [(secs(x.get("from")), secs(x.get("to")), x.get("topic", "")) for x in result.get("summary", {}).get("asides") or []]
    aside = lambda x: x["who"] in ("我", cfg["me_name"]) and any(a <= x["t"] <= b for a, b, _ in asides)  # noqa: E731  旁聊只剔记录者的话，同时段主讲照算
    me = lambda w: cfg["me_name"] if w == "我" else w  # noqa: E731  逐字稿里「我」显示成名字，统计也要（10-29 表里「我」3 分钟、下面又说张三没发言）
    out += render_talk(talk_stats([dict(x, who=me(x["who"])) for x in lines if not aside(x)],  # 旁聊不算本会发言
                                  [store.canonical(cfg, a) for a in [cfg["me_name"]] + m.attendees]))
    shots = result.get("shots") or []
    rel = quote(f"_附件/{m.start:%Y-%m-%d %H%M}")  # 附件夹在逐字稿旁边，Obsidian 按相对路径嵌图
    inline = [x for x in shots if x.get("relevant")]
    out += ["## 逐字稿"]
    other = result.get("compare") or {}
    cuts = sorted([(c["at"], f"> ⚡ [{mmss(c['at'])}] 断线重连，中断约 {c['gap']} 秒") for c in m.meta.get("segments", [])[1:]]
                  + [(a, f"> 🔇 [{mmss(a)}–{mmss(b)}] 对方声音可能没录到" + "".join(
                      f"\n> {other['source']} [{mmss(x['t'])}] {x['who']}：{x['text']}" for x in other.get("gap_fill", []) if a - 2 <= x["t"] <= b + 2)) for a, b in dead]
                  + [(a, f"> 💬 [{mmss(a)}–{mmss(b)}] 旁聊（与本会无关，未计入纪要）：{t}") for a, b, t in asides])
    for i, p in enumerate(paras):
        while cuts and cuts[0][0] <= p["t"]:
            out += ["", cuts[0][1]]
            cuts = cuts[1:]
        out += ["", f"**[{p['ts']}] {p['who']}**：{p['text']} ^{p['id']}"]
        nxt = paras[i + 1]["t"] if i + 1 < len(paras) else float("inf")
        for x in inline:  # 截图插在截图时刻正在说的那段后面
            if (p["t"] <= x["t"] or i == 0) and x["t"] < nxt:
                mm, ss = divmod(x["t"], 60)
                out += ["", f"![](<{rel}/{quote(x['file'])}>)", f"> 📷 [{mm:02d}:{ss:02d}] " + x.get("desc", "").replace("\n", " ")]
    if rest := [x for x in shots if not x.get("relevant")]:
        judged = any("relevant" in x for x in shots)
        out += ["", "## " + ("未归入的截图（判为与会议无关，可在网页上改）" if judged else "会中截图（点「AI 分析」后按内容插进逐字稿）"), ""]
        for x in rest:
            mm, ss = divmod(x["t"], 60)
            out.append(f"- [{mm:02d}:{ss:02d}] [{x['file']}](<{rel}/{quote(x['file'])}>)" + (f"：{x['reason']}" if x.get("reason") else ""))
    if n := m.meta.get("muted_dropped"):
        out += ["", f"> 🔇 闭麦时麦克风录到的 {n} 句已删除（会上听不到，原文和录音都不保留）"]
    if other:
        out += ["", f"## 和{other['source']}比对", ""]
        if other.get("error"):
            out.append(f"> ⚠️ 没比成：{other['error']}（文字重合 {pct(other['matched'])}）")
        else:
            out.append(f"本地录音时段内共 {other['cues']} 条，文字重合 {pct(other['matched'])}；断音段补回 {len(other['gap_fill'])} 条（见逐字稿 🔇 处），本地可能漏 {len(other['missing'])} 条：")
            out += ["", *[f"- [{mmss(x['t'])}] {x['who']}：{x['text']}" for x in other["missing"]]]
    if result.get("error"):
        out += ["", f"> ⚠️ AI 校对失败，以下为原始标签：{result['error']}"]
    if sp := result.get("speakers"):
        out += ["", "---", "", "## AI 说话人判定（可核对）", "",
                "| 标签 | 判定 | 把握 | 声纹最像 | 依据 |", "|---|---|---|---|---|"]
        for tag, s in sp.items():
            vm = "、".join(f"{n} {pct(sc)}" for n, sc in voice.get(tag, [])) or "—"
            out.append(f"| {tag} | {s.get('name') or '未知'} | {s.get('confidence', '')} | {vm} | {s.get('evidence', '')} |")
    if result.get("terms"):
        out += ["", "## 本场归一的词", ""] + [
            f"- {'、'.join(t['variants'])} → **{t['canonical']}**（{t.get('evidence', '')}）" for t in result["terms"]]
    if result.get("new_people"):
        out += ["", "## 名单外的新人名（确认后可加进人员名单）", ""] + [
            f"- {p['name']}：{p.get('evidence', '')}" for p in result["new_people"]]
    return "\n".join(out) + "\n"


def voice_speakers(cfg: dict, voice: dict) -> dict:
    """不调 AI 时只靠声纹认人：相似度过「同一人阈值」就标名字。"""
    out = {}
    for tag, matches in voice.items():
        if tag == "我" or tag.startswith("_") or not matches:
            continue
        name, sc = matches[0]
        if sc - TIER_PEN.get(voice.get("_tier", {}).get(name, ""), 0) >= cfg["voice"]["strong"]:
            out[tag] = {"name": name, "confidence": "high", "evidence": f"声纹比对 {name} {pct(sc)}（未做 AI 分析）", "by": "voice"}
    return out


def nearby_voice(cfg: dict, m: Meeting, muted: list[dict]) -> str | None:
    """闭麦时麦克风录到的声音，强匹配到本人以外的某个人就返回名字。认不出的（远处杂音、声纹很低）照旧不算发言。"""
    # ponytail: 整段闭麦句一起判，同时混两个人时靠后面 split_by_voice 拆；只差一点过线的宁可单列
    e = embed(cfg, m, [{**x, "who": "我"} for x in muted])
    v = match(cfg, e, voice_tiers(cfg, m, muted)).get("我") or []
    if not v or v[0][0] == cfg["me_name"]:
        return None
    pen = TIER_PEN.get(voice_tiers(cfg, m, muted).get(v[0][0], ""), 0)
    return v[0][0] if v[0][1] - pen >= cfg["voice"]["strong"] else None


def me_not_main(cfg: dict, voice: dict, speakers: dict) -> dict | None:
    """麦克风里说得最多的默认是「我」；但会议室里身边人可能比我说得多（10-26 FlowHub 会：「我」和本人声纹 0.30，
    「现场同事B」0.92）。本人已在别的标签上被声纹认出、且「我」对不上本人时，把「我」改认成别人。"""
    me = cfg["me_name"]
    if "我" not in voice or dict(voice.get("我", [])).get(me, 0) >= cfg["voice"]["weak"]:  # 线下会没有「我」标签
        return None
    if not any(sp.get("name") == me for t, sp in speakers.items() if t != "我"):
        matches = voice.get("我") or []
        if me not in store.voiceprints(cfg) or (len(matches) and me not in dict(matches) and matches[-1][1] >= cfg["voice"]["weak"]):
            return None  # 库里没有本人，或本人只是没排进前几名：判断不了
        if matches and matches[0][0] != me and matches[0][1] >= cfg["voice"]["strong"]:
            return {"name": matches[0][0], "confidence": "medium",
                    "evidence": f"麦克风里的声音和{me}声纹对不上（{dict(matches).get(me, 0)}），最像 {matches[0][0]}"}
        return {"name": "麦克风旁的人（未确认）", "confidence": "medium",
                "evidence": f"麦克风里的声音和{me}声纹对不上（{dict(matches).get(me, 0)}）"}
    top = (voice.get("我") or [None])[0]
    name = top[0] if top and top[0] != me and top[1] >= cfg["voice"]["strong"] else "现场同事"
    return {"name": name, "confidence": "medium",
            "evidence": f"麦克风里说得最多的不是{me}（声纹 {dict(voice.get('我', [])).get(me, 0)}），{me}已由声纹在别的标签认出"}


def analyzed(m: Meeting) -> bool:
    """这场是否做过 AI 分析（之后纠正说话人等重跑时沿用）。"""
    if not m.f("result.json").exists():
        return False
    r = json.loads(m.f("result.json").read_text())
    return r.get("mode") == "ai" or ("mode" not in r and bool(r.get("usage")))  # 早期结果没有 mode，调过 AI 就有 usage


WEB = "http://127.0.0.1:8767"


def notify(cfg: dict, title: str, body: str, base: str | None = None) -> None:
    """macOS 系统通知。装了 terminal-notifier 就用它（点通知打开那场会），没装用 osascript。发不出去不影响处理。"""
    if not cfg.get("notify", True) or sys.platform != "darwin":  # ponytail: Windows 先不弹通知，管理页里看状态
        return
    tn = shutil.which("terminal-notifier") or ("/opt/homebrew/bin/terminal-notifier"
                                              if Path("/opt/homebrew/bin/terminal-notifier").exists() else None)
    if tn:
        url = f"{WEB}/#meeting/{base}" if base else WEB
        subprocess.run([tn, "-title", "Meeting Scribe", "-subtitle", title, "-message", body, "-open", url,
                        "-sound", "Glass", "-group", base or "scribe"], capture_output=True)
        return
    q = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')  # noqa: E731  AppleScript 字符串转义
    subprocess.run(["osascript", "-e", f'display notification "{q(body)}" with title "{q(title)}" sound name "Glass"'],
                   capture_output=True)


def done_message(m: Meeting, ai: bool) -> tuple[str, str]:
    r = json.loads(m.f("result.json").read_text())
    s = r.get("summary", {})
    title = s.get("title") or m.meta.get("title", "")
    who = len({n for n in r.get("names", {}).values()} | set(r.get("tags", [])) - set(r.get("names", {}))) + 1
    if ai and s:
        mine = sum(1 for t in s.get("todos", []) if t.get("mine"))
        return "AI 分析完成", f"{title}：{len(s.get('todos', []))} 条待办（我的 {mine} 条）、{len(s.get('decisions', []))} 条已定"
    return "逐字稿已生成", f"{title} · {m.minutes} 分钟 · {who} 人发言"


def process(cfg: dict, m: Meeting, log=print, ai: bool | None = None) -> Path:
    """ai=None：按设置「每场自动 AI 分析」，或这场之前分析过就沿用上次的 AI 结果（不再调 AI）；True 重新分析；False 不用 AI。"""
    if m.meta.get("restored"):  # 从纪要补回的会：没录音没转写，重跑会把纪要覆盖成空的（restore.py）
        raise RuntimeError("这场的录音和转写已经没了，只留了纪要，不能重新处理或分析")
    reuse = ai is None and analyzed(m)
    if ai is None:
        ai = cfg["llm"]["auto"] or reuse
    ai = ai and cfg["llm"]["enabled"]
    running = m.f("meta.running")
    running.write_text(str(time.time()))
    m.f("error.txt").unlink(missing_ok=True)
    try:
        out = _process(cfg, m, log, ai, reuse)
        if cfg["storage"]["compress"]:
            try:
                compact(m)
            except Exception as e:  # 压缩失败不影响逐字稿，原 wav 还在
                log(f"压缩录音跳过：{e}")
        try:
            notify(cfg, *done_message(m, ai), base=m.base)
        except Exception:
            pass
        return out
    except Exception as e:
        m.f("error.txt").write_text(str(e))
        notify(cfg, "会议处理失败", f"{m.meta.get('title', m.base)}：{str(e)[:80]}", base=m.base)
        raise
    finally:
        running.unlink(missing_ok=True)


def _process(cfg: dict, m: Meeting, log, ai: bool, reuse: bool = False) -> Path:
    if m.meta.get("premium"):  # 用户标过的重要会才用贵模型
        cfg = {**cfg, "llm": {**cfg["llm"], "premium": True}}
    asr_cache = m.f("asr.json")
    lines = json.loads(asr_cache.read_text()) if asr_cache.exists() else None
    if lines is None or (lines and "a" not in lines[0]):  # 转过就只重跑声纹 + AI 校对，不再花转写钱（转出来是空的也算转过）
        log("转写中…")
        lines = asr(cfg, m)
        asr_cache.write_text(json.dumps(lines, ensure_ascii=False))
    # 会议窗口探针（要在声纹之前：声纹按参会名单分档，10-28 早会名单还空着，老周 0.62 被当成「会上提到」没认）：磁贴名字当参会名单；开麦时段给对方标签打底（一个账号多个声音=会议室，不按账号认）
    from . import tiles
    tile_names, on = tiles.timeline(m)
    if tile_names:  # 录音 App 自己读的名单不可靠（10-26 读成了侧边栏菜单），有磁贴就以磁贴为准
        m.meta["participants"] = tile_names
    # 录音 App 的标题是开录那一刻的窗口名，常是入会预览或主窗口页签（10-27 抓成「Teams OKR」）；会议窗口名为准
    if (tt := tiles.title(m)) and tt != m.meta.get("title"):
        m.meta.setdefault("raw_title", m.meta.get("title", ""))
        m.meta["title"] = tt
    if tile_names or tt:
        m.meta_path.write_text(json.dumps(m.meta, ensure_ascii=False, indent=2))
    lines = sorted((dict(x) for x in lines), key=lambda x: x["t"])
    leak_fix: dict = {}
    if not m.meta.get("offline"):
        lines = drop_mic_leaks(m, lines, leak_fix)
    muted_mic: list[dict] = []
    if not m.meta.get("offline") and not m.meta.get("offline_attendees"):  # 线下一起开的会，闭着 Teams 麦也是当面在说
        lines, muted_mic = tiles.split_muted(m, lines)
    beside: set = set()  # 闭麦时身边的同事在讲（11-04 System Demo：Mia 坐旁边演示 10 分钟）：留在正文，标签走「现场同事」
    if muted_mic and cfg["voice"]["enabled"]:
        try:
            if name := nearby_voice(cfg, m, muted_mic):
                log(f"闭麦时麦克风的声音是 {name}，留在正文")
                beside = {line_key(x) for x in muted_mic}
                lines, muted_mic = sorted(lines + muted_mic, key=lambda x: x["t"]), []
        except Exception as e:  # 认不出就照旧单列
            log(f"闭麦声纹跳过：{e}")
    if muted_mic:  # 闭麦私聊不保留（用户 11-13 定）：删转写原文、录音里那几段静音，只记句数
        try:
            drop_muted(m, muted_mic)
            log(f"闭麦时麦克风录到 {len(muted_mic)} 句，已删原文并静音")
        except Exception as e:  # 静音失败不挡逐字稿，下次处理再删
            log(f"闭麦静音跳过：{e}")
    leak_fix["mic_muted"] = sorted(round(x["t"], 2) for x in muted_mic)
    lines = fold_tiny(m, lines)
    orig = {line_key(x): x["who"] for x in lines}
    for x in lines:
        if line_key(x) in beside and x["who"] == "我":
            x["who"] = "现场同事"
    if cfg["voice"]["enabled"]:
        try:
            lines = split_by_voice(cfg, m, lines, voice_tiers(cfg, m, lines))
        except Exception as e:  # 拆不了照常按 ASR 标签走
            log(f"逐句拆分跳过：{e}")
    lines = drop_cross_echo(lines)  # 要在逐句拆分之后：麦克风原始「我」里混着同屋人的话，拆过才知道哪句真是我
    raw = [dict(x) for x in lines]  # 改名前的标签，切试听片段用

    from . import tencent
    if tencent.is_tencent(m) and config.get_key("tencent"):
        try:  # 腾讯会议：元宝纪要的发言人当参会名单，分段留给 AI 认人
            n = tencent.notes(cfg, m)
            if n and not m.meta.get("participants"):
                m.meta["participants"] = n["speakers"]
                m.meta_path.write_text(json.dumps(m.meta, ensure_ascii=False, indent=2))
        except Exception as e:  # 拿不到不挡逐字稿
            log(f"腾讯会议纪要跳过：{e}")

    embs, voice = {}, {}
    if cfg["voice"]["enabled"]:
        try:
            log("声纹比对中…")
            embs = embed(cfg, m, lines)
            m.f("voice.json").write_text(json.dumps(embs))
            voice = match(cfg, embs, voice_tiers(cfg, m, lines))
        except Exception as e:  # 声纹挂了不挡逐字稿
            log(f"声纹跳过：{e}")

    mic = tiles.assign(lines, on, embs, voice, cfg["voice"]["strong"], cfg["voice"]["same"], m.minutes * 60,
                       cfg["voice"]["weak"]) if on else {}
    for i, name in (tiles.line_owners(lines, on, m.minutes * 60) if on else {}).items():
        name = store.canonical(cfg, name)
        base = lines[i]["who"].split("·")[0]
        if store.canonical(cfg, (mic.get(lines[i]["who"]) or {}).get("name", "")) == name or lines[i]["who"].endswith("·" + name):
            continue
        sub = f"{base}·{name}"
        lines[i]["who"] = sub
        mic[sub] = {"name": name, "confidence": "high", "by": "mic-line",
                    "evidence": "这句话说话时只有这个平时不开麦的账号开着麦"}
    for sp in mic.values():  # Teams 显示名换成人员名单里的叫法（别名列写了「Zhou Lei」就认作老周）
        sp["name"] = store.canonical(cfg, sp["name"])

    result: dict = {"mode": "ai" if ai else "asr"}
    # 纠正名字/重新处理时沿用上次 AI 的结果：网页每点一次「记住」都会重跑，原来每次都再调 AI（站会一次约 ¥0.6）
    prev = json.loads(m.f("result.json").read_text()) if reuse and m.f("result.json").exists() else {}
    if prev.get("speakers") is not None:
        result = {k: prev[k] for k in ("mode", "speakers", "terms", "new_people", "suspects", "usage", "line_speakers") if k in prev}
        # 逐句开麦拆出的新子标签上次没有；手标存进库的声纹盖过上次 AI 的认法
        result["speakers"] = {**mic, **result["speakers"], **voice_speakers(cfg, voice)}
    elif not ai:
        result["speakers"] = {**mic, **voice_speakers(cfg, voice)}  # 声纹优先
    else:
        try:
            log("AI 校对中…")
            result = refine(cfg, m, lines, voice)
            # 可能听错：行号 → 时间（跳原文、在逐字稿里标黄都按时间）
            result["suspects"] = [{"ts": f"{int(lines[s['line']]['t']) // 60:02d}:{int(lines[s['line']]['t']) % 60:02d}",
                                   "t": int(lines[s["line"]]["t"]), "text": lines[s["line"]]["text"], "reason": s.get("reason", "")}
                                  for s in result.get("suspects", []) if isinstance(s.get("line"), int) and 0 <= s["line"] < len(lines)]
            ls = {}  # 抢麦逐句归属：行号 → 句子键，重跑时行号会变
            for k, name in (result.get("line_speakers") or {}).items():
                if str(k).isdigit() and 0 <= int(k) < len(lines) and name:
                    ls[line_key(lines[int(k)])] = store.canonical(cfg, name)
            result["line_speakers"] = ls
        except Exception as e:  # AI 校对挂了照样出原始逐字稿
            result = {"mode": "ai", "error": str(e), "speakers": {**mic, **voice_speakers(cfg, voice)}}
        for tag, sp in {**mic, **voice_speakers(cfg, voice)}.items():  # AI 没认出来的，用开麦/声纹打底
            if str((result.setdefault("speakers", {}).get(tag) or {}).get("name") or "").strip().lower() in ("", "null", "none"):
                result["speakers"][tag] = sp
    swaps = apply_terms(lines, result.get("terms", []))
    if swaps:
        g = store.glossary(cfg)
        for v, k in swaps:
            g.setdefault(k, set()).add(v)
        store.save_glossary(cfg, g)
    if m.f("manual.json").exists():
        for tag, name in json.loads(m.f("manual.json").read_text()).items():
            result.setdefault("speakers", {})[tag] = {"name": name, "confidence": "high", "evidence": "手动标注", "by": "manual"}
    if (fix := me_not_main(cfg, voice, result.get("speakers", {}))) and (result.get("speakers", {}).get("我") or {}).get("by") != "manual":
        result.setdefault("speakers", {})["我"] = fix
    for sp in result.get("speakers", {}).values():  # AI/开麦给的 Teams 显示名换成名单叫法，去掉「(extern)」
        if sp.get("name"):
            sp["name"] = store.canonical(cfg, sp["name"])
    for x in lines:  # 抢麦：同一标签里 AI 按内容判给别人的句子，拆成「对方C·Nora」这样的子标签
        if (name := result.get("line_speakers", {}).get(line_key(x))) and x["who"] != "我" and not x["who"].endswith("·" + name):
            sub = f"{x['who'].split('·')[0]}·{name}"
            if (result.setdefault("speakers", {}).get(sub) or {}).get("by") != "manual":  # 手标过的不让 AI 盖掉
                result["speakers"][sub] = {"name": name, "confidence": "medium", "by": "ai-line",
                                           "evidence": "AI 按内容逐句判定（这个标签混了几个人）"}
            x["who"] = sub
    ml = json.loads(m.f("manual_lines.json").read_text()) if m.f("manual_lines.json").exists() else {}
    for x in lines:  # 手标的子标签按句子记：拆分怎么变都还认得
        if (name := ml.get(line_key(x))):
            sub = f"{x['who'].split('·')[0]}·{name}"
            x["who"] = sub
            result.setdefault("speakers", {})[sub] = {"name": name, "confidence": "high", "evidence": "手动标注", "by": "manual"}
    result["relabel"] = {line_key(x): x["who"] for x in lines if x["who"] != orig.get(line_key(x))}
    live = {x["who"] for x in lines}  # 重跑后已经不存在的旧子标签（对方A·2…）别再挂在说话人列表里
    result["speakers"] = {k: v for k, v in result.get("speakers", {}).items() if k in live}
    names = rename_map(result.get("speakers", {}))
    if cfg["voice"]["merge"]:
        names = merge_same(names, voice.get("_same", []), cfg["voice"]["merge_at"])
    raw_tags = sorted({x["who"] for x in lines} - {"我"})
    for x in lines:
        x["who"] = names.get(x["who"], x["who"])

    # 自动收录只收稳的：「我」= 麦克风主讲人；别人要 AI 判 high 且本场有参会名单佐证
    if cfg["voice"]["enabled"] and cfg["voice"]["auto_enroll"]:
        src = f"{m.meta.get('title', '')} {m.start:%m-%d %H:%M}"
        # 「我」轨里混了别人（外放回声、身边人多）时和本人声纹对不上，收进去会污染（10-26 两场 0.29/0.44 被收了）
        me_sc = dict(voice.get("我", [])).get(cfg["me_name"], 0)
        if "我" in embs and (cfg["me_name"] not in store.voiceprints(cfg) or me_sc >= cfg["voice"]["weak"]):
            store.enroll(cfg, cfg["me_name"], embs["我"], sample_clip(m, raw), src + " · 我")
        for tag, sp in result.get("speakers", {}).items():
            # 声纹认出来的不再收：拿库里的声音认人再存回库，会把只是像的人（FlowHub 会 A/C 相似 0.74）一起滚进去
            if (sp.get("name") and sp.get("confidence") == "high" and sp.get("by") not in ("voice", "manual")
                    and m.attendees and tag in embs):
                store.enroll(cfg, sp["name"], embs[tag], sample_clip(m, raw, tag), f"{src} · {tag}")

    from . import shots as shotmod
    try:  # 会中截图：先归进附件；点「AI 分析」才读图判相关（读过的有缓存）
        # 公司模式不读图：WorkBuddy 命令行不收图片，截图又不能发给公司外的看图模型；只归档、套旧缓存
        shot_list, u = shotmod.describe(cfg, m, shotmod.collect(cfg, m), lines, log, call=ai and not company(cfg))
        if u["in"]:
            result.setdefault("usage", []).append({"step": "读截图", **u})
    except Exception as e:  # 截图挂了不挡逐字稿
        log(f"截图跳过：{e}")
        shot_list = []
    result["shots"] = shot_list
    try:
        result["dead_air"] = dead_air(m.wav("app"))
    except Exception as e:  # 解不开音频不挡逐字稿
        log(f"对方轨缺失检测跳过：{e}")
    from . import compare
    try:
        if (got := compare.fetch(cfg, m)):
            result["compare"] = {"source": got["source"], **compare.run(got["cues"], lines, result.get("dead_air", []))}
    except Exception as e:  # 取不到不挡逐字稿，转录出来后 `scribe compare` 再比
        log(f"转录比对跳过：{e}")

    if prev.get("summary"):  # 沿用上次纪要，只把改过的人名换掉
        s = json.dumps(prev["summary"], ensure_ascii=False)
        for tag, sp in (prev.get("speakers") or {}).items():
            old, new = sp.get("name"), (result["speakers"].get(tag) or {}).get("name")
            if old and new and old != new:
                s = s.replace(old, new)
        result["summary"] = json.loads(s)
    elif ai and cfg["summary"]["enabled"]:
        try:
            log("会议提炼中…")
            fill = (result.get("compare") or {}).get("gap_fill") or []
            extra = f"\n\n## 没录到的时段，{result['compare']['source']}记下的内容\n" + "\n".join(f"[{mmss(x['t'])}] {x['who']}：{x['text']}" for x in fill) if fill else ""
            result["summary"], usage = summarize(cfg, m, lines, shotmod.prompt_text(shot_list) + extra, result.get("dead_air", []))
            result.setdefault("usage", []).append({"step": "提炼", **usage})
            store.learn_products(cfg, result["summary"].get("owners") or [], m.meta.get("title", ""))
        except Exception as e:  # 提炼挂了不挡逐字稿
            result["summary_error"] = str(e)

    m.f("result.json").write_text(json.dumps(
        {"tags": raw_tags, "names": names, "voice": voice, **leak_fix, **result}, ensure_ascii=False))
    od = config.out_dir(cfg)
    od.mkdir(parents=True, exist_ok=True)
    title = result.get("summary", {}).get("title") or m.meta.get("title", m.base)  # AI 按内容起的标题优先
    safe = "".join(c if c not in '/\\:*?"<>|' else "_" for c in title)
    out = od / f"{m.start:%Y-%m-%d %H%M} {safe}.md"
    old = m.transcript_path()
    out.write_text(render(cfg, m, lines, result, voice))
    if old and old != out and old.exists():  # 标题变了：旧文件是上次自动生成的，删掉免得 Obsidian 里一场会两份
        old.unlink()
    m.f("meta.done").write_text(str(out))
    return out


def drop_muted(m: Meeting, muted: list[dict], margin: float = 2) -> None:
    """闭麦时麦克风录到的句子：从转写缓存删掉；整段闭麦时段（开关麦前后各让 margin 秒）麦克风轨静音、
    混音轨换成对方轨（混音=对方+自己，不能整段置零），拆会前的原录音同样处理；meta 只记句数。"""
    from . import tiles
    spans = [(a + margin, b - margin) for a, b in tiles.muted_spans(m) if b - a > 2 * margin]
    sp = m.dir / f"{m.meta.get('split_from')}_meta.json"
    src = Meeting(sp) if m.meta.get("split_from") and sp.exists() else m  # 拆出它的那场可能已被删
    groups = [({tr: m.wav(tr) for tr in ("app", "mic", "mix")}, 0.0)]
    if src.meta.get("uncut"):  # 拆会前的原录音也有这段（meta.uncut 记在第一段上）
        found = {}
        for name in src.meta["uncut"]:
            p = m.dir / name
            p = p if p.exists() else p.with_suffix(".m4a")
            found[next((tr for tr in ("app", "mic", "mix") if f"_{tr}." in p.name), "")] = p
        groups.append((found, (m.start - src.start).total_seconds()))
    for seg in m.meta.get("segments") or []:  # 断线续录拼成一场：各段原录音按段起点对齐（段内时间 = 会议时间 - at）
        found = {}
        for tr, name in seg["files"].items():
            q = m.dir / name
            found[tr] = q if q.exists() else q.with_suffix(".m4a")
        groups.append((found, -seg["at"]))
    for files, off in groups:
        sp = [(a + off, b + off) for a, b in spans]
        if (mic := files.get("mic")) and mic.exists():
            silence(mic, sp)
        if (mix := files.get("mix")) and mix.exists():
            silence(mix, sp, fill=files.get("app"))
    if m.f("asr.before-join.json").exists():  # 拼接前的留底也删掉闭麦时段的麦克风句
        bj = json.loads(m.f("asr.before-join.json").read_text())
        m.f("asr.before-join.json").write_text(json.dumps([x for x in bj if not (x["track"] == "mic" and any(
            a <= x["t"] and x["t"] + x["b"] - x["a"] <= b for a, b in tiles.muted_spans(m)))], ensure_ascii=False))
    if m.f("result.before-join.json").exists():
        r = json.loads(m.f("result.before-join.json").read_text())
        if r.pop("muted_mic", None) is not None:
            m.f("result.before-join.json").write_text(json.dumps(r, ensure_ascii=False))
    keys = {line_key(x) for x in muted}
    asr_cache = m.f("asr.json")
    asr_cache.write_text(json.dumps([x for x in json.loads(asr_cache.read_text()) if line_key(x) not in keys], ensure_ascii=False))
    m.meta["muted_dropped"] = m.meta.get("muted_dropped", 0) + len(muted)
    m.meta_path.write_text(json.dumps(m.meta, ensure_ascii=False, indent=2))


def silence(path: Path, spans: list[tuple[float, float]], fill: Path | None = None) -> None:
    """把音轨里这些时段（秒）置零，给了 fill 就用 fill 那条轨同时段的声音替换；原格式写回（wav 原样，m4a 重新压）。"""
    x = pcm16k(path).copy()
    y = pcm16k(fill) if fill and fill.exists() else None
    for a, b in spans:
        i, j = max(0, int(a * 16000)), min(len(x), int(min(b, len(x) / 16000) * 16000))
        if i >= j:
            continue
        x[i:j] = 0
        if y is not None:
            k = min(j, len(y))
            x[i:k] = y[i:k]
    tmp = path.with_name(path.stem + ".silencing.wav")
    with wave.open(str(tmp), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)  # noqa: E702
        w.writeframes(x.tobytes())
    if path.suffix == ".wav":
        tmp.replace(path)
        return
    out = path.with_name(path.stem + ".silencing" + path.suffix)
    subprocess.run([config.ffmpeg(), "-loglevel", "error", "-y", "-i", str(tmp), "-c:a", "aac", "-b:a", "24k", str(out)], check=True)
    tmp.unlink()
    out.replace(path)


def line_key(x: dict) -> str:
    return f"{x['track']}:{x['t']}"


def labeled_lines(m: Meeting, res: dict) -> list[dict]:
    """按已保存的处理结果还原句子的标签（剔漏音、逐句拆分/抢麦归属），还没改名。"""
    lines = sorted((dict(x) for x in json.loads(m.f("asr.json").read_text())), key=lambda x: x["t"])
    lines = drop_mic_leaks(m, lines, res) if "mic_leaks" in res else lines
    muted = set(res.get("mic_muted") or [])
    lines = [x for x in lines if not (x["track"] == "mic" and round(x["t"], 2) in muted)]
    for x in lines:
        x["who"] = res.get("relabel", {}).get(line_key(x), x["who"])
    return fold_tiny(m, drop_cross_echo(lines))


def fold_tiny(m: Meeting, lines: list[dict]) -> list[dict]:
    """老会议的标签是按旧规则切的：零碎小标签（没手标过的）同样并成「听不清」。"""
    manual = json.loads(m.f("manual.json").read_text()) if m.f("manual.json").exists() else {}
    dur: dict[str, float] = {}
    for x in lines:
        dur[x["who"]] = dur.get(x["who"], 0) + x["b"] - x["a"]
    tiny = {w for w, d in dur.items() if re.fullmatch(r"(对方|现场同事)[A-Z]", w) and d * 1000 < MIN_PERSON_MS
            and w not in manual}
    for x in lines:
        if x["who"] in tiny:
            x["who"] = MUMBLE
    return lines


def named_lines(cfg: dict, m: Meeting, res: dict) -> list[dict]:
    """按已保存的处理结果，还原出逐字稿用的句子（换好词、改好名）。网页详情页用，不调 AI。"""
    lines = labeled_lines(m, res)
    apply_terms(lines, res.get("terms", []))
    for x in lines:
        x["who"] = res.get("names", {}).get(x["who"], x["who"])
    return lines


def sample_clip(m: Meeting, lines: list[dict], tag: str = "我") -> np.ndarray:
    return clip(m, lines, tag, max_s=8, min_seg=2)  # 试听 8 秒左右够认人


def enroll_tag(cfg: dict, m: Meeting, tag: str, name: str) -> None:
    name = store.canonical(cfg, name)  # 网页手填「alise」认成名单里的「Alice（李四）」，不另起一人
    manual = json.loads(m.f("manual.json").read_text()) if m.f("manual.json").exists() else {}
    manual.update({t: name for t in tag.split("+") if "·" not in t})  # 手标是定论，重跑时不再过声纹阈值（站会主持人对自己的声纹只有 0.56）
    m.f("manual.json").write_text(json.dumps(manual, ensure_ascii=False))
    if subs := [t for t in tag.split("+") if "·" in t]:  # 子标签重跑会变，按句子记
        res = json.loads(m.f("result.json").read_text()) if m.f("result.json").exists() else {}
        ml = json.loads(m.f("manual_lines.json").read_text()) if m.f("manual_lines.json").exists() else {}
        ml.update({line_key(x): name for x in labeled_lines(m, res) if x["who"] in subs})
        m.f("manual_lines.json").write_text(json.dumps(ml, ensure_ascii=False))
    for t in tag.split("+"):  # 合并组一次收录：「对方A+对方C+对方D」
        _enroll_one(cfg, m, t, name)
    store.ensure_person(cfg, name, f"{m.meta.get('title', '')} {m.start:%m-%d} 声纹收录")


def _enroll_one(cfg: dict, m: Meeting, tag: str, name: str) -> None:
    """纠正一次就记住：把这场里某标签的声音存成某人声纹，附一段原声供以后核对。"""
    embs = json.loads(m.f("voice.json").read_text()) if m.f("voice.json").exists() else {}
    res = json.loads(m.f("result.json").read_text()) if m.f("result.json").exists() else {}
    lines = labeled_lines(m, res)  # 标签是去漏音、逐句拆分/抢麦归属之后的
    if tag not in embs:  # 抢麦拆出的子标签是认完人才有的，当场补算
        embs = embed(cfg, m, [x for x in lines if x["who"] == tag])
    if tag not in embs:  # 说话太短算不出声纹：名字已记进 manual.json，只是不进声纹库
        return
    store.enroll(cfg, name, embs[tag], sample_clip(m, lines, tag), f"{m.meta.get('title', '')} {m.start:%m-%d %H:%M} · {tag}")

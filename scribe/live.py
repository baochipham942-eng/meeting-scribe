"""会中：录音进行中每 2 分钟把新录的那段送去转写，DeepSeek flash 找「冲我来的问题」写背景和建议回答；网页上随时提问。

都落到输出目录的 _当前会议.md：深度问题用户直接去 Claude Code 会话问，Claude 读这个文件（用户 10-28 定，不设 Claude 按钮）。
会后照常整场重转、认人、出纪要；这里的分段结果只给会中用（分段转写每段的「对方A」各自编号，认人不可靠）。

录音 App 录音时文件在 MARKERS 目录（10-28 实测）：对方轨 <base>_app16k_raw.tmp = 16k 单声道 float32 裸数据，
麦克风轨 <base>_mic.wav = 16k 单声道 int16（头部长度散会才写）。
"""
import json
import re
import struct
import tempfile
import threading
import time
import wave
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from . import config, pipeline, store
from .axwatch import MARKERS

CHUNK = 120  # 秒。用户 10-28 定：1~2 分钟延迟够用，不上实时识别（贵）
SR = 16000
CTX_CHARS = 60000  # ponytail: 提问时带最近 6 万字（约 2 小时会），再长的会截掉开头
_lock = threading.Lock()
status = {"state": "idle", "error": ""}


# 例会（站会、PO Sync、各种周会）只报进度，最占额度、会中也用不上：默认不做会中转写，网页上可单场打开（用户 10-28）
ROUTINE = re.compile(r"\bDSU\b|daily|stand-?up|PO Sync|weekly|周会|早会|站会|例会", re.I)
ROUTINE_TYPES = {"站会", "进度同步"}


def routine(cfg: dict, title: str) -> str:
    """是例会就返回原因，否则空。会名看不出来时，看以前同名的会 AI 分析判成了什么类型。"""
    if not title:
        return ""
    words = cfg.get("live", {}).get("routine_words") or []
    if ROUTINE.search(title) or any(w.lower() in title.lower() for w in words):
        return "会名像例会"
    for m in pipeline.meetings(cfg):
        if m.meta.get("title") == title and m.f("result.json").exists():
            types = set(json.loads(m.f("result.json").read_text()).get("summary", {}).get("types", []))
            if types & ROUTINE_TYPES:
                return f"以前同名的会是{'/'.join(types & ROUTINE_TYPES)}"
    return ""


def current() -> str | None:
    m = sorted(MARKERS.glob("*_recording.marker"))
    return m[-1].name.removesuffix("_recording.marker") if m else None


def _state_path(cfg: dict, base: str) -> Path:
    return config.path(cfg, "recordings_dir") / f"{base}_live.json"


def load(cfg: dict, base: str) -> dict:
    p = _state_path(cfg, base)
    if p.exists():
        return json.loads(p.read_text())
    return {"base": base, "start": datetime.strptime(base, "%Y%m%d_%H%M%S").timestamp(),
            "done": {"app": 0.0, "mic": 0.0}, "lines": [], "asks": [], "qa": [], "usage": {"in": 0, "out": 0}}


def save(cfg: dict, st: dict, md: bool = True) -> None:
    """md=False：散会后的会在详情页里问，别动 _当前会议.md（那是正在开的会）。"""
    _state_path(cfg, st["base"]).write_text(json.dumps(st, ensure_ascii=False))
    if md:
        write_md(cfg, st)


# ---------- 读录音中的文件 ----------

def _wav_data(path: Path) -> int:
    """录音中的 wav 头部长度字段还没写（10-28 实测 RIFF 后是 JUNK 占位），自己找 data 块的起点。"""
    head = path.open("rb").read(4096)
    i = 12
    while i + 8 <= len(head):
        cid, size = head[i:i + 4], struct.unpack("<I", head[i + 4:i + 8])[0]
        if cid == b"fmt ":
            ch, rate = struct.unpack("<HI", head[i + 10:i + 16])
            bits = struct.unpack("<H", head[i + 22:i + 24])[0]
            if (ch, rate, bits) != (1, SR, 16):
                raise RuntimeError(f"麦克风轨格式变了：{ch} 声道 {rate}Hz {bits}bit")
        if cid == b"data":
            return i + 8
        i += 8 + size
    raise RuntimeError("麦克风轨还没有 data 块")


def available(base: str, track: str) -> float:
    """这条音轨录到第几秒了。"""
    if track == "app":
        p = MARKERS / f"{base}_app16k_raw.tmp"
        return p.stat().st_size / 4 / SR if p.exists() else 0.0
    p = MARKERS / f"{base}_mic.wav"
    return (p.stat().st_size - _wav_data(p)) / 2 / SR if p.exists() and p.stat().st_size > 4096 else 0.0


def read(base: str, track: str, a: float, b: float) -> np.ndarray:
    """[a, b) 秒的 int16 音频。"""
    if track == "app":
        with (MARKERS / f"{base}_app16k_raw.tmp").open("rb") as f:
            f.seek(int(a * SR) * 4)
            x = np.frombuffer(f.read(int((b - a) * SR) * 4), dtype=np.float32)
        return (np.clip(np.nan_to_num(x), -1, 1) * 32767).astype(np.int16)
    p = MARKERS / f"{base}_mic.wav"
    with p.open("rb") as f:
        f.seek(_wav_data(p) + int(a * SR) * 2)
        return np.frombuffer(f.read(int((b - a) * SR) * 2), dtype=np.int16)


def cut(base: str, track: str, at: float, look: float = 10) -> float:
    """段尾不硬切在第 2 分钟整：往前 10 秒里找最安静的 0.3 秒（多半是句间停顿）切，免得一句话被切成两截、切口的字转丢。
    ponytail: 10 秒里一直有人说话就只能切在最轻的地方；要更稳再改成两段重叠 + 去重。"""
    x = read(base, track, at - look, at).astype(np.float64)
    win = int(0.3 * SR)
    if len(x) < win * 2:
        return at
    e = np.convolve(x ** 2, np.ones(win), "valid")[::SR // 20]  # 每 50ms 一个点
    return at - look + (int(np.argmin(e)) * (SR // 20) + win // 2) / SR


def _quiet(x: np.ndarray, db: float = -50) -> bool:
    return not len(x) or 20 * np.log10(np.sqrt(np.mean(x.astype(np.float64) ** 2)) / 32768 + 1e-12) < db


# ---------- 分段转写 ----------

def _meeting_shim(cfg: dict, st: dict):
    """tiles 只用到 m.f() 和 m.start。"""
    d = config.path(cfg, "recordings_dir")
    return SimpleNamespace(f=lambda s: d / f"{st['base']}_{s}", start=datetime.fromtimestamp(st["start"]).astimezone())


def _who(on: dict, cfg: dict, a: float, b: float) -> str:
    """对方轨这句话说话时只有一个账号开着麦就标他；会议室设备、几个人都开着麦就只写「对方」，会后再精认。"""
    from .tiles import _overlap
    hit = [n for n, spans in on.items() if _overlap(a, b, spans) >= 0.5 * max(b - a, 0.1)]
    return store.canonical(cfg, hit[0]) if len(hit) == 1 else "对方"


def transcribe_chunk(cfg: dict, st: dict) -> list[dict]:
    from . import tiles
    vocab = pipeline.hotwords_vocab(cfg)
    new = []
    shim = _meeting_shim(cfg, st)
    _, on = tiles.timeline(shim)
    muted = tiles.muted_spans(shim)
    for track in ("app", "mic"):
        a, end = st["done"][track], available(st["base"], track)
        if end - a < CHUNK:
            continue
        b = cut(st["base"], track, a + CHUNK)
        x = read(st["base"], track, a, b)
        st["done"][track] = b
        if track == "mic":  # 闭麦时段不送转写（用户 11-13：闭着麦的私聊不保留），开关麦前后各留 2 秒
            x = x.copy()
            for sa, sb in muted:
                x[max(0, int((sa + 2 - a) * SR)):max(0, int((min(sb - 2, b) - a) * SR))] = 0
        if _quiet(x):  # 没人说话的段不送，省转写费
            continue
        with tempfile.TemporaryDirectory() as tmp:
            w = Path(tmp) / f"{st['base']}_{track}_{int(a)}.wav"
            with wave.open(str(w), "wb") as f:
                f.setnchannels(1); f.setsampwidth(2); f.setframerate(SR)  # noqa: E702
                f.writeframes(x.tobytes())
            sents = pipeline.transcribe_file(cfg, w, Path(tmp), vocab)
        for s in pipeline.label(sents, track, "对方", "我" if track == "mic" else None):
            s["t"], s["a"], s["b"] = s["t"] + a, s["a"] + a, s["b"] + a
            s["who"] = cfg["me_name"] if track == "mic" else _who(on, cfg, s["a"], s["b"])
            new.append(s)
    # ponytail: 麦克风轨的耳机漏音（别人的声音）没剔，会后整场处理会剔
    new, _ = tiles.split_muted(shim, new)  # 贴着开关麦、没被静音盖住的整句闭麦话也丢掉
    new.sort(key=lambda s: s["t"])
    st["lines"] += new
    st["lines"].sort(key=lambda s: s["t"])
    return new


# ---------- DeepSeek flash ----------

def _flash(cfg: dict, prompt: str, usage: dict, think: bool = False) -> dict:
    """会中要快且稳：直连 DeepSeek flash，关思考（实测关了 4 秒出），不走 CodeBuddy 换模型。
    公司模式例外：只能走公司 WorkBuddy，慢一些（命令行冷启动十几秒）。"""
    if pipeline.company(cfg):
        res, u = pipeline._chat_codebuddy(cfg, prompt)
        usage["in"] = usage.get("in", 0) + u.get("in", 0)
        usage["out"] = usage.get("out", 0) + u.get("out", 0)
        return res
    llm = cfg["llm"]
    key = config.get_key("llm")
    if not key:
        raise RuntimeError("没配 DeepSeek key")
    r = pipeline.http(cfg).post(f"{llm['base_url'].rstrip('/')}/chat/completions", timeout=180,
                                headers={"Authorization": f"Bearer {key}"},
                                json={"model": llm.get("live_model", "deepseek-flash"),
                                      "response_format": {"type": "json_object"},
                                      "thinking": {"type": "enabled" if think else "disabled"},
                                      "messages": [{"role": "user", "content": prompt}]})
    r.raise_for_status()
    body = r.json()
    u = body.get("usage", {})
    usage["in"] = usage.get("in", 0) + u.get("prompt_tokens", 0)
    usage["out"] = usage.get("out", 0) + u.get("completion_tokens", 0)
    return json.loads(body["choices"][0]["message"]["content"])


def _add(st: dict, usage: dict) -> None:
    for k in ("in", "out"):
        st["usage"][k] += usage.get(k, 0)


def _ts(t: float) -> str:
    return f"{int(t) // 60:02d}:{int(t) % 60:02d}"


def transcript(lines: list[dict], chars: int = CTX_CHARS) -> str:
    text = "\n".join(f"[{_ts(x['t'])}] {x['who']}：{x['text']}" for x in lines)
    return text[-chars:]


def _roster(cfg: dict) -> str:
    """人员名单压成一行一人，给模型纠正听错的人名（10-28：Luke 被转成 UK）。会开得越多名单越全，召回越准。"""
    _, rows = store.people(cfg)
    out = []
    for r in rows:
        if not r or not r[0]:
            continue
        alias = r[1] if len(r) > 1 and r[1] not in ("", "—") else ""
        role = r[2] if len(r) > 2 and r[2] not in ("", "?") else ""
        out.append(f"- {r[0]}" + (f"（也写作/常被听成：{alias[:60]}）" if alias else "") + (f"：{role[:50]}" if role else ""))
    return "\n".join(out) or "（无）"


def _me(cfg: dict) -> str:
    _, rows = store.people(cfg)
    row = next((r for r in rows if r and r[0] == cfg["me_name"]), None)
    alias = row[1] if row and len(row) > 1 and row[1] not in ("", "—") else ""
    return cfg["me_name"] + (f"（也被叫作：{alias}）" if alias else "")


ASK_PROMPT = """你在帮{me}实时盯一场进行中的会议（{title}）。背景：{context}
他可能走神了，你要把会上冲他来的问题挑出来，替他准备好背景和回答。

人员名单（转写常把人名听错、听成英文缩写，按名单和别名纠正后再写，例如名单里写了「UK」是 Luke 的误写）：
{roster}

已经整理过的问题（别重复）：
{done}

还挂着的问题（编号 = 上面的 #N）：看新内容里有没有被撤掉——别人接过去答了、有人澄清这事和他无关（比如被点名后马上有人说「这个不是问你的/是 XX 的事」）、问的人自己收回——撤掉的放进 closed：
{pending}

前面的对话（只作上下文）：
{before}

刚转写出来的新内容（只从这里找）：
{new}

「冲他来的问题」只有三种：①叫他的名字问他、要他回答或表态；②有人在等他接话（刚问完一个只有他能答的问题：他负责的产品/系统的现状、口径、排期）；③给他派了活、要他确认。
不算：他自己提的问题和发言、别人之间的讨论和争论（哪怕在聊他负责的东西）、别人自问自答、泛泛的「大家有没有问题」；
点了他的名、但新内容里紧接着有人接过去答了或澄清和他无关的，也不算（10-28 活动预算 Review：Mia 点了他，Alice 马上解释这块不归他）。
宁缺毋滥：拿不准就不收，他走神回来只看这几条。
「谁问的」照抄逐字稿里的说话人，不要自己加身份。转写有错字，按意思理解。
只输出 JSON：{{"asks": [{{"ts": "MM:SS", "who": "谁问的", "question": "问题（用一句话说清，不照抄口语）",
"background": "他需要知道的来龙去脉：前面谁说了什么、相关的已定事项或分歧，2~3 句",
"answer": "建议他怎么回，给出要点；会上信息不够判断的写明还缺什么、建议先问清什么"}}],
"closed": [{{"n": 编号, "why": "一句话：谁接过去答了/谁澄清和他无关"}}]}}，都没有就 {{"asks": [], "closed": []}}"""


def scan_asks(cfg: dict, st: dict, new: list[dict], usage: dict) -> None:
    if not new:
        return
    before = [x for x in st["lines"] if x["t"] < new[0]["t"]]
    res = _flash(cfg, ASK_PROMPT.format(
        me=_me(cfg), title=st.get("title", ""), context=cfg.get("context") or "无", roster=_roster(cfg),
        done="\n".join(f"#{i} [{a['ts']}] {a['question']}" for i, a in enumerate(st["asks"])) or "（无）",
        pending="\n".join(f"#{i} [{a['ts']}] {a.get('who', '')}：{a['question']}" for i, a in open_asks(st, new[0]["t"])) or "（无）",
        before=transcript(before, 20000) or "（无）", new=transcript(new)), usage,
        # 后台扫，不赶时间：开思考。10-28 关思考时同一场两次扫结果差很多，还会把「点了名但马上被澄清无关」的收进来
        think=True)
    for c in res.get("closed") or []:  # 被别人接走/澄清无关的：留着但标成已撤，页面折到最后
        if isinstance(c.get("n"), int) and 0 <= c["n"] < len(st["asks"]):
            st["asks"][c["n"]]["closed"] = c.get("why") or "已不需要你回应"
    me = cfg["me_name"]  # 10-28 活动预算 Review 会后扫出 8 条里 4 条是他自己问的
    st["asks"] += [a for a in res.get("asks", []) if a.get("question") and not str(a.get("who", "")).startswith(me)]


def _secs(ts: str) -> int:
    m, _, s = str(ts).partition(":")
    return int(m) * 60 + int(s) if m.isdigit() and s.isdigit() else 0


def open_asks(st: dict, now: float, window: int = 600) -> list[tuple[int, dict]]:
    """最近 10 分钟里还没撤的问题：新转出来的内容可能把它们接走了。"""
    return [(i, a) for i, a in enumerate(st["asks"]) if not a.get("closed") and now - _secs(a.get("ts", "")) <= window]


QA_PROMPT = """{me}正在开会（{title}），会中向你提问。背景：{context}
参会人：{people}
人员名单（逐字稿里的人名可能听错，按名单和别名纠正）：
{roster}

{note}
{text}

之前问过的：
{qa}

他现在的问题：{q}

结合逐字稿回答，直接给结论和要点，简短，他在开会没空看长文。逐字稿里没有的信息说清楚是你的推断。
只输出 JSON：{{"answer": "回答", "refs": ["支撑回答的逐字稿时间点 MM:SS"]}}"""


LIVE_NOTE = "会议到目前的逐字稿（每 2 分钟更新一次，说话人是粗认的：「对方」= 没认出是谁，转写有错字按意思理解）："
DONE_NOTE = "整场逐字稿（会后整理过，说话人已认人；转写有错字按意思理解）："


def _answer(cfg: dict, title: str, lines: list[dict], qa: list, q: str, usage: dict, note: str) -> dict:
    names = sorted({x["who"] for x in lines} - {"对方"})
    res = _flash(cfg, QA_PROMPT.format(
        me=_me(cfg), title=title, context=cfg.get("context") or "无", people="、".join(names) or "未知", note=note, roster=_roster(cfg),
        text=transcript(lines) or "（还没有转写出来的内容）",
        qa="\n".join(f"问：{x['q']}\n答：{x['answer']}" for x in qa[-5:]) or "（无）", q=q), usage)
    return {"q": q, "answer": res.get("answer", ""), "refs": res.get("refs", [])}


def ask(cfg: dict, q: str) -> dict:
    base = current()
    if not base:
        raise RuntimeError("现在没有在录的会")
    with _lock:
        st = load(cfg, base)
    usage: dict = {}
    item = {"at": _ts(time.time() - st["start"]), **_answer(cfg, st.get("title", ""), st["lines"], st["qa"], q, usage, LIVE_NOTE)}
    with _lock:  # 提问期间后台可能刚写过新的一段，重读再追加
        cur = load(cfg, base)
        cur["qa"].append(item)
        _add(cur, usage)
        save(cfg, cur)
    return item


def note(cfg: dict, text: str) -> dict:
    """会中速记：随手记一个词、一个关注点，带录音里的时间点。会后提炼当纪要骨架（ChatGPT Meetings / Granola 的做法）。"""
    base = current()
    if not base:
        raise RuntimeError("现在没有在录的会")
    with _lock:
        st = load(cfg, base)
        t = time.time() - st["start"]
        item = {"t": t, "at": _ts(t), "text": text}
        st.setdefault("notes", []).append(item)
        save(cfg, st)
    return item


def notes_text(st: dict) -> str:
    return "\n".join(f"[{x['at']}] {x['text']}" for x in st.get("notes", []))


def force(cfg: dict) -> None:
    """例会这场也要会中：之前跳过的段下一轮起补转。"""
    base = current()
    if not base:
        raise RuntimeError("现在没有在录的会")
    with _lock:
        st = load(cfg, base)
        st.update(force=True, skipped="")
        save(cfg, st)


# ---------- 开过的会：详情页里一样能问、能找 @我 ----------

def _done_lines(cfg: dict, m) -> list[dict]:
    """会后整理过的逐字稿（换好词、认好人），「我」换成名字。"""
    res = json.loads(m.f("result.json").read_text()) if m.f("result.json").exists() else {}
    lines = pipeline.named_lines(cfg, m, res)
    for x in lines:
        x["who"] = cfg["me_name"] if x["who"] == "我" else x["who"]
    return lines


def _title(m) -> str:
    res = json.loads(m.f("result.json").read_text()) if m.f("result.json").exists() else {}
    return res.get("summary", {}).get("title") or m.meta.get("title", "")


def _lines_for(cfg: dict, m, st: dict) -> tuple[list[dict], str]:
    """会后整理还没跑完（散会刚处理、asr.json 还没出）就先用会中那份逐字稿，不报错。"""
    if m.f("result.json").exists():
        return _done_lines(cfg, m), DONE_NOTE
    if st["lines"]:
        return st["lines"], LIVE_NOTE
    raise RuntimeError("这场会还在整理，会中也没转写过，等处理完再问")


def ask_meeting(cfg: dict, m, q: str) -> dict:
    with _lock:
        st = load(cfg, m.base)
    usage: dict = {}
    lines, note = _lines_for(cfg, m, st)
    item = {"at": "会后", **_answer(cfg, _title(m) or st.get("title", ""), lines, st["qa"], q, usage, note)}
    with _lock:
        cur = load(cfg, m.base)
        cur["qa"].append(item)
        _add(cur, usage)
        save(cfg, cur, md=False)
    return item


def scan_meeting(cfg: dict, m) -> list[dict]:
    """整场找 @我的问题。按 10 分钟一窗扫（和会中同一个提示词，前面的内容当上下文），会后认过人，比会中准。
    重扫会替换上次会后扫出的，会中扫出的保留。"""
    with _lock:
        st = load(cfg, m.base)
    lines, _ = _lines_for(cfg, m, st)
    st["title"] = st.get("title") or _title(m)
    st["asks"] = [a for a in st["asks"] if not a.get("after")]
    found, usage = [], {}
    end = lines[-1]["t"] if lines else 0
    for a in range(0, int(end) + 1, 600):
        new = [x for x in lines if a <= x["t"] < a + 600]
        if not new:
            continue
        tmp = {**st, "lines": [x for x in lines if x["t"] < a + 600], "asks": st["asks"] + found}
        scan_asks(cfg, tmp, new, usage)
        found += [dict(x, after=True) for x in tmp["asks"][len(st["asks"]) + len(found):]]
    with _lock:
        cur = load(cfg, m.base)
        cur["asks"] = [a for a in cur["asks"] if not a.get("after")] + found
        _add(cur, usage)
        save(cfg, cur, md=False)
    return found


# ---------- 跨会问答：「上周和 Mia 定了什么」（Claude Meetings / ChatGPT 会后都能在普通对话里问过去的会） ----------

INDEX_CHARS = 60000  # ponytail: 目录按新到旧装满 6 万字为止（约 150 场）；会再多改成先按人名/日期粗筛
PICK_MAX = 4
ASK_ALL_KEEP = 50


def _digest(cfg: dict, m) -> str:
    """一场会压成目录里的一行：只收处理过、有纪要的会。"""
    if not m.f("result.json").exists():
        return ""
    s = json.loads(m.f("result.json").read_text()).get("summary", {})
    if not s:
        return ""
    who = "、".join(dict.fromkeys(store.canonical(cfg, a) for a in m.attendees[:12])) or "未知"
    parts = [f"{m.start:%Y-%m-%d %H:%M}（周{'一二三四五六日'[m.start.weekday()]}）{s.get('title') or m.meta.get('title', '')}",
             f"参会：{who}", "要点：" + "；".join(s.get("tldr", []))]
    if s.get("decisions"):
        parts.append("已定：" + "；".join(d.get("text", "") for d in s["decisions"]))
    if s.get("todos"):
        parts.append("待办：" + "；".join(f"{t.get('text', '')}（{t.get('owner', '')}）" for t in s["todos"]))
    if s.get("open_questions"):
        parts.append("待确认：" + "；".join(q.get("text", "") for q in s["open_questions"]))
    return "｜".join(parts)[:600]


PICK_PROMPT = """{me}在问他开过的会，你先从会议目录里挑出要翻看的会。今天是 {today}。
目录每行：编号. 时间 标题｜参会｜要点｜已定｜待办｜待确认。

{index}

他的问题：{q}

挑回答这个问题要看的会，最多 {k} 场，最相关的排前面。问「上次」「最近」的优先近的；问某个人就看参会和内容里有没有他。
一场都不相关就给空数组。只输出 JSON：{{"picks": [编号]}}"""

ANSWER_ALL_PROMPT = """{me}在问他开过的会。背景：{context}今天是 {today}。
人员名单（逐字稿里的人名可能听错，按名单和别名纠正）：
{roster}

{meetings}

他的问题：{q}

只依据上面这几场会回答，直接给结论和要点。提到哪场会要写会名和日期；纪要和逐字稿里都没有的说清是推断；这几场里没找到就直说没找到，别编。
只输出 JSON：{{"answer": "回答", "refs": [{{"n": 会议编号, "ts": "支撑回答的逐字稿时间点 MM:SS"}}]}}"""


def _ask_all_path(cfg: dict) -> Path:
    return config.path(cfg, "recordings_dir") / "_ask_all.json"


def ask_all_history(cfg: dict) -> list[dict]:
    p = _ask_all_path(cfg)
    return json.loads(p.read_text()) if p.exists() else []


def ask_all(cfg: dict, q: str) -> dict:
    ms, rows, size = [], [], 0
    for m in pipeline.meetings(cfg):  # 新到旧
        if not (d := _digest(cfg, m)):
            continue
        if size + len(d) > INDEX_CHARS:
            break
        rows.append(f"{len(ms)}. {d}")
        ms.append(m)
        size += len(d)
    if not ms:
        raise RuntimeError("还没有处理完的会议")
    usage: dict = {}
    today = f"{datetime.now():%Y-%m-%d}（周{'一二三四五六日'[datetime.now().weekday()]}）"
    picks = _flash(cfg, PICK_PROMPT.format(me=_me(cfg), today=today, index="\n".join(rows), q=q, k=PICK_MAX), usage).get("picks") or []
    picks = list(dict.fromkeys(n for n in picks if isinstance(n, int) and 0 <= n < len(ms)))[:PICK_MAX]
    item = {"q": q, "at": f"{datetime.now():%Y-%m-%d %H:%M}", "answer": "", "refs": []}
    if not picks:
        item["answer"] = "会议目录里没找到和这个问题相关的会。"
    else:
        per = CTX_CHARS // len(picks)  # ponytail: 每场逐字稿只带最后 per 字，开头靠纪要要点补
        def text(m):
            try:
                return transcript(_done_lines(cfg, m), per)
            except Exception:  # 转写文件被归档搬走等：只靠纪要要点答
                return "（逐字稿读不到）"
        blocks = [f"## 会议 {n}：{_digest(cfg, ms[n])}\n逐字稿：\n{text(ms[n])}" for n in picks]
        res = _flash(cfg, ANSWER_ALL_PROMPT.format(
            me=_me(cfg), context=(cfg.get("context") or "无") + "\n", today=today, roster=_roster(cfg),
            meetings="\n\n".join(blocks), q=q), usage, think=True)
        item["answer"] = res.get("answer", "")
        for r in res.get("refs") or []:
            n = r.get("n") if isinstance(r, dict) else None
            if isinstance(n, int) and n in picks:
                m = ms[n]
                item["refs"].append({"base": m.base, "title": _title(m), "date": f"{m.start:%m-%d}", "ts": r.get("ts", "")})
    item["usage"] = usage
    with _lock:
        hist = [item] + ask_all_history(cfg)
        _ask_all_path(cfg).write_text(json.dumps(hist[:ASK_ALL_KEEP], ensure_ascii=False))
    return item


# ---------- _当前会议.md ----------

def md_path(cfg: dict) -> Path:
    return config.out_dir(cfg) / "_当前会议.md"


def write_md(cfg: dict, st: dict, ended: bool = False) -> None:
    start = datetime.fromtimestamp(st["start"])
    head = ("> ⏹ 已散会。整场精修后的纪要转写完会出现在会议列表；以下是会中实时记录，说话人只是粗认。"
            if ended else f"> ● 录音中，每 2 分钟更新。最后更新 {datetime.now():%H:%M}，"
                          f"已转写到 {_ts(min(st['done'].values()))}。说话人是粗认的（「对方」= 没认出），转写有错字。")
    out = [f"# 当前会议：{st.get('title') or '录音中的会议'}", "",
           f"开始 {start:%Y-%m-%d %H:%M} · 录音 base `{st['base']}`", "", head, ""]
    if st.get("notes"):
        out += ["## 我的速记", ""] + [f"- [{x['at']}] {x['text']}" for x in st["notes"]] + [""]
    if st["asks"]:
        out += ["## @我的问题", ""]
        for a in reversed([a for a in st["asks"] if not a.get("closed")]):
            out += [f"### [{a.get('ts', '')}] {a.get('who', '')}：{a['question']}", "",
                    f"- 背景：{a.get('background', '')}", f"- 建议回答：{a.get('answer', '')}", ""]
    if closed := [a for a in st["asks"] if a.get("closed")]:
        out += ["## 已撤的问题（被别人接走或澄清和你无关）", ""] + [
            f"- [{a.get('ts', '')}] {a.get('who', '')}：{a['question']} —— {a['closed']}" for a in closed] + [""]
    if st["qa"]:
        out += ["## 会中提问（DeepSeek flash 答的）", ""]
        for x in st["qa"]:
            out += [f"**[{x['at']}] 问**：{x['q']}", "", f"答：{x['answer']}", ""]
    out += ["## 逐字稿", ""] + [f"[{_ts(x['t'])}] **{x['who']}**：{x['text']}" for x in st["lines"]]
    p = md_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(out) + "\n")


# ---------- 后台循环 ----------

def tick(cfg: dict, last: dict) -> None:
    base = current()
    if not base:
        if last.get("base"):  # 刚散会：最后不满 2 分钟的那段不转了（会后整场重转），标记一下
            st = load(cfg, last["base"])
            write_md(cfg, st, ended=True)
            last.clear()
        status["state"] = "idle"
        return
    last["base"] = base
    with _lock:
        st = load(cfg, base)
    if not st.get("title"):
        from . import tiles
        if t := tiles.title(_meeting_shim(cfg, st)):  # 会议窗口还没读到就先空着，页面显示「录音中的会议」
            st["title"] = pipeline.clean_title(t, "")
    st["skipped"] = "" if st.get("force") or not cfg.get("live", {}).get("skip_routine", True) else routine(cfg, st.get("title", ""))
    if st["skipped"]:
        with _lock:
            cur = load(cfg, base)
            cur.update(title=st["title"], skipped=st["skipped"])
            save(cfg, cur)
        status["state"] = f"live {base} 例会不转写"
        return
    new = transcribe_chunk(cfg, st)
    usage: dict = {}
    if new:
        try:
            scan_asks(cfg, st, new, usage)
        except Exception as e:  # @我挂了不挡逐字稿
            status["error"] = f"@我扫描失败：{str(e)[:150]}"
    with _lock:  # 转写那几十秒里网页可能问过问题：提问记录和用量以文件里的为准
        cur = load(cfg, base)
        st["qa"], st["usage"] = cur["qa"], cur["usage"]
        _add(st, usage)
        save(cfg, st)
    status["state"] = f"live {base} {_ts(min(st['done'].values()))}"


def loop(interval: float = 15) -> None:
    last: dict = {}
    while True:
        try:
            cfg = config.load()
            if cfg.get("live", {}).get("enabled", True):
                tick(cfg, last)
        except Exception as e:  # 会中挂了不影响录音和会后处理，记下原因
            status["error"] = str(e)[:200]
        time.sleep(interval)


def start() -> None:
    threading.Thread(target=loop, daemon=True).start()

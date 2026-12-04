"""会议窗口探针（<base>_ax.jsonl）→ 参会名单 + 每个账号的开麦时段 → 给「对方X」标签打底认人。

一个账号背后可能是一间会议室，所以开麦只当证据、声纹说了算：
- 标签和库里声纹强匹配：照声纹，不看开麦（在别人设备上说话的人也认得对）。
- 一个账号只对上一个声音（或对上的几个标签声纹互相像，是同一人被拆开）：按账号名认，并收声纹。
- 一个账号对上几个不同的声音：判为会议室设备，只标「X 设备上的某人」，不收声纹。
"""
import json
from itertools import combinations


from .pipeline import Meeting, seg_sim

COVER = 0.9  # 标签说话时，某账号开着麦的比例要到这么高才算候选（留 10% 给静音切换的时间误差）


def tiles_in(items: list) -> dict[str, bool]:
    """一帧会议窗口里的视频磁贴：{名字: 是否开麦}。自己（Myself video）不算。"""
    cur: dict[str, bool] = {}
    me = {t.split(", ")[1] for r, t in items if t.startswith("Myself video, ")}
    for i, (role, text) in enumerate(items):
        # 参会人面板（用户手动打开时才有）：「名字, Muted/Unmuted」一行一人，是完整名单——磁贴一屏放不下（10-27 PO Sync 37 人只露出 32 格）
        if role == "AXRow" and (text.endswith(", Muted") or text.endswith(", Unmuted")):
            name = text.rsplit(", ", 1)[0]
            for role in (", Organizer", ", Co-organizer", ", Presenter"):  # 面板给主持人加角色后缀，同一个人别算两次
                name = name.removesuffix(role)
            for tag in (" External familiar", " External", " Unverified"):  # 外部账号/未验证标记（10-27：Liu, Ava (ABC-FD) External familiar）
                name = name.removesuffix(tag)
            bot = any(r2 == "AXPopUpButton" and "Bot" in x for r2, x in items[i + 1:i + 4])  # Facilitator 这类 AI agent
            if not bot and name not in me:
                cur[name] = text.endswith(", Unmuted")
            continue
        if role != "AXMenuItem" or "production tools" not in text or text.startswith("Myself video"):
            continue
        name = next((x for r2, x in items[i + 1:i + 3] if r2 == "AXStaticText"), None)
        if not name or not text.startswith(name):  # 磁贴描述以名字开头；入会提示等文字混进来会被这条挡掉
            continue
        low = text.lower()
        cur[name] = not ("muted" in low and "unmuted" not in low)
    return cur


def line_owners(lines: list[dict], on: dict[str, list[tuple[float, float]]], length: float,
                rare: float = 0.3, slack: float = 2.0, max_span: float = 60.0) -> dict[int, str]:
    """逐句看开麦：说这句时，平时不开麦（整场开麦 < rare）的账号里恰好只有一个开着，这句就归它。
    10-27 PO Sync：主持人 Grace 整场开麦，转写把 Iris、Hana 的汇报都并进她的标签；Iris 整场只开麦 19 秒，正好盖住她那三句。
    只认 max_span 秒以内的开麦段：10-27 MA 会某位参会人开着麦一放 195s/233s，会议室里别人这期间说的全被算给她。
    ponytail: 60s 拍脑袋，一个人一口气说超过一分钟的那段会认不出，交给声纹/AI。"""
    # 开麦占比按整场算，要在滤掉长段之前：11-05 Kevin 整场开麦 47%，长段滤掉后被当成「平时不开麦」，会议室 5 个人的 113 句全归了他
    cover = {n: sum(b - a for a, b in v) / length for n, v in on.items()}
    on = {n: [(s, e) for s, e in sp if e - s <= max_span] for n, sp in on.items()}
    out = {}
    for i, x in enumerate(lines):
        if x.get("track") != "app":
            continue
        a, b = x["t"], x["t"] + (x["b"] - x["a"])
        cands = [n for n, sp in on.items() if cover[n] < rare
                 and _overlap(a, b, [(s - slack, e + slack) for s, e in sp]) >= 0.5 * (b - a)]
        if len(cands) == 1:
            out[i] = cands[0]
    return out


def self_mic(items: list) -> bool | None:
    """这一帧自己的麦克风：True 开、False 闭，None 没读到自己的磁贴。"""
    for _, text in items:
        if text.startswith("Myself video, "):
            low = text.lower()
            return not ("muted" in low and "unmuted" not in low)
    return None


def split_muted(m: Meeting, lines: list[dict], margin: float = 2) -> tuple[list[dict], list[dict]]:
    """(留下的句子, 闭麦时麦克风录到的句子)。闭麦说的话会上没人听见，不算会议发言。
    11-04 dealer voucher 月会：张三全程闭麦没说话，麦克风收到的 15 句被算成他的发言（声纹只有 0.19~0.26）。
    只有确实读到闭麦才算（前后各留 margin 秒给开关麦的时间差）；读不到磁贴的时段照旧留下。"""
    spans = muted_spans(m)
    kept, out = [], []
    for x in lines:
        a, b = x["t"] - margin, x["t"] + x["b"] - x["a"] + margin
        hit = x["track"] == "mic" and any(sa <= a and b <= sb for sa, sb in spans)
        (out if hit else kept).append(x)
    return kept, out


def muted_spans(m: Meeting) -> list[tuple[float, float]]:
    """读到自己闭麦的时段（相对会议开始的秒数）。探针只记变化：一帧的状态持续到下一帧；最后一帧闭麦就一直闭到录音结束。
    读不到自己磁贴的帧（None）不算闭麦。"""
    f = m.f("ax.jsonl")
    if not f.exists():
        return []
    t0 = m.start.timestamp()
    spans, since = [], None
    for line in f.open():
        r = json.loads(line)
        states = [s for w in r["windows"] if (s := self_mic(w["items"])) is not None]
        t, mute = r["t"] - t0, bool(states) and states[0] is False
        if mute and since is None:
            since = t
        elif not mute and since is not None:
            spans.append((since, t))
            since = None
    if since is not None:
        spans.append((since, float("inf")))
    return spans


def names_in(items: list) -> list[str]:
    return list(tiles_in(items))


def timeline(m: Meeting) -> tuple[list[str], dict[str, list[tuple[float, float]]]]:
    """(参会名单, {名字: [(开麦起, 止)秒, …]})，时间是相对录音开始的秒数。自己（Myself video）不算。"""
    f = m.f("ax.jsonl")
    if not f.exists():
        return [], {}
    t0 = m.start.timestamp()
    names: list[str] = []
    on: dict[str, list[list[float]]] = {}
    state: dict[str, bool] = {}
    t = 0.0
    for line in f.open():
        r = json.loads(line)
        t = r["t"] - t0
        cur: dict[str, bool] = {}
        for w in r["windows"]:
            cur |= tiles_in(w["items"])
        if not cur:  # 这一帧没读到磁贴（窗口切换/最小化），不当作全员静音
            continue
        for name, mic in cur.items():
            if name not in names:
                names.append(name)
            if mic and not state.get(name):
                on.setdefault(name, []).append([t, t])
            state[name] = mic
        for name, mic in state.items():
            if mic and on.get(name):
                on[name][-1][1] = t
    for name, mic in state.items():  # 录到最后还开着
        if mic and on.get(name):
            on[name][-1][1] = t + 1
    return names, {k: [(a, b + 1) for a, b in v] for k, v in on.items()}  # 快照只记变化，+1 秒补到下一帧


def _overlap(a: float, b: float, spans: list[tuple[float, float]]) -> float:
    return sum(max(0.0, min(b, y) - max(a, x)) for x, y in spans)


def title(m: Meeting) -> str:
    """会议窗口标题（出现最多的那个），录音 App 抓到入会预览窗口名时用它补。"""
    from collections import Counter
    f = m.f("ax.jsonl")
    if not f.exists():
        return ""
    from .pipeline import clean_title, NOT_MEETING
    c = Counter(clean_title(w.get("title", "")) for line in f.open() for w in json.loads(line)["windows"])
    return next((k for k, _ in c.most_common() if k and k != "线上 会议" and k.lower() not in NOT_MEETING), "")


def assign(lines: list[dict], on: dict[str, list[tuple[float, float]]], embs: dict, voice: dict,
           strong: float, same: float, length: float, weak: float = 1.0) -> dict:
    """返回 speakers 格式：{标签: {name, confidence, evidence}}。只管对方轨标签。

    声音只可能来自开着麦的账号：候选 = 这个标签说话时几乎一直开着麦的账号；
    有几个候选时取整场开麦最少的（专门为说话才开麦的人），一直开着麦的账号提供不了信息。
    """
    cover = {n: sum(b - a for a, b in v) / length for n, v in on.items()}
    dur: dict[str, float] = {}
    hit: dict[str, dict[str, float]] = {}
    for x in lines:
        if x.get("track") != "app":
            continue
        d = x["b"] - x["a"]
        dur[x["who"]] = dur.get(x["who"], 0) + d
        for name, spans in on.items():
            hit.setdefault(x["who"], {}).setdefault(name, 0.0)
            hit[x["who"]][name] += _overlap(x["t"], x["t"] + d, spans)
    by_account: dict[str, list[tuple[str, float]]] = {}
    for tag, scores in hit.items():
        cands = [(n, ov / dur[tag]) for n, ov in scores.items() if dur.get(tag) and ov / dur[tag] >= COVER]
        if cands:
            name, share = min(cands, key=lambda c: cover[c[0]])
            by_account.setdefault(name, []).append((tag, share))

    out = {}
    for name, tags in by_account.items():
        labels = [t for t, _ in tags]
        vecs = [embs[t] for t in labels if t in embs]
        one_voice = len(labels) == 1 or (len(vecs) == len(labels) and all(
            seg_sim(a, b) >= same for a, b in combinations(vecs, 2)))
        for tag, share in tags:
            vm = (voice.get(tag) or [None])[0]
            if vm and vm[1] >= strong:
                continue  # 声纹强匹配的交给声纹
            why = f"说话时 {share:.0%} 是 {name} 开着麦（该账号整场开麦 {cover[name]:.0%}）"
            if one_voice:
                out[tag] = {"name": name, "confidence": "high" if cover[name] <= 0.7 else "medium",
                            "evidence": why + "，该账号只有这一个声音", "by": "mic"}
            elif vm and vm[1] >= weak and voice.get("_tier", {}).get(vm[0]) == "参会":
                # 会议室设备上的几个人里，声纹不够强但最像一个参会人（10-28 Mia 在 Alice 设备上 58%）
                out[tag] = {"name": vm[0], "confidence": "medium", "by": "mic-voice",
                            "evidence": why + f"，该账号有 {len(labels)} 个声音；声纹最像参会人 {vm[0]} {vm[1]:.0%}"}
            else:
                out[tag] = {"name": f"{name} 设备上的某人{tag[-1]}", "confidence": "medium",  # 带标签字母：同名会被网页并成一行，没法分别试听、分别认
                            "evidence": why + f"，但该账号有 {len(labels)} 个不同声音，像会议室设备", "by": "mic"}
    return out


def prompt_text(names: list[str], on: dict[str, list[tuple[float, float]]]) -> str:
    def mmss(s):
        return f"{int(s) // 60:02d}:{int(s) % 60:02d}"
    spans = "\n".join(f"{n}：" + "、".join(f"{mmss(a)}-{mmss(b)}" for a, b in v[:40]) for n, v in on.items())
    return (f"Teams 会议窗口里的参会人：{'、'.join(names)}\n各账号开麦时段（一个账号可能是会议室里几个人共用，只作证据，声纹优先）：\n{spans}")

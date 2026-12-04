"""本地数据：人员名单（Markdown 表）、词表（Markdown 表）、声纹库（JSON）。"""
import json
import re
import time
import uuid
import wave
from pathlib import Path

import numpy as np

from . import config

GLOSSARY_HEAD = ("---\ntags: [会议逐字稿, 词表]\n---\n# 会议词表\n\n"
                 "> 同一个词的 ASR 不同写法 → 标准写法。每场会后自动追加，可手改。\n\n")
PEOPLE_TEMPLATE = ("---\ntags: [会议逐字稿, 人员名单]\n---\n# 人员名单\n\n"
                   "> 重名的人用「名字（区分词）」写成不同行，如「Kevin（产品）」「Kevin（售后）」。\n\n"
                   "| 姓名/称呼 | 别名/常见误写 | 角色/团队 | 常谈话题 | 出处 |\n|---|---|---|---|---|\n")


# ---------- Markdown 表格：读写第一张表，表前表后的文字原样保留 ----------

def _cells(row: str) -> list[str]:
    return [c.strip() for c in row.strip().strip("|").split("|")]


def read_table(p: Path) -> tuple[str, list[str], list[list[str]], str]:
    """返回 (表前文字, 表头, 行, 表后文字)。"""
    lines = p.read_text().splitlines()
    start = next((i for i, l in enumerate(lines) if l.lstrip().startswith("|")), None)
    if start is None:
        return "\n".join(lines) + "\n", [], [], ""
    end = start
    while end < len(lines) and lines[end].lstrip().startswith("|"):
        end += 1
    header = _cells(lines[start])
    rows = [_cells(l) for l in lines[start + 2:end]]
    before = "\n".join(lines[:start]) + "\n" if start else ""
    after = "\n".join(lines[end:])
    return before, header, rows, after


def write_table(p: Path, before: str, header: list[str], rows: list[list[str]], after: str = "") -> None:
    esc = lambda c: str(c).replace("|", "／").replace("\n", " ")  # noqa: E731
    out = [f"| {' | '.join(header)} |", "|" + "---|" * len(header)]
    out += [f"| {' | '.join(esc(c) for c in (r + [''] * len(header))[:len(header)])} |" for r in rows]
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(before + "\n".join(out) + "\n" + (after + "\n" if after.strip() else ""))


# ---------- 人员名单 ----------

def people(cfg: dict) -> tuple[list[str], list[list[str]]]:
    p = config.people_file(cfg)
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(PEOPLE_TEMPLATE)
    _, header, rows, _ = read_table(p)
    return header, rows


def canonical(cfg: dict, name: str) -> str:
    """名字出现在某人的「别名/常见误写」里就换成他的称呼；「X 设备上的某人」只换 X。"""
    name = name.replace(" (extern)", "")  # Teams 给外部账号加的后缀，不是名字的一部分
    base, sep, rest = name.partition(" 设备上的某人")
    suffix = sep + rest
    key = base.strip().casefold()
    if not key:
        return name
    _, rows = people(cfg)
    for r in rows:  # 先认称呼本身（不分大小写，「lucas」=「Peter」），再认别名
        if r[0].casefold() == key or r[0].split("（")[0].casefold() == key:
            return r[0] + suffix
    for r in rows:
        if len(r) > 1 and key in r[1].casefold():
            return r[0] + suffix
    # Teams「Mia Lu」对名单「Mia」：名单只有一个人叫这个英文名才认（10-28 声纹库里 Mia 存成了三个名字）
    first = key.split()[0] if " " in key and key.isascii() else ""
    hits = [r[0] for r in rows if first and r[0].split("（")[0].casefold() == first]
    return hits[0] + suffix if len(hits) == 1 else name


def ensure_person(cfg: dict, name: str, source: str) -> bool:
    """名单里没有这个人就补一行（纠正说话人时填的新名字），有就不动。"""
    header, rows = people(cfg)
    if any(r and r[0] == name for r in rows):
        return False
    row = [name] + [""] * (len(header) - 1)
    row[-1] = source
    save_people(cfg, rows + [row])
    return True


def save_people(cfg: dict, rows: list[list[str]]) -> None:
    p = config.people_file(cfg)
    before, header, _, after = read_table(p)
    write_table(p, before, header, rows, after)


# ---------- 组织（参会人按公司/团队分组） ----------

ORG_TEMPLATE = ("---\ntags: [会议逐字稿, 组织]\n---\n# 组织归属\n\n"
                "> 「匹配」填部门代码（Teams 名字括号里的，如 ABC-FD）或人名（人员名单里的称呼 / Teams 显示名）。"
                "人名行优先于代码行；带 (extern) 的算哪家公司在设置里填。"
                "「负责产品」带 ? 的是 AI 按会议主题推测的，确认后去掉 ?。\n\n"
                "| 匹配 | 公司 | 团队 | 负责产品 |\n|---|---|---|---|\n")
_DEPT = re.compile(r"\(([A-Za-z]+)(?:-([A-Za-z0-9]+))?\)\s*$")


def org(cfg: dict) -> dict[str, tuple[str, str]]:
    p = config.org_file(cfg)
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(ORG_TEMPLATE)
    _, _, rows, _ = read_table(p)
    return {r[0].casefold(): tuple((r + ["", "", ""])[1:4]) for r in rows if r and r[0]}


def dept(cfg: dict, raw: str, table: dict | None = None) -> tuple[str, str]:
    """Teams 显示名 → (公司, 团队)。人名行 > 部门代码行 > 括号前缀 > (extern)=设置里的 extern_company；不知道的公司给空。"""
    table = org(cfg) if table is None else table
    company, team = "", ""
    if m := _DEPT.search(raw):
        code, sub = m.group(1), m.group(2)
        if code.casefold() == "extern":
            company = cfg.get("extern_company", "")
        else:
            company, team = table.get(f"{code}-{sub}".casefold() if sub else code.casefold(), (code.upper(), sub or ""))[:2]
    if row := _person_row(cfg, raw, table):
        return row[0] or company, row[1] or team
    return company, team


def _person_row(cfg: dict, raw: str, table: dict) -> tuple | None:
    for key in (canonical(cfg, raw), _DEPT.sub("", raw).strip()):
        if row := table.get(key.casefold()):
            return row
    return None


def product(cfg: dict, raw: str, table: dict | None = None) -> str:
    row = _person_row(cfg, raw, org(cfg) if table is None else table)
    return row[2] if row else ""


def learn_products(cfg: dict, owners: list[dict], source: str) -> None:
    """AI 按会议主题推测的「谁负责哪个产品」写回 _组织.md：只填空格子，标 ?；人工写过的不动。"""
    p = config.org_file(cfg)
    org(cfg)
    before, header, rows, after = read_table(p)
    if len(header) < 4:
        header = header + ["负责产品"]
    rows = [(r + [""] * 4)[:max(4, len(r))] for r in rows]
    for o in owners:
        name, prod = (o.get("name") or "").strip(), (o.get("product") or "").strip()
        if not name or not prod:
            continue
        key = canonical(cfg, name)
        row = next((r for r in rows if r[0].casefold() in (key.casefold(), name.casefold())), None)
        if row is None:
            company, team = dept(cfg, name)
            rows.append(row := [key, company, team, ""])
        if not row[3]:
            row[3] = f"{prod}?"
    write_table(p, before, header, rows, after)


# ---------- 词表 ----------

def glossary(cfg: dict) -> dict[str, set[str]]:
    p = config.glossary_file(cfg)
    if not p.exists():
        return {}
    _, _, rows, _ = read_table(p)
    return {r[0]: {v.strip() for v in r[1].split("、") if v.strip()} for r in rows if len(r) >= 2 and r[0]}


def save_glossary(cfg: dict, g: dict[str, set[str]]) -> None:
    write_table(config.glossary_file(cfg), GLOSSARY_HEAD, ["标准写法", "见过的写法"],
                [[k, "、".join(sorted(v))] for k, v in sorted(g.items())])


# ---------- 名词表：会上冒出的缩写/黑话，AI 推测含义、你确认后进这里 ----------

TERMS_HEAD = ("---\ntags: [会议逐字稿, 名词]\n---\n# 会议名词\n\n"
              "> 会上出现的缩写、系统名、黑话。AI 按上下文推测含义，确认后加进来；之后认人、提炼、热词都会参考。可手改。\n\n")


def known_terms(cfg: dict) -> dict[str, str]:
    p = config.terms_file(cfg)
    if not p.exists():
        return {}
    _, _, rows, _ = read_table(p)
    return {r[0]: r[1] if len(r) > 1 else "" for r in rows if r and r[0]}


def add_term(cfg: dict, term: str, meaning: str, source: str) -> None:
    p = config.terms_file(cfg)
    rows = read_table(p)[2] if p.exists() else []
    rows = [r for r in rows if r and r[0] != term] + [[term, meaning, source]]
    write_table(p, TERMS_HEAD, ["名词", "含义", "出处"], rows)


# ---------- 领域词库：_词库/<名字>.md，一行一个「- 词」 ----------

def wordbanks(cfg: dict) -> dict[str, list[str]]:
    d = config.wordbank_dir(cfg)
    out = {}
    for p in sorted(d.glob("*.md")) if d.exists() else []:
        out[p.stem] = [l[2:].strip() for l in p.read_text().splitlines() if l.startswith("- ") and l[2:].strip()]
    return out


# ---------- 声纹库 {名字: [{id, emb, src, at}, ...]}，每段配一个 samples/<id>.wav 供人试听核对 ----------

def _vdb(cfg: dict) -> Path:
    return config.voice_dir(cfg) / "voiceprints.json"


def sample_wav(cfg: dict, sid: str) -> Path:
    return config.voice_dir(cfg) / "samples" / f"{sid}.wav"


def voiceprints(cfg: dict) -> dict[str, list[dict]]:
    p = _vdb(cfg)
    db = json.loads(p.read_text()) if p.exists() else {}
    # 兼容早期只存向量的格式（没有试听音频）
    return {n: [v if isinstance(v, dict) else {"id": "", "emb": v, "src": "", "at": ""} for v in vs]
            for n, vs in db.items()}


def _save_vdb(cfg: dict, db: dict) -> None:
    p = _vdb(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(db))


def clean_segs(cfg: dict, name: str, segs: list, db: dict) -> list:
    """收录前逐句筛：一句转写里常夹着几个人（10-28 早会 Mia 那句 8 秒，前面是老周和赵六），
    开麦归属又是按句给的，整句收进去声纹就混了。
    只在本批里比：留和本批多数句子像的（≥weak），再去掉明显是库里别人的（≥strong 且比本批更像那人）。
    不拿库里这个人的旧声纹卡：同一个人隔着会议室麦和 Teams 声音差很多（10-28 实测 0.36），按旧的卡会把新设备的样本全扔了。"""
    weak, strong = cfg["voice"]["weak"], cfg["voice"]["strong"]
    if len(segs) < 3:
        return segs  # ponytail: 一两句没法互相比，照收
    arr = np.array(segs, dtype=float)
    arr /= np.linalg.norm(arr, axis=1, keepdims=True) + 1e-9
    others = {n: np.array([v for e in es for v in (e.get("segs") or [e["emb"]])], dtype=float)
              for n, es in db.items() if n != name and es}
    keep = []
    for i, x in enumerate(arr):
        me = float(np.median(np.delete(arr, i, 0) @ x))
        other = max((float(np.median(v @ x)) for v in others.values()), default=0)
        if me >= weak and not (other >= strong and other > me):
            keep.append(segs[i])
    return keep


def enroll(cfg: dict, name: str, segs: list, pcm: np.ndarray | None = None, src: str = "") -> bool:
    """segs：逐句声纹（旧调用传一条向量也行）。存最多 20 句 + 质心（质心只用来去重）。"""
    name = canonical(cfg, name)  # Teams 显示名和名单称呼存成两个人，同一个人就对不上自己
    if "设备上的某人" in name or name in ("现场同事", "听不清"):  # 这是「还没认出」的占位名，不是人（10-28 库里混进过一个）
        return False
    segs = segs if segs and isinstance(segs[0], list) else [segs]
    db = voiceprints(cfg)
    segs = clean_segs(cfg, name, segs, db)
    if not segs:
        return False  # 剩不下几句是这个人的：宁可不收，收错了以后每场都认错
    c = np.mean(np.array(segs), axis=0)
    emb = (c / np.linalg.norm(c)).tolist()
    if any(float(np.array(v["emb"]) @ np.array(emb)) > 0.99 for v in db.get(name, [])):
        return False  # 同一场重跑会算出同一个向量，不重复存
    sid = uuid.uuid4().hex[:12]
    if pcm is not None and len(pcm):
        w_path = sample_wav(cfg, sid)
        w_path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(w_path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(pcm.astype(np.int16).tobytes())
    entries = db.get(name, []) + [{"id": sid, "emb": emb, "segs": segs[:20], "src": src, "at": time.strftime("%Y-%m-%d %H:%M")}]
    keep = cfg["voice"]["keep"]  # 每人留最近几段，换耳机/外放都能覆盖
    for old in entries[:-keep]:
        _drop_wav(cfg, old)
    db[name] = entries[-keep:]
    _save_vdb(cfg, db)
    return True


def _drop_wav(cfg: dict, entry: dict) -> None:
    if entry.get("id"):
        sample_wav(cfg, entry["id"]).unlink(missing_ok=True)


def forget(cfg: dict, name: str, sid: str | None = None) -> None:
    """删整个人，或只删其中一段（sid）。声纹属于敏感个人信息，音频文件一并删。"""
    db = voiceprints(cfg)
    keep = []
    for e in db.pop(name, []):
        if sid is None or e["id"] == sid:
            _drop_wav(cfg, e)
        else:
            keep.append(e)
    if keep:
        db[name] = keep
    _save_vdb(cfg, db)

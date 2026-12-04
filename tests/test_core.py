"""核心规则的回归：每条都是 10-23 实测踩过的坑。"""

import numpy as np

from scribe import config, pipeline, store


def _s(sid, a, b, text="x"):
    return {"speaker_id": sid, "begin_time": a, "end_time": b, "text": text}


def test_mic_short_backchannel_folds_into_me():
    # 「嗯/好的」被聚成别人 → 占比 <15% 并回「我」；真插话多的同事保留
    sents = [_s(0, 0, 200000), _s(1, 200000, 201000), _s(2, 201000, 241000)]
    who = [x["who"] for x in pipeline.label(sents, "mic", "现场同事", "我")]
    assert who == ["我", "我", "现场同事A"]


def test_app_labels_by_talk_time():
    sents = [_s(5, 0, 40000), _s(9, 40000, 90000), _s(7, 90000, 93000)]
    who = [x["who"] for x in pipeline.label(sents, "app", "对方", None)]
    assert who == ["对方B", "对方A", "听不清"]  # 合计不到 30 秒的零碎不算一个人


def test_apply_terms_skips_dangerous_swaps():
    lines = [{"text": "KF 和 kft 还有 可夫特，老周说的"}]
    terms = [{"canonical": "KFT", "variants": ["kft", "可夫特", "KF"]},  # KF 是 KFT 子串，换了会变 KFTT
             {"canonical": "老周", "variants": ["强"]}]  # 单字会误伤
    pipeline.apply_terms(lines, terms)
    assert lines[0]["text"] == "KF 和 KFT 还有 KFT，老周说的"


def test_apply_terms_latin_variant_whole_word_only():
    lines = [{"text": "做ha总，传到SharePoint，两个chapter，Ha"}]
    pipeline.apply_terms(lines, [{"canonical": "黑客马拉松", "variants": ["ha", "Ha"]}])
    assert lines[0]["text"] == "做黑客马拉松总，传到SharePoint，两个chapter，黑客马拉松"


def test_rename_low_confidence_is_only_suspected():
    m = pipeline.rename_map({"对方A": {"name": "老周", "confidence": "high"},
                             "对方B": {"name": "Kevin（产品）", "confidence": "low"},
                             "对方C": {"name": None, "confidence": "low"}})
    assert m == {"对方A": "老周", "对方B": "对方B（疑似Kevin（产品））"}


def test_people_table_roundtrip_keeps_preface(tmp_path, monkeypatch):
    cfg = config.load()
    cfg["output_dir"] = str(tmp_path)
    header, rows = store.people(cfg)  # 不存在时建模板
    store.save_people(cfg, rows + [["Kevin（产品）", "", "产品负责人", "", ""], ["Kevin（售后）", "", "售后", "", ""]])
    text = config.people_file(cfg).read_text()
    assert "重名的人" in text
    assert [r[0] for r in store.people(cfg)[1]] == ["Kevin（产品）", "Kevin（售后）"]


def test_enroll_dedupes_and_caps(tmp_path):
    cfg = config.load()
    cfg["voice"]["dir"] = str(tmp_path)
    cfg["voice"]["keep"] = 2
    import math
    # 同一个人的几段：彼此相似（收录前会筛掉不像本人的句子），又不至于 >0.99 被当成重复
    e = lambda i: [1 / math.hypot(1, i / 2), (i / 2) / math.hypot(1, i / 2), 0.0, 0.0]  # noqa: E731
    assert store.enroll(cfg, "老周", e(0))
    assert not store.enroll(cfg, "老周", e(0))  # 同一场重跑不重复存
    import numpy as np
    store.enroll(cfg, "老周", e(1), np.ones(16000, dtype=np.int16), "某场会 · 对方A")
    store.enroll(cfg, "老周", e(2), np.ones(16000, dtype=np.int16))
    vs = store.voiceprints(cfg)["老周"]
    assert [[round(x, 6) for x in v["emb"]] for v in vs] == [[round(x, 6) for x in e(1)], [round(x, 6) for x in e(2)]]  # 只留最近 keep 段
    assert len(list((tmp_path / "samples").glob("*.wav"))) == 2  # 挤掉的那段原声也删了
    store.forget(cfg, "老周", vs[0]["id"])
    assert [[round(x, 6) for x in v["emb"]] for v in store.voiceprints(cfg)["老周"]] == [[round(x, 6) for x in e(2)]]


def test_merge_same_groups_transitively():
    same = [("对方D", "对方C", 0.85), ("对方D", "对方A", 0.78), ("对方A", "对方C", 0.75),  # A/C/D 一组没人认出
            ("对方B", "对方E", 0.9),  # 一个认出 → 跟着叫
            ("对方F", "对方G", 0.95), ("对方G", "对方H", 0.9),  # 组里两个不同名字 → 不动
            ("对方I", "对方J", 0.7)]  # 低于阈值不并
    names = {"对方B": "老周", "对方F": "张三", "对方H": "李四"}
    out = pipeline.merge_same(names, same, 0.75)
    assert out["对方C"] == out["对方D"] == "对方A" and "对方A" not in out  # 都叫字母最前的
    assert out["对方E"] == "老周"
    assert "对方G" not in out and out["对方F"] == "张三" and out["对方H"] == "李四"
    assert "对方J" not in out


def test_new_name_added_to_people(tmp_path):
    cfg = config.load()
    cfg["output_dir"] = str(tmp_path)
    assert store.ensure_person(cfg, "王五", "某会 声纹收录")
    assert not store.ensure_person(cfg, "王五", "又一场")
    rows = store.people(cfg)[1]
    assert rows == [["王五", "", "", "", "某会 声纹收录"]]


def test_hotwords_take_canonical_only(tmp_path):
    cfg = config.load()
    cfg["output_dir"] = str(tmp_path)
    store.people(cfg)
    store.save_people(cfg, [["Kevin（产品）", "哈利、哈瑞", "", "", ""], ["?", "", "", "", ""]])
    store.save_glossary(cfg, {"Gift Center": {"gc", "G C"}, "这是一个超过十五个汉字长度限制的很长的词": set()})
    words = [w["text"] for w in pipeline.hotword_list(cfg)]
    assert words == ["Kevin", "Gift Center"]  # 别名/误写不加权，区分词去掉，超长和占位符跳过


def test_summary_links_jump_to_nearest_paragraph():
    cfg = config.load()
    cfg["me_name"] = "张三"
    lines = [{"t": 3, "who": "我", "text": "a"}, {"t": 18, "who": "对方A", "text": "b"},
             {"t": 19, "who": "对方A", "text": "c"}, {"t": 27, "who": "我", "text": "d"}]
    paras = pipeline.paragraphs(cfg, lines)
    assert [(p["who"], p["id"], p["text"]) for p in paras] == [("张三", "t0003", "a"), ("对方A", "t0018", "bc"), ("张三", "t0027", "d")]
    assert pipeline.anchor(paras, "00:25") == "t0018"  # 落在两段之间 → 前一段
    md = "\n".join(pipeline.render_summary(
        {"todos": [{"text": "补原型", "mine": True, "ts": "00:27"}],
         "requirements": [{"text": "支持虚拟权益", "raised_by": "对方A", "ts": "00:18"}]}, paras))
    assert "## 我的待办" in md and "[[#^t0027|00:27]]" in md
    assert "[[#^t0018\\|00:18]]" in md  # 表格里 | 已转义


def test_known_terms_roundtrip_and_feed_hotwords(tmp_path):
    cfg = config.load()
    cfg["output_dir"] = str(tmp_path)
    store.add_term(cfg, "VND", "供应商团队", "某会 10-23")
    store.add_term(cfg, "VND", "外包供应商团队", "某会 10-24")  # 同名覆盖不重复
    assert store.known_terms(cfg) == {"VND": "外包供应商团队"}
    assert "VND" in [w["text"] for w in pipeline.hotword_list(cfg)]


def test_check_section_and_todo_details():
    paras = [{"t": 0, "id": "t0000"}, {"t": 60, "id": "t0100"}]
    md = "\n".join(pipeline.render_summary(
        {"conflicts": [{"now": "叫 Gift Hub", "before": "叫 Gift Center", "from": "周会 10-20", "ts": "01:05"}],
         "todos": [{"text": "我看一下文档", "mine": True, "kind": "口头承诺", "due": "下周三", "due_date": "2026-10-28", "ts": "00:30"}]},
        paras, [{"ts": "01:10", "text": "give summer 改名", "reason": "应为 gift service"}]))
    # 楼层：冲突紧跟结论在前，可能听错折叠在最后
    assert md.index("和之前已定不一致") < md.index("## 我的待办") < md.index("可能听错")
    assert "> [!note]- 可能听错" in md
    assert "`口头`" in md and "下周三 → 2026-10-28" in md


def test_voice_only_naming_without_ai():
    cfg = config.load()
    cfg["voice"]["strong"] = 0.6
    voice = {"我": [("张三", 0.9)], "对方A": [("老周", 0.82), ("Victor", 0.3)], "对方B": [("Victor", 0.41)],
             "对方C": [], "_same": [("对方A", "对方B", 0.8)]}
    sp = pipeline.voice_speakers(cfg, voice)
    assert sp == {"对方A": {"name": "老周", "confidence": "high", "evidence": "声纹比对 老周 82%（未做 AI 分析）", "by": "voice"}}


def test_analyzed_flag_including_legacy(tmp_path):
    import json as j
    meta = tmp_path / "20261023_164514_meta.json"
    meta.write_text(j.dumps({"startedAt": "2026-10-23T08:45:19Z", "stoppedAt": "2026-10-23T08:56:00Z", "files": {}}))
    m = pipeline.Meeting(meta)
    assert not pipeline.analyzed(m)
    m.f("result.json").write_text(j.dumps({"mode": "asr"}))
    assert not pipeline.analyzed(m)
    m.f("result.json").write_text(j.dumps({"usage": [{"step": "提炼"}]}))  # 早期没 mode 字段
    assert pipeline.analyzed(m)


def test_wordbanks_feed_hotwords_with_priority_and_cap(tmp_path, monkeypatch):
    cfg = config.load()
    cfg["output_dir"] = str(tmp_path)
    store.people(cfg)
    store.save_people(cfg, [["老周", "", "", "", ""]])
    d = config.wordbank_dir(cfg); d.mkdir()
    (d / "车企.md").write_text("# 车企\n\n- Taycan\n- 老周\n- 核销\n")
    (d / "AI.md").write_text("- LLM\n")
    cfg["wordbanks"] = ["车企"]  # AI 没勾
    h = pipeline.hotword_list(cfg)
    assert [(x["text"], x["weight"]) for x in h] == [("老周", 4), ("Taycan", 3), ("核销", 3)]  # 人名优先且不重复，词库权重压低
    monkeypatch.setattr(pipeline, "HOTWORD_CAP", 2)
    assert len(pipeline.hotword_list(cfg)) == 2


def test_clean_title_strips_org_and_tab_names():
    assert pipeline.clean_title("Meeting compact view | Phoenix DSU | Example Corp | a@b.c") == "Phoenix DSU"
    t = "Phoenix SM&PO onboarding | Example Corp | zhang.san@example.com"
    assert pipeline.clean_title(t, "Microsoft Teams") == "Phoenix SM&PO onboarding"
    assert pipeline.clean_title("SharePoint", "Microsoft Teams") == "Microsoft Teams 会议"
    assert pipeline.clean_title("OKR", "Microsoft Teams") == "OKR"


def test_silent_app_track(tmp_path):
    import wave
    import numpy as np
    def w(name, amp):
        p = tmp_path / name
        with wave.open(str(p), "wb") as f:
            f.setnchannels(1); f.setsampwidth(2); f.setframerate(16000)  # noqa: E702
            f.writeframes((np.sin(np.arange(16000) / 5) * amp).astype(np.int16).tobytes())
        return p
    assert pipeline.silent(w("quiet.wav", 20))  # 约 -67 dB
    assert not pipeline.silent(w("loud.wav", 3000))  # 约 -24 dB


def test_tencent_overview_speakers_and_timestamps():
    from scribe import tencent
    ov = "会议主题：礼品中心产品边界研讨发言人：丽丽、王五、张三会议摘要：本次会议……"
    assert tencent.speakers_from_overview(ov) == ["丽丽", "王五", "张三"]
    assert tencent.speakers_from_overview("没有发言人字段") == []
    assert tencent._secs("20:27") == 1227 and tencent._secs("1:02:03") == 3723


def test_mic_timeline_names_single_voice_account_and_flags_room():
    import numpy as np
    from scribe import tiles
    # Peter 整场开着麦（会议室设备），Zhou Lei 只在自己说话时开
    on = {"Peter Qin": [(0, 300)], "Zhou Lei": [(100, 140)]}
    lines = [{"track": "app", "who": "对方A", "t": 5, "a": 5, "b": 50},
             {"track": "app", "who": "对方B", "t": 105, "a": 105, "b": 135},
             {"track": "app", "who": "对方C", "t": 200, "a": 200, "b": 250}]
    e = lambda v: (np.array(v) / np.linalg.norm(v)).tolist()  # noqa: E731
    embs = {"对方A": e([1, 0, 0]), "对方B": e([0, 1, 0]), "对方C": e([0, 0, 1])}  # 三个不同声音
    out = tiles.assign(lines, on, embs, {}, strong=0.6, same=0.7, length=300)
    assert out["对方B"]["name"] == "Zhou Lei" and out["对方B"]["confidence"] == "high"  # 一直开麦的 Peter 不抢
    assert (out["对方A"]["name"], out["对方C"]["name"]) == ("Peter Qin 设备上的某人A", "Peter Qin 设备上的某人C")  # 一个账号两个声音=会议室
    # 声纹强匹配的不归开麦管
    out = tiles.assign(lines, on, embs, {"对方B": [("老周", 0.8)]}, strong=0.6, same=0.7, length=300)
    assert "对方B" not in out


def test_me_label_corrected_when_owner_found_elsewhere():
    cfg = config.load()
    cfg["me_name"] = "张三"
    voice = {"我": [("小风", 0.43), ("张三", 0.3)], "现场同事B": [("张三", 0.92)]}
    sp = {"现场同事B": {"name": "张三", "confidence": "high"}}
    assert pipeline.me_not_main(cfg, voice, sp)["name"] == "现场同事"
    assert pipeline.me_not_main(cfg, {"我": [("张三", 0.8)]}, sp) is None  # 「我」就是本人时不动


def test_mic_leak_replay_from_saved_result():
    # 网页详情页按 result.json 里存的漏音时间和改名还原，不解音频
    lines = [{"track": "mic", "who": "我", "t": 10.0, "a": 9, "b": 11, "text": "乱码"},
             {"track": "mic", "who": "现场同事B", "t": 20.0, "a": 19, "b": 25, "text": "本人"},
             {"track": "app", "who": "对方A", "t": 10.0, "a": 10, "b": 12, "text": "对方"}]
    fix = {"mic_leaks": [10.0], "mic_rename": {"现场同事B": "我"}}
    out = pipeline.drop_mic_leaks(None, lines, fix)
    assert [(x["who"], x["text"]) for x in out] == [("我", "本人"), ("对方A", "对方")]


def test_seg_sim_is_median_of_pairwise_and_accepts_old_format():
    a = [[1.0, 0.0], [0.8, 0.6]]
    b = [[1.0, 0.0]]
    assert abs(pipeline.seg_sim(a, b) - 0.9) < 1e-9  # 两两 1.0、0.8 的中位数
    assert pipeline.seg_sim([1.0, 0.0], {"emb": [1.0, 0.0]}) == 1.0  # 旧格式一条向量 / 库条目都认


def test_split_plan_moves_clearly_other_voice():
    # 10-27 站会：对方A 里混了孙七几句；零星一句像别人的不拆
    lines = [{"who": "对方A"} for _ in range(6)]
    q, z = {"老周": 0.6, "孙七": 0.3}, {"老周": 0.3, "孙七": 0.72}
    scores = {0: q, 1: z, 2: z, 3: q, 4: q, 5: {"老周": 0.3, "赵六": 0.7}}
    assert pipeline.split_plan(lines, scores, strong=0.6) == {1: "对方A·孙七", 2: "对方A·孙七"}


def test_render_puts_relevant_shot_after_paragraph_being_spoken():
    # 10-27 卡券对账单会：截图插在截图时刻正在说的那段后面，无关的进末尾「未归入」
    from datetime import datetime
    from types import SimpleNamespace
    from pathlib import Path
    cfg = config.load()
    m = SimpleNamespace(f=lambda suf: Path("/nonexistent"), meta={"title": "t"}, start=datetime(2026, 10, 27, 10, 59), minutes=50, attendees=[])
    lines = [{"t": 0, "who": "对方A", "text": "开场"}, {"t": 100, "who": "对方B", "text": "看这个页面"},
             {"t": 200, "who": "对方A", "text": "好"}]
    shots = [{"file": "a.png", "t": 150, "relevant": True, "desc": "FlowHub 激励数据"},
             {"file": "b.png", "t": 160, "relevant": False, "reason": "别的事"}]
    md = pipeline.render(cfg, m, lines, {"shots": shots}, {})
    assert md.index("看这个页面") < md.index("a.png") < md.index("**[03:20]")
    assert md.index("未归入的截图") < md.index("b.png")


def test_outlier_clusters_pulls_out_unenrolled_speaker():
    # 10-27：Alice 标签里混了库里没有的 Ava——不像主人、彼此又像的句子聚成一簇；零星离群句不拆
    import numpy as np
    a, b, c = np.eye(3)
    embs = {i: a for i in range(10)} | {10 + i: b for i in range(5)} | {20: c}
    main = {i: 0.7 for i in range(10)} | {10 + i: 0.3 for i in range(5)} | {20: 0.3}
    assert pipeline.outlier_clusters(embs, main) == [[10, 11, 12, 13, 14]]


def test_line_owners_by_rare_unmute():
    # 10-27 PO Sync：主持人整场开麦，Iris 只在自己那几句开麦 ⇒ 那几句归 Iris
    from scribe import tiles
    lines = [{"t": 10, "a": 10, "b": 14, "track": "app"}, {"t": 50, "a": 50, "b": 55, "track": "app"}]
    on = {"Grace": [(0, 100)], "Iris": [(49, 56)]}
    assert tiles.line_owners(lines, on, 100) == {1: "Iris"}


def test_dept_groups_by_company_and_team(tmp_path):
    cfg = config.load()
    cfg["output_dir"] = str(tmp_path)
    cfg["extern_company"] = "XYZ"
    config.org_file(cfg).write_text(store.ORG_TEMPLATE + "| ABC-AO1 | ABC | 售后 |\n| Mia Lu | | Phoenix |\n")
    assert store.dept(cfg, "Xu, Oscar (ABC-AO1)") == ("ABC", "售后")
    assert store.dept(cfg, "Liu, Ava (ABC-FD)") == ("ABC", "FD")  # 没登记的代码先按括号拆
    assert store.dept(cfg, "Mia Lu (extern)") == ("XYZ", "Phoenix")  # 人名行补团队，公司按 extern
    assert store.dept(cfg, "Peter Qin") == ("", "")


def test_panel_strips_external_and_unverified_tags():
    from scribe import tiles
    items = [("AXRow", "Liu, Ava (ABC-FD) External familiar, Unmuted"), ("AXRow", "Peter Qin Unverified, Muted")]
    assert tiles.tiles_in(items) == {"Liu, Ava (ABC-FD)": True, "Peter Qin": False}


def test_learn_products_fills_only_empty_cells(tmp_path):
    cfg = config.load()
    cfg["output_dir"] = str(tmp_path)
    config.org_file(cfg).write_text(store.ORG_TEMPLATE + "| ABC-FD | ABC | IT | |\n| Tom | ABC | IT | FlowHub |\n")
    store.learn_products(cfg, [{"name": "Tom", "product": "发票平台"},
                               {"name": "Liu, Ava (ABC-FD)", "product": "FlowHub"}], "t")
    assert store.product(cfg, "Tom") == "FlowHub"  # 人工写过的不动
    assert store.product(cfg, "Liu, Ava (ABC-FD)") == "FlowHub?"
    assert store.dept(cfg, "Liu, Ava (ABC-FD)") == ("ABC", "IT")


def test_prompts_format_with_their_own_fields():
    # 10-27：给纪要提示词加 {attendees} 时误改了认人提示词，「AI 校对失败：'attendees'」
    import string
    fields = lambda t: {f for _, f, _, _ in string.Formatter().parse(t) if f}  # noqa: E731
    assert "attendees" in fields(pipeline.SUMMARY_PROMPT)
    assert "attendees" not in fields(pipeline.PROMPT)


def test_free_model_skips_recently_paid(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "PAID_STATE", tmp_path / "paid.json")
    llm = {"model": "x", "models": ["deepseek-v4.1-flash", "hy3"]}
    assert pipeline._model_order(llm) == ["deepseek-v4.1-flash", "hy3"]
    pipeline._mark_paid("deepseek-v4.1-flash")
    assert pipeline._model_order(llm) == ["hy3"]  # 扣过分的不再兜底（用户 10-27：便宜的都不行就报错）
    assert pipeline._model_order({**llm, "premium": True, "premium_models": ["deepseek-v4-pro"]}) == ["deepseek-v4-pro"]


def test_codebuddy_falls_through_busy_models(monkeypatch):
    calls = []
    def once(cfg, prompt, model):
        calls.append(model)
        if model == "a":
            raise RuntimeError("模型繁忙")
        return {"ok": 1}, {"model": model}
    monkeypatch.setattr(pipeline, "_codebuddy_once", once)
    monkeypatch.setattr(pipeline, "_model_order", lambda llm: ["a", "b"])
    assert pipeline._chat_codebuddy({"llm": {}}, "p")[0] == {"ok": 1} and calls == ["a", "b"]


def test_attendee_lines_keep_dept_code_and_me(tmp_path):
    from types import SimpleNamespace
    cfg = config.load()
    cfg["output_dir"] = str(tmp_path)
    cfg["me_name"] = "张三"
    config.org_file(cfg).write_text(store.ORG_TEMPLATE + "| ABC-AO2 | ABC | 售后 | |\n| 张三 | XYZ | Phoenix | 卡券 |\n")
    out = pipeline.attendee_lines(cfg, SimpleNamespace(attendees=["Feng, Nora (ABC-AO2)"]))
    assert "张三：XYZ / Phoenix / 卡券" in out and "ABC / 售后" in out


def test_talk_stats_share_interrupts_silent():
    L = lambda who, a, b: {"who": who, "a": a, "b": b, "t": a, "text": "x"}  # noqa: E731
    t = pipeline.talk_stats([L("甲", 0, 30), L("乙", 29, 40), L("甲", 40, 50)], ["甲", "乙", "丙"])
    assert [d["name"] for d in t["rows"]] == ["甲", "乙"] and t["rows"][0]["share"] == 78  # 40s / 51s
    assert t["rows"][1]["interrupts"] == 1 and t["silent"] == ["丙"]


def test_reconnect_segments_join_into_one_meeting(tmp_path, monkeypatch):
    import json
    import wave
    import numpy as np
    from scribe import tiles
    monkeypatch.setattr(tiles, "title", lambda m: "")
    def seg(base, start, stop, delay, amp, title="活动预算 Review"):
        files = {}
        for tr in ("app", "mic", "mix"):
            files[tr] = f"{base}_{tr}.wav"
            with wave.open(str(tmp_path / files[tr]), "wb") as f:
                f.setnchannels(1); f.setsampwidth(2); f.setframerate(16000)  # noqa: E702
                f.writeframes(np.full(16000 * 2, amp, np.int16).tobytes())
        (tmp_path / f"{base}_meta.json").write_text(json.dumps({
            "appName": "Microsoft Teams", "title": title, "files": files, "micDelaySeconds": delay,
            "startedAt": start, "stoppedAt": stop, "participants": [base]}))
    seg("a", "2026-10-28T09:00:00Z", "2026-10-28T09:00:02Z", 0.5, 100)
    seg("b", "2026-10-28T09:00:12Z", "2026-10-28T09:00:14Z", 1.5, 200)
    seg("c", "2026-10-28T09:20:00Z", "2026-10-28T09:20:02Z", 0.5, 300)  # 20 分钟后：不算续录
    seg("d", "2026-10-28T09:00:20Z", "2026-10-28T09:00:22Z", 0.5, 300, title="别的会")
    cfg = {"recordings_dir": str(tmp_path), "output_dir": str(tmp_path / "out")}
    ms = {m.base: m for m in pipeline.meetings(cfg)}
    assert pipeline.resumed_from(cfg, ms["c"]) is None and pipeline.resumed_from(cfg, ms["d"]) is None
    o = pipeline.resumed_from(cfg, ms["b"])
    assert o.base == "a"
    j = pipeline.join(cfg, o, ms["b"])
    assert [m.base for m in pipeline.meetings(cfg)] == ["d", "c", "a"]  # b 不再单独出现
    app, mic = pipeline.pcm16k(j.wav("app")), pipeline.pcm16k(j.wav("mic"))
    assert len(app) == 16000 * 14 and app[16000 * 5] == 0 and app[16000 * 12] == 200  # 断线 10 秒补静音
    assert mic[16000 * 13 - 1] == 0 and mic[16000 * 13] == 200  # mic 多 1 秒延迟
    assert j.meta["participants"] == ["a", "b"] and j.minutes == 0 and j.meta["segments"][1]["gap"] == 10


def test_room_device_voice_names_attendee_and_teams_name_maps_to_roster(tmp_path, monkeypatch):
    from scribe import tiles
    lines = [{"who": "对方A", "track": "app", "t": 0, "a": 0, "b": 50},
             {"who": "对方C", "track": "app", "t": 60, "a": 60, "b": 110}]
    on = {"Li, Alise (ABC)": [(0, 300)]}
    embs = {"对方A": [[1.0, 0.0]], "对方C": [[0.0, 1.0]]}
    voice = {"对方C": [("Mia", 0.58)], "_tier": {"Mia": "参会"}}
    out = tiles.assign(lines, on, embs, voice, strong=0.6, same=0.7, length=300, weak=0.45)
    assert out["对方C"]["name"] == "Mia" and "设备上的某人" in out["对方A"]["name"]
    monkeypatch.setattr(store, "people", lambda cfg: ([], [["Mia", "—"], ["Peter", ""], ["Peter（秦）", ""]]))
    assert store.canonical({}, "Mia Lu (extern)") == "Mia"
    assert store.canonical({}, "Peter Qin") == "Peter Qin"  # 名单里两个 Peter：不猜


def test_live_reads_growing_recording_files(tmp_path, monkeypatch):
    import numpy as np
    from scribe import live
    monkeypatch.setattr(live, "MARKERS", tmp_path)
    base = "20261028_214021"
    (tmp_path / f"{base}_recording.marker").write_text("")
    (tmp_path / f"{base}_app16k_raw.tmp").write_bytes(np.full(16000 * 3, 0.5, np.float32).tobytes())
    # 录音中的 wav：RIFF 长度没写、先有 JUNK 占位块
    fmt = b"fmt " + (16).to_bytes(4, "little") + (1).to_bytes(2, "little") + (1).to_bytes(2, "little") + \
        (16000).to_bytes(4, "little") + (32000).to_bytes(4, "little") + (2).to_bytes(2, "little") + (16).to_bytes(2, "little")
    junk = b"JUNK" + (28).to_bytes(4, "little") + bytes(28)
    pcm = np.concatenate([np.zeros(16000, np.int16), np.full(16000 * 4, 1000, np.int16)]).tobytes()
    (tmp_path / f"{base}_mic.wav").write_bytes(b"RIFF" + bytes(4) + b"WAVE" + junk + fmt + b"data" + bytes(4) + pcm + bytes(5000))
    assert live.current() == base
    assert live.available(base, "app") == 3
    assert live.read(base, "app", 1, 2).max() == 16383
    x = live.read(base, "mic", 0.5, 1.5)
    assert x[0] == 0 and x[-1] == 1000 and len(x) == 16000
    assert live._quiet(live.read(base, "mic", 0, 1)) and not live._quiet(live.read(base, "mic", 1, 2))


def test_live_skips_routine_meetings(monkeypatch):
    from scribe import live
    monkeypatch.setattr(pipeline, "meetings", lambda cfg: [])
    cfg = {"live": {"routine_words": ["双周会"]}}
    for t in ["Phoenix DSU", "PO Sync Meeting (China Customer Platform ART)", "VC 周会", "Daily Standup", "产品双周会"]:
        assert live.routine(cfg, t), t
    for t in ["活动预算 Review", "C端方案沟通", "Service Loyalty 对接 FlowHub", "MA自动发放卡券运营和配置流程讨论", ""]:
        assert not live.routine(cfg, t), t


def test_live_chunk_cuts_at_pause(tmp_path, monkeypatch):
    import numpy as np
    from scribe import live
    monkeypatch.setattr(live, "MARKERS", tmp_path)
    x = np.full(16000 * 130, 0.3, np.float32)
    x[16000 * 114:16000 * 115] = 0  # 第 114 秒有 1 秒停顿
    (tmp_path / "b_app16k_raw.tmp").write_bytes(x.tobytes())
    assert 114 <= live.cut("b", "app", 120) <= 115


def test_split_me_moves_other_voices_off_me(monkeypatch):
    import numpy as np
    me = np.array([[1.0, 0.0]])
    lines = [{"who": "我", "track": "mic", "a": i * 3, "b": i * 3 + 2, "t": i * 3, "text": ""} for i in range(5)]
    embs = iter([[1, 0], [1, 0], [1, 0], [0, 1], [0.5, 0.5]])
    monkeypatch.setattr(pipeline, "pcm16k", lambda p: np.zeros(16000 * 20, np.int16))
    monkeypatch.setattr(pipeline, "emb1", lambda ex, pcm: next(embs))
    m = type("M", (), {"wav": lambda self, t: None})()
    cfg = {"me_name": "张三", "voice": {"strong": 0.6, "weak": 0.45}}
    out = pipeline.split_me(cfg, m, lines, {"张三": me}, None)
    assert [x["who"] for x in out] == ["我", "我", "我", "现场同事", "我"]  # 0.5 夹在中间：拿不准不拆


def test_enroll_drops_segments_of_other_people(tmp_path, monkeypatch):
    from scribe import store
    db = {"老周": [{"emb": [0, 1, 0], "segs": [[0, 1, 0]]}]}
    cfg = {"voice": {"weak": 0.45, "strong": 0.6}}
    segs = [[1, 0, 0], [0.99, 0.1, 0], [0.98, 0, 0.1], [0, 1, 0]]  # 最后一句是老周
    assert len(store.clean_segs(cfg, "Mia", segs, db)) == 3
    db["Mia"] = [{"emb": [0, 0, 1], "segs": [[0, 0, 1]]}]  # 库里旧声纹是别的设备录的，不拿它卡新样本
    assert len(store.clean_segs(cfg, "Mia", segs, db)) == 3


def test_cross_echo_keeps_one_copy():
    # 10-29：用户的话被同屋会议室账号又播一遍；同屋人的话被用户的麦收成「现场同事」
    L = lambda tr, who, a, text: {"track": tr, "who": who, "t": a, "a": a, "b": a + 5, "text": text}  # noqa: E731
    lines = [L("mic", "我", 0, "哎，稍等一下，就是包含了从pos拿到数据的这个工作量对吧？"),
             L("app", "对方F", 1, "是包含了从P S拿到数据的这个工作。"),
             L("mic", "现场同事", 20, "但是我们这边只用机扣件，他是真的发生这件事情的话"),
             L("app", "对方A", 20, "啊，但我们这边只用G扣件，他是真的发生这件事情的话"),
             L("mic", "我", 40, "嗯，对对对。"),
             L("app", "对方A", 40, "对对对，o ok那我们还得记两列了。")]  # 短附和不算重复
    kept = [(x["track"], x["who"]) for x in pipeline.drop_cross_echo(lines)]
    assert kept == [("mic", "我"), ("app", "对方A"), ("mic", "我"), ("app", "对方A")]


def test_dead_air_skips_head_and_tail(tmp_path, monkeypatch):
    pcm = np.zeros(16000 * 400, dtype=np.int16)
    pcm[16000 * 10:16000 * 100] = 5   # 开头 10 秒纯零（入会前）不算
    pcm[16000 * 250:16000 * 390] = 5  # 100~250 秒纯零 150 秒算；结尾 10 秒不算
    pcm[16000 * 120] = 5  # 中间一个采样有声就切开：100~120、121~250
    monkeypatch.setattr(pipeline, "pcm16k", lambda p: pcm)
    f = tmp_path / "x_app.wav"
    f.write_bytes(b"")
    assert pipeline.dead_air(f, min_sec=120) == [[121, 250]]
    assert pipeline.dead_air(f) == [[100, 120], [121, 250]]  # 默认 10 秒：11-04 丢 95 秒也要报


def test_autoshot_detects_sharing_and_same_frame():
    from scribe import axwatch
    wins = [{"title": "主窗口", "items": [["AXButton", "Chat"]]},
            {"title": "Meeting compact view | X", "items": [["AXGroup", "Shared content view"]]}]
    assert axwatch.shared_window(wins) == "Meeting compact view | X"
    assert axwatch.shared_window(wins[:1]) == ""
    a = bytes(range(256))
    assert axwatch.same_frame(a, bytes(min(255, x + 3) for x in a))
    assert not axwatch.same_frame(a, bytes(255 - x for x in a))
    assert not axwatch.same_frame(b"", a)


def test_split_two_meetings_and_trim_tail(tmp_path):
    """10-29：Pre-refinement 散会后 Vendor Sync 入会预览让录音接着录，进了下一场就录成一段。"""
    import json
    import wave
    from datetime import datetime, timezone
    t0 = datetime(2026, 10, 29, 8, 0, 0, tzinfo=timezone.utc)
    total = 1000
    for tr in ("app", "mic", "mix"):
        with wave.open(str(tmp_path / f"20261029_160000_{tr}.wav"), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)  # noqa: E702
            w.writeframes(np.arange(total * 16000, dtype=np.int64).astype(np.int16).tobytes())
    meta = {"appName": "Microsoft Teams", "title": "Meeting join | Microsoft Teams meeting",
            "startedAt": "2026-10-29T08:00:00Z", "stoppedAt": "2026-10-29T08:16:40Z",
            "files": {tr: f"20261029_160000_{tr}.wav" for tr in ("app", "mic", "mix")}, "micDelaySeconds": 0.2}
    (tmp_path / "20261029_160000_meta.json").write_text(json.dumps(meta))
    win = lambda name: [{"title": f"{name} | Example Corp | a@b.c", "items": []}]  # noqa: E731
    rows = [(5, win("A 会")), (100, [{"title": f"Meeting compact view | {'A 会'} | a@b.c", "items": []}]),
            (400, []), (520, win("B 会")), (800, [])]
    (tmp_path / "20261029_160000_ax.jsonl").write_text(
        "".join(json.dumps({"t": t0.timestamp() + t, "app": "MSTeams", "windows": w}) + "\n" for t, w in rows))
    m = pipeline.Meeting(tmp_path / "20261029_160000_meta.json")
    assert [(n, a, b) for n, a, b in pipeline.meeting_spans(m)] == [("A 会", 5, 400), ("B 会", 520, 800)]
    a, b = pipeline.split({}, m)
    assert (a.base, a.meta["title"], round((a.stop - a.start).total_seconds())) == ("20261029_160000", "A 会", 410)
    assert (b.base, b.meta["title"], b.meta["split_from"]) == ("20261029_160650", "B 会", "20261029_160000")
    assert round((b.stop - b.start).total_seconds()) == 400  # 410 ~ 810
    assert len(pipeline.pcm16k(b.wav("app"))) == 400 * 16000
    assert pipeline.pcm16k(b.wav("app"))[0] == np.int16(410 * 16000 % 65536 - (65536 if 410 * 16000 % 65536 >= 32768 else 0))
    assert a.meta["uncut"] and all(json.loads(x)["t"] < t0.timestamp() + 410 for x in a.f("ax.jsonl").open())
    assert len(b.f("ax.jsonl").read_text().splitlines()) == 2
    assert pipeline.split({}, a) == [a]  # 切过的不再切


def test_voice_tier_me_always_attending(monkeypatch):
    """线下会 Teams 名单只有英文名，本人也要算参会，不被未上会档差压掉。"""
    cfg = config.load()
    monkeypatch.setattr(store, "people", lambda c: ([], []))
    monkeypatch.setattr(store, "voiceprints", lambda c: {cfg["me_name"]: [], "某人": []})
    m = type("M", (), {"attendees": ["Zhang San (extern)"]})()
    t = pipeline.voice_tiers(cfg, m, [{"text": ""}])
    assert t[cfg["me_name"]] == "参会" and t["某人"] == "未上会"


def test_dead_air_skips_in_room_meeting(tmp_path, monkeypatch):
    """现场会：对方轨只有零星几段声音，不报「没录到」。"""
    pcm = np.zeros(16000 * 1200, dtype=np.int16)
    for a in (30, 400, 900):
        pcm[16000 * a:16000 * (a + 20)] = 5
    monkeypatch.setattr(pipeline, "pcm16k", lambda p: pcm)
    f = tmp_path / "x_app.wav"
    f.write_bytes(b"")
    assert pipeline.dead_air(f) == []


def _ax_meeting(tmp_path, frames):
    import json
    meta = tmp_path / "x_meta.json"
    meta.write_text(json.dumps({"startedAt": "2026-11-04T03:00:00Z", "title": "t", "appName": "Microsoft Teams"}))
    m = pipeline.Meeting(meta)
    t0 = m.start.timestamp()
    tile = "Myself video, Zhang San (extern), Has control of production tools, {}, Has context menu"
    with m.f("ax.jsonl").open("w") as f:
        for t, st in frames:
            items = [["AXMenuItem", tile.format(st)]] if st else []
            f.write(json.dumps({"t": t0 + t, "windows": [{"title": "t", "items": items}]}) + "\n")
    return m


def _mic(t, dur=2.0, track="mic"):
    return {"t": t, "a": t, "b": t + dur, "track": track, "who": "我", "text": "x"}


def test_split_muted_only_when_really_muted(tmp_path):
    from scribe import tiles
    # 0~100 闭麦，100~200 开麦，200~300 读不到磁贴，300 起闭麦
    m = _ax_meeting(tmp_path, [(0, "Muted"), (100, "Unmuted"), (200, None), (300, "Muted")])
    lines = [_mic(50), _mic(99), _mic(150), _mic(250), _mic(350), _mic(50, track="app")]
    kept, out = tiles.split_muted(m, lines)
    assert [x["t"] for x in out] == [50, 350]  # 99 贴着开麦时刻留下，读不到磁贴的 250 留下，对方轨不动
    assert [(x["t"], x["track"]) for x in kept] == [(99, "mic"), (150, "mic"), (250, "mic"), (50, "app")]


def test_split_muted_no_probe_keeps_all(tmp_path):
    from scribe import tiles
    m = _ax_meeting(tmp_path, [])
    m.f("ax.jsonl").unlink()
    assert tiles.split_muted(m, [_mic(50)]) == ([_mic(50)], [])


def test_drop_muted_scrubs_text_and_audio(tmp_path):
    import json, wave
    import numpy as np
    m = _ax_meeting(tmp_path, [(0, "Unmuted"), (1, "Muted"), (8, "Unmuted")])

    def track(name, v):
        p = tmp_path / f"x_{name}.wav"
        with wave.open(str(p), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)  # noqa: E702
            w.writeframes(np.full(16000 * 10, v, dtype=np.int16).tobytes())
        return p.name
    m.meta["files"] = {"app": track("app", 7), "mic": track("mic", 1000), "mix": track("mix", 1007)}
    m.f("asr.json").write_text(json.dumps([_mic(4), _mic(9)]))
    pipeline.drop_muted(m, [_mic(4)])
    assert [x["t"] for x in json.loads(m.f("asr.json").read_text())] == [9]

    def read(name):
        with wave.open(str(tmp_path / name)) as w:
            return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    mic, mix = read(m.meta["files"]["mic"]), read(m.meta["files"]["mix"])
    s = slice(3 * 16000, 6 * 16000)  # 闭麦 1~8 秒，前后各让 2 秒 → 3~6 秒
    assert (mic[s] == 0).all() and (mic[:2 * 16000] == 1000).all() and (mic[7 * 16000:] == 1000).all()
    assert (mix[s] == 7).all() and (mix[7 * 16000:] == 1007).all()  # 混音换成对方轨，不是整段置零
    assert json.loads(m.meta_path.read_text())["muted_dropped"] == 1


def test_labeled_lines_drop_muted(tmp_path):
    import json
    m = _ax_meeting(tmp_path, [])
    m.f("asr.json").write_text(json.dumps([_mic(50), _mic(60)]))
    assert [x["t"] for x in pipeline.labeled_lines(m, {"mic_muted": [50]})] == [60]


def test_me_unconfirmed_voice_not_named_me(monkeypatch):
    monkeypatch.setattr(store, "voiceprints", lambda cfg: {"张三": []})
    cfg = {"me_name": "张三", "voice": {"weak": 0.45, "strong": 0.6}}
    assert "未确认" in pipeline.me_not_main(cfg, {"我": [("张三", 0.19), ("老周", 0.1)]}, {})["name"]
    assert pipeline.me_not_main(cfg, {"我": [("张三", 0.5)]}, {}) is None
    assert pipeline.me_not_main(cfg, {"我": [("老周", 0.7), ("Alice", 0.5)]}, {}) is None  # 本人只是没排进前几
    monkeypatch.setattr(store, "voiceprints", lambda cfg: {})
    assert pipeline.me_not_main(cfg, {"我": [("老周", 0.3)]}, {}) is None
    monkeypatch.setattr(store, "voiceprints", lambda cfg: {"张三": []})
    assert pipeline.me_not_main(cfg, {"我": [("Mia", 0.68), ("Alice", 0.39)]}, {})["name"] == "Mia"  # 强匹配直接标名


def test_nearby_voice_only_strong_other_person(monkeypatch):
    cfg = {"me_name": "张三", "voice": {"strong": 0.6}}
    monkeypatch.setattr(pipeline, "embed", lambda *a, **k: {"我": []})
    monkeypatch.setattr(pipeline, "voice_tiers", lambda *a: {"Mia": "参会", "老周": "未上会"})
    for v, want in [([("Mia", 0.68)], "Mia"), ([("Mia", 0.3)], None), ([("张三", 0.8)], None),
                    ([("老周", 0.7)], None), ([], None)]:  # 过线、太低、是本人、未上会减档后不过线、没算出来
        monkeypatch.setattr(pipeline, "match", lambda *a, v=v: {"我": v})
        assert pipeline.nearby_voice(cfg, None, [_mic(1)]) == want


def test_meeting_types_from_title():
    M = lambda t: type("M", (), {"meta": {"title": t}})
    assert pipeline.meeting_types(M("System Demo (ART)"), {}) == ["系统演示"]
    assert pipeline.meeting_types(M("PO Sync"), {"summary": {"types": ["进度同步"]}}) == ["进度同步"]
    assert pipeline.meeting_types(M("Demonstration"), {}) == []
    assert pipeline.meeting_types(M("系统演示"), {"summary": {"types": ["系统演示"]}}) == ["系统演示"]


VTT = """WEBVTT

a/1
00:00:10.000 --> 00:00:14.000
<v Li, Wendy>我们先看一下卡券中心的整体设计方案</v>

a/2
00:01:10.000 --> 00:01:14.000
<v Ma, Ethan>架构上面去掉聚合服务改成直接交换令牌</v>

a/3
00:02:10.000 --> 00:02:14.000
<v Li, Wendy>预付卡增加三种扣减方式需要说明文字</v>

a/4
00:03:10.000 --> 00:03:12.000
<v Li, Wendy>好的</v>
"""


def test_teams_compare_fills_gap_and_lists_missing():
    from scribe import compare
    cues = compare.parse_vtt(VTT)
    assert cues[1] == {"t": 70, "who": "Ma, Ethan", "text": "架构上面去掉聚合服务改成直接交换令牌"}
    # 本地录音比 Teams 晚开 100 秒之外还丢了一段：Teams 70 秒那句落在断音段
    lines = [{"t": 110, "text": "我们先看一下卡券中心的整体设计方案"}, {"t": 300, "text": "无关的另一句话内容在这里"}]
    r = compare.run(cues, lines, [[160, 180]])
    assert r["offset"] == 100 and not r.get("error")
    assert [x["t"] for x in r["gap_fill"]] == [170]
    assert [x["t"] for x in r["missing"]] == [230]  # 「好的」太短不判漏


def test_teams_compare_rejects_unrelated():
    from scribe import compare
    r = compare.run(compare.parse_vtt(VTT), [{"t": 10, "text": "the quick brown fox jumps"}], [])
    assert r["error"] and not r["gap_fill"] and not r["missing"]


def test_compare_ignores_cues_outside_local_recording():
    from scribe import compare
    # 对方录制比本地早开 2 小时：本地没录的时段不算漏，也不拉低重合度
    text = "我们先看一下卡券中心的整体设计方案"
    cues = [{"t": -7000 + i * 30, "who": "", "text": f"本地没有录到的另一段内容第{i}句话"} for i in range(50)] + [{"t": 100, "who": "A", "text": text}]
    r = compare.run(cues, [{"t": 100, "text": text}, {"t": 400, "text": "后面还有一句本地的话"}], [])
    assert r["cues"] == 1 and r["matched"] == 1 and r["missing"] == []


def test_feishu_transcript_parse():
    from datetime import datetime, timezone, timedelta
    from scribe import feishu
    text = "2026-11-01 21:07:26 CST|59min 36s\n\nKeywords:\n模块、流程图\n\nSpeaker 1 00:00:00.520 \n开胃菜啊\n\n张三 00:01:02.100 \n第二句\n"
    start = datetime(2026, 11, 1, 21, 7, 16).astimezone()
    assert feishu.parse(text, start) == [{"t": 10, "who": "Speaker 1", "text": "开胃菜啊"}, {"t": 72, "who": "张三", "text": "第二句"}]


def test_tencent_find_uses_real_record_time_and_unwraps(monkeypatch):
    import json as J
    from scribe import tencent
    # 预定到 19:30、实际录到 21:42；回包 data.body 多包一层
    body = {"meeting_info_list": [{"meeting_id": "1", "start_time": "2026-11-03T19:00:00+08:00", "end_time": "2026-11-03T19:30:00+08:00",
                                   "records": [{"media_start_time": "2026-11-03T18:56:05+08:00", "duration": "02:46:00"}]}]}

    class R:
        def raise_for_status(self): pass
        def json(self):
            return {"result": {"content": [{"text": J.dumps({"_meta": {}, "data": {"body": J.dumps(body)}})}]}}

    class S:
        def post(self, *a, **k): return R()
    monkeypatch.setattr(tencent, "http", lambda cfg: S())
    monkeypatch.setattr(tencent.config, "get_key", lambda n: "tok")

    class M:
        start = pipeline.datetime.fromisoformat("2026-11-03T20:59:02+08:00")
        meta = {"stoppedAt": "2026-11-03T13:42:00Z"}
    assert tencent.find({}, M())["meeting_id"] == "1"


def test_stream_merge_speakers_by_entry_id():
    from scribe import compare, stream
    vtt = "\ufeffWEBVTT\r\n\r\nx/159-0\r\n00:00:01.000 --> 00:00:02.000\r\n第一句\r\n\r\nx/285-0\r\n00:00:03.000 --> 00:00:04.000\r\n第二句上\r\n第二句下\r\n\r\nx/285-1\r\n00:00:05.000 --> 00:00:06.000\r\n第三句\r\n"
    # 条数不等、顺序打乱：只能按 id 对，按顺序会挂错人
    entries = [{"id": "x/285", "speakerDisplayName": "乙"}, {"id": "x/159", "speakerDisplayName": "甲"}]
    cues = compare.parse_vtt(stream.merge(vtt, entries))
    assert [(c["who"], c["text"]) for c in cues] == [("甲", "第一句"), ("乙", "第二句上 第二句下"), ("乙", "第三句")]


def test_line_owners_cover_counts_long_spans():
    """整场常开麦、只是中间有短段的账号不算「平时不开麦」（11-05 Kevin 47%）。"""
    from scribe.tiles import line_owners
    line = {"track": "app", "t": 500.0, "a": 0, "b": 5}
    busy = [(0.0, 400.0), (498.0, 510.0)]  # 41%：长段 400s + 这句的短段
    assert line_owners([line], {"Busy": busy}, 1000.0) == {}
    assert line_owners([line], {"Rare": [(498.0, 510.0)]}, 1000.0) == {0: "Rare"}


def test_sweep_archives_raw_now_and_tracks_when_old(tmp_path, monkeypatch):
    # 11-06 磁盘告急：切开前的原始 wav 每场约 500MB 却要留 30 天；转完就搬走，到期音轨也搬而不是删
    import json
    rec, dest = tmp_path / "rec", tmp_path / "vault"
    rec.mkdir()
    def mk(base, started, uncut):
        files = {"mix": f"{base}_mix_cut.m4a"}
        (rec / f"{base}_meta.json").write_text(json.dumps({"startedAt": started, "stoppedAt": started, "files": files, "uncut": uncut}))
        (rec / f"{base}_meta.done").write_text("x")
        for x in [*files.values(), *uncut]:
            (rec / x).write_text("a")
    mk("20991231_000000", "2099-12-31T00:00:00Z", ["20991231_000000_mix.wav"])  # 新的：只搬原始整段
    mk("20200101_000000", "2020-01-01T00:00:00Z", [])  # 过期：音轨也搬
    cfg = {"storage": {"keep_days": 30, "archive": str(dest)}}
    monkeypatch.setattr(pipeline.config, "path", lambda c, k: rec)
    monkeypatch.setattr(pipeline.Meeting, "status", lambda self: "已完成")
    assert pipeline.sweep(cfg) == 2
    assert sorted(p.name for p in dest.iterdir()) == ["20200101_000000_mix_cut.m4a", "20991231_000000_mix.wav"]
    assert (rec / "20991231_000000_mix_cut.m4a").exists()
    cfg["storage"]["archive"] = str(tmp_path / "nope:/x")  # 目标不可达 → 不删
    (rec / "20991231_000000_mix.wav").write_text("a")
    pipeline.sweep(cfg)
    assert (rec / "20991231_000000_mix.wav").exists()


def test_spans_ignore_window_flicker(tmp_path):
    # 11-05 腾讯会议主窗口「腾讯会议」和会议名交替出现，一场会被切成 652 段 2 秒的会
    import json
    from datetime import datetime, timezone
    t0 = datetime(2026, 11, 5, 10, 53, 50, tzinfo=timezone.utc).timestamp()
    meta = {"appName": "Tencent Meeting", "startedAt": "2026-11-05T10:53:50Z", "stoppedAt": "2026-11-05T11:30:00Z", "files": {}}
    (tmp_path / "20261105_185350_meta.json").write_text(json.dumps(meta))
    a, b = [{"title": "腾讯会议", "items": []}], [{"title": "AI 训练师", "items": []}]
    rows = [(i * 2, a if i % 3 else b) for i in range(600)] + [(1300, b), (1400, [{"title": "周会", "items": []}])]
    (tmp_path / "20261105_185350_ax.jsonl").write_text(
        "".join(json.dumps({"t": t0 + t, "windows": w}) + "\n" for t, w in rows))
    m = pipeline.Meeting(tmp_path / "20261105_185350_meta.json")
    assert [(n, a) for n, a, _ in pipeline.meeting_spans(m)] == [("AI 训练师", 0), ("周会", 1400)]


def test_tiles_title_strips_compact_view(tmp_path):
    import json
    from scribe.pipeline import Meeting
    from scribe import tiles
    (tmp_path / "x_meta.json").write_text(json.dumps({"title": "Meeting compact view", "appName": "Microsoft Teams"}))
    w = {"windows": [{"title": "Meeting compact view | CCP ART Discovery Workshop | Example Corp | a@b.c"}, {"title": "全部会议"}]}
    (tmp_path / "x_ax.jsonl").write_text(json.dumps(w) + "\n")
    assert tiles.title(Meeting(tmp_path / "x_meta.json")) == "CCP ART Discovery Workshop"


def test_delete_meeting_removes_files_transcript_and_voiceprints(tmp_path, monkeypatch):
    import copy, json
    from scribe import config, store, web
    rec, out = tmp_path / "rec", tmp_path / "out"
    rec.mkdir(); out.mkdir()
    cfg = copy.deepcopy(config.DEFAULTS)
    cfg.update(recordings_dir=str(rec), output_dir=str(out))
    cfg["voice"]["dir"] = str(tmp_path / "v")
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr(web, "_live", lambda c: [])
    meta = {"appName": "Tencent Meeting", "title": "TencentMeeting",
            "startedAt": "2026-11-06T11:13:15Z", "stoppedAt": "2026-11-06T11:32:05Z"}
    seg = {**meta, "segments": [{"base": "20261106_191315", "at": 0, "files": {}}, {"base": "20261106_192000", "at": 405, "files": {}}]}
    (rec / "20261106_191315_meta.json").write_text(json.dumps(seg))
    (rec / "20261106_192000_meta.joined.json").write_text("{}")  # 拼进来的续录段
    (rec / "20261106_192000_mix.wav").write_text("x")
    att = out / "_附件" / "2026-11-06 1913"; att.mkdir(parents=True); (att / "a.png").write_text("x")
    (rec / "20261106_191315_mix.m4a").write_text("x")
    (rec / "20261106_191316_meta.json").write_text(json.dumps(meta))  # 邻居别误删
    tp = out / "t.md"; tp.write_text("x")
    (rec / "20261106_191315_meta.done").write_text(str(tp))
    store._save_vdb(cfg, {"甲": [{"id": "a1", "emb": [1.0], "src": "TencentMeeting 11-06 19:13 · 对方A", "at": ""},
                                 {"id": "b2", "emb": [1.0], "src": "别的会 11-05 10:00 · 对方A", "at": ""}]})
    web.delete_meeting("20261106_191315")
    assert sorted(p.name for p in rec.iterdir()) == ["20261106_191316_meta.json"]
    assert not tp.exists() and not att.exists()
    assert [e["src"] for e in store.voiceprints(cfg)["甲"]] == ["别的会 11-05 10:00 · 对方A"]


def _live_cfg(tmp_path):
    cfg = config.load()
    cfg["recordings_dir"] = cfg["output_dir"] = str(tmp_path)
    return cfg


def test_live_note_feeds_summary_prompt(tmp_path, monkeypatch):
    """会中速记带时间点落进 live.json，会后提炼的提示词里当骨架。"""
    import json
    from scribe import live
    monkeypatch.setattr(live, "MARKERS", tmp_path)
    base = "20261114_100000"
    (tmp_path / f"{base}_recording.marker").write_text("")
    cfg = _live_cfg(tmp_path)
    item = live.note(cfg, "预算口径要追 Mia")
    assert item["text"] == "预算口径要追 Mia" and ":" in item["at"]
    assert "预算口径要追 Mia" in live.md_path(cfg).read_text()
    (tmp_path / f"{base}_meta.json").write_text(json.dumps({"title": "活动预算 Review", "startedAt": "2026-11-14T02:00:00Z"}))
    m = pipeline.Meeting(tmp_path / f"{base}_meta.json")
    seen = {}
    monkeypatch.setattr(pipeline, "_chat", lambda c, p: (seen.update(p=p), ({}, {}))[1])
    monkeypatch.setattr(pipeline, "history", lambda c, m: [])
    pipeline.summarize(cfg, m, [{"t": 1, "who": "我", "text": "好"}])
    assert "会中速记" in seen["p"] and f"[{item['at']}] 预算口径要追 Mia" in seen["p"]
    assert not live.notes_text({})  # 没速记的老会不加这一段


def test_ask_all_picks_meetings_and_maps_refs(tmp_path, monkeypatch):
    """跨会问答：目录挑会 → 只用挑中的会答；越界编号丢掉，引用换成会议 base，问过的留历史。"""
    import json
    from scribe import live
    cfg = _live_cfg(tmp_path)
    for base, title in (("20261110_100000", "卡券对账"), ("20261112_150000", "活动预算 Review")):
        (tmp_path / f"{base}_meta.json").write_text(json.dumps({"title": title, "startedAt": f"{base[:4]}-{base[4:6]}-{base[6:8]}T02:00:00Z"}))
        (tmp_path / f"{base}_result.json").write_text(json.dumps({"summary": {"title": title, "tldr": [f"{title}结论"]}}))
    (tmp_path / "20261113_090000_meta.json").write_text(json.dumps({"title": "没处理完", "startedAt": "2026-11-13T01:00:00Z"}))
    monkeypatch.setattr(live, "_done_lines", lambda c, m: [{"t": 65, "who": "Mia", "text": f"{m.meta['title']}原话"}])
    calls = []
    def fake(c, prompt, usage, think=False):
        calls.append(prompt)
        return {"picks": [1, 9, 1]} if len(calls) == 1 else {"answer": "定了 A 方案", "refs": [{"n": 1, "ts": "01:05"}, {"n": 0}]}
    monkeypatch.setattr(live, "_flash", fake)
    r = live.ask_all(cfg, "卡券对账定了什么")
    assert "没处理完" not in calls[0] and "0. " in calls[0] and "1. " in calls[0]  # 新到旧：0=预算，1=卡券
    assert "卡券对账原话" in calls[1] and "活动预算 Review原话" not in calls[1]
    assert r["answer"] == "定了 A 方案" and r["refs"] == [{"base": "20261110_100000", "title": "卡券对账", "date": "11-10", "ts": "01:05"}]
    assert live.ask_all_history(cfg)[0]["q"] == "卡券对账定了什么"


def test_restore_from_md(tmp_path):
    """丢了录音和结果、只剩纪要的会：只补做过 AI 分析的，补出来的不能重跑（会把纪要覆盖成空的）。"""
    import json

    import pytest

    from scribe import restore
    md = tmp_path / "2026-10-29 1700 卡券双周会.md"
    md.write_text('---\ntitle: "Teams OKR"\ndate: 2026-10-29 17:00\napp: Microsoft Teams\nduration_min: 23\n'
                  'participants: ["Alice"]\ntags: ["会议逐字稿", "会议类型/进度同步"]\n---\n\n'
                  "# 卡券双周会 · 2026-10-29 17:00\n\n## 参会人（2）\n\n- Alice\n\n## 一句话结论\n\n- 11/9 切库\n\n"
                  "## 待办\n\n- [ ] 发切库通知 —— Alice [[#^t1818\\|18:29]]\n\n## 逐字稿\n\n[00:01] 我：嗯\n\n## 本场归一的词\n\n- VC\n")
    got = restore.parse(md)
    s = got["result"]["summary"]
    assert s["title"] == "卡券双周会" and s["types"] == ["进度同步"] and s["tldr"] == ["11/9 切库"]
    assert s["todos"] == [{"text": "发切库通知", "owner": "Alice [18:29]"}]
    assert "参会人" not in s["md"] and "逐字稿" not in s["md"] and "本场归一的词" in s["md"] and "[18:29]" in s["md"]
    assert got["meta"]["participants"] == ["Alice"] and got["meta"]["restored"]
    (tmp_path / "x.md").write_text('---\ndate: 2026-10-28 10:08\n---\n\n## 逐字稿\n')
    assert restore.parse(tmp_path / "x.md") is None  # 没做过 AI 分析的不补
    (tmp_path / "r_meta.json").write_text(json.dumps(got["meta"]))
    with pytest.raises(RuntimeError):
        pipeline.process({}, pipeline.Meeting(tmp_path / "r_meta.json"))


def test_local_cluster_average_linkage_keeps_people_apart():
    # 两个人各 30 句（同一人句间相似约 0.7，跨人约 0.3，带同一声道的共同音色）→ 分成两簇、不串
    from scribe import local_asr
    rng = np.random.default_rng(0)
    base = rng.normal(size=(2, 192))
    base /= np.linalg.norm(base, axis=1, keepdims=True)
    shared = rng.normal(size=192)
    shared /= np.linalg.norm(shared)
    rows = []
    for p in (0, 1):
        for _ in range(30):
            v = 0.8 * base[p] + 0.55 * shared + 0.45 * rng.normal(size=192) / np.sqrt(192)
            rows.append(v / np.linalg.norm(v))
    ids = local_asr.cluster(np.array(rows), 0.45)
    assert len(set(ids[:30])) == 1 and len(set(ids[30:])) == 1 and ids[0] != ids[30]
    assert local_asr.cluster(np.empty((0, 192))) == []


def test_mcp_search_whole_word_and_spelled_acronyms(tmp_path, monkeypatch):
    from scribe import mcp_server
    md = tmp_path / "t.md"
    md.write_text("我们申请一个 U A T 环境\nevaluate 一下\nUAT2 不算\n", encoding="utf-8")

    class M:
        base, meta, minutes, attendees = "b", {"title": "周会"}, 30, []
        start = __import__("datetime").datetime.now().astimezone()
    monkeypatch.setattr(mcp_server, "_done", lambda days: iter([(M, md)]))
    hits = mcp_server.search_meetings("UAT")
    assert len(hits) == 1 and "U A T" in hits[0]["text"].splitlines()[0]
    assert mcp_server.search_meetings("环境 申请")  # 多词都出现才算


def test_asr_skips_empty_track(tmp_path, monkeypatch):
    import wave
    from types import SimpleNamespace
    def wav(name, n):
        p = tmp_path / name
        with wave.open(str(p), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
            w.writeframes((np.random.default_rng(0).integers(-8000, 8000, n)).astype("<i2").tobytes())
        return p
    files = {"app": wav("app.wav", 16000), "mic": wav("mic.wav", 0)}
    m = SimpleNamespace(meta={"offline": False}, wav=lambda t: files.get(t), meta_path=tmp_path / "meta.json")
    sent = []
    monkeypatch.setattr(pipeline, "transcribe_file", lambda cfg, w, tmp, vocab: sent.append(w.name) or [])
    monkeypatch.setattr(pipeline, "hotwords_vocab", lambda cfg: None)
    pipeline.asr({}, m)
    assert sent == ["app.wav"]


def test_compact_keeps_empty_track_and_compresses_rest(tmp_path):
    import json
    import wave
    from types import SimpleNamespace
    for name, n in (("a_app.wav", 32000), ("a_mic.wav", 0)):
        with wave.open(str(tmp_path / name), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
            w.writeframes((np.random.default_rng(0).integers(-8000, 8000, n)).astype("<i2").tobytes())
    m = SimpleNamespace(dir=tmp_path, meta={"files": {"app": "a_app.wav", "mic": "a_mic.wav"}}, meta_path=tmp_path / "m.json")
    pipeline.compact(m)
    assert m.meta["files"] == {"app": "a_app.m4a", "mic": "a_mic.wav"}
    assert json.loads(m.meta_path.read_text())["files"]["app"] == "a_app.m4a"


def test_retry_network_failure_once(tmp_path):
    from types import SimpleNamespace
    files = {}
    m = SimpleNamespace(f=lambda suf: files.setdefault(suf, tmp_path / suf))
    retryable = lambda: pipeline.Meeting.retryable(m)  # noqa: E731
    m.f("error.txt").write_text("('Connection aborted.', BrokenPipeError(32, 'Broken pipe'))")
    assert retryable()
    m.f("retried").write_text("x")
    assert not retryable()  # 只试一次
    m.f("retried").unlink()
    m.f("error.txt").write_text('转写失败: {"code": "DECODE_ERROR"}')
    assert not retryable()  # 不是网络问题，重跑也一样

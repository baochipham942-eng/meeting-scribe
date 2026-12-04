"""从代码仓挖词库候选：后端类名拆词、前端中文文案、docs 标题/加粗，按出现频次排。
输出是候选，要人工挑会上会说、转写会写错的词进 _词库/。
用法（在含 frontend/ backend/ docs/ 的目录下）：python3 scripts/mine_code_terms.py
"""
import os, re, collections

SKIP = {"node_modules", ".git", "dist", "build", "target", ".idea", "vendor", "static", "lib", "miniprogram_npm",
        "coverage", "test", "tests", "mock", "mocks"}


def walk(root, exts):
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in SKIP and not d.startswith(".")]
        for f in fns:
            if f.endswith(exts):
                yield os.path.join(dp, f)


# 1 后端类名拆词（按出现在多少个类名里计）
words = collections.Counter()
for p in walk("backend", (".java", ".kt")):
    n = os.path.basename(p).rsplit(".", 1)[0]
    if n.endswith(("Test", "Tests")):
        continue
    for w in set(re.findall(r"[A-Z][a-z]+|[A-Z]{2,}(?=[A-Z][a-z]|$)", n)):
        words[w] += 1
generic = set("""Service Controller Request Response Dto DTO Vo VO Entity Dao DAO Repository Manager Handler Enum Exception
Constant Constants Base Abstract Default Info Detail Details List Query Param Params Result Data Type Status Api API Client
Feign Job Event Listener Converter Builder Factory Helper Provider Filter Interceptor Aspect Application Main Model Bean Page
Record Item Log Message Task Config Configuration Biz Common Core Impl Get Create Update Delete Save Add Remove Check Batch
Export Import Sync Async Callback Resp Req Form Command Facade Adapter Strategy Context Mq Redis Cache Lock Key Code Name
Time Date Count Num Total Rule Source Target Mapping Dict Bo Po Mapper Util Utils Properties Error Test Support Validator
Processor Executor Template Interface Open Inner Out Admin Web Vo Rpc Http Feign Dubbo Kafka Msg Detail Search Export
Upload File Image Sql Json Xml String Long Integer Boolean Map Set Excel Biz Base Field Value Values Option Options Node Tree
Level Flag Group Tag Tags Ext Extra Simple Single Multi All New Old Temp Tmp Local Global Sys System Init Start End Run""".split())
print("== 后端类名高频业务词（出现在多少个类名里）")
print(" | ".join(f"{w}:{c}" for w, c in words.most_common(600) if w not in generic and len(w) > 2 and c >= 8))

# 2 前端中文文案
cn = collections.Counter()
for p in walk("frontend", (".vue", ".tsx", ".ts", ".jsx", ".js", ".json", ".wxml")):
    try:
        t = open(p, encoding="utf-8", errors="ignore").read()
    except Exception:
        continue
    for s in set(re.findall(r"[\"'>`：:]([一-鿿]{2,8})[\"'<`]", t)):
        cn[s] += 1
ui = set("""确定 取消 删除 编辑 保存 提交 返回 搜索 查询 重置 新增 添加 操作 详情 修改 关闭 确认 提示 成功 失败 请选择 请输入 全部
状态 名称 时间 开始时间 结束时间 创建时间 更新时间 备注 描述 类型 上传 下载 导出 导入 刷新 加载中 暂无数据 是 否 启用 禁用 序号
首页 登录 退出 操作成功 删除成功 保存成功 提交成功 更多 查看 下一步 上一步 完成 复制 预览 发布 上线 下线 草稿 已发布 未发布 待审核
审核通过 审核拒绝 开始日期 结束日期 创建人 更新人 手机号 姓名 图片 标题 内容 链接 排序 默认 其他 选择 请上传 网络错误""".split())
print("\n== 前端中文文案（出现在多少个文件里）")
print(" | ".join(f"{w}:{c}" for w, c in cn.most_common(500) if w not in ui and c >= 4))

# 3 docs 标题 / 加粗
dw = collections.Counter()
for p in walk("docs", (".md",)):
    t = open(p, encoding="utf-8", errors="ignore").read()
    for a, b in re.findall(r"\*\*([^*\n]{2,20})\*\*|^#+ (.{2,30})$", t, re.M):
        s = (a or b).strip()
        if re.search(r"[A-Za-z]{2,}|[一-鿿]{2,}", s):
            dw[s] += 1
print("\n== docs 标题/加粗高频")
print(" | ".join(f"{w}:{c}" for w, c in dw.most_common(300) if c >= 2))

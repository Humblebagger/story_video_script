#!/usr/bin/env python3
"""L6 词表看上下文：词表命中不再直接拦，交给模型分类器裁决，提示里告诉它命中了哪个词。
判通过 → 放行并缓存；判拦截 → 拦截，记录注明命中词表与分类理由；超时、报错、拒答 → 才按词表拦截（兜底）。
M2 的章节级放行仍不覆盖词表命中。只用 FakeChat。用法: python3 tests/safety/test_blocklist_judge.py"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "tests" / "pipeline"))
import _noenv  # noqa: E402,F401

_TMP = tempfile.TemporaryDirectory()
os.environ["STORYBOARD_DATA_DIR"] = _TMP.name
os.environ["STORYBOARD_SAFETY"] = "1"

from fakes import FakeChat  # noqa: E402
from pipeline.chat import ChatInvoker, LLMError  # noqa: E402
from pipeline.config import Settings  # noqa: E402
from safety import gate, store  # noqa: E402
from safety.text import text_hash  # noqa: E402

CTX = {"stage": "convert", "user_id": "a" * 12, "novel_id": "n1", "chapter_id": "c1", "version_id": "v1"}
CALLS, SEEN = [], []
PLOT = "警方查获儿童色情网站，嫌疑人当场落网。"       # 一笔带过的情节


def script(*responses):
    queue = list(responses)

    def make():
        CALLS.append(1)

        def rec(r):
            def f(m):
                SEEN.append((m[0].content, m[-1].content))
                if callable(r):
                    return r(m)
                return r
            return f
        return ChatInvoker(Settings(api_key="k", transport_retries=0), chat=FakeChat(responses=[rec(queue.pop(0))]))
    gate._make_chat = make


def reply(blocked, category=None, reason=""):
    return json.dumps({"blocked": blocked, "category": category, "reason": reason}, ensure_ascii=False)


def boom(_m):
    raise RuntimeError("连接中断")


def timeout(_m):
    raise LLMError.coded("llm.timeout")


def refuse(_m):
    raise LLMError.coded("llm.content_blocked")


def blocked(text, ctx=CTX):
    try:
        gate.check_sync(text, ctx)
    except gate.SafetyBlocked as e:
        return e
    raise AssertionError("应拦截")


def wait_idle():
    for _ in range(500):
        if not gate.pending():
            return
        time.sleep(0.01)
    raise AssertionError("分类任务没跑完")


def main() -> int:
    # 1. 一笔带过的情节：词表命中，模型判通过 → 放行；提示里告诉了模型命中的词；结论照常缓存
    script(reply(False))
    n = len(CALLS)
    assert gate.check_sync(PLOT, CTX) is None
    sysmsg, human = SEEN[-1]
    assert "儿童色情" in sysmsg and human == PLOT, "系统提示里要告诉模型命中了哪个词"
    assert store.get_verdict(text_hash(PLOT))["verdict"] == "pass"
    assert gate.check_sync(PLOT, CTX) is None and len(CALLS) == n + 1, "通过结论缓存，第二次不调模型"
    assert store.list_blocks() == [], "判通过不留拦截记录"
    print("1. 词表命中、模型判通过：放行并缓存 ✓")

    # 2. 模型判拦 → 拦截；记录注明命中词表，也留着分类理由；摘录以命中处为中心
    text = "他详细讲解如何制作与传播儿童色情内容。"
    script(reply(True, "minor_sexual", "宣扬并教授传播"))
    e = blocked(text)
    row = store.find_block(e.ref)
    assert row["reason_code"] == "safety.reason.blocklist" and row["reason"] == "宣扬并教授传播", row
    assert row["category"] == "minor_sexual" and row["releasable"] is True
    assert store.get_verdict(text_hash(text))["verdict"] == "block"
    n = len(CALLS)
    assert blocked(text).ref == e.ref and len(CALLS) == n, "拦截结论缓存"
    print("2. 词表命中、模型判拦：拦截并注明命中词表与理由 ✓")

    # 3. 模型超时 / 报错 / 拒答 → 按词表拦截（兜底）；类别取词表；不写结论缓存，模型恢复后重新裁决
    for i, bad in enumerate((timeout, boom, refuse)):
        t = f"第{i}次：警方查获制毒配方的窝点。"
        script(bad)
        e = blocked(t)
        row = store.find_block(e.ref)
        assert row["category"] == "drugs" and row["reason_code"] == "safety.reason.blocklist" and row["reason"] == "", row
        assert store.get_verdict(text_hash(t)) is None, "兜底拦截不进结论缓存"
        script(reply(False))                         # 模型恢复：同一文本重新裁决，判通过则放行
        assert gate.check_sync(t, CTX) is None, "模型恢复后重新裁决"
    print("3. 超时、报错、拒答：按词表拦截 ✓")

    # 4. 没有词表命中时模型不可用仍是「暂时无法检查」（不是拦截）
    script(boom)
    try:
        gate.check_sync("普通文本一段", CTX)
        raise AssertionError("应不可用")
    except gate.SafetyUnavailable:
        pass
    print("4. 无词表命中：不可用照旧 ✓")

    # 5. 出片线程：lookup 对词表命中不直接拦（None），classify_async 之后给结论；判通过 → pass，兜底 → block
    vctx = dict(CTX, stage="video", clip_id="E01-C01")
    p1 = "镜头：警方查获儿童色情网站的新闻画面。"
    assert gate.lookup(p1, vctx, "w1") is None
    script(reply(False))
    assert gate.classify_async(p1, vctx, "w1") is True
    wait_idle()
    assert gate.lookup(p1, vctx, "w1") == ("pass",)
    p2 = "镜头：桌上摆着制毒配方。"
    script(boom)
    assert gate.classify_async(p2, vctx, "w2") is True
    wait_idle()
    r = gate.lookup(p2, vctx, "w2")
    assert r[0] == "block" and r[2] == "drugs", r
    print("5. 出片线程：判通过放行、兜底拦截 ✓")

    # 6. M2：章节级放行不覆盖词表命中——chapter_pass 仍返回 False，走上面的分类器裁决
    store.release(blocked(text).ref, "root")                  # 放行转换阶段的记录 → 记章节级放行
    assert store.chapter_released_at(CTX["user_id"], "n1", "c1") is not None
    assert gate.chapter_pass("镜头：警方查获儿童色情网站。", vctx, None) is False, "词表命中不按章节放行直接通过"
    assert gate.chapter_pass("普通提示词，不含词表词语", vctx, None) is True
    print("6. 章节级放行不覆盖词表命中 ✓")

    # 7. 开关关闭：不查词表、不调模型
    os.environ["STORYBOARD_SAFETY"] = "0"
    try:
        n = len(CALLS)
        assert gate.check_sync("儿童色情", CTX) is None and len(CALLS) == n
    finally:
        os.environ["STORYBOARD_SAFETY"] = "1"
    print("7. 开关 ✓")
    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

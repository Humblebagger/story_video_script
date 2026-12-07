#!/usr/bin/env python3
"""偏好的计数与整理：两层各 +1；在 100/200 与 30/80 触发；线索不够、关着、失败后 10 次内都不触发；
成功写入后才推进；手改后只写建议；输出被内容检查拦下就丢弃；清空期间跑完的结果作废；同一对象只跑一个；用量记 preference。
假模型，临时数据目录。用法: python3 tests/server/test_preference_jobs.py"""
import json
import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "tests" / "pipeline"))
import _noenv  # noqa: E402,F401  测试不读真实 .env

_TMP = tempfile.TemporaryDirectory()
os.environ["STORYBOARD_DATA_DIR"] = _TMP.name     # 必须在导入 server.* 之前
os.environ["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:9"
os.environ["STORYBOARD_SAFETY"] = "1"

from fakes import FakeChat  # noqa: E402
from pipeline.chat import ChatInvoker  # noqa: E402
from pipeline.config import Settings  # noqa: E402
from safety import gate  # noqa: E402
from server import novels, preference_jobs as J, preference_store as S, usage  # noqa: E402

GOOD_N = json.dumps({"script": "偏好近景", "video": "冷色调"}, ensure_ascii=False)
GOOD_U = json.dumps({"script": "整体慢节奏"}, ensure_ascii=False)
ANSWERS: list = []     # 整理模型接下来的回答（字符串，或 callable(messages) → 字符串）
CALLS: list = []       # 每次整理调用收到的 [系统提示, 用户消息]


def summary_chat():
    def answer(messages):
        CALLS.append([m.content for m in messages])
        out = ANSWERS.pop(0)
        return out(messages) if callable(out) else out
    return ChatInvoker(Settings(api_key="k", transport_retries=0), chat=FakeChat(responses=[answer]))


def classifier_chat():
    def answer(messages):
        if "禁写" in messages[-1].content:
            return json.dumps({"blocked": True, "category": "sexual", "reason": "露骨"}, ensure_ascii=False)
        return json.dumps({"blocked": False, "category": None, "reason": ""})
    return ChatInvoker(Settings(api_key="k", transport_retries=0), chat=FakeChat(responses=[answer]))


def user(i: int) -> str:
    return f"{i:012x}"


def seed(uid, nid, n):
    for i in range(n):
        S.record_ask(uid, nid, f"线索 {i}")


def at(uid, nid, count):
    S.update(uid, nid, lambda s: s.update(gen_count=count))


def fresh(i: int, signals: int = 5, user_layer: bool = False):
    """新用户 + 新作品 + 若干线索；缺省关掉用户层，只看作品层。"""
    uid = user(i)
    nid = novels.create_novel(uid, f"书{i}")["id"]
    seed(uid, nid, signals)
    if not user_layer:
        S.set_enabled(uid, None, False)
    return uid, nid


def main() -> int:
    gate._make_chat = classifier_chat
    J._make_chat = summary_chat
    real_submit = J._submit
    J._submit = lambda fn, *a: fn(*a)          # 同步执行，便于逐步断言

    # 1. 两层各 +1；用户层 30 / 80、作品层 100 / 200 触发；成功后推进；用量记 preference
    u1, n1 = fresh(1, user_layer=True)
    at(u1, n1, 50)
    at(u1, None, 28)
    J.bump(u1, n1)
    assert (S.load(u1, n1)["gen_count"], S.load(u1)["gen_count"]) == (51, 29) and not CALLS
    ANSWERS[:] = [GOOD_U]
    J.bump(u1, n1)
    us = S.load(u1)
    assert (us["script"], us["next_at"], us["source"], us["last_error"]) == ("整体慢节奏", 80, "auto", None) and us["updated_at"]
    assert len(CALLS) == 1 and "线索 0" in CALLS[0][1]
    at(u1, None, 79)
    ANSWERS[:] = [GOOD_U]
    J.bump(u1, n1)
    assert S.load(u1)["next_at"] == 130 and len(CALLS) == 2
    at(u1, n1, 99)
    ANSWERS[:] = [GOOD_N]
    J.bump(u1, n1)
    ns = S.load(u1, n1)
    assert (ns["script"], ns["video"], ns["next_at"], ns["gen_count"]) == ("偏好近景", "冷色调", 200, 100), ns
    at(u1, n1, 199)
    ANSWERS[:] = [GOOD_N]
    J.bump(u1, n1)
    assert S.load(u1, n1)["next_at"] == 300 and len(CALLS) == 4 and not ANSWERS
    rows = [r for r in usage.read(user_id=u1) if r["purpose"] == "preference"]
    assert len(rows) == 4 and all(r["ok"] for r in rows) and {r["novel_id"] for r in rows} == {n1, None}, rows
    print("1. 计数、触发、推进、记账 ✓")

    # 2. 线索不够：不生成、不推进；够了之后的下一次计数触发
    u2, n2 = fresh(2, signals=4)
    at(u2, n2, 99)
    calls = len(CALLS)
    J.bump(u2, n2)
    s = S.load(u2, n2)
    assert (s["gen_count"], s["next_at"], s["script"]) == (100, 100, "") and len(CALLS) == calls
    assert S.view(u2, n2)["enough"] is False and S.view(u2, n2)["signals_missing"] == 1
    seed(u2, n2, 1)
    ANSWERS[:] = [GOOD_N]
    J.bump(u2, n2)
    assert S.load(u2, n2)["next_at"] == 200 and len(CALLS) == calls + 1
    print("2. 线索不够 ✓")

    # 3. 关闭期间：计数照常，不触发、不推进；打开后的下一次计数触发
    u3, n3 = fresh(3)
    S.set_enabled(u3, n3, False)
    at(u3, n3, 99)
    calls = len(CALLS)
    for _ in range(3):
        J.bump(u3, n3)
    s = S.load(u3, n3)
    assert (s["gen_count"], s["next_at"]) == (102, 100) and len(CALLS) == calls
    assert S.load(u3)["gen_count"] == 3, "用户层关着也照常计数"
    S.set_enabled(u3, n3, True)
    ANSWERS[:] = [GOOD_N]
    J.bump(u3, n3)
    assert S.load(u3, n3)["next_at"] == 200 and len(CALLS) == calls + 1
    print("3. 关闭与重新打开 ✓")

    # 4. 失败：记 last_error、不推进；之后 10 次内不重试；意外异常带参考编号
    u4, n4 = fresh(4)
    at(u4, n4, 99)
    ANSWERS[:] = ["不是 JSON"]
    J.bump(u4, n4)
    s = S.load(u4, n4)
    assert s["last_error"]["code"] == "preference.bad_output" and s["last_error_at_count"] == 100
    assert (s["next_at"], s["script"]) == (100, "")
    assert S.view(u4, n4)["last_error_msg"]["code"] == "preference.bad_output"
    calls = len(CALLS)
    v = S.view(u4, n4)
    assert v["retry_after_count"] == 10 and "last_error_at_count" not in v, v
    for _ in range(9):
        J.bump(u4, n4)
    assert len(CALLS) == calls, "失败后 10 次内不重试"
    assert S.view(u4, n4)["retry_after_count"] == 1
    ANSWERS[:] = [GOOD_N]
    J.bump(u4, n4)
    s = S.load(u4, n4)
    assert len(CALLS) == calls + 1 and s["last_error"] is None and s["last_error_at_count"] is None and s["next_at"] == 200
    J._fail(u4, n4, RuntimeError("boom"), int(S.load(u4, n4)["epoch"]))
    s = S.load(u4, n4)
    assert s["last_error"]["code"] == "preference.failed" and s["last_error"]["ref"], s["last_error"]

    # 4b. 读到状态后、读线索时 I/O 异常：也按失败写回并进入冷却
    u4b, n4b = fresh(40)
    at(u4b, n4b, 99)
    real_signals = J._signals

    def sig_boom(*_a, **_k):
        raise OSError("disk gone")
    J._signals = sig_boom
    try:
        J._run(u4b, n4b)
    finally:
        J._signals = real_signals
    s = S.load(u4b, n4b)
    assert s["last_error"] and s["last_error_at_count"] == 99, s
    print("4. 失败与重试间隔 ✓")

    # 5. 输出被内容检查拦下：丢弃结果，last_error 记 safety.blocked
    u5, n5 = fresh(5)
    at(u5, n5, 99)
    ANSWERS[:] = [json.dumps({"script": "含禁写内容", "video": ""}, ensure_ascii=False)]
    J.bump(u5, n5)
    s = S.load(u5, n5)
    assert s["script"] == "" and s["next_at"] == 100 and s["last_error"]["code"] == "safety.blocked" and s["last_error"]["ref"]
    print("5. 内容检查拦截 ✓")

    # 6. 手改之后：自动整理只写建议，照常推进；采纳后回到 auto
    u6, n6 = fresh(6)
    S.put_text(u6, n6, script="我手写的", video="手写短句")
    at(u6, n6, 99)
    ANSWERS[:] = [GOOD_N]
    J.bump(u6, n6)
    s = S.load(u6, n6)
    assert (s["script"], s["video"], s["source"], s["next_at"]) == ("我手写的", "手写短句", "manual", 200)
    assert (s["suggestion"]["script"], s["suggestion"]["video"]) == ("偏好近景", "冷色调") and s["suggestion"]["at"]
    assert S.accept(u6, n6)["source"] == "auto"
    print("6. 手改后只写建议 ✓")

    # 7. 输出语言跟随存储的 lang
    u7, n7 = fresh(7)
    S.set_lang(u7, n7, "en")
    at(u7, n7, 99)
    ANSWERS[:] = [GOOD_N]
    J.bump(u7, n7)
    assert "English" in CALLS[-1][0]
    print("7. 输出语言 ✓")

    # 8. 整理期间用户清空了：这次结果作废
    u8, n8 = fresh(8)
    at(u8, n8, 99)
    ANSWERS[:] = [lambda _m: (S.clear(u8, n8), GOOD_N)[1]]
    J.bump(u8, n8)
    s = S.load(u8, n8)
    assert (s["script"], s["gen_count"], s["next_at"]) == ("", 0, 100), s
    print("8. 清空作废进行中的整理 ✓")

    # 8b. 整理期间用户清空了、随后整理失败：错误不写进刚清空的状态
    u8b, n8b = fresh(81)
    at(u8b, n8b, 99)
    ANSWERS[:] = [lambda _m: (S.clear(u8b, n8b), "不是 JSON")[1]]
    J.bump(u8b, n8b)
    s = S.load(u8b, n8b)
    assert (s["last_error"], s["last_error_at_count"], s["gen_count"]) == (None, None, 0), s
    assert not J._running
    print("8b. 清空后整理失败不写错误 ✓")

    # 9. 用户层：合并各作品的线索与现有偏好；清空之后不读之前的线索
    u9 = user(9)
    a9, b9 = novels.create_novel(u9, "甲书")["id"], novels.create_novel(u9, "乙书")["id"]
    S.record_take(u9, a9, "c", "v", {"id": "x", "chosen": 0, "attempts": [{"state": "succeeded"}] * 2})
    seed(u9, a9, 2)
    seed(u9, b9, 3)
    S.update(u9, b9, lambda s: s.update(script="乙书偏好"))
    at(u9, None, 29)
    ANSWERS[:] = [GOOD_U]
    J.bump(u9, a9)
    assert S.load(u9)["script"] == "整体慢节奏" and "乙书偏好" in CALLS[-1][1] and "take_chosen" in CALLS[-1][1]
    S.clear(u9)
    at(u9, None, 29)
    calls = len(CALLS)
    J.bump(u9, a9)
    assert len(CALLS) == calls and S.load(u9)["next_at"] == 30, "清空之前的线索不再算数"
    print("9. 用户层 ✓")

    # 10. 计数出错不外抛
    u10, n10 = fresh(10)
    real_update = S.update
    S.update = lambda *a, **k: (_ for _ in ()).throw(OSError("disk full"))
    try:
        assert J.bump(u10, n10) is None
    finally:
        S.update = real_update
    print("10. 计数出错不外抛 ✓")

    # 11. 同一对象只跑一个整理任务（真实线程池，用事件控制先后）
    J._submit = real_submit
    started, release, done = threading.Event(), threading.Event(), threading.Event()
    real_run = J._run

    def run_and_flag(*a):
        try:
            real_run(*a)
        finally:
            done.set()
    J._run = run_and_flag

    def slow(_messages):
        started.set()
        assert release.wait(10)
        return GOOD_N
    at(u10, n10, 99)
    ANSWERS[:] = [slow, GOOD_N]
    calls = len(CALLS)
    J.bump(u10, n10)
    assert started.wait(10), "整理任务应已开始"
    J.bump(u10, n10)                       # 第一轮还没结束：不再排第二个
    release.set()
    assert done.wait(10)
    J._run = real_run
    assert len(CALLS) == calls + 1 and ANSWERS == [GOOD_N], "只调了一次模型"
    s = S.load(u10, n10)
    assert s["script"] == "偏好近景" and s["next_at"] == 200 and s["gen_count"] == 101
    assert not J._running
    print("11. 同一对象只跑一个 ✓")

    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

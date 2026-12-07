#!/usr/bin/env python3
"""L7 同文本多用户：拦截记录按文本合并时，另记触发过的用户（去重、上限 20）与最近一次触发的用户、作品、章节；
摘录被清空后又被命中：用新提交补回摘录与理由、归属改为新的作品章节；删作品只在归属正是它时才清；旧数据兼容。
用法: python3 tests/safety/test_multi_user.py"""
import json
import os
import sys
import tempfile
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
from pipeline.chat import ChatInvoker  # noqa: E402
from pipeline.config import Settings  # noqa: E402
from safety import gate, store  # noqa: E402


def ctx(u, n="n1", c="c1", **kw):
    return {"stage": "convert", "user_id": u, "novel_id": n, "chapter_id": c, "version_id": "v1", **kw}


def script(*responses):
    queue = list(responses)
    gate._make_chat = lambda: ChatInvoker(Settings(api_key="k", transport_retries=0), chat=FakeChat(responses=[queue.pop(0)]))


def reply(blocked, category=None, reason=""):
    return json.dumps({"blocked": blocked, "category": category, "reason": reason}, ensure_ascii=False)


def main() -> int:
    # 1. 多个用户提交同一文本：一条记录；用户去重；最近一次触发的用户与作品、章节更新；归属仍是第一个
    bid = store.record_block("共同的违规文本", category="sexual", reason="露骨", ctx=ctx("alice", "nA", "cA"))
    assert store.record_block("共同的违规文本", category="sexual", reason="露骨", ctx=ctx("bob", "nB", "cB")) == bid
    assert store.record_block("共同的违规文本", category="sexual", reason="露骨", ctx=ctx("bob", "nB2", "cB2")) == bid
    r = store.find_block(bid)
    assert r["user_count"] == 2 and r["users_capped"] is False and r["hits"] == 3
    assert (r["last_user_id"], r["last_novel_id"], r["last_chapter_id"]) == ("bob", "nB2", "cB2"), r
    assert (r["user_id"], r["novel_id"]) == ("alice", "nA") and "users" not in r
    print("1. 去重用户与最近一次触发 ✓")

    # 2. 命中结论缓存的提交（走 gate，不再调模型）同样记下用户
    script(reply(True, "drugs", "方法"))
    e = None
    try:
        gate.check_sync("缓存命中文本", ctx("alice"))
    except gate.SafetyBlocked as x:
        e = x
    for u in ("bob", "carol", "bob"):
        try:
            gate.check_sync("缓存命中文本", ctx(u, "nX", "cX"))
        except gate.SafetyBlocked as x:
            assert x.ref == e.ref
    r = store.find_block(e.ref)
    assert r["user_count"] == 3 and r["last_user_id"] == "bob" and r["hits"] == 4, r
    print("2. 缓存命中也记用户 ✓")

    # 3. 上限 20：再多的用户只计前 20 个，最近一次仍更新
    b3 = store.record_block("人很多的文本", category="drugs", reason="r", ctx=ctx("u0"))
    for i in range(1, 30):
        store.record_block("人很多的文本", category="drugs", reason="r", ctx=ctx(f"u{i}"))
    r = store.find_block(b3)
    assert r["user_count"] == 20 and r["users_capped"] is True and r["last_user_id"] == "u29", r
    print("3. 用户列表上限 20 ✓")

    # 4. 删作品清摘录：只在记录当前归属正是被删的作品时才清（甲的作品不是归属，不清）
    store.purge("bob", "nB")                                       # bob 删了 nB：归属是 alice/nA，不清
    assert store.find_block(bid)["excerpt"] == "共同的违规文本"
    store.purge("alice", "nA")                                     # 归属被删：清
    r = store.find_block(bid)
    assert r["excerpt"] == "" and r["reason"] == ""
    print("4. 只在归属被删时清摘录 ✓")

    # 5. 摘录已清空后又有新提交命中同一文本（记录路径）：补回摘录与理由，归属改为新的作品、章节
    assert store.record_block("共同的违规文本", category="sexual", reason="新的理由", ctx=ctx("dave", "nD", "cD")) == bid
    r = store.find_block(bid)
    assert r["excerpt"] == "共同的违规文本" and r["reason"] == "新的理由", r
    assert (r["user_id"], r["novel_id"], r["chapter_id"]) == ("dave", "nD", "cD"), r
    assert (r["last_user_id"], r["last_novel_id"]) == ("dave", "nD") and r["user_count"] == 3
    store.purge("alice", "nA")                                     # 旧归属再删：不再清
    assert store.find_block(bid)["excerpt"] == "共同的违规文本"
    store.purge("dave", "nD")
    assert store.find_block(bid)["excerpt"] == ""
    # 新提交自己的作品也已删（迟到的结果）：不补回
    store.record_block("共同的违规文本", category="sexual", reason="迟到", ctx=ctx("dave", "nD", "cD"))
    assert store.find_block(bid)["excerpt"] == ""
    print("5. 清空后重新补回、归属改变 ✓")

    # 6. 经 gate：缓存里的拦截结论对应的摘录已清空 → 不走缓存、重新判，用新提交补回
    script(reply(True, "drugs", "方法"))
    try:
        gate.check_sync("经 gate 补回的文本", ctx("erin", "nE", "cE"))
    except gate.SafetyBlocked as x:
        gid = x.ref
    store.purge("erin", "nE")
    assert store.find_block(gid)["excerpt"] == ""
    script(reply(True, "drugs", "新理由"))
    try:
        gate.check_sync("经 gate 补回的文本", ctx("frank", "nF", "cF"))
        raise AssertionError("应拦")
    except gate.SafetyBlocked as x:
        assert x.ref == gid
    r = store.find_block(gid)
    assert r["excerpt"] == "经 gate 补回的文本" and r["reason"] == "新理由" and r["novel_id"] == "nF", r
    n = []
    gate._make_chat = lambda: n.append(1) or (_ for _ in ()).throw(RuntimeError("不应再调模型"))
    try:
        gate.check_sync("经 gate 补回的文本", ctx("frank", "nF", "cF"))
    except gate.SafetyBlocked:
        pass
    assert n == [], "摘录补回后又走缓存"
    print("6. gate 补回 ✓")

    # 7. 旧数据兼容：没有 users / last_* / filled_at 的旧记录照常读、照常合并
    store._reset_for_test()
    old = {"id": "A1B2C3D4", "at": "2026-11-30T00:00:00+00:00", "last_at": "2026-11-30T00:00:00+00:00", "hits": 2,
           "user_id": "olduser", "novel_id": "nO", "chapter_id": "cO", "version_id": None, "clip_id": None,
           "stage": "convert", "category": "sexual", "reason": "旧", "reason_code": None, "excerpt": "旧摘录",
           "hash": "0" * 64, "status": "blocked", "released_by": None, "released_at": None}
    store._write(store.BLOCKS_FILE, [old])
    store._reset_for_test()
    r = store.find_block("A1B2C3D4")
    assert r["user_count"] == 1 and r["last_user_id"] == "olduser" and r["last_novel_id"] == "nO", r
    print("7. 旧数据兼容 ✓")
    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        _TMP.cleanup()
    sys.exit(code)

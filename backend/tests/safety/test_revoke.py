#!/usr/bin/env python3
"""L3 放行可撤回：撤回后结论缓存里的放行通过结论删掉、转换阶段连带撤销章节级放行、记录回到未放行、写审计（与放行同格式）；
同一文本再提交时重新检查；404 / 409 / 403 / 审计写失败 / 存储写失败。用法: python3 tests/safety/test_revoke.py"""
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
import pipeline.config as _pipeline_config  # noqa: E402
_pipeline_config._load_dotenv = lambda *_a, **_k: None
os.environ["STORYBOARD_RENDER_RUNNER"] = "0"
os.environ["STORYBOARD_SAFETY"] = "1"

from fakes import FakeChat  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from pipeline.chat import ChatInvoker  # noqa: E402
from pipeline.config import Settings  # noqa: E402
from safety import gate, store  # noqa: E402
from safety.text import text_hash  # noqa: E402
from server import app as app_mod  # noqa: E402
from server import audit, auth  # noqa: E402

CALLS = []


def script(*responses):
    queue = list(responses)

    def make():
        CALLS.append(1)
        return ChatInvoker(Settings(api_key="k", transport_retries=0), chat=FakeChat(responses=[queue.pop(0)]))
    gate._make_chat = make


def reply(blocked, category=None, reason=""):
    return json.dumps({"blocked": blocked, "category": category, "reason": reason}, ensure_ascii=False)


def main() -> int:
    with TestClient(app_mod.app) as c:
        root = auth.register("root", "secret1")
        auth.update_user(root["id"], role="admin")
        bob = auth.register("bob", "secret1")
        H = {"Authorization": f"Bearer {auth.issue_token(root['id'])}"}
        B = {"Authorization": f"Bearer {auth.issue_token(bob['id'])}"}
        ctx = {"stage": "convert", "user_id": bob["id"], "novel_id": "n1", "chapter_id": "c1", "version_id": "v1"}
        url = lambda b, act: f"/admin/safety/blocks/{b}/{act}"

        # 1. 权限
        b0 = store.record_block("权限用", category="sexual", reason="r", ctx=ctx)
        assert c.post(url(b0, "revoke"), headers=B).status_code == 403 and c.post(url(b0, "revoke")).status_code == 401
        print("1. 权限 ✓")

        # 2. 没放行过 409；不存在 404（大小写、O/0 同放行）
        r = c.post(url(b0, "revoke"), headers=H)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "admin.safety.not_released", r.text
        r = c.post(url("ZZZZZZZZ", "revoke"), headers=H)
        assert r.status_code == 404 and r.json()["detail"]["code"] == "admin.safety.not_found", r.text
        print("2. 409 / 404 ✓")

        # 3. 放行转换阶段的记录 → 撤回：缓存里的通过删掉、章节放行撤销、记录回到未放行、写审计
        script(reply(True, "sexual", "露骨"))
        try:
            gate.check_sync("要被放行又撤回的文本", ctx)
        except gate.SafetyBlocked as e:
            bid = e.ref
        assert c.post(url(bid, "release"), headers=H).status_code == 200
        assert gate.check_sync("要被放行又撤回的文本", ctx) is None
        assert store.chapter_released_at(bob["id"], "n1", "c1") is not None
        n_calls, n_audit = len(CALLS), len(audit.read(1000))
        r = c.post(url(bid, "revoke"), headers=H)
        assert r.status_code == 200 and r.json()["status"] == "blocked" and r.json()["released_by"] is None, r.text
        assert r.json()["username"] == "bob"
        assert store.get_verdict(text_hash("要被放行又撤回的文本")) is None, "放行写进缓存的通过结论删掉"
        assert store.chapter_released_at(bob["id"], "n1", "c1") is None, "章节级放行撤销"
        assert gate.chapter_pass("别的提示词", dict(ctx, stage="video"), None) is False
        rows = audit.read(2)
        assert [x["action"] for x in rows] == ["revoke_safety_release", "revoke_safety_release"] and len(audit.read(1000)) == n_audit + 2
        assert [x["after"]["status"] for x in rows] == ["blocked", "requested"] and rows[0]["after"]["id"] == bid
        assert rows[1]["target"] == "bob" and rows[1]["before"] == {"status": "released"}, rows[1]
        assert c.get("/admin/safety/count", headers=H).json()["blocked"] >= 2
        print("3. 撤回、审计 ✓")

        # 4. 撤回后同一文本再次提交时重新检查（调模型）；再拦则合并回同一条记录
        script(reply(True, "sexual", "露骨"))
        try:
            gate.check_sync("要被放行又撤回的文本", ctx)
            raise AssertionError("撤回后应重新检查并拦截")
        except gate.SafetyBlocked as e:
            assert e.ref == bid and len(CALLS) == n_calls + 1
        assert c.post(url(bid, "revoke"), headers=H).status_code == 409, "已撤回的不能再撤回"
        print("4. 撤回后重新检查 ✓")

        # 5. 同一章有两条已放行的转换记录：撤回其中一条，章节放行时间退到另一条的放行时间；全撤回后才没有
        ids = []
        for t in ("同章文本甲", "同章文本乙"):
            ids.append(store.record_block(t, category="drugs", reason="r", ctx=dict(ctx, chapter_id="c9")))
        a = store.release(ids[0], "root")
        b = store.release(ids[1], "root")
        assert store.chapter_released_at(bob["id"], "n1", "c9") == max(a["released_at"], b["released_at"])
        store.unrelease(ids[1])
        assert store.chapter_released_at(bob["id"], "n1", "c9") == a["released_at"]
        store.unrelease(ids[0])
        assert store.chapter_released_at(bob["id"], "n1", "c9") is None
        # 非转换阶段的放行不动章节放行
        vid_row = store.record_block("出片文本", category="drugs", reason="r", ctx=dict(ctx, stage="video", clip_id="E01-C01"))
        a2 = store.release(ids[0], "root")
        store.release(vid_row, "root")
        store.unrelease(vid_row)
        assert store.chapter_released_at(bob["id"], "n1", "c9") == a2["released_at"], "出片阶段的撤回不动章节放行"
        print("5. 章节级放行的回退 ✓")

        # 6. 审计写失败 → 503 带代码、不撤回；撤回写盘失败 → 503、审计保持 requested、缓存里的放行仍在，重试成功
        b6 = store.record_block("第六节", category="drugs", reason="r", ctx=ctx)
        store.release(b6, "root")
        real_audit, real_write = app_mod.audit.write, store._write

        def boom(*_a, **_k):
            raise OSError("disk full /secret/path")
        app_mod.audit.write = boom
        try:
            r = c.post(url(b6, "revoke"), headers=H)
        finally:
            app_mod.audit.write = real_audit
        assert r.status_code == 503 and r.json()["detail"]["code"] == "admin.safety.audit_failed", r.text
        assert store.find_block(b6)["status"] == "released" and store.get_verdict(text_hash("第六节"))["released"]
        n_audit = len(audit.read(1000))
        store._write = boom
        try:
            r = c.post(url(b6, "revoke"), headers=H)
        finally:
            store._write = real_write
        assert r.status_code == 503 and r.json()["detail"]["code"] == "admin.safety.storage_failed" and "secret" not in r.text
        assert len(audit.read(1000)) == n_audit + 1 and audit.read(1)[0]["after"]["status"] == "requested"
        assert store.find_block(b6)["status"] == "released" and store.get_verdict(text_hash("第六节"))["released"], "失败后内存回到盘上"
        assert c.post(url(b6, "revoke"), headers=H).status_code == 200
        print("6. 失败路径 ✓")
    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        _TMP.cleanup()
    sys.exit(code)

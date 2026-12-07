#!/usr/bin/env python3
"""后台的内容拦截接口：权限、列表（用户名、作品与章节名、筛选、按编号查）、查看记审计、未放行计数、放行（审计、
幂等、模型拒答 409、不存在 404）、删除章节与作品时清空摘录。用法: python3 tests/safety/test_admin_api.py"""
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _noenv  # noqa: E402,F401  测试不读真实 .env

_TMP = tempfile.TemporaryDirectory()
os.environ["STORYBOARD_DATA_DIR"] = _TMP.name     # 必须在导入 server.* 之前
import pipeline.config as _pipeline_config  # noqa: E402
_pipeline_config._load_dotenv = lambda *_a, **_k: None
os.environ["STORYBOARD_RENDER_RUNNER"] = "0"

from fastapi.testclient import TestClient  # noqa: E402
from safety import store  # noqa: E402
from safety.text import text_hash  # noqa: E402
from server import app as app_mod  # noqa: E402
from server import audit, auth, novels  # noqa: E402


def main() -> int:
    with TestClient(app_mod.app) as c:      # with：触发启动钩子（清理）
        root = auth.register("root", "secret1")
        auth.update_user(root["id"], role="admin")
        bob = auth.register("bob", "secret1")
        H = {"Authorization": f"Bearer {auth.issue_token(root['id'])}"}
        B = {"Authorization": f"Bearer {auth.issue_token(bob['id'])}"}
        nid = novels.create_novel(bob["id"], "药")["id"]
        cid = novels.create_chapter(bob["id"], nid, "第一章", text="原文")["id"]
        cid2 = novels.create_chapter(bob["id"], nid, "第二章", text="原文")["id"]
        ctx = {"stage": "convert", "user_id": bob["id"], "novel_id": nid, "chapter_id": cid, "version_id": "v1"}
        b1 = store.record_block("违规甲", category="sexual", reason="露骨", ctx=ctx)
        b2 = store.record_block("违规乙", category="drugs", reason="方法",
                                ctx=dict(ctx, stage="video", chapter_id=cid2, clip_id="E01-C01"))
        b3 = store.record_block("被拒丙", category="unspecified", reason_code=store.REFUSED, ctx=ctx, cache=False)

        # 1. 权限：普通用户 403，未登录 401
        for method, path in (("get", "/admin/safety/blocks"), ("get", "/admin/safety/count"),
                             ("post", f"/admin/safety/blocks/{b1}/release")):
            assert getattr(c, method)(path, headers=B).status_code == 403, path
            assert getattr(c, method)(path).status_code == 401, path
        print("1. 权限 ✓")

        # 2. 列表：最近的在前，带用户名、作品名、章节名；查看记审计；计数接口不记审计
        n_audit = len(audit.read(1000))
        rows = c.get("/admin/safety/blocks", headers=H).json()["blocks"]
        assert {r["id"] for r in rows} == {b1, b2, b3} and len(rows) == 3
        assert [r["last_at"] for r in rows] == sorted((r["last_at"] for r in rows), reverse=True), "最近的在前"
        r1 = next(r for r in rows if r["id"] == b1)
        assert (r1["username"], r1["novel_title"], r1["chapter_title"]) == ("bob", "药", "第一章")
        assert r1["excerpt"] == "违规甲" and r1["reason"] == "露骨" and r1["releasable"] is True and "hash" not in r1
        assert next(r for r in rows if r["id"] == b3)["releasable"] is False
        assert next(r for r in rows if r["id"] == b2)["clip_id"] == "E01-C01"
        last = audit.read(1)[0]
        assert len(audit.read(1000)) == n_audit + 1 and last["action"] == "view_safety_blocks"
        assert c.get("/admin/safety/count", headers=H).json() == {"blocked": 3}
        assert len(audit.read(1000)) == n_audit + 1, "计数接口不带摘录，不记审计"
        print("2. 列表与审计 ✓")

        # 3. 筛选：状态、天数、编号（小写也认）；非法状态 422
        assert [r["id"] for r in c.get(f"/admin/safety/blocks?ref={b2.lower()}", headers=H).json()["blocks"]] == [b2]
        assert c.get("/admin/safety/blocks?ref=ZZZZZZZZ", headers=H).json()["blocks"] == []
        assert c.get("/admin/safety/blocks?status=released", headers=H).json()["blocks"] == []
        assert len(c.get("/admin/safety/blocks?days=7", headers=H).json()["blocks"]) == 3
        assert c.get("/admin/safety/blocks?status=bogus", headers=H).status_code == 422
        print("3. 筛选 ✓")

        # 4. 放行：状态改变、结论缓存改为通过、写审计；再放行幂等；模型拒答 409；不存在 404
        r = c.post(f"/admin/safety/blocks/{b1}/release", headers=H)
        assert r.status_code == 200 and r.json()["status"] == "released" and r.json()["released_by"] == "root"
        assert store.get_verdict(text_hash("违规甲")) == {**store.get_verdict(text_hash("违规甲")),
                                                         "verdict": "pass", "released": True}
        last = audit.read(1)[0]
        assert last["action"] == "release_safety_block" and last["target"] == "bob" and last["after"]["id"] == b1
        assert c.post(f"/admin/safety/blocks/{b1}/release", headers=H).status_code == 200
        r = c.post(f"/admin/safety/blocks/{b3}/release", headers=H)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "admin.safety.not_releasable"
        r = c.post("/admin/safety/blocks/ZZZZZZZZ/release", headers=H)
        assert r.status_code == 404 and r.json()["detail"]["code"] == "admin.safety.not_found"
        assert c.get("/admin/safety/count", headers=H).json() == {"blocked": 2}
        assert [r["id"] for r in c.get("/admin/safety/blocks?status=released", headers=H).json()["blocks"]] == [b1]
        print("4. 放行 ✓")

        # 5. 用户删章节、删作品：对应记录的摘录与理由清空，记录还在
        assert c.delete(f"/novels/{nid}/chapters/{cid2}", headers=B).status_code == 200
        assert store.find_block(b2)["excerpt"] == "" and store.find_block(b1)["excerpt"] == "违规甲"
        assert c.delete(f"/novels/{nid}", headers=B).status_code == 200
        assert store.find_block(b1)["excerpt"] == "" and store.find_block(b1)["reason"] == ""
        rows = c.get("/admin/safety/blocks", headers=H).json()["blocks"]
        assert len(rows) == 3 and all(r["novel_title"] is None for r in rows), "作品已删：名字为空，记录保留"
        print("5. 删除时清空 ✓")

        # 6. 存储失败：放行写盘失败 -> 503 带代码，不是 500；内存丢弃，磁盘恢复后重试成功
        real_write = store._write
        def boom(*_a, **_k):
            raise OSError("disk full /secret/path")
        store._write = boom
        try:
            r = c.post(f"/admin/safety/blocks/{b2}/release", headers=H)
        finally:
            store._write = real_write
        assert r.status_code == 503 and r.json()["detail"]["code"] == "admin.safety.storage_failed", r.text
        assert "secret" not in r.text
        assert c.post(f"/admin/safety/blocks/{b2}/release", headers=H).status_code == 200
        print("6. 存储失败 ✓")

        # 7. 删除时先清摘录再删（第四轮 3）：清理失败 → 503 带代码，章节与作品都还在，可重试；之后迟到的记录不留摘录
        nid7 = novels.create_novel(bob["id"], "七")["id"]
        cid7 = novels.create_chapter(bob["id"], nid7, "七一", text="原文")["id"]
        ctx7 = dict(ctx, novel_id=nid7, chapter_id=cid7)
        b7 = store.record_block("第七节违规", category="drugs", reason="方法", ctx=ctx7)
        store._write = boom
        try:
            r = c.delete(f"/novels/{nid7}/chapters/{cid7}", headers=B)
            assert r.status_code == 503 and r.json()["detail"]["code"] == "safety.purge_failed", r.text
            assert "secret" not in r.text
            r = c.delete(f"/novels/{nid7}", headers=B)
            assert r.status_code == 503 and r.json()["detail"]["code"] == "safety.purge_failed", r.text
        finally:
            store._write = real_write
        assert novels.get_chapter(bob["id"], nid7, cid7)["id"] == cid7, "清理失败：章节保持不删"
        assert store.find_block(b7)["excerpt"] == "第七节违规"
        assert c.delete(f"/novels/{nid7}/chapters/{cid7}", headers=B).status_code == 200, "重试成功"
        assert store.find_block(b7)["excerpt"] == ""
        late = store.record_block("删除后才到的结论", category="drugs", reason="迟到", ctx=ctx7)
        assert store.find_block(late)["excerpt"] == "" and store.find_block(late)["reason"] == ""
        assert c.delete(f"/novels/{nid7}/chapters/nope", headers=B).status_code == 404
        print("7. 删除时先清后删 ✓")

        # 8. 放行审计（第四轮 4）：先写 requested 审计；审计写失败 → 503 带代码、不放行；放行写盘失败 → 503，审计保持 requested
        b8 = store.record_block("第八节违规", category="drugs", reason="方法", ctx=ctx)
        real_audit = app_mod.audit.write

        def audit_boom(*_a, **_k):
            raise OSError("audit disk full /secret/path")
        app_mod.audit.write = audit_boom
        try:
            r = c.post(f"/admin/safety/blocks/{b8}/release", headers=H)
        finally:
            app_mod.audit.write = real_audit
        assert r.status_code == 503 and r.json()["detail"]["code"] == "admin.safety.audit_failed", r.text
        assert "secret" not in r.text
        assert store.find_block(b8)["status"] == "blocked" and store.get_verdict(text_hash("第八节违规"))["verdict"] == "block"
        n_audit = len(audit.read(10000))
        store._write = boom
        try:
            r = c.post(f"/admin/safety/blocks/{b8}/release", headers=H)
        finally:
            store._write = real_write
        assert r.status_code == 503 and r.json()["detail"]["code"] == "admin.safety.storage_failed", r.text
        rows8 = audit.read(10000)
        assert len(rows8) == n_audit + 1 and rows8[0]["action"] == "release_safety_block"
        assert rows8[0]["after"]["status"] == "requested" and rows8[0]["after"]["id"] == b8, rows8[0]
        r = c.post(f"/admin/safety/blocks/{b8}/release", headers=H)
        assert r.status_code == 200
        rows8 = audit.read(10000)
        assert [x["after"]["status"] for x in rows8[:2]] == ["released", "requested"], rows8[:2]
        # 查看列表的审计写失败也是带代码的错误
        app_mod._safety_view_seen.clear()
        app_mod.audit.write = audit_boom
        try:
            r = c.get("/admin/safety/blocks", headers=H)
        finally:
            app_mod.audit.write = real_audit
        assert r.status_code == 503 and r.json()["detail"]["code"] == "admin.safety.audit_failed", r.text
        print("8. 放行审计 ✓")

        # 9. 同文本多用户（L7）：后台显示最近一次触发的用户、作品、章节与用户数；旧记录兼容
        carol = auth.register("carol", "secret1")
        nid9 = novels.create_novel(carol["id"], "九")["id"]
        cid9 = novels.create_chapter(carol["id"], nid9, "九一", text="原文")["id"]
        nidb = novels.create_novel(bob["id"], "乙作")["id"]
        cidb = novels.create_chapter(bob["id"], nidb, "乙一", text="原文")["id"]
        b9 = store.record_block("第九节违规", category="drugs", reason="方法", ctx=dict(ctx, novel_id=nidb, chapter_id=cidb))
        assert store.record_block("第九节违规", category="drugs", reason="方法",
                                  ctx=dict(ctx, user_id=carol["id"], novel_id=nid9, chapter_id=cid9)) == b9
        row9 = next(r for r in c.get("/admin/safety/blocks", headers=H).json()["blocks"] if r["id"] == b9)
        assert (row9["username"], row9["novel_title"], row9["chapter_title"]) == ("carol", "九", "九一"), row9
        assert row9["user_count"] == 2 and "users" not in row9
        print("9. 同文本多用户显示 ✓")

        # 10. 删除版本、自由节点（L5）：先清归属于它的摘录与理由再删；清不了 503 且不删；只清归属于它的；旧记录（无版本标识）不动
        nid10 = novels.create_novel(bob["id"], "十")["id"]
        cid10 = novels.create_chapter(bob["id"], nid10, "十一", text="原文")["id"]
        for v in ("va", "vb"):
            novels.create_version(bob["id"], nid10, cid10, v, {}, "原文")
        c10 = dict(ctx, novel_id=nid10, chapter_id=cid10)
        ba = store.record_block("版本甲的违规", category="drugs", reason="方法", ctx=dict(c10, version_id="va"))
        bf = store.record_block("自由节点的违规", category="drugs", reason="方法",
                                ctx=dict(c10, version_id="va", stage="video", clip_id="F01"))
        bs = store.record_block("段落的违规", category="drugs", reason="方法",
                                ctx=dict(c10, version_id="va", stage="video", clip_id="E01-C01"))
        bb = store.record_block("版本乙的违规", category="drugs", reason="方法", ctx=dict(c10, version_id="vb"))
        bold = store.record_block("没有版本标识的旧记录", category="drugs", reason="方法", ctx=dict(c10, version_id=None))
        real_free_delete, real_render_dir = app_mod.render_free.delete, app_mod.novels.render_dir
        deleted = []
        app_mod.render_free.delete = lambda root, fid, before_delete=None: (
            before_delete and before_delete(), deleted.append(fid), {"clips": [], "free": []})[-1]
        app_mod.novels.render_dir = lambda *_a: Path(_TMP.name)
        app_mod._film_view = lambda s, lenient=False: s
        store._write = boom
        try:
            r = c.delete(f"/novels/{nid10}/chapters/{cid10}/versions/va/render/free/F01", headers=B)
            assert r.status_code == 503 and r.json()["detail"]["code"] == "safety.purge_failed" and deleted == [], r.text
            r = c.delete(f"/novels/{nid10}/chapters/{cid10}/versions/va", headers=B)
            assert r.status_code == 503 and r.json()["detail"]["code"] == "safety.purge_failed", r.text
        finally:
            store._write = real_write
        assert novels.get_version(bob["id"], nid10, cid10, "va")["id"] == "va", "清理失败：版本保持不删"
        assert store.find_block(bf)["excerpt"] == "自由节点的违规"
        c.delete(f"/novels/{nid10}/chapters/{cid10}/versions/va/render/free/F01", headers=B)
        assert deleted == ["F01"] and store.find_block(bf)["excerpt"] == "" and store.find_block(bf)["reason"] == ""
        assert store.find_block(bs)["excerpt"] == "段落的违规" and store.find_block(ba)["excerpt"] == "版本甲的违规", "只清那个节点的"
        app_mod.render_free.delete, app_mod.novels.render_dir = real_free_delete, real_render_dir
        assert c.delete(f"/novels/{nid10}/chapters/{cid10}/versions/va", headers=B).status_code == 200
        assert store.find_block(ba)["excerpt"] == "" and store.find_block(bs)["excerpt"] == ""
        assert store.find_block(bb)["excerpt"] == "版本乙的违规" and store.find_block(bold)["excerpt"] == "没有版本标识的旧记录"
        assert c.delete(f"/novels/{nid10}/chapters/{cid10}/versions/nope", headers=B).status_code == 404
        # 409（采用中、出片中）：摘录保留；校验通过才清
        novels.create_version(bob["id"], nid10, cid10, "vc", {}, "原文")
        bc = store.record_block("版本丙的违规", category="drugs", reason="方法", ctx=dict(c10, version_id="vc"))
        ch10 = novels._load_chapter(bob["id"], nid10, cid10)
        ch10["adopted_version"] = "vc"
        novels._save_chapter(bob["id"], nid10, ch10)
        r = c.delete(f"/novels/{nid10}/chapters/{cid10}/versions/vc", headers=B)
        assert r.status_code == 422 and store.find_block(bc)["excerpt"] == "版本丙的违规", (r.status_code, r.text)
        novels.create_version(bob["id"], nid10, cid10, "vd", {}, "原文")
        bd = store.record_block("版本丁的违规", category="drugs", reason="方法", ctx=dict(c10, version_id="vd"))
        rdir = novels._chapter_dir(bob["id"], nid10, cid10) / "render" / "vd"
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "session.json").write_text("{}", encoding="utf-8")
        from render import session as rs
        real_load, real_fly = rs.load, rs.any_in_flight
        rs.load, rs.any_in_flight = (lambda d: {"x": 1}), (lambda s_: True)
        try:
            r = c.delete(f"/novels/{nid10}/chapters/{cid10}/versions/vd", headers=B)
        finally:
            rs.load, rs.any_in_flight = real_load, real_fly
        assert r.status_code == 409 and store.find_block(bd)["excerpt"] == "版本丁的违规", "出片中 409：摘录保留"
        ch10["adopted_version"] = None
        novels._save_chapter(bob["id"], nid10, ch10)
        print("10. 删版本、删自由节点清摘录 ✓")

        # 11. 90 天清理（L5）：管理员读取列表时也触发（每天最多一次）
        old = store.record_block("九十天前的违规", category="drugs", reason="方法", ctx=c10)
        for r_ in store._blocks_data():
            if r_["id"] == old:
                r_["at"] = "2020-01-01T00:00:00+00:00"
        assert store.find_block(old)["excerpt"] == "九十天前的违规"
        store._last_cleanup = time.monotonic()                      # 刚清过：读列表不再清
        c.get("/admin/safety/blocks", headers=H)
        assert store.find_block(old)["excerpt"] == "九十天前的违规", "每天最多一次"
        store._last_cleanup = time.monotonic() - store.CLEANUP_EVERY_SEC - 1       # 超过一天
        rows = c.get("/admin/safety/blocks", headers=H).json()["blocks"]
        assert next(x for x in rows if x["id"] == old)["excerpt"] == "", "读取列表时到期清理"
        print("11. 读取列表时触发到期清理 ✓")

        # 12. 分页（L8）：每页 50 条、offset/limit、返回总数；同管理员同筛选 10 分钟内只写一条查看审计（翻页不重复写）
        for i in range(120):
            store.record_block(f"分页文本{i:03d}", category="drugs", reason="r", ctx=c10)
        n_audit = len(audit.read(10000))
        app_mod._safety_view_seen.clear()
        p1 = c.get("/admin/safety/blocks", headers=H).json()
        total = p1["total"]
        assert total >= 120 and len(p1["blocks"]) == 50 and p1["offset"] == 0 and p1["limit"] == 50, (total, len(p1["blocks"]))
        assert len(audit.read(10000)) == n_audit + 1 and audit.read(1)[0]["after"]["n"] == total
        p2 = c.get("/admin/safety/blocks?offset=50", headers=H).json()
        p3 = c.get("/admin/safety/blocks?offset=100", headers=H).json()
        assert len(p2["blocks"]) == 50 and len(p3["blocks"]) == total - 100 and p3["total"] == total
        ids = [b["id"] for b in p1["blocks"] + p2["blocks"] + p3["blocks"]]
        assert len(ids) == len(set(ids)) == total, "分页不重不漏"
        assert [b["last_at"] for b in p1["blocks"] + p2["blocks"] + p3["blocks"]] == sorted(
            (b["last_at"] for b in p1["blocks"] + p2["blocks"] + p3["blocks"]), reverse=True), "排序跨页一致"
        assert len(audit.read(10000)) == n_audit + 1, "翻页不写审计"
        assert c.get("/admin/safety/blocks?limit=5&offset=5", headers=H).json()["blocks"][0]["id"] == p1["blocks"][5]["id"]
        assert c.get("/admin/safety/blocks?limit=0", headers=H).status_code == 422
        assert c.get("/admin/safety/blocks?offset=-1", headers=H).status_code == 422
        assert c.get("/admin/safety/blocks?offset=100000", headers=H).json()["blocks"] == []
        # focus=编号：落在包含这条记录的那一页；找不到就停在 offset
        tail = p3["blocks"][-1]["id"]
        f = c.get(f"/admin/safety/blocks?focus={tail.lower()}", headers=H).json()
        assert f["offset"] == 100 and tail in [b["id"] for b in f["blocks"]], f["offset"]
        assert c.get("/admin/safety/blocks?focus=ZZZZZZZZ", headers=H).json()["offset"] == 0
        print("12. 分页 ✓")

        # 13. 查看审计服务端去重：page_turn 参数被忽略；同管理员同筛选 10 分钟内一条；换筛选再写；超时再写（可注入时钟）
        real_clock = app_mod._safety_view_clock
        now = [1000.0]
        app_mod._safety_view_clock = lambda: now[0]
        app_mod._safety_view_seen.clear()
        try:
            def views():
                return len([a for a in audit.read(100000) if a["action"] == "view_safety_blocks"])
            v0 = views()
            c.get("/admin/safety/blocks?page_turn=true", headers=H)
            assert views() == v0 + 1, "page_turn 被忽略，照常审计"
            c.get("/admin/safety/blocks?offset=50&page_turn=true", headers=H)
            c.get("/admin/safety/blocks?offset=100", headers=H)
            c.get("/admin/safety/blocks?offset=0&limit=10", headers=H)
            assert views() == v0 + 1, "同筛选翻页只写一条"
            c.get("/admin/safety/blocks?status=blocked", headers=H)
            assert views() == v0 + 2, "换筛选再写一条"
            c.get("/admin/safety/blocks?status=blocked&offset=50", headers=H)
            c.get("/admin/safety/blocks?days=7", headers=H)
            assert views() == v0 + 3
            now[0] += 599
            c.get("/admin/safety/blocks", headers=H)
            assert views() == v0 + 3, "10 分钟内不再写"
            now[0] += 2
            c.get("/admin/safety/blocks", headers=H)
            assert views() == v0 + 4, "超时再写一条"
            # 另一个管理员各自计
            root2 = auth.register("root2", "secret1")
            auth.update_user(root2["id"], role="admin")
            H2 = {"Authorization": f"Bearer {auth.issue_token(root2['id'])}"}
            c.get("/admin/safety/blocks", headers=H2)
            assert views() == v0 + 5, "不同管理员各自去重"
            # 审计写失败：不算已审计，下一次照写
            now[0] += 700
            app_mod.audit.write = audit_boom
            try:
                assert c.get("/admin/safety/blocks", headers=H).status_code == 503
            finally:
                app_mod.audit.write = real_audit
            c.get("/admin/safety/blocks", headers=H)
            assert views() == v0 + 6, "审计失败那次不占去重名额"
            # 同一编号的不同写法只写一条（与列表筛选同一口径）
            v1 = views()
            c.get("/admin/safety/blocks?ref=ab-cd1234", headers=H)
            c.get("/admin/safety/blocks?ref=ABCD%201234", headers=H)
            c.get("/admin/safety/blocks?ref=abcd1234", headers=H)
            assert views() == v1 + 1, "同编号不同写法只写一条"
            # 并发：第一个请求的审计写入还没完成（阻塞）时，第二个同键请求仍然写审计
            now[0] += 700
            import threading
            v2 = views()
            entered, gate_ev = threading.Event(), threading.Event()
            calls = [0]

            def slow_write(*a, **k):
                calls[0] += 1
                if calls[0] == 1:
                    entered.set()
                    gate_ev.wait(5)
                return real_audit(*a, **k)
            app_mod.audit.write = slow_write
            try:
                t = threading.Thread(target=lambda: c.get("/admin/safety/blocks?status=released", headers=H))
                t.start()
                assert entered.wait(5)
                c.get("/admin/safety/blocks?status=released", headers=H)     # 第二个同键请求：第一个还没写完
                gate_ev.set()
                t.join(5)
            finally:
                app_mod.audit.write = real_audit
            assert views() == v2 + 2, "首次审计未完成时，同键请求不跳过审计（允许重复，不许漏写）"
            # 第一个请求的审计写失败，第二个同键请求照写
            now[0] += 700
            v3 = views()
            app_mod.audit.write = audit_boom
            try:
                assert c.get("/admin/safety/blocks?status=released", headers=H).status_code == 503
            finally:
                app_mod.audit.write = real_audit
            c.get("/admin/safety/blocks?status=released", headers=H)
            assert views() == v3 + 1
        finally:
            app_mod._safety_view_clock = real_clock
        print("13. 查看审计去重 ✓")

    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        _TMP.cleanup()
    sys.exit(code)

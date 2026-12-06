#!/usr/bin/env python3
"""偏好的挂点：手改与助手改各记一条镜头改动、撤销删去被撤销的那条；人工采用才记；选片只在成功尝试 ≥2 且换了选择时记；
助手原话截断、两层都关不记；转换与提交成功各 +1、被拦不加；转换与出片请求带上偏好。
假转换、假分类器、假视频厂商，临时数据目录。用法: python3 tests/server/test_preference_hooks.py"""
import copy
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
import _noenv  # noqa: E402,F401  测试不读真实 .env

_TMP = tempfile.TemporaryDirectory()
os.environ["STORYBOARD_DATA_DIR"] = _TMP.name     # 必须在导入 server.* 之前
os.environ["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:9"
os.environ["STORYBOARD_VIDEO_PROVIDER"] = "fake"
os.environ["STORYBOARD_RENDER_RUNNER"] = "0"
os.environ["STORYBOARD_SAFETY"] = "1"

from fastapi.testclient import TestClient  # noqa: E402
from fakes import FakeChat  # noqa: E402
from pipeline.chat import ChatInvoker, LLMError  # noqa: E402
from pipeline.config import Settings  # noqa: E402
from render import providers, session as render_session  # noqa: E402
from render.providers.fake import FakeVideo  # noqa: E402
from safety import gate  # noqa: E402
from server import app as app_mod  # noqa: E402
from server import auth, novels, preference_store as S  # noqa: E402

FAKE = FakeVideo()
providers.register("fake", lambda: FAKE)
DOC = json.loads((ROOT / "tests" / "real_text_yao" / "output_merged.json").read_text(encoding="utf-8"))


def classifier_chat():
    def answer(messages):
        if "禁写" in messages[-1].content:
            return json.dumps({"blocked": True, "category": "sexual", "reason": "露骨"}, ensure_ascii=False)
        return json.dumps({"blocked": False, "category": None, "reason": ""})
    return ChatInvoker(Settings(api_key="k", transport_retries=0), chat=FakeChat(responses=[answer]))


def first_shot(uid, nid, cid, vid):
    return novels.get_version(uid, nid, cid, vid)["result"]["episodes"][0]["shots"][0]


def main() -> int:
    gate._make_chat = classifier_chat
    app_mod._schedule_digest = lambda *a: False          # 不跑章后整理
    c = TestClient(app_mod.app)
    uid = auth.register("alice", "secret1")["id"]
    user = {"id": uid}
    H = {"Authorization": f"Bearer {auth.issue_token(uid)}"}
    nid = novels.create_novel(uid, "药")["id"]
    cid = novels.create_chapter(uid, nid, "第一章", text="原文")["id"]
    novels.create_version(uid, nid, cid, "v1", {}, "原文")
    novels.update_version_state(uid, nid, cid, "v1", "succeeded", result=copy.deepcopy(DOC))
    novels.adopt_version(uid, nid, cid, "v1")             # 首个成功版本的自动采用走这条路，不经过接口
    V = f"/novels/{nid}/chapters/{cid}/versions"
    sid, size0 = DOC["episodes"][0]["shots"][0]["id"], DOC["episodes"][0]["shots"][0]["shot_size"]
    assert S.read_signals(uid, nid) == [], "自动采用不记线索"

    # 1. 手改（PUT 版本）：记一条，只含变化字段
    doc1 = copy.deepcopy(DOC)
    doc1["episodes"][0]["shots"][0]["shot_size"] = "close_up"
    r = c.put(f"{V}/v1", headers=H, json=doc1)
    assert r.status_code == 200, r.text
    rows = S.read_signals(uid, nid)
    assert len(rows) == 1 and (rows[0]["kind"], rows[0]["source"], rows[0]["shot_id"]) == ("shot_edit", "manual", sid)
    assert rows[0]["changes"] == {"shot_size": [size0, "close_up"]} and (rows[0]["cid"], rows[0]["vid"]) == (cid, "v1")
    print("1. 手改 ✓")

    # 2. 助手改：带 tool_call_id；撤销接口：不记，并删去那一条，分镜写回
    before = copy.deepcopy(first_shot(uid, nid, cid, "v1"))
    doc2 = copy.deepcopy(novels.get_version(uid, nid, cid, "v1")["result"])
    doc2["episodes"][0]["shots"][0]["atmosphere"] = "冷雾弥漫"
    app_mod._save_version_doc(user, nid, cid, "v1", doc2, "assistant", "tc1")
    rows = S.read_signals(uid, nid)
    assert len(rows) == 2 and (rows[-1]["source"], rows[-1]["tool_call_id"]) == ("assistant", "tc1")
    assert list(rows[-1]["changes"]) == ["atmosphere"]
    data = {"kind": "shots", "chapter_id": cid, "version_id": "v1",
            "shots": {sid: {"before": before, "after": copy.deepcopy(first_shot(uid, nid, cid, "v1"))}}}
    real_undo_data = app_mod._assistant_undo_data
    app_mod._assistant_undo_data = lambda _u, _n, _t: data
    try:
        r = c.post(f"/novels/{nid}/assistant/undo", headers=H, json={"tool_call_id": "tc1"})
    finally:
        app_mod._assistant_undo_data = real_undo_data
    assert r.status_code == 200, r.text
    rows = S.read_signals(uid, nid)
    assert len(rows) == 1 and all(x.get("tool_call_id") != "tc1" for x in rows), rows
    assert first_shot(uid, nid, cid, "v1")["atmosphere"] == before["atmosphere"]
    print("2. 助手改与撤销 ✓")

    # 3. 人工采用（接口且 changed=True）才记：采用本身 + 采用版统计；重复采用不记
    novels.create_version(uid, nid, cid, "v2", {}, "原文")
    novels.update_version_state(uid, nid, cid, "v2", "succeeded", result=copy.deepcopy(DOC))
    n = len(S.read_signals(uid, nid))
    r = c.post(f"{V}/v2/adopt", headers=H)
    assert r.status_code == 200 and r.json()["changed"] is True, r.text
    a, st = S.read_signals(uid, nid)[-2:]
    assert (a["kind"], a["vid"], a["versions"]) == ("version_adopt", "v2", 2), a
    assert st["kind"] == "adopted_stats" and st["shots"] > 0 and st["shot_size"]
    assert c.post(f"{V}/v2/adopt", headers=H).json()["changed"] is False
    assert len(S.read_signals(uid, nid)) == n + 2
    print("3. 人工采用 ✓")

    # 4. 选片：成功尝试 ≥2 且换了选择才记；自由节点同样
    R = f"{V}/v2/render"
    r = c.post(R + "/session", headers=H, json={"budget_cny": 100000})
    assert r.status_code == 200, r.text
    clips = [x["id"] for x in r.json()["clips"]]
    assert c.post(R + "/free", headers=H, json={}).status_code == 200
    root = novels.render_dir(uid, nid, cid, "v2")

    def give(item_id, ok_count, chosen):
        with render_session.mutate(root) as ss:
            it = next(x for x in render_session.items(ss) if x["id"] == item_id)
            it["attempts"] = [{"task_id": f"t{i}", "state": "succeeded", "cost_cny": 1.0,
                               "file": f"clips/{item_id}.t{i}.mp4", "last_frame": None, "error": None,
                               "error_msg": None, "at": render_session._now(),
                               "fingerprint": it.get("fingerprint"), "first_frame_used": None}
                              for i in range(ok_count)]
            it["state"], it["chosen"] = "done", chosen

    give(clips[0], 3, 2)
    n = len(S.read_signals(uid, nid))
    assert c.put(R + f"/clips/{clips[0]}/chosen", headers=H, json={"attempt": 0}).status_code == 200
    t = S.read_signals(uid, nid)[-1]
    assert (t["kind"], t["item_id"], t["takes"], t["picked"], t["vid"]) == ("take_chosen", clips[0], 3, 1, "v2"), t
    assert c.put(R + f"/clips/{clips[0]}/chosen", headers=H, json={"attempt": 0}).status_code == 200
    assert len(S.read_signals(uid, nid)) == n + 1, "再选同一次不重复记"
    give(clips[1], 1, None)
    assert c.put(R + f"/clips/{clips[1]}/chosen", headers=H, json={"attempt": 0}).status_code == 200
    assert len(S.read_signals(uid, nid)) == n + 1, "只有一次成功不记"
    give("F01", 2, 1)
    assert c.put(R + "/free/F01/chosen", headers=H, json={"attempt": 0}).status_code == 200
    t = S.read_signals(uid, nid)[-1]
    assert (t["kind"], t["item_id"], t["takes"], t["picked"]) == ("take_chosen", "F01", 2, 1), t
    print("4. 选片 ✓")

    # 5. 助手原话：截断到 200 字，语言记到两层；两层都关闭时不记
    def fake_stream(u, novel_id, where, lang, payload, token, model, **_k):
        app_mod.assistant_store.end(u["id"], novel_id, token)
        return {"ok": True}
    app_mod._assistant_stream = fake_stream
    app_mod._assistant_model_or_503 = lambda *a: None
    r = c.post(f"/novels/{nid}/assistant/messages", headers=H, json={"text": "多用近景" + "啊" * 300, "lang": "en"})
    assert r.status_code == 200, r.text
    q = S.read_signals(uid, nid)[-1]
    assert q["kind"] == "assistant_ask" and len(q["text"]) == 200 and q["text"].startswith("多用近景")
    assert S.load(uid)["lang"] == "en" and S.load(uid, nid)["lang"] == "en"
    S.set_enabled(uid, None, False)
    S.set_enabled(uid, nid, False)
    n = len(S.read_signals(uid, nid))
    assert c.post(f"/novels/{nid}/assistant/messages", headers=H, json={"text": "两层都关了"}).status_code == 200
    assert len(S.read_signals(uid, nid)) == n
    S.set_enabled(uid, None, True)
    S.set_enabled(uid, nid, True)
    print("5. 助手原话 ✓")

    # 6. 计数：转换通过内容检查、进入执行时两层各 +1；被拦下的不加；首个成功版本的自动采用不记线索
    from server import preference_jobs as J
    converted = []

    def fake_convert(text, params, settings=None, log=print, warnings_out=None, seed_assets=None, manifest_out=None,
                     progress_out=None, on_partial=None, start_numbering=None, novel_context=None, on_event=None):
        converted.append(novel_context)
        if manifest_out is not None:
            manifest_out.update({"verification": {"status": "passed"}})
        return copy.deepcopy(DOC)

    app_mod.convert_text = fake_convert
    app_mod._digest_chat = lambda: (_ for _ in ()).throw(LLMError.coded("llm.not_configured"))
    nid3 = novels.create_novel(uid, "计数用的书")["id"]

    def run(text, title):
        ch = c.post(f"/novels/{nid3}/chapters", headers=H, json={"title": title, "text": text}).json()
        r = c.post(f"/novels/{nid3}/chapters/{ch['id']}/versions", headers=H, json={})
        assert r.status_code == 200, r.text
        for _ in range(500):
            if app_mod._jobs[r.json()["job_id"]]["status"] not in ("queued", "running"):
                break
            time.sleep(0.02)
        return app_mod._jobs[r.json()["job_id"]]

    base_user = S.load(uid)["gen_count"]
    job = run("他推门进屋。", "一")
    assert job["status"] == "succeeded", job.get("error")
    assert S.load(uid, nid3)["gen_count"] == 1 and S.load(uid)["gen_count"] == base_user + 1
    assert not any(r["kind"] in ("version_adopt", "adopted_stats") for r in S.read_signals(uid, nid3))
    job = run("这一章有禁写内容。", "二")
    assert job["status"] == "failed" and job["error_msg"]["code"] == "safety.blocked"
    assert S.load(uid, nid3)["gen_count"] == 1 and S.load(uid)["gen_count"] == base_user + 1, "被内容限制拦下的不算"
    # 视频提交成功后的回调：两层各 +1；出片线程用的就是它
    assert app_mod._render_runner.on_submitted is app_mod._render_submitted
    s2 = render_session.load(root)
    app_mod._render_submitted(root, s2, s2["clips"][0])
    assert S.load(uid, nid)["gen_count"] == 1 and S.load(uid)["gen_count"] == base_user + 2
    assert J.bump is not None
    print("6. 计数 ✓")

    # 7. 转换注入：两层开着且有文字时带进 NovelContext，并发一条进度事件；关掉的那层不带
    S.put_text(uid, None, script="整体偏好慢节奏")
    S.put_text(uid, nid3, script="多用近景与推镜", video="冷色调")
    job = run("她走进院子。", "三")
    assert job["status"] == "succeeded", job.get("error")
    ctx = converted[-1]
    assert (ctx.user_pref, ctx.novel_pref) == ("整体偏好慢节奏", "多用近景与推镜")
    codes = [e.get("code") for e in job["log"]]
    assert "job.event.preference" in codes and "job.event.memory" not in codes, codes
    S.set_enabled(uid, nid3, False)
    S.set_enabled(uid, None, False)
    job = run("他合上门。", "四")
    ctx = converted[-1]
    assert (ctx.user_pref, ctx.novel_pref) == ("", "")
    assert "job.event.preference" not in [e.get("code") for e in job["log"]]
    S.set_enabled(uid, nid3, True)
    S.set_enabled(uid, None, True)
    print("7. 转换注入 ✓")

    # 8. 出片请求带上作品层的画面短句；这一层关掉后不带
    S.put_text(uid, nid, script="多用近景", video="冷色调，慢推")
    s3 = render_session.load(root)
    c0 = s3["clips"][0]
    req, _ = app_mod._render_request(root, s3, c0)
    assert req.prompt == c0["prompt"] + "\n画面偏好（镜头自身已写明的设定优先）：冷色调，慢推" and req.pref_video_hash
    S.set_enabled(uid, nid, False)
    req, _ = app_mod._render_request(root, s3, c0)
    assert req.prompt == c0["prompt"] and req.pref_video_hash is None
    S.set_enabled(uid, nid, True)
    print("8. 出片请求带画面短句 ✓")

    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

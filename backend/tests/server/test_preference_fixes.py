#!/usr/bin/env python3
"""偏好验收缺口修复：转换与出片请求带界面语言写进两层 state；撤销助手改动时一并删去同一轮的助手原话；
保存被拦的提示用 preference.save_blocked 并指明是哪一段。
假转换、假分类器、假视频厂商，临时数据目录。用法: python3 tests/server/test_preference_fixes.py"""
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
from render import providers  # noqa: E402
from render.providers.fake import FakeVideo  # noqa: E402
from safety import gate  # noqa: E402
from server import app as app_mod  # noqa: E402
from server import auth, novels, preference_jobs as J, preference_store as S  # noqa: E402

providers.register("fake", lambda: FakeVideo())
DOC = json.loads((ROOT / "tests" / "real_text_yao" / "output_merged.json").read_text(encoding="utf-8"))


def classifier_chat():
    def answer(messages):
        if "禁写" in messages[-1].content:
            return json.dumps({"blocked": True, "category": "sexual", "reason": "露骨"}, ensure_ascii=False)
        return json.dumps({"blocked": False, "category": None, "reason": ""})
    return ChatInvoker(Settings(api_key="k", transport_retries=0), chat=FakeChat(responses=[answer]))


def setup(c, name):
    uid = auth.register(name, "secret1")["id"]
    H = {"Authorization": f"Bearer {auth.issue_token(uid)}"}
    nid = novels.create_novel(uid, "药")["id"]
    cid = novels.create_chapter(uid, nid, "第一章", text="原文")["id"]
    novels.create_version(uid, nid, cid, "v1", {}, "原文")
    novels.update_version_state(uid, nid, cid, "v1", "succeeded", result=copy.deepcopy(DOC))
    novels.adopt_version(uid, nid, cid, "v1")
    return uid, H, nid, cid


def main() -> int:
    gate._make_chat = classifier_chat
    app_mod._schedule_digest = lambda *a: False
    c = TestClient(app_mod.app)

    def fake_convert(text, params, settings=None, log=print, warnings_out=None, seed_assets=None, manifest_out=None,
                     progress_out=None, on_partial=None, start_numbering=None, novel_context=None, on_event=None):
        if manifest_out is not None:
            manifest_out.update({"verification": {"status": "passed"}})
        return copy.deepcopy(DOC)
    app_mod.convert_text = fake_convert
    app_mod._digest_chat = lambda: (_ for _ in ()).throw(LLMError.coded("llm.not_configured"))

    # 1. 整理语言跟随界面：转换与出片请求带 lang，计数时写进两层 state
    uid, H, nid, cid = setup(c, "alice")
    assert S.load(uid)["lang"] == "zh" and S.load(uid, nid)["lang"] == "zh"
    V = f"/novels/{nid}/chapters/{cid}/versions"
    ch2 = c.post(f"/novels/{nid}/chapters", headers=H, json={"title": "二", "text": "他推门进屋。"}).json()
    r = c.post(f"/novels/{nid}/chapters/{ch2['id']}/versions", headers=H, json={"lang": "en"})
    assert r.status_code == 200, r.text
    for _ in range(500):
        if app_mod._jobs[r.json()["job_id"]]["status"] not in ("queued", "running"):
            break
        time.sleep(0.02)
    assert S.load(uid)["lang"] == "en" and S.load(uid, nid)["lang"] == "en", "转换带 lang 写进两层"
    assert S.load(uid, nid)["gen_count"] == 1
    # 不传保持原值；非法值忽略
    ch3 = c.post(f"/novels/{nid}/chapters", headers=H, json={"title": "三", "text": "她走进院子。"}).json()
    for body in ({}, {"lang": "fr"}):
        r = c.post(f"/novels/{nid}/chapters/{ch3['id']}/versions", headers=H, json=body)
        assert r.status_code == 200, r.text
        for _ in range(500):
            if app_mod._jobs[r.json()["job_id"]]["status"] not in ("queued", "running"):
                break
            time.sleep(0.02)
        assert S.load(uid)["lang"] == "en" and S.load(uid, nid)["lang"] == "en", body
    # 到阈值整理时用的就是 en
    seen = []
    real_sum = J.P.summarize_novel
    J.P.summarize_novel = lambda chat, signals, prev, lang: (seen.append(lang), {"script": "s", "video": "v"})[1]
    real_mk = J._make_chat
    J._make_chat = lambda: ChatInvoker(Settings(api_key="k", transport_retries=0), chat=FakeChat(responses=["x"]))
    try:
        for i in range(6):
            S.record_ask(uid, nid, f"线索 {i}")
        S.update(uid, nid, lambda s: s.update(gen_count=100))
        J._run(uid, nid)
    finally:
        J.P.summarize_novel, J._make_chat = real_sum, real_mk
    assert seen == ["en"], seen
    # 出片：段 run / 批量 run / 自由节点 run 都带 lang（接口不论成败，先记语言）
    S.set_lang(uid, None, "zh")
    S.set_lang(uid, nid, "zh")
    R = f"{V}/v1/render"
    r = c.post(R + "/session", headers=H, json={"budget_cny": 100000})
    assert r.status_code == 200, r.text
    clip = r.json()["clips"][0]["id"]
    for path in (f"/clips/{clip}/run", "/run"):
        S.set_lang(uid, None, "zh")
        S.set_lang(uid, nid, "zh")
        c.post(R + path, headers=H, json={"expected_cny": 0, "lang": "en"})
        assert S.load(uid)["lang"] == "en" and S.load(uid, nid)["lang"] == "en", path
    S.set_lang(uid, None, "zh")
    S.set_lang(uid, nid, "zh")
    assert c.post(R + "/free", headers=H, json={}).status_code == 200
    c.post(R + "/free/F01/run", headers=H, json={"lang": "en"})
    assert S.load(uid)["lang"] == "en" and S.load(uid, nid)["lang"] == "en", "自由节点"
    c.post(R + f"/clips/{clip}/run", headers=H, json={})
    assert S.load(uid)["lang"] == "en", "不传保持原值"
    print("1. 整理语言跟随界面 ✓")

    # 4. 撤销时一并删去同一轮的助手原话
    uid, H, nid, cid = setup(c, "bob")
    user = {"id": uid}
    S.record_ask(uid, nid, "把所有镜头改成特写", turn="T1")
    S.record_ask(uid, nid, "另一句", turn="T2")
    S.record_ask(uid, nid, "没有轮次的老线索")
    base = copy.deepcopy(novels.get_version(uid, nid, cid, "v1")["result"])
    sid0 = base["episodes"][0]["shots"][0]["id"]
    sid1 = base["episodes"][0]["shots"][1]["id"]

    def edit(i, value, tc, turn):
        doc = copy.deepcopy(novels.get_version(uid, nid, cid, "v1")["result"])
        doc["episodes"][0]["shots"][i]["atmosphere"] = value
        app_mod._save_version_doc(user, nid, cid, "v1", doc, "assistant", tc, turn)

    edit(0, "冷雾一", "tcA", "T1")
    edit(1, "冷雾二", "tcB", "T1")
    edit(0, "冷雾三", "tcC", "T2")
    rows = S.read_signals(uid, nid)
    assert [r.get("turn") for r in rows if r["kind"] == "shot_edit"] == ["T1", "T1", "T2"], rows
    assert [r["turn"] for r in rows if r["kind"] == "assistant_ask" and r.get("turn")] == ["T1", "T2"]
    S.record_shot_edits(uid, nid, cid, "v1", {}, {}, "undo", "tcA")
    asks = [r["text"] for r in S.read_signals(uid, nid) if r["kind"] == "assistant_ask"]
    assert "把所有镜头改成特写" in asks, "同一轮还有保留着的 shot_edit：原话留着"
    S.record_shot_edits(uid, nid, cid, "v1", {}, {}, "undo", "tcB")
    rows = S.read_signals(uid, nid)
    asks = [r["text"] for r in rows if r["kind"] == "assistant_ask"]
    assert "把所有镜头改成特写" not in asks and "另一句" in asks and "没有轮次的老线索" in asks, asks
    assert [r["tool_call_id"] for r in rows if r["kind"] == "shot_edit"] == ["tcC"]
    S.record_shot_edits(uid, nid, cid, "v1", {}, {}, "undo", "tcZ")       # 找不到：什么都不做
    assert len(S.read_signals(uid, nid)) == len(rows)
    # 发消息时 turn 一路带到流式回答与原话线索
    got = {}

    def fake_stream(u, novel_id, where, lang, payload, token, model, **k):
        got.update(k)
        app_mod.assistant_store.end(u["id"], novel_id, token)
        return {"ok": True}
    app_mod._assistant_stream = fake_stream
    app_mod._assistant_model_or_503 = lambda *a: None
    r = c.post(f"/novels/{nid}/assistant/messages", headers=H, json={"text": "多用近景"})
    assert r.status_code == 200, r.text
    q = [x for x in S.read_signals(uid, nid) if x["kind"] == "assistant_ask"][-1]
    assert q["text"] == "多用近景" and q["turn"] and got.get("turn") == q["turn"], (q, got)
    # 恢复被中断的一轮：轮次取存档里最后一条用户消息的 id
    from types import SimpleNamespace
    from langchain_core.messages import AIMessage, HumanMessage
    from assistant import graph as G
    agent = SimpleNamespace(get_state=lambda cfg: SimpleNamespace(values={"messages": [
        HumanMessage("a", id="T1"), AIMessage("x"), HumanMessage("b", id="T2"), AIMessage("y")]}))
    assert G.last_turn(agent, {}) == "T2"
    assert G.last_turn(SimpleNamespace(get_state=lambda cfg: SimpleNamespace(values={})), {}) is None
    assert G.run_config("u", "n", {}, "zh", turn="T9")["configurable"]["turn"] == "T9"
    print("4. 撤销一并删助手原话 ✓")

    # 6. 保存被拦：preference.save_blocked，指明是哪一段
    uid, H, nid, cid = setup(c, "carol")
    M, N = "/me/preference", f"/novels/{nid}/preference"
    cases = ((M, {"script": "禁写"}, "preference.field.script"),
             (N, {"script": "禁写", "video": "好"}, "preference.field.script"),
             (N, {"script": "好", "video": "禁写画面"}, "preference.field.video"))
    for path, body, field in cases:
        r = c.put(path, headers=H, json=body)
        d = r.json()["detail"]
        assert r.status_code == 422 and d["code"] == "preference.save_blocked" and d["ref"], r.text
        assert d["params"]["field"] == {"t": "ref", "code": field}, d
        assert d["params"]["category"] == {"t": "ref", "code": "safety.category.sexual"}, d
        assert "未保存" in d["message"] and "不符合使用规范" in d["message"]
    print("6. 保存被拦提示 ✓")

    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""偏好接口：用户层 /me/preference 与作品层 /novels/{nid}/preference 的读取、手改（截断、去占位符、被拦 422）、
开关、建议的采纳与忽略、清空；只看得到自己的；删除小说时偏好目录一并删除。
假分类器，临时数据目录。用法: python3 tests/server/test_preference_api.py"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "tests" / "pipeline"))
import _noenv  # noqa: E402,F401  测试不读真实 .env

_TMP = tempfile.TemporaryDirectory()
os.environ["STORYBOARD_DATA_DIR"] = _TMP.name     # 必须在导入 server.* 之前
os.environ["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:9"
os.environ["STORYBOARD_RENDER_RUNNER"] = "0"
os.environ["STORYBOARD_SAFETY"] = "1"

from fastapi.testclient import TestClient  # noqa: E402
from fakes import FakeChat  # noqa: E402
from pipeline.chat import ChatInvoker  # noqa: E402
from pipeline.config import Settings  # noqa: E402
from safety import gate  # noqa: E402
from server import app as app_mod  # noqa: E402
from server import auth, novels, preference_store as S  # noqa: E402

INTERNAL = {"last_error_at_count", "epoch", "signals_since"}


def classifier_chat():
    def answer(messages):
        if "禁写" in messages[-1].content:
            return json.dumps({"blocked": True, "category": "sexual", "reason": "露骨"}, ensure_ascii=False)
        return json.dumps({"blocked": False, "category": None, "reason": ""})
    return ChatInvoker(Settings(api_key="k", transport_retries=0), chat=FakeChat(responses=[answer]))


def main() -> int:
    gate._make_chat = classifier_chat
    c = TestClient(app_mod.app)
    alice = auth.register("alice", "secret1")["id"]
    bob = auth.register("bob", "secret2")["id"]
    H = {"Authorization": f"Bearer {auth.issue_token(alice)}"}
    HB = {"Authorization": f"Bearer {auth.issue_token(bob)}"}
    nid = novels.create_novel(alice, "药")["id"]
    M, N = "/me/preference", f"/novels/{nid}/preference"

    # 1. 要登录；缺省状态；lang 走查询参数；只看得到自己的小说
    assert c.get(M).status_code == 401 and c.get(N).status_code == 401
    v = c.get(M, headers=H).json()
    assert (v["enabled"], v["gen_count"], v["next_at"], v["script"], v["source"], v["suggestion"]) == \
        (True, 0, 30, "", "auto", None), v
    assert (v["signals"], v["enough"], v["last_error"], v["last_error_msg"]) == (0, False, None, None)
    assert "video" not in v and not INTERNAL & set(v)
    v = c.get(N + "?lang=en", headers=H).json()
    assert v["next_at"] == 100 and v["video"] == "" and v["lang"] == "en" and not INTERNAL & set(v)
    assert c.get("/novels/nope/preference", headers=H).status_code == 404
    assert c.get(N, headers=HB).status_code == 404, "别人的小说"
    print("1. 读取 ✓")

    # 2. 手改：截断、去占位符、不打码；被拦 422 且不保存；检查不可用 503
    r = c.put(M, headers=H, json={"script": "火山场景用远景{ref:C01}" + "长" * 400, "lang": "zh"})
    v = r.json()
    assert r.status_code == 200 and v["script"].startswith("火山场景用远景长") and len(v["script"]) == 300, r.text
    assert v["source"] == "manual"
    r = c.put(N, headers=H, json={"script": "多用近景", "video": "冷色调@图片1，慢推" + "长" * 200})
    v = r.json()
    assert r.status_code == 200 and v["script"] == "多用近景", r.text
    assert v["video"].startswith("冷色调，慢推") and len(v["video"]) == 120
    for path, body in ((M, {"script": "有禁写内容"}), (N, {"script": "好", "video": "禁写画面"}),
                       (N, {"script": "禁写", "video": "好"})):
        r = c.put(path, headers=H, json=body)
        d = r.json()["detail"]
        assert r.status_code == 422 and d["code"] == "preference.save_blocked" and d["ref"], r.text
        assert d["params"]["category"] == {"t": "ref", "code": "safety.category.sexual"}
    assert c.get(N, headers=H).json()["script"] == "多用近景", "被拦不保存"
    gate._make_chat = lambda: (_ for _ in ()).throw(RuntimeError("down"))
    r = c.put(M, headers=H, json={"script": "一段没检查过的新文字"})
    assert r.status_code == 503 and r.json()["detail"]["code"] == "safety.unavailable", r.text
    gate._make_chat = classifier_chat
    print("2. 手改 ✓")

    # 3. 开关
    assert c.patch(N, headers=H, json={"enabled": False}).json()["enabled"] is False
    assert c.patch(M, headers=H, json={"enabled": False, "lang": "en"}).json()["enabled"] is False
    assert S.load(alice)["lang"] == "en"
    assert c.patch(N, headers=H, json={"enabled": True}).json()["enabled"] is True
    assert c.patch(M, headers=H, json={"enabled": True}).json()["enabled"] is True
    assert c.patch(N, headers=H, json={}).status_code == 422
    print("3. 开关 ✓")

    # 4. 建议：没有时采纳 409；采纳回到 auto；忽略只清建议
    r = c.post(N + "/suggestion/accept", headers=H)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "preference.no_suggestion", r.text
    S.update(alice, nid, lambda s: s.update(suggestion={"script": "新建议", "video": "新短句", "at": "2026-12-05T00:00:00+00:00"}))
    assert c.get(N, headers=H).json()["suggestion"]["script"] == "新建议"
    v = c.post(N + "/suggestion/accept", headers=H, json={"lang": "zh"}).json()
    assert (v["script"], v["video"], v["source"], v["suggestion"]) == ("新建议", "新短句", "auto", None), v
    S.update(alice, None, lambda s: s.update(suggestion={"script": "用户层建议", "at": "2026-12-05T00:00:00+00:00"}))
    v = c.post(M + "/suggestion/dismiss", headers=H).json()
    assert v["suggestion"] is None and v["script"].startswith("火山场景用远景")
    assert c.post(M + "/suggestion/dismiss", headers=H).status_code == 200, "没有建议时忽略照常返回"
    assert c.post(M + "/suggestion/accept", headers=H).status_code == 409
    print("4. 建议 ✓")

    # 5. last_error 过普通用户出口（旧代码归一），内部字段不外放
    S.update(alice, nid, lambda s: s.update(last_error={"code": "film.minimax.no_key", "params": {}}, last_error_at_count=1))
    v = c.get(N, headers=H).json()
    assert v["last_error_msg"]["code"] == "film.vendor.no_key" and v["last_error"] and not INTERNAL & set(v)
    print("5. 错误出口 ✓")

    # 6. 清空：作品层删线索、计数归 0、next_at 回到 100；用户层归 0、回到 30、抹掉各作品里的助手原话
    S.record_ask(alice, nid, "说过的话")
    S.update(alice, nid, lambda s: s.update(gen_count=137, next_at=200))
    v = c.post(N + "/clear", headers=H).json()
    assert (v["script"], v["video"], v["gen_count"], v["next_at"], v["signals"], v["last_error"]) == \
        ("", "", 0, 100, 0, None), v
    assert S.read_signals(alice, nid) == []
    S.record_ask(alice, nid, "清空用户层之前说的")
    S.update(alice, None, lambda s: s.update(gen_count=44, next_at=80))
    v = c.post(M + "/clear", headers=H).json()
    assert (v["script"], v["gen_count"], v["next_at"], v["signals"]) == ("", 0, 30, 0), v
    assert S.read_signals(alice, nid)[-1]["text"] == ""
    print("6. 清空 ✓")

    # 7. 删除小说：偏好目录一并删除，之后的写入不把目录建回来
    assert c.put(N, headers=H, json={"script": "要随小说一起删", "video": ""}).status_code == 200
    assert S._dir(alice, nid).exists()
    assert c.delete(f"/novels/{nid}", headers=H).status_code == 200
    assert not S._dir(alice, nid).exists() and c.get(N, headers=H).status_code == 404
    S.update(alice, nid, lambda s: s.update(gen_count=1))
    assert not S._dir(alice, nid).exists()
    print("7. 删除小说 ✓")

    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

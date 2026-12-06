#!/usr/bin/env python3
"""偏好存储：缺省状态、手改（截断、去占位符、内容检查）、开关、建议的采纳与忽略、视图、注入用读取、
线索的记录与合并、清空、并发。假分类器，临时数据目录。用法: python3 tests/server/test_preference_store.py"""
import copy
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
os.environ["STORYBOARD_SAFETY"] = "1"             # _noenv 设成了 0，这里要测保存时的内容检查

from fakes import FakeChat  # noqa: E402
from pipeline import preference as P  # noqa: E402
from pipeline.chat import ChatInvoker  # noqa: E402
from pipeline.config import Settings  # noqa: E402
from safety import gate  # noqa: E402
from server import novels, preference_store as S  # noqa: E402

DOC = json.loads((ROOT / "tests" / "real_text_yao" / "output_merged.json").read_text(encoding="utf-8"))
U = "a" * 12


def classifier_chat():
    """假分类器：文本里有「禁写」就拦，其余通过。"""
    def answer(messages):
        if "禁写" in messages[-1].content:
            return json.dumps({"blocked": True, "category": "sexual", "reason": "露骨"}, ensure_ascii=False)
        return json.dumps({"blocked": False, "category": None, "reason": ""})
    return ChatInvoker(Settings(api_key="k", transport_retries=0), chat=FakeChat(responses=[answer]))


def main() -> int:
    gate._make_chat = classifier_chat
    nid = novels.create_novel(U, "书")["id"]

    # 1. 缺省状态：读取不落盘
    u, n = S.load(U), S.load(U, nid)
    assert (u["enabled"], u["gen_count"], u["next_at"], u["script"], u["source"], u["suggestion"], u["lang"]) == \
        (True, 0, 30, "", "auto", None, "zh"), u
    assert "video" not in u and u["signals_since"] is None
    assert n["next_at"] == 100 and n["video"] == "" and "signals_since" not in n
    assert not S._state_path(U).exists() and not S._state_path(U, nid).exists()
    print("1. 缺省状态 ✓")

    # 2. 手改：截断、去占位符、不打码、过内容检查；source 置 manual、清空建议；被拦不保存
    s = S.put_text(U, nid, script="  火山场景用远景{ref:C01}" + "长" * 400, video="冷色调@图片1，慢推" + "长" * 200, lang="en")
    assert s["script"].startswith("火山场景用远景长") and len(s["script"]) == 300, s["script"][:20]
    assert s["video"].startswith("冷色调，慢推") and len(s["video"]) == 120
    assert s["source"] == "manual" and s["lang"] == "en" and s["updated_at"]
    assert S.load(U, nid)["script"] == s["script"], "已落盘"
    S.update(U, nid, lambda st: st.update(suggestion={"script": "建议", "video": "", "at": "x"}))
    assert S.put_text(U, nid, script="只改一段", video=s["video"])["suggestion"] is None
    for bad in ({"script": "这里有禁写内容", "video": "好"}, {"script": "好", "video": "禁写画面"}):
        try:
            S.put_text(U, nid, **bad)
            raise AssertionError("应当被拦")
        except gate.SafetyBlocked as e:
            assert e.code == "safety.blocked" and e.ref
    assert S.load(U, nid)["script"] == "只改一段", "被拦不保存"
    u = S.put_text(U, None, script="整体慢节奏", video="用户层没有这一段")
    assert u["script"] == "整体慢节奏" and "video" not in u and u["source"] == "manual"
    print("2. 手改 ✓")

    # 3. 建议：采纳覆盖正文并回到 auto；没有建议时采纳报错；忽略只清建议
    S.update(U, nid, lambda st: st.update(suggestion={"script": "新建议", "video": "新短句", "at": "x"}))
    s = S.accept(U, nid)
    assert (s["script"], s["video"], s["source"], s["suggestion"]) == ("新建议", "新短句", "auto", None)
    try:
        S.accept(U, nid)
        raise AssertionError("没有建议应当报错")
    except S.PreferenceError as e:
        assert e.code == "preference.no_suggestion"
    S.update(U, nid, lambda st: st.update(suggestion={"script": "再来", "video": "", "at": "x"}))
    s = S.dismiss(U, nid)
    assert s["suggestion"] is None and s["script"] == "新建议"
    assert S.dismiss(U, nid)["suggestion"] is None, "没有建议时照常返回"
    print("3. 建议 ✓")

    # 4. 开关、语言、注入用的读取
    assert S.scripts(U, nid) == ("整体慢节奏", "新建议") and S.video_phrase(U, nid) == "新短句"
    assert S.set_enabled(U, nid, False)["enabled"] is False
    assert S.scripts(U, nid) == ("整体慢节奏", "") and S.video_phrase(U, nid) == ""
    S.set_enabled(U, None, False)
    assert S.scripts(U, nid) == ("", "")
    S.set_enabled(U, nid, True)
    S.set_enabled(U, None, True)
    stamp = S._state_path(U).stat().st_mtime_ns
    S.set_lang(U, None, "zh")
    assert S._state_path(U).stat().st_mtime_ns == stamp, "语言没变不写盘"
    S.set_lang(U, None, "fr")
    assert S.load(U)["lang"] == "zh", "只收 zh / en"
    S.set_lang(U, None, "en")
    assert S.load(U)["lang"] == "en"
    print("4. 开关、语言、读取 ✓")

    # 5. 视图：不含内部字段；last_error 过出口（旧代码归一）；线索条数与是否够数
    S.update(U, nid, lambda st: st.update(last_error={"code": "film.minimax.no_key", "params": {}}, last_error_at_count=3))
    v = S.view(U, nid)
    assert not {"last_error_at_count", "epoch", "signals_since"} & set(v), sorted(v)
    assert v["last_error_msg"]["code"] == "film.vendor.no_key" and v["last_error"], v
    assert (v["signals"], v["enough"]) == (0, False)
    assert S.view(U)["last_error"] is None and S.view(U)["last_error_msg"] is None
    S.update(U, nid, lambda st: st.update(last_error=None, last_error_at_count=None))
    print("5. 视图 ✓")

    # 6. 作品删了：不把目录建回来
    gone = novels.create_novel(U, "要删的书")["id"]
    S.put_text(U, gone, script="x", video="")
    assert S._dir(U, gone).exists()
    novels.delete_novel(U, gone)
    S.update(U, gone, lambda st: st.update(gen_count=5))
    assert not S._dir(U, gone).exists() and S.load(U, gone)["gen_count"] == 0
    print("6. 删除小说 ✓")

    # 7. 并发：读改写在锁内串行；一方卡在 fn 里时另一方等着，不丢更新
    S.update(U, None, lambda st: st.update(gen_count=0))
    inside, release, done = threading.Event(), threading.Event(), threading.Event()

    def slow(st):
        inside.set()
        assert release.wait(5)
        st["gen_count"] += 1

    def fast():
        S.update(U, None, lambda st: st.update(gen_count=st["gen_count"] + 10))
        done.set()
    t1 = threading.Thread(target=lambda: S.update(U, None, slow))
    t1.start()
    assert inside.wait(5)
    t2 = threading.Thread(target=fast)
    t2.start()
    assert not done.wait(0.2), "锁被占着，另一个更新要等"
    release.set()
    t1.join(5)
    t2.join(5)
    assert done.is_set() and S.load(U)["gen_count"] == 11, S.load(U)["gen_count"]
    try:
        S.update(U, None, lambda st: (st.update(gen_count=99), (_ for _ in ()).throw(RuntimeError("x"))))
    except RuntimeError:
        pass
    assert S.load(U)["gen_count"] == 11, "fn 抛异常不保存"
    print("7. 并发 ✓")

    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

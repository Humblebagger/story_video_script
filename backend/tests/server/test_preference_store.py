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
            assert e.code == "preference.save_blocked" and e.ref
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

    # 7. 镜头改动线索：手改一条、只含变化字段；10 分钟内同一字段合并；改回原值等于没改；超时另起一条
    clock = {"t": 1000.0}
    S._now = lambda: clock["t"]
    first = DOC["episodes"][0]["shots"][0]
    sid, size0, dur0 = first["id"], first["shot_size"], first["duration_sec"]

    def edited(base, **fields):
        d = copy.deepcopy(base)
        d["episodes"][0]["shots"][0].update(fields)
        return d

    d1 = edited(DOC, shot_size="close_up")
    assert S.record_shot_edits(U, nid, "c1", "v1", DOC, d1) == 1
    rows = S.read_signals(U, nid)
    assert len(rows) == 1 and (rows[0]["kind"], rows[0]["source"], rows[0]["shot_id"]) == ("shot_edit", "manual", sid)
    assert rows[0]["changes"] == {"shot_size": [size0, "close_up"]} and "tool_call_id" not in rows[0]
    assert (rows[0]["cid"], rows[0]["vid"], rows[0]["ts"]) == ("c1", "v1", 1000.0) and rows[0]["at"]
    assert S.record_shot_edits(U, nid, "c1", "v1", d1, d1) == 0, "没有变化不记"
    clock["t"] += 300
    d2 = edited(d1, shot_size="medium", duration_sec=9)
    assert S.record_shot_edits(U, nid, "c1", "v1", d1, d2) == 1, "景别并进上一条，时长是新字段另记一条"
    rows = S.read_signals(U, nid)
    assert [r["changes"] for r in rows] == [{"shot_size": [size0, "medium"]}, {"duration_sec": [dur0, 9]}], rows
    clock["t"] += 60
    d3 = edited(d2, shot_size=size0)
    assert S.record_shot_edits(U, nid, "c1", "v1", d2, d3) == 0
    assert [r["changes"] for r in S.read_signals(U, nid)] == [{"duration_sec": [dur0, 9]}], "改回原值：那条去空后删掉"
    clock["t"] += 601
    d4 = edited(d3, duration_sec=4)
    S.record_shot_edits(U, nid, "c1", "v1", d3, d4)
    assert [r["changes"] for r in S.read_signals(U, nid)] == [{"duration_sec": [dur0, 9]}, {"duration_sec": [9, 4]}]
    S.record_shot_edits(U, nid, "c1", "v9", d3, d4)
    assert len(S.read_signals(U, nid)) == 3, "别的版本不合并"
    print("7. 手改线索与合并 ✓")

    # 8. 助手改带 tool_call_id、不合并；撤销不记，并删去被撤销的那一条
    d5 = edited(d4, atmosphere="冷雾")
    assert S.record_shot_edits(U, nid, "c1", "v1", d4, d5, "assistant", "tc1") == 1
    d6 = edited(d5, atmosphere="暖光")
    S.record_shot_edits(U, nid, "c1", "v1", d5, d6, "assistant", "tc2")
    rows = S.read_signals(U, nid)
    assert [r.get("tool_call_id") for r in rows[-2:]] == ["tc1", "tc2"] and rows[-1]["source"] == "assistant"
    n = len(rows)
    assert S.record_shot_edits(U, nid, "c1", "v1", d6, d5, "undo", "tc2") == 0
    rows = S.read_signals(U, nid)
    assert len(rows) == n - 1 and all(r.get("tool_call_id") != "tc2" for r in rows)
    assert S.record_shot_edits(U, nid, "c1", "v1", d5, d4, "undo", "nope") == 0 and len(S.read_signals(U, nid)) == n - 1
    clock["t"] += 1
    S.record_shot_edits(U, nid, "c1", "v1", d5, edited(d5, atmosphere="手改的氛围"))
    last = S.read_signals(U, nid)[-1]
    assert last["source"] == "manual" and last["changes"] == {"atmosphere": ["冷雾", "手改的氛围"]}, "手改不并进助手的记录"
    print("8. 助手改与撤销 ✓")

    # 9. 采用、选片、助手原话
    S.record_adopt(U, nid, "c1", "v2", 3, DOC)
    a, st = S.read_signals(U, nid)[-2:]
    assert (a["kind"], a["vid"], a["versions"]) == ("version_adopt", "v2", 3)
    assert st["kind"] == "adopted_stats" and st["shots"] == sum(len(e["shots"]) for e in DOC["episodes"]) and st["shot_size"]
    ok = {"state": "succeeded"}
    item = {"id": "E01-C01", "chosen": 2,
            "attempts": [ok, {"state": "failed"}, ok, {"state": "cancelled"}, {**ok, "free_id": "F01"}]}
    S.record_take(U, nid, "c1", "v1", item)
    t = S.read_signals(U, nid)[-1]
    assert (t["kind"], t["item_id"], t["takes"], t["picked"]) == ("take_chosen", "E01-C01", 2, 2), t
    n = len(S.read_signals(U, nid))
    S.record_take(U, nid, "c1", "v1", {**item, "attempts": [ok, {"state": "failed"}], "chosen": 0})   # 只有一次成功
    S.record_take(U, nid, "c1", "v1", {**item, "chosen": 4})                                           # 选的是自由节点交付来的副本
    assert len(S.read_signals(U, nid)) == n
    S.record_ask(U, nid, "  多用近景" + "啊" * 300)
    q = S.read_signals(U, nid)[-1]
    assert q["kind"] == "assistant_ask" and len(q["text"]) == 200 and q["text"].startswith("多用近景")
    S.set_enabled(U, None, False)
    S.set_enabled(U, nid, False)
    n = len(S.read_signals(U, nid))
    S.record_ask(U, nid, "两层都关了")
    assert len(S.read_signals(U, nid)) == n, "两层都关闭时不记原话"
    S.set_enabled(U, nid, True)
    S.record_ask(U, nid, "开着一层就记")
    assert len(S.read_signals(U, nid)) == n + 1
    S.set_enabled(U, None, True)
    v = S.view(U, nid)
    assert v["signals"] == P.user_actions(S.read_signals(U, nid)) >= 5 and v["enough"]
    print("9. 采用、选片、助手原话 ✓")

    # 10. 用户层线索与两种清空
    nid2 = novels.create_novel(U, "第二本")["id"]
    S.record_ask(U, nid2, "第二本里说的话")
    us = S.user_signals(U)
    assert {r["nid"] for r in us} == {nid, nid2} and [r["ts"] for r in us] == sorted(r["ts"] for r in us)
    assert S.view(U)["signals"] == P.user_actions(us)
    S.update(U, nid, lambda s: s.update(gen_count=137, next_at=200, last_error_at_count=130,
                                        suggestion={"script": "s", "video": "", "at": "x"},
                                        last_error={"code": "preference.failed", "params": {}}))
    epoch = S.load(U, nid)["epoch"]
    c = S.clear(U, nid)
    assert (c["script"], c["video"], c["suggestion"], c["gen_count"], c["next_at"], c["source"], c["last_error"]) == \
        ("", "", None, 0, 100, "auto", None), c
    assert c["epoch"] == epoch + 1 and c["enabled"] is True and c["last_error_at_count"] is None
    assert S.read_signals(U, nid) == [] and not S.signals_path(U, nid).exists(), "作品层清空删除线索"
    S.record_ask(U, nid, "清空之前说的")
    S.record_take(U, nid, "c1", "v1", item)
    S.update(U, None, lambda s: s.update(gen_count=44, next_at=80, script="旧"))
    clock["t"] += 10
    c = S.clear(U)
    assert (c["script"], c["gen_count"], c["next_at"], c["signals_since"]) == ("", 0, 30, clock["t"]), c
    asks = [r for d in (nid, nid2) for r in S.read_signals(U, d) if r["kind"] == "assistant_ask"]
    assert asks and all(r["text"] == "" for r in asks), "各作品里的助手原话被抹掉"
    assert any(r["kind"] == "take_chosen" for r in S.read_signals(U, nid)), "其余结构化字段保留"
    assert S.user_signals(U) == [], "之后的整理不读清空之前的线索"
    clock["t"] += 1
    S.record_ask(U, nid2, "清空之后说的")
    assert [r["text"] for r in S.user_signals(U)] == ["清空之后说的"]
    print("10. 用户层线索与清空 ✓")

    # 11. 并发：追加写与清空同时进行不出错、没有半行
    errors, start = [], threading.Event()

    def writer(i):
        start.wait()
        try:
            for k in range(40):
                S.record_ask(U, nid2, f"并发 {i}-{k}")
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    def clearer():
        start.wait()
        try:
            for _ in range(10):
                S.clear(U, nid2)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)] + [threading.Thread(target=clearer)]
    for th in threads:
        th.start()
    start.set()
    for th in threads:
        th.join(20)
    assert not errors and not any(th.is_alive() for th in threads), errors
    path = S.signals_path(U, nid2)
    raw = path.read_text(encoding="utf-8") if path.exists() else ""
    assert all(json.loads(line)["kind"] == "assistant_ask" for line in raw.splitlines())
    print("11. 并发 ✓")

    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

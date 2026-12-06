#!/usr/bin/env python3
"""偏好记忆的纯函数：镜头改动线索、采用版统计、触发条件与推进、文字清理、整理调用。
用法: python3 tests/pipeline/test_preference.py"""
import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakes import FakeChat  # noqa: E402
from langchain_core.messages import HumanMessage, SystemMessage  # noqa: E402
from pipeline import preference as P  # noqa: E402
from pipeline.chat import ChatInvoker  # noqa: E402
from pipeline.config import Settings  # noqa: E402

DOC = json.loads((ROOT / "tests" / "real_text_yao" / "output_merged.json").read_text(encoding="utf-8"))


def chat_of(*responses):
    fake = FakeChat(responses=list(responses))
    return ChatInvoker(Settings(api_key="k", transport_retries=0), chat=fake), fake


def sent(fake, kind):
    return [m for m in fake.requests[0]["messages"] if isinstance(m, kind)][0].content


def main() -> int:
    # 1. 镜头改动：按 id 配对，只留变化字段；自由文字截 40 字；不在名单里的字段（action）不记
    new = copy.deepcopy(DOC)
    s0, s1 = new["episodes"][0]["shots"][0], new["episodes"][0]["shots"][1]
    o0, o1 = DOC["episodes"][0]["shots"][0], DOC["episodes"][0]["shots"][1]
    s0["shot_size"] = "close_up"
    s0["camera"]["movement"] = "push_in"
    s0["atmosphere"] = "雾" * 60
    s0["action"] = "不在记录范围内的字段"
    s1["duration_sec"] = o1["duration_sec"] + 1
    ch = P.shot_changes(DOC, new)
    assert set(ch) == {s0["id"], s1["id"]}, ch
    assert ch[s0["id"]] == {"shot_size": [o0["shot_size"], "close_up"],
                            "camera.movement": [o0["camera"]["movement"], "push_in"],
                            "atmosphere": [o0["atmosphere"][:40], "雾" * 40]}, ch[s0["id"]]
    assert ch[s1["id"]] == {"duration_sec": [o1["duration_sec"], o1["duration_sec"] + 1]}
    assert P.shot_changes(DOC, DOC) == {} and P.shot_changes({}, DOC) == {} and P.shot_changes(DOC, {}) == {}
    # 这一集镜头有增减（新增、删除、拆分）：新镜头不记，这一集不记时长，其余字段照记
    reshaped = copy.deepcopy(DOC)
    shots = reshaped["episodes"][0]["shots"]
    extra = copy.deepcopy(shots[0])
    extra["id"] = "E01-SH999"
    shots.insert(1, extra)
    shots[0]["duration_sec"] = 2
    shots[0]["shot_size"] = "wide"
    del reshaped["episodes"][1]["shots"][0]
    ch = P.shot_changes(DOC, reshaped)
    assert ch == {shots[0]["id"]: {"shot_size": [o0["shot_size"], "wide"]}}, ch
    print("1. 镜头改动 ✓")

    # 2. 采用版统计：占比从高到低、合计约为 1、平均时长
    st = P.adopted_stats(DOC)
    total = sum(len(e["shots"]) for e in DOC["episodes"])
    assert st["shots"] == total and abs(sum(st["shot_size"].values()) - 1) < 0.06 and st["avg_duration"] > 0, st
    assert list(st["shot_size"].values()) == sorted(st["shot_size"].values(), reverse=True)
    assert set(st["movement"]) <= {"static", "push_in", "pull_out", "pan", "tilt", "track", "follow", "orbit",
                                   "crane", "handheld", "zoom"}
    assert P.adopted_stats({}) == {"shots": 0, "shot_size": {}, "movement": {}, "avg_duration": 0.0}
    print("2. 采用版统计 ✓")

    # 3. 触发条件与推进
    assert (P.FIRST_AT, P.STEP) == ({"novel": 100, "user": 30}, {"novel": 100, "user": 50})
    assert (P.MIN_USER_ACTIONS, P.RETRY_AFTER, P.SIGNALS_MAX) == (5, 10, 400)
    base = {"enabled": True, "gen_count": 100, "next_at": 100, "last_error_at_count": None}
    assert P.due(base, 5) and not P.due(base, 4), "线索不够不触发"
    assert not P.due({**base, "gen_count": 99}, 9) and not P.due({**base, "enabled": False}, 9)
    assert not P.due({**base, "gen_count": 109, "last_error_at_count": 100}, 9), "失败后 10 次内不重试"
    assert P.due({**base, "gen_count": 110, "last_error_at_count": 100}, 9)
    assert P.next_after(P.NOVEL, 100, 100) == 200 and P.next_after(P.NOVEL, 200, 200) == 300
    assert P.next_after(P.USER, 30, 30) == 80 and P.next_after(P.USER, 80, 80) == 130
    assert P.next_after(P.NOVEL, 100, 250) == 300, "计数越过好几格：推进到大于当前计数的下一格"
    rows = [{"kind": "shot_edit"}, {"kind": "take_chosen"}, {"kind": "assistant_ask", "text": "x"},
            {"kind": "assistant_ask", "text": ""}, {"kind": "adopted_stats"}, {"kind": "version_adopt"}]
    assert P.user_actions(rows) == 3, "只数用户动作；被抹掉原话的不算"
    print("3. 触发条件与推进 ✓")

    # 4. 文字清理：去占位符、去首尾空白、截断；不做厂商名打码
    assert P.clean_text("  火山口{ref:C01}远景@图片1 参考图2  ", 300) == "火山口远景"
    assert len(P.clean_text("字" * 500, 120)) == 120 and P.clean_text(None, 10) == ""
    print("4. 文字清理 ✓")

    # 5. 作品层整理：输出截断、去占位符、不打码（「火山」原样）；提示词带语言、说明 adopted_stats 分量低、不许写服务商名
    good = json.dumps({"script": "偏好近景与推镜；火山场景用远景{ref:C01}", "video": "冷色调，慢推@图片1" + "长" * 200},
                      ensure_ascii=False)
    signals = [{"kind": "shot_edit", "shot_id": "E01-SH001", "changes": {"shot_size": ["wide", "close_up"]},
                "ts": 1.0, "vid": "v1", "cid": "c1", "tool_call_id": "t1"}] * 3
    chat, fake = chat_of(good)
    out = P.summarize_novel(chat, signals, {"script": "旧偏好", "video": ""}, "en")
    assert out["script"] == "偏好近景与推镜；火山场景用远景", out
    assert len(out["video"]) == 120 and out["video"].startswith("冷色调，慢推长") and "@图片" not in out["video"]
    sys_text, human = sent(fake, SystemMessage), sent(fake, HumanMessage)
    assert "English" in sys_text and "adopted_stats" in sys_text and "分量低于" in sys_text and "服务商" in sys_text
    assert "旧偏好" in human and "close_up" in human and "tool_call_id" not in human and '"ts"' not in human
    assert len(fake.requests) == 1, "一次调用"
    # 超过 400 条取最近 400 条；语言缺省中文
    many = [{"kind": "take_chosen", "takes": 2, "picked": i} for i in range(450)]
    chat, fake = chat_of(good)
    P.summarize_novel(chat, many, {}, "zh")
    human = sent(fake, HumanMessage)
    assert '"picked": 49}' not in human and '"picked": 50}' in human and '"picked": 449}' in human
    assert "简体中文" in sent(fake, SystemMessage)
    print("5. 作品层整理 ✓")

    # 6. 用户层整理：只出 script；带上各作品现有偏好与上一版
    chat, fake = chat_of(json.dumps({"script": "整体偏好慢节奏" + "长" * 400}, ensure_ascii=False))
    out = P.summarize_user(chat, signals, ["作品甲的偏好"], {"script": "上一版用户偏好"}, "zh")
    assert set(out) == {"script"} and len(out["script"]) == 300
    human = sent(fake, HumanMessage)
    assert "作品甲的偏好" in human and "上一版用户偏好" in human and "close_up" in human
    print("6. 用户层整理 ✓")

    # 7. 非法输出一律 ValueError（调用方记 last_error）
    for bad in ("不是 JSON", json.dumps({"script": ["x"]}), json.dumps({"script": ""}), "[1]",
                json.dumps({"script": "好", "video": 3})):
        chat, _ = chat_of(bad)
        try:
            P.summarize_novel(chat, signals, {}, "zh")
        except ValueError:
            continue
        raise AssertionError(f"应当报错：{bad}")
    chat, _ = chat_of(json.dumps({"script": "  "}))
    try:
        P.summarize_user(chat, signals, [], {}, "zh")
        raise AssertionError("空的 script 应当报错")
    except ValueError:
        pass
    print("7. 非法输出 ✓")

    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

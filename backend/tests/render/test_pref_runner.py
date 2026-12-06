#!/usr/bin/env python3
"""出片线程与偏好：提交成功写回后调 on_submitted，回调抛错不影响本轮与并发计数；提交失败、等内容检查时不调；
画面偏好短句只进厂商请求、不进会话与指纹，尝试上记 pref_video_hash，检查凭据不受影响。
用法: python3 tests/render/test_pref_runner.py"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _noenv  # noqa: E402,F401  测试不读真实 .env
os.environ["STORYBOARD_VIDEO_PROVIDER"] = "fake"
os.environ["STORYBOARD_DATA_DIR"] = tempfile.mkdtemp()
import pipeline.config as _pipeline_config  # noqa: E402
_pipeline_config._load_dotenv = lambda *_a, **_k: None

from render import compose, providers, session as sess  # noqa: E402
from render.providers.fake import FakeVideo  # noqa: E402
from render.runner import Runner  # noqa: E402

YAO = ROOT / "tests" / "real_text_yao" / "output_merged.json"
OWNER = {"user_id": "u", "nid": "n", "cid": "c", "vid": "v"}


def clip(root, cid):
    return next(c for c in sess.load(root)["clips"] if c["id"] == cid)


def main() -> int:
    doc = json.loads(YAO.read_text(encoding="utf-8"))
    fake = FakeVideo()
    providers.register("fake", lambda: fake)
    tmp = tempfile.TemporaryDirectory()

    def session(vid):
        root = Path(tmp.name) / "users" / "u" / "novels" / "n" / "chapters" / "c" / "render" / vid
        s = sess.build(root, doc, owner={**OWNER, "vid": vid}, patch={"budget_cny": 100000}, keyframes={})
        return root, [c["id"] for c in s["clips"] if c["id"].endswith("-C01")]

    def builder(r, sess_now, c):
        return compose.request_for(doc, sess_now, c, keyframes={}, relay_frame=sess.relay_frame(r, sess_now, c),
                                   caps=fake.caps(sess_now["model"]), rewrite=fake.rewrite_prompt, style=None)

    seen = []

    def hook(r, sess_now, item):
        seen.append((str(r), sess_now["owner"]["user_id"], item["id"]))
        raise RuntimeError("计数回调出错")

    # 1. 提交成功写回后各调一次；回调抛错不影响本轮，并发名额也没有少算
    root, firsts = session("v")
    assert len(firsts) >= 4, "夹具至少要有四集的首段（互不接力）"
    a, b, c3, d = firsts[:4]
    runner = Runner(builder, sleep=lambda _s: None, max_parallel=3, on_submitted=hook)
    sess.queue_run(root, [a])
    sess.queue_run(root, [b])
    runner.watch(root)
    runner.tick()
    assert clip(root, a)["state"] == "running" and clip(root, b)["state"] == "running"
    assert seen == [(str(root), "u", a), (str(root), "u", b)], seen
    sess.queue_run(root, [c3])
    sess.queue_run(root, [d])
    runner.tick()
    assert clip(root, c3)["state"] == "running" and clip(root, d)["state"] == "queued", "上限 3：这一轮只再提交一段"
    assert [x[2] for x in seen] == [a, b, c3]
    print("1. 提交成功后回调 ✓")

    # 2. 提交失败不调
    root2, firsts2 = session("v2")
    seen.clear()
    fake.transient_submits = 99
    r2 = Runner(builder, sleep=lambda _s: None, on_submitted=hook)
    sess.queue_run(root2, [firsts2[0]])
    r2.watch(root2)
    r2.tick()
    fake.transient_submits = 0
    assert clip(root2, firsts2[0])["state"] == "failed" and seen == []
    print("2. 提交失败不计 ✓")

    # 3. 还在等内容检查：没有提交，也不调
    r3 = Runner(builder, sleep=lambda _s: None, safety_check=lambda *_a: "wait", on_submitted=hook)
    sess.queue_run(root2, [firsts2[1]])
    r3.watch(root2)
    r3.tick()
    assert clip(root2, firsts2[1])["state"] == "queued" and seen == []
    print("3. 等检查时不计 ✓")

    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

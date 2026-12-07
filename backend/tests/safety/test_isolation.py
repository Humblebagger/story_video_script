#!/usr/bin/env python3
"""测试隔离：测试进程里 safety.gate 缺省的分类 chat 是会抛错的假对象，绝不构造真实客户端。
没有脚本化假模型的检查（STORYBOARD_SAFETY=1 且缺省工厂）只会得到「暂时无法检查」。
用法: python3 tests/safety/test_isolation.py"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _noenv  # noqa: E402,F401

_TMP = tempfile.TemporaryDirectory()
os.environ["STORYBOARD_DATA_DIR"] = _TMP.name
os.environ["STORYBOARD_SAFETY"] = "1"

from pipeline.chat import ChatInvoker  # noqa: E402
from safety import classifier, gate  # noqa: E402


def main() -> int:
    chat = gate._make_chat()
    assert not isinstance(chat, ChatInvoker), "缺省分类 chat 不得是真实客户端"
    assert chat.usage_totals() == {} or not chat.usage_totals().get("calls")
    try:
        chat.invoke([])
    except Exception as e:  # noqa: BLE001
        assert "测试" in str(e), e
    else:
        raise AssertionError("假 chat 必须抛错")
    assert not isinstance(classifier.make_chat(), ChatInvoker), "classifier.make_chat 也被换掉"
    print("1. 缺省 chat 是假对象 ✓")

    try:
        gate.check_sync("没有脚本化模型的普通文本。", {"stage": "convert", "user_id": "u1", "novel_id": "n1"})
    except gate.SafetyUnavailable:
        pass
    else:
        raise AssertionError("缺省工厂下检查应不可用，而不是放行")
    print("2. 缺省工厂下检查不放行 ✓")
    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

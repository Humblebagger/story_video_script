"""偏好的计数与整理任务（spec docs/specs/2026-11-22-preference-memory-design.md §3、§4）。

bump() 在章节转换进入执行、视频段或自由节点提交成功写回后各调一次：作品层与用户层各 +1。
满数、开着、离上次失败够远、用户动作够数时，把整理交给专用线程池（单线程，不占转换的线程池）。
同一层同一对象同时只跑一个。整理成功写入后才推进 next_at；失败只记 last_error。
"""
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Optional

from pipeline import preference as P
from pipeline.chat import ChatInvoker
from pipeline.config import load_settings
from safety import gate as safety_gate
from server import error_refs, preference_store as store, usage
from server.messages import msg
from server.store import now_iso

log = logging.getLogger("server.preference")

_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="preference")
_running: set = set()          # 正在排队或整理中的 (用户, 作品或 None)
_rlock = threading.Lock()


def _make_chat():
    """整理用的模型调用（测试替换成包着 FakeChat 的 ChatInvoker）。"""
    return ChatInvoker(replace(load_settings(), thinking="disabled"))


def _submit(fn, *args) -> None:
    """交给专用线程池（测试替换成同步执行）。"""
    _pool.submit(fn, *args)


def _signals(uid: str, nid: Optional[str]) -> list:
    return store.read_signals(uid, nid) if nid else store.user_signals(uid)


def bump(uid: str, nid: str) -> None:
    """一次生成：作品层与用户层各 +1，够条件就排整理任务。任何异常都只记日志（计数不能影响转换与出片）。"""
    try:
        for layer_nid in (nid, None):
            state = store.update(uid, layer_nid, lambda s: s.update(gen_count=int(s.get("gen_count") or 0) + 1))
            _maybe_start(uid, layer_nid, state)
    except Exception as e:  # noqa: BLE001
        log.warning("偏好计数失败 %s", type(e).__name__)  # i18n: internal


def _maybe_start(uid: str, nid: Optional[str], state: dict) -> bool:
    if not state.get("enabled", True) or int(state.get("gen_count") or 0) < int(state.get("next_at") or 0):
        return False                    # 没到数或关着：不用读线索
    if not P.due(state, P.user_actions(_signals(uid, nid))):
        return False
    key = (uid, nid)
    with _rlock:
        if key in _running:
            return False
        _running.add(key)
    try:
        _submit(_run, uid, nid)
    except Exception:
        with _rlock:
            _running.discard(key)
        raise
    return True


def _run(uid: str, nid: Optional[str]) -> None:
    """整理一次。开始时再判断一遍（排队期间可能被关掉或清空）。"""
    layer = P.NOVEL if nid else P.USER
    chat, ok, epoch = None, False, None
    try:
        state = store.load(uid, nid)
        epoch = int(state.get("epoch") or 0)           # 读到状态就取代数：之后任何一步失败都能按失败写回
        signals = _signals(uid, nid)
        if not P.due(state, P.user_actions(signals)):
            return
        lang = state.get("lang") or "zh"
        prev = {"script": state.get("script") or "", "video": state.get("video") or ""}
        chat = _make_chat()
        if nid:
            out = P.summarize_novel(chat, signals, prev, lang)
        else:
            out = P.summarize_user(chat, signals, store.novel_scripts(uid), prev, lang)
        ok = True
        ctx = {"stage": "preference", "user_id": uid, "novel_id": nid}
        for text in out.values():
            if text:
                safety_gate.check_sync(text, ctx)      # 被拦抛 SafetyBlocked：这次结果丢弃
        _apply(uid, nid, layer, epoch, out)
    except Exception as e:  # noqa: BLE001
        _fail(uid, nid, e, epoch)
    finally:
        if chat is not None:
            _record_usage(uid, nid, chat, ok)
        with _rlock:
            _running.discard((uid, nid))


def _apply(uid: str, nid: Optional[str], layer: str, epoch: int, out: dict) -> None:
    def fn(state: dict) -> None:
        if int(state.get("epoch") or 0) != epoch:
            return                                     # 整理期间用户清空了：结果作废
        if state.get("source") == "manual":
            state["suggestion"] = {**out, "at": now_iso()}
        else:
            state.update(out, suggestion=None, updated_at=now_iso())
        state.update(next_at=P.next_after(layer, int(state["next_at"]), int(state["gen_count"])),
                     last_error=None, last_error_at_count=None)
    store.update(uid, nid, fn)


def _fail(uid: str, nid: Optional[str], e: BaseException, epoch: Optional[int]) -> None:
    """失败只记在状态上：消息对象（带代码），至少再过 RETRY_AFTER 次生成才重试。
    epoch 是任务开始时的代数；写之前确认没变（整理期间用户清空了就不写，只记日志）。epoch 为 None（还没读到状态就失败）不写。"""
    if isinstance(e, ValueError) and not getattr(e, "code", None):
        m = msg("preference.bad_output")               # 模型输出不是合法的 JSON 对象
    elif error_refs.expected(e):
        m = e.as_msg()                                 # 内容检查拦截、已映射的模型服务错误等
    else:
        m = error_refs.unexpected(e, "preference.failed", user_id=uid, where=f"preference {nid or 'user'}")
    if epoch is None:
        log.warning("偏好整理在读取状态前失败 %s", type(e).__name__)  # i18n: internal
        return

    def fn(s: dict) -> None:
        if int(s.get("epoch") or 0) != epoch:
            log.info("偏好整理失败但期间已清空，错误不写入 %s", type(e).__name__)  # i18n: internal
            return
        s.update(last_error=m, last_error_at_count=int(s.get("gen_count") or 0))
    try:
        store.update(uid, nid, fn)
    except Exception as e2:  # noqa: BLE001
        log.warning("偏好失败状态写入失败 %s", type(e2).__name__)  # i18n: internal


def _record_usage(uid: str, nid: Optional[str], chat, ok: bool) -> None:
    try:
        totals = chat.usage_totals()
        if totals.get("calls"):
            usage.record(user_id=uid, purpose="preference", model=load_settings().model,
                         usage=totals, ok=ok, novel_id=nid)
    except Exception as e:  # noqa: BLE001  落账失败不能影响整理
        log.warning("偏好整理落账失败 %s", type(e).__name__)  # i18n: internal

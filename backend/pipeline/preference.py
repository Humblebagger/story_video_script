"""两层偏好记忆的纯函数（spec docs/specs/2026-11-22-preference-memory-design.md §2–§4）。

不碰存储：镜头改动线索怎么从改前改后的分镜里算出来、采用版的统计、什么时候该整理、
整理成功后计数推进到哪、偏好文字入库前怎么清理，以及把线索整理成偏好文字的一次小调用。
"""
import json
from collections import Counter
from typing import List

from langchain_core.messages import HumanMessage, SystemMessage

from .chat import extract_json
from render.compose import strip_placeholders

NOVEL, USER = "novel", "user"
FIRST_AT = {NOVEL: 100, USER: 30}      # 首次整理的生成次数
STEP = {NOVEL: 100, USER: 50}          # 之后每隔多少次
MIN_USER_ACTIONS = 5                   # 用户动作不足这么多条不整理
RETRY_AFTER = 10                       # 整理失败后至少再过这么多次生成才重试
SIGNALS_MAX = 400                      # 一次整理最多读最近多少条线索
SCRIPT_MAX, VIDEO_MAX = 300, 120
FREE_MAX, ASK_MAX = 40, 200            # 自由文字字段、助手原话的截断长度
MERGE_WINDOW_SEC = 600                 # 同一镜头同一字段的连续手改，多久之内合并成一条
USER_ACTION_KINDS = ("shot_edit", "take_chosen", "assistant_ask")
_PLAIN = ("duration_sec", "shot_size", "time_of_day", "transition_out")
_FREE = ("weather", "atmosphere")


def clean_text(text, limit: int) -> str:
    """偏好文字入库前：去掉参考图占位符、去首尾空白、截断。按用户内容处理，不做厂商名打码。"""
    return strip_placeholders(str(text or "")).strip()[:limit]


def _short(v):
    return v[:FREE_MAX] if isinstance(v, str) else v


def _fields(shot: dict) -> dict:
    out = {k: shot.get(k) for k in _PLAIN + _FREE}
    cam = shot.get("camera") if isinstance(shot.get("camera"), dict) else {}
    out.update({f"camera.{k}": v for k, v in cam.items()})
    return out


def _shots(doc) -> List[dict]:
    return [s for ep in (doc or {}).get("episodes") or [] for s in ep.get("shots") or [] if isinstance(s, dict)]


def shot_changes(before: dict, after: dict) -> dict:
    """{镜头 id: {字段: [旧值, 新值]}}：按镜头 id 配对，只留变化的字段（自由文字截断）。
    新增、删除的镜头不记；一集里镜头 id 有增减（含拆分、合并）时，这一集不记时长的变化。"""
    old_eps = {ep.get("id"): ep for ep in (before or {}).get("episodes") or []}
    out: dict = {}
    for ep in (after or {}).get("episodes") or []:
        prev_ep = old_eps.get(ep.get("id"))
        if prev_ep is None:
            continue
        old = {s.get("id"): s for s in prev_ep.get("shots") or [] if isinstance(s, dict)}
        cur = [s for s in ep.get("shots") or [] if isinstance(s, dict)]
        reshaped = set(old) != {s.get("id") for s in cur}
        for s in cur:
            prev = old.get(s.get("id"))
            if prev is None:
                continue
            a, b = _fields(prev), _fields(s)
            diff = {k: [_short(a.get(k)), _short(b.get(k))] for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)}
            if reshaped:
                diff.pop("duration_sec", None)
            if diff:
                out[s["id"]] = diff
    return out


def adopted_stats(doc: dict) -> dict:
    """采用版的景别占比、运镜占比（从高到低）与平均时长。"""
    shots = _shots(doc)
    n = len(shots)
    if not n:
        return {"shots": 0, "shot_size": {}, "movement": {}, "avg_duration": 0.0}

    def share(values) -> dict:
        return {k: round(v / n, 2) for k, v in Counter(x for x in values if x).most_common()}

    return {"shots": n, "shot_size": share(s.get("shot_size") for s in shots),
            "movement": share((s.get("camera") or {}).get("movement") for s in shots),
            "avg_duration": round(sum(float(s.get("duration_sec") or 0) for s in shots) / n, 2)}


def user_actions(signals) -> int:
    """线索里的用户动作条数（改镜头、选片、对助手说的话）；原话已被抹掉的不算。"""
    return sum(1 for r in signals if r.get("kind") in USER_ACTION_KINDS
               and not (r.get("kind") == "assistant_ask" and not r.get("text")))


def due(state: dict, actions: int) -> bool:
    """该不该整理：开着、计数到了、离上次失败够远、用户动作够数。"""
    count = int(state.get("gen_count") or 0)
    if not state.get("enabled", True) or count < int(state.get("next_at") or 0):
        return False
    failed_at = state.get("last_error_at_count")
    if failed_at is not None and count - int(failed_at) < RETRY_AFTER:
        return False
    return actions >= MIN_USER_ACTIONS


def next_after(layer: str, next_at: int, gen_count: int) -> int:
    """整理成功后的下一个触发点：沿固定网格推进到大于当前计数的下一格。"""
    n = next_at + STEP[layer]
    while n <= gen_count:
        n += STEP[layer]
    return n

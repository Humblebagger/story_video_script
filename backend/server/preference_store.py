"""两层偏好的存储（spec docs/specs/2026-11-22-preference-memory-design.md §2、§5、§7）。

作品层：users/<uid>/novels/<nid>/preference/state.json 与 signals.jsonl（删小说时随目录一起删）；
用户层：users/<uid>/preference.json。nid 为 None 表示用户层。
一把模块级锁管全部读改写、追加和清空；状态文件原子写；线索追加沿用 usage.ensure_line_start。
不导入 server.novels（它反过来要读这里的偏好）：路径自己拼，作品是否还在只看 novel.json。
"""
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Optional

from pipeline import preference as P
from safety import gate as safety_gate
from server import public
from server.auth import user_dir
from server.messages import UserError, msg, ref, with_ref
from server.store import now_iso
from server.usage import ensure_line_start

_lock = threading.RLock()
_ID_RE = re.compile(r"^[0-9a-zA-Z_-]{1,64}$")
_now = time.time                      # 测试替换成可控的时钟
_HIDDEN = ("last_error", "last_error_at_count", "epoch", "signals_since")
LANGS = ("zh", "en")


class PreferenceError(UserError, ValueError):
    """业务规则不满足（没有可采纳的建议）。"""


# ---------- 路径与读写 ----------

def _novel_root(uid: str, nid: str) -> Path:
    if not _ID_RE.match(nid or ""):
        raise ValueError(f"bad novel id: {nid!r}")
    return user_dir(uid) / "novels" / nid


def _dir(uid: str, nid: str) -> Path:
    return _novel_root(uid, nid) / "preference"


def _state_path(uid: str, nid: Optional[str] = None) -> Path:
    return _dir(uid, nid) / "state.json" if nid else user_dir(uid) / "preference.json"


def signals_path(uid: str, nid: str) -> Path:
    return _dir(uid, nid) / "signals.jsonl"


def _alive(uid: str, nid: str) -> bool:
    return (_novel_root(uid, nid) / "novel.json").exists()


def _layer(nid: Optional[str]) -> str:
    return P.NOVEL if nid else P.USER


def _default(layer: str) -> dict:
    state = {"enabled": True, "gen_count": 0, "next_at": P.FIRST_AT[layer], "script": "", "source": "auto",
             "suggestion": None, "updated_at": None, "last_error": None, "last_error_at_count": None,
             "lang": "zh", "epoch": 0}
    if layer == P.NOVEL:
        state["video"] = ""
    else:
        state["signals_since"] = None
    return state


def load(uid: str, nid: Optional[str] = None) -> dict:
    """当前状态（缺的字段补缺省值）；文件不存在或读不出来按缺省状态处理。不落盘。"""
    with _lock:
        try:
            data = json.loads(_state_path(uid, nid).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        return {**_default(_layer(nid)), **(data if isinstance(data, dict) else {})}


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def update(uid: str, nid: Optional[str], fn) -> dict:
    """锁内读改写：fn(state) 原地改，抛异常就不保存。作品已删时不写盘（不把目录建回来）。返回改后的状态。"""
    with _lock:
        state = load(uid, nid)
        fn(state)
        if nid is None or _alive(uid, nid):
            _write(_state_path(uid, nid), json.dumps(state, ensure_ascii=False, indent=2) + "\n")
        return state


# ---------- 线索：读取 ----------

def read_signals(uid: str, nid: str) -> list:
    """这部作品的全部线索（按写入顺序）；解析不了的行跳过。"""
    with _lock:
        path = signals_path(uid, nid)
        if not path.exists():
            return []
        out = []
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    out.append(row)
        return out


def _novel_ids(uid: str) -> list:
    root = user_dir(uid) / "novels"
    if not root.exists():
        return []
    return sorted(d.name for d in root.iterdir() if (d / "novel.json").exists())


def user_signals(uid: str) -> list:
    """该用户所有作品在 signals_since 之后的线索，按时间排序，每条带 nid。"""
    with _lock:
        since = load(uid).get("signals_since")
        out = []
        for nid in _novel_ids(uid):
            for row in read_signals(uid, nid):
                if since is not None and float(row.get("ts") or 0) <= float(since):
                    continue
                out.append({**row, "nid": nid})
        out.sort(key=lambda r: float(r.get("ts") or 0))
        return out


def novel_scripts(uid: str) -> list:
    """该用户各作品现有的转换用偏好文字（非空的）。"""
    with _lock:
        return [s for s in (load(uid, nid).get("script", "").strip() for nid in _novel_ids(uid)) if s]


# ---------- 线索：写入 ----------

def _row(kind: str, **fields) -> dict:
    return {"kind": kind, "at": now_iso(), "ts": round(_now(), 3), **fields}


def _append(uid: str, nid: str, rows: list) -> None:
    """追加线索（调用方持锁）。作品已删就不写。"""
    if not rows or not _alive(uid, nid):
        return
    path = signals_path(uid, nid)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        ensure_line_start(path, f)
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        f.flush()


def _rewrite(uid: str, nid: str, rows: list) -> None:
    """整份重写线索（合并、撤销、抹掉原话时用；调用方持锁）。"""
    if _alive(uid, nid):
        _write(signals_path(uid, nid), "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))


def _merge_into(rows: list, vid: str, shot_id: str, diff: dict, now: float) -> bool:
    """把这次手改并进最近 10 分钟内同一版本同一镜头的手改记录：同一字段保留首个旧值与最后的新值，
    改回原值就去掉这个字段。并进去的字段从 diff 里取走。返回有没有改动已有记录。"""
    touched = False
    for prev in reversed(rows):
        if not diff:
            break
        changes = prev.get("changes")
        if (prev.get("kind") != "shot_edit" or prev.get("source") != "manual" or prev.get("vid") != vid
                or prev.get("shot_id") != shot_id or not isinstance(changes, dict)
                or now - float(prev.get("ts") or 0) > P.MERGE_WINDOW_SEC):
            continue
        for field in [f for f in diff if f in changes]:
            changes[field][1] = diff.pop(field)[1]
            if changes[field][0] == changes[field][1]:
                del changes[field]
            prev.update(at=now_iso(), ts=round(now, 3))
            touched = True
    return touched


def record_shot_edits(uid: str, nid: str, cid: str, vid: str, before: dict, after: dict,
                      source: str = "manual", tool_call_id: Optional[str] = None,
                      turn: Optional[str] = None) -> int:
    """保存分镜后记镜头改动。source：manual 手改 / assistant 助手改（带 tool_call_id 与那一轮对话的 turn，不合并）/
    undo 撤销（不记，并删去 tool_call_id 那次助手修改留下的记录；同一 turn 已没有保留着的镜头改动时，
    那一轮的助手原话也一并删去）。返回新写入的条数。"""
    with _lock:
        if not _alive(uid, nid):
            return 0
        if source == "undo":
            rows = read_signals(uid, nid)
            gone = [r for r in rows
                    if tool_call_id and r.get("kind") == "shot_edit" and r.get("tool_call_id") == tool_call_id]
            if gone:
                kept = [r for r in rows if not any(r is g for g in gone)]
                for t in {g.get("turn") for g in gone if g.get("turn")}:
                    if not any(r.get("kind") == "shot_edit" and r.get("turn") == t for r in kept):
                        kept = [r for r in kept if not (r.get("kind") == "assistant_ask" and r.get("turn") == t)]
                _rewrite(uid, nid, kept)
            return 0
        changes = P.shot_changes(before, after)
        if not changes:
            return 0
        rows = read_signals(uid, nid) if source == "manual" else []
        now, touched, fresh = _now(), False, []
        for shot_id, diff in changes.items():
            if source == "manual":
                touched = _merge_into(rows, vid, shot_id, diff, now) or touched
            if diff:
                extra = {"tool_call_id": tool_call_id} if tool_call_id else {}
                if turn:
                    extra["turn"] = turn
                fresh.append(_row("shot_edit", cid=cid, vid=vid, shot_id=shot_id, changes=diff, source=source, **extra))
        if touched:
            _rewrite(uid, nid, [r for r in rows if r.get("kind") != "shot_edit" or r.get("changes")] + fresh)
        else:
            _append(uid, nid, fresh)
        return len(fresh)


def record_adopt(uid: str, nid: str, cid: str, vid: str, versions: int, doc: dict) -> None:
    """人工采用了一个版本：记采用本身，以及这个版本的景别、运镜、时长统计。"""
    with _lock:
        _append(uid, nid, [_row("version_adopt", cid=cid, vid=vid, versions=int(versions)),
                           _row("adopted_stats", cid=cid, vid=vid, **P.adopted_stats(doc))])


def record_take(uid: str, nid: str, cid: str, vid: str, item: dict) -> None:
    """人工选片：只在这一段自己的成功尝试 ≥2 时记。失败、取消的不算，自由节点交付来的副本（带 free_id）不算。"""
    own = [i for i, a in enumerate(item.get("attempts") or [])
           if a.get("state") == "succeeded" and not a.get("free_id")]
    chosen = item.get("chosen")
    if len(own) < 2 or chosen not in own:
        return
    with _lock:
        _append(uid, nid, [_row("take_chosen", cid=cid, vid=vid, item_id=item.get("id"),
                                takes=len(own), picked=own.index(chosen) + 1)])


def record_ask(uid: str, nid: str, text, turn: Optional[str] = None) -> None:
    """助手收到的用户原话（最多 200 字），带那一轮对话的 turn（撤销时据此一并删去）。两层偏好都关着时不记。"""
    body = str(text or "").strip()[:P.ASK_MAX]
    with _lock:
        if body and (load(uid).get("enabled", True) or load(uid, nid).get("enabled", True)):
            _append(uid, nid, [_row("assistant_ask", text=body, **({"turn": turn} if turn else {}))])


# ---------- 手改、开关、建议 ----------

def _check(text: str, uid: str, nid: Optional[str], field: str) -> None:
    """保存前的内容检查。被拦时换成 preference.save_blocked：说明是保存、是哪一段（field），类别与参考编号照旧。"""
    if not text:
        return
    try:
        safety_gate.check_sync(text, {"stage": "preference", "user_id": uid, "novel_id": nid})
    except safety_gate.SafetyBlocked as e:
        m = e.as_msg() or {}
        out = msg("preference.save_blocked", field=ref(f"preference.field.{field}"),
                  category=(m.get("params") or {}).get("category") or ref("safety.category.unspecified"))
        raise safety_gate.SafetyBlocked.from_msg(with_ref(out, m["ref"]) if m.get("ref") else out) from e


def put_text(uid: str, nid: Optional[str], *, script, video=None, lang: Optional[str] = None) -> dict:
    """手改：截断、去占位符、过内容检查（拦截抛 SafetyBlocked，不保存）；source 置 manual 并清空建议。
    作品层的两段文字作为一个整体；用户层忽略 video。内容检查在锁外（可能要等模型几秒）。"""
    script = P.clean_text(script, P.SCRIPT_MAX)
    video = P.clean_text(video, P.VIDEO_MAX) if nid else ""
    _check(script, uid, nid, "script")
    _check(video, uid, nid, "video")

    def fn(state: dict) -> None:
        state.update(script=script, source="manual", suggestion=None, updated_at=now_iso())
        if nid:
            state["video"] = video
        if lang in LANGS:
            state["lang"] = lang
    return update(uid, nid, fn)


def set_enabled(uid: str, nid: Optional[str], enabled: bool) -> dict:
    return update(uid, nid, lambda s: s.update(enabled=bool(enabled)))


def set_lang(uid: str, nid: Optional[str], lang) -> None:
    """记下界面语言（整理输出跟随它）。只收 zh / en；没变不写盘。"""
    if lang not in LANGS:
        return
    with _lock:
        if load(uid, nid).get("lang") != lang:
            update(uid, nid, lambda s: s.update(lang=lang))


def accept(uid: str, nid: Optional[str]) -> dict:
    """采纳建议：覆盖正文，source 回到 auto，清空建议。没有建议抛 PreferenceError。"""
    def fn(state: dict) -> None:
        sug = state.get("suggestion")
        if not sug:
            raise PreferenceError.of("preference.no_suggestion")
        state.update(script=sug.get("script") or "", source="auto", suggestion=None, updated_at=now_iso())
        if nid:
            state["video"] = sug.get("video") or ""
    return update(uid, nid, fn)


def dismiss(uid: str, nid: Optional[str]) -> dict:
    return update(uid, nid, lambda s: s.update(suggestion=None))


# ---------- 给接口与注入用 ----------

def view(uid: str, nid: Optional[str] = None) -> dict:
    """给界面的状态：不含内部字段；last_error 过普通用户出口；附用户动作线索条数与是否够数。"""
    with _lock:
        state = load(uid, nid)
        actions = P.user_actions(read_signals(uid, nid) if nid else user_signals(uid))
    out = {k: v for k, v in state.items() if k not in _HIDDEN}
    err = state.get("last_error")
    out["last_error"], out["last_error_msg"] = public.error_pair({"error_msg": err}) if err else (None, None)
    out["signals"], out["enough"] = actions, actions >= P.MIN_USER_ACTIONS
    out["signals_missing"] = max(0, P.MIN_USER_ACTIONS - actions)
    failed_at = state.get("last_error_at_count")      # 失败冷却：还需几次生成才重试（不暴露内部计数原值）
    out["retry_after_count"] = (max(0, P.RETRY_AFTER - (int(state.get("gen_count") or 0) - int(failed_at)))
                                if failed_at is not None else 0)
    return out


def scripts(uid: str, nid: str) -> tuple:
    """转换注入用：(用户层文字, 作品层文字)；关着或为空的给空串。"""
    user, novel = load(uid), load(uid, nid)
    return ((user.get("script") or "").strip() if user.get("enabled", True) else "",
            (novel.get("script") or "").strip() if novel.get("enabled", True) else "")


def video_phrase(uid: str, nid: str) -> str:
    """出片注入用：作品层的视频画面短句；关着或为空给空串。"""
    novel = load(uid, nid)
    return (novel.get("video") or "").strip() if novel.get("enabled", True) else ""


# ---------- 清空 ----------

def clear(uid: str, nid: Optional[str] = None) -> dict:
    """清空。作品层：删线索文件，文字与建议清空，计数归 0，next_at 回到首次阈值。
    用户层：文字与建议清空，计数归 0，next_at 回到首次阈值，signals_since 记为现在，
    并把各作品线索里助手原话的文字抹掉（其余结构化字段保留）。epoch 加一：正在跑的整理结果作废。"""
    layer = _layer(nid)
    with _lock:
        if nid:
            try:
                signals_path(uid, nid).unlink()
            except FileNotFoundError:
                pass
        else:
            for one in _novel_ids(uid):
                rows = read_signals(uid, one)
                if any(r.get("kind") == "assistant_ask" and r.get("text") for r in rows):
                    _rewrite(uid, one, [{**r, "text": ""} if r.get("kind") == "assistant_ask" else r for r in rows])

        def fn(state: dict) -> None:
            state.update(script="", suggestion=None, source="auto", gen_count=0, next_at=P.FIRST_AT[layer],
                         last_error=None, last_error_at_count=None, updated_at=now_iso(),
                         epoch=int(state.get("epoch") or 0) + 1)
            if nid:
                state["video"] = ""
            else:
                state["signals_since"] = round(_now(), 3)
        return update(uid, nid, fn)

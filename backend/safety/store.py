"""结论缓存与拦截记录（spec §2.4）。

verdicts.json：文本 hash → 结论（pass / block）。全站共享：只按文本 hash，不分用户。
blocks.json：拦截记录（管理员在后台看、放行；同一文本只有一条，另记触发过的用户 users（上限 20）与最近一次触发的 last_user_id / last_novel_id / last_chapter_id；
摘录被清空后再被命中时用新提交补回并改归属，filled_at 记补回时间）、已删范围与章节级放行：
{"rows": [...], "purged_scopes": [[用户, 作品], [用户, 作品, 章节]], "chapter_releases": [[用户, 作品, 章节, 放行时间]]}。
旧格式（整份是记录列表）照常读入，已删范围为空。
两份都是整份 JSON、原子写；一把模块级锁管读改写；内存里留一份，进程内只读盘一次。
"""
import json
import logging
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional

from safety import blocklist
from safety.categories import POLICY_VERSION
from safety.text import excerpt, text_hash
from server import error_refs
from server.auth import DATA_DIR
from server.messages import UserError
from server.store import now_iso

DIR = DATA_DIR / "safety"
VERDICTS_FILE = DIR / "verdicts.json"
BLOCKS_FILE = DIR / "blocks.json"
MAX_VERDICTS = 20000
KEEP_DAYS = 90
MAX_USERS = 20                                 # 同一文本触发过的用户去重列表上限
CLEANUP_EVERY_SEC = 24 * 3600
REFUSED = "safety.reason.model_refused"       # 底层模型服务拒绝：只记不缓存，放行无效

log = logging.getLogger("safety.store")
_lock = threading.RLock()
_verdicts: Optional[dict] = None
_blocks: Optional[list] = None
_creleases: Optional[dict] = None   # 章节级放行：(用户, 作品, 章节) → 放行时间（转换阶段的放行，下游出片的未编辑版本用）
_scopes: Optional[set] = None       # 已删范围：(用户, 作品) / (用户, 作品, 章节)；迟到写入不留摘录与理由
_last_cleanup = 0.0


class StoreError(UserError, ValueError):
    """后台操作不成立（409）。"""


class NotFound(UserError, LookupError):
    """没有这条拦截记录（404）。"""


def policy() -> str:
    """当前策略版本：系统提示版本 + 词表文件 hash。"""
    return f"{POLICY_VERSION}:{blocklist.file_hash()}"


def _read(path, default):
    """文件不存在才是空数据；权限、读写错误、编码或 JSON 损坏一律上抛 OSError（调用方保持内存未加载，不拿空数据冒充）。"""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return default
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError as e:              # 含 UnicodeDecodeError（ValueError 的子类）与 JSONDecodeError
        raise OSError(f"{path.name} unparsable") from e


def _write(path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def _load() -> None:
    """两份文件一起读进内存，并对账：记录已放行而结论缓存里不是放行通过的，补成放行通过。"""
    global _verdicts, _blocks, _scopes, _creleases
    if _verdicts is not None and _blocks is not None and _scopes is not None and _creleases is not None:
        return
    v = _read(VERDICTS_FILE, {})
    b = _read(BLOCKS_FILE, [])
    if isinstance(b, dict):
        rows, scopes, crs = b.get("rows"), b.get("purged_scopes"), b.get("chapter_releases")
    else:
        rows, scopes, crs = b, [], []
    _verdicts = v if isinstance(v, dict) else {}
    _blocks = rows if isinstance(rows, list) else []
    _scopes = {tuple(x) for x in (scopes if isinstance(scopes, list) else []) if isinstance(x, list)}
    _creleases = {}
    for x in (crs if isinstance(crs, list) else []):
        if isinstance(x, list) and len(x) == 4 and all(isinstance(i, str) for i in x):
            k = (x[0], x[1], x[2])
            _creleases[k] = max(x[3], _creleases.get(k, ""))
    fixed = False
    for r in _blocks:
        if r.get("status") != "released" or r.get("reason_code") == REFUSED:
            continue
        cur = _verdicts.get(r["hash"])
        if not (cur and cur.get("verdict") == "pass" and cur.get("released")):
            _verdicts[r["hash"]] = {"verdict": "pass", "released": True, "policy": policy(),
                                    "at": r.get("released_at") or now_iso()}
            fixed = True
    if fixed:
        try:
            _write(VERDICTS_FILE, _verdicts)
        except OSError:          # 补写失败不吞：丢掉内存、让下次访问重新读盘并再对账，直到写成功
            _verdicts, _blocks, _scopes, _creleases = None, None, None, None
            raise


def _verdicts_data() -> dict:
    _load()
    return _verdicts


def _blocks_data() -> list:
    _load()
    return _blocks


@contextmanager
def _txn():
    """持锁的一次修改：任何一步失败（含写盘）就丢掉内存状态、下次从盘上重读，不留半截。"""
    global _verdicts, _blocks, _scopes, _creleases
    with _lock:
        try:
            yield
        except BaseException:
            _verdicts, _blocks, _scopes, _creleases = None, None, None, None
            raise


def _save_verdicts() -> None:
    _write(VERDICTS_FILE, _verdicts_data())


def _scopes_data() -> set:
    _load()
    return _scopes


def _save_blocks() -> None:
    rows = _blocks_data()
    _write(BLOCKS_FILE, {"rows": rows, "purged_scopes": sorted(list(x) for x in _scopes_data()),
                         "chapter_releases": sorted([*k, at] for k, at in _creleases.items())})


def _purged(ctx: dict) -> bool:
    """这条记录归属的作品或章节已被用户删除。"""
    u, n, c = ctx.get("user_id"), ctx.get("novel_id"), ctx.get("chapter_id")
    if not u or not n:
        return False
    sc = _scopes_data()
    return (u, n) in sc or (c is not None and (u, n, c) in sc)


def _reset_for_test() -> None:
    """丢掉内存里的那份，下次从盘上重新读（测试用）。"""
    global _verdicts, _blocks, _scopes, _creleases
    with _lock:
        _verdicts, _blocks, _scopes, _creleases = None, None, None, None


def chapter_released_at(user_id, novel_id, chapter_id) -> Optional[str]:
    """这一章的转换阶段被管理员放行的时间；没有放行过返回 None。"""
    if not (user_id and novel_id and chapter_id):
        return None
    with _lock:
        _load()
        return _creleases.get((user_id, novel_id, chapter_id))


def _evict(data: dict) -> None:
    plain = sorted((k for k, v in data.items() if not v.get("released")), key=lambda k: data[k].get("at") or "")
    for k in plain[:max(0, len(plain) - MAX_VERDICTS)]:
        del data[k]


def get_verdict(h: str) -> Optional[dict]:
    """这个 hash 的有效结论；策略版本对不上的当作没有（放行过的永不失效）。"""
    with _lock:
        v = _verdicts_data().get(h)
        if v is None or not (v.get("released") or v.get("policy") == policy()):
            return None
        return dict(v)


def set_pass(h: str) -> None:
    with _txn():
        data = _verdicts_data()
        if (data.get(h) or {}).get("released"):
            return
        data[h] = {"verdict": "pass", "policy": policy(), "at": now_iso()}
        _evict(data)
        _save_verdicts()


def _users_of(row: dict) -> list:
    """触发过这段文本的用户（去重，最多 MAX_USERS 个）；旧记录没有这个字段，只有第一个触发的用户。"""
    users = row.get("users")
    if isinstance(users, list):
        return users
    return [row["user_id"]] if row.get("user_id") else []


def _note_trigger(row: dict, ctx: dict) -> None:
    """同一文本又被拦：记下触发的用户（去重、有上限）和最近一次触发的用户、作品、章节。"""
    users = list(_users_of(row))
    uid = ctx.get("user_id")
    if uid and uid not in users and len(users) < MAX_USERS:
        users.append(uid)
    row["users"] = users
    if uid:
        row["last_user_id"] = uid
        row["last_novel_id"] = ctx.get("novel_id")
        row["last_chapter_id"] = ctx.get("chapter_id")


def _view(row: dict) -> dict:
    """给后台的形状：旧记录补默认（最近一次触发 = 归属，用户数 = 1）。"""
    users = _users_of(row)
    out = {k: v for k, v in row.items() if k != "users"}
    out.update(releasable=row.get("reason_code") != REFUSED, user_count=len(users), users_capped=len(users) >= MAX_USERS)
    if row.get("last_user_id"):
        out.update(last_user_id=row["last_user_id"], last_novel_id=row.get("last_novel_id"),
                   last_chapter_id=row.get("last_chapter_id"))
    else:
        out.update(last_user_id=row.get("user_id"), last_novel_id=row.get("novel_id"),
                   last_chapter_id=row.get("chapter_id"))
    return out


def block_cleared(block_id: str) -> bool:
    """这条拦截记录的摘录已被清空（原作品被删或到期）：再有同文本命中时要重新判一次，用新提交把摘录与理由补回来。"""
    with _lock:
        row = next((r for r in _blocks_data() if r["id"] == block_id), None)
        return row is not None and row["status"] == "blocked" and not row.get("excerpt")


def record_block(text, *, category: str, ctx: dict, reason: str = "", reason_code: Optional[str] = None,
                 cache: bool = True, audit: bool = False, snippet: Optional[str] = None) -> Optional[str]:
    """记一次拦截，返回编号。同一文本（且同为未放行）再次被拦：返回原编号，次数加一。
    cache=False：只写记录，不写结论缓存（模型拒答用，见 REFUSED）。
    该文本已被管理员放行（迟到的分类结果）：不覆盖、不记录，返回 None，调用方按通过处理。
    snippet：摘录用的文本（已按违规位置截好）；不传取 text 开头。
    audit=True：已经发生的事件（转换中生成模型拒答）只记审计记录，不受放行保护、不碰结论缓存（须同时 cache=False）。"""
    assert not (audit and cache), "审计记录不写结论缓存"
    h = text_hash(text)
    with _txn():
        if not audit and (_verdicts_data().get(h) or {}).get("released"):
            return None
        rows = _blocks_data()
        row = next((r for r in rows if r["hash"] == h and r["status"] == "blocked"
                    and (r.get("reason_code") == REFUSED) == (reason_code == REFUSED)), None)
        now = now_iso()
        if row is not None:          # 合并进已有记录
            row["hits"] = int(row.get("hits") or 1) + 1
            row["last_at"] = now
            _note_trigger(row, ctx)
            if not row.get("excerpt") and not _purged(ctx):
                # 摘录已被清空（原作品删除或到期）：用新提交重新填入摘录与理由，归属改为新的作品、章节
                row.update(user_id=ctx.get("user_id"), novel_id=ctx.get("novel_id"), chapter_id=ctx.get("chapter_id"),
                           version_id=ctx.get("version_id"), clip_id=ctx.get("clip_id"), stage=ctx.get("stage"),
                           reason="" if reason_code == REFUSED else str(reason or "")[:80], filled_at=now,
                           excerpt=excerpt(text if snippet is None else snippet))
        else:
            gone = _purged(ctx)      # 删除之后才到的结论：记录照记，不留摘录与理由
            row = {"id": error_refs.new_ref(), "at": now, "last_at": now, "hits": 1,
                   "user_id": ctx.get("user_id"), "novel_id": ctx.get("novel_id"),
                   "chapter_id": ctx.get("chapter_id"), "version_id": ctx.get("version_id"),
                   "clip_id": ctx.get("clip_id"), "stage": ctx.get("stage"), "category": category,
                   "reason": "" if gone else str(reason or "")[:80], "reason_code": reason_code,
                   "excerpt": "" if gone else excerpt(text if snippet is None else snippet), "hash": h, "status": "blocked",
                   "released_by": None, "released_at": None}
            _note_trigger(row, ctx)
            rows.append(row)
        _save_blocks()
        if cache:
            data = _verdicts_data()
            data[h] = {"verdict": "block", "block_id": row["id"], "category": category,
                       "policy": policy(), "at": now}
            _evict(data)
            _save_verdicts()
        bid = row["id"]
    _cleanup_quietly()
    return bid


def touch_block(block_id: str, ctx: Optional[dict] = None) -> None:
    """命中已缓存的拦截结论：次数加一、更新最近时间，记下这次触发的用户与作品、章节。"""
    with _txn():
        row = next((r for r in _blocks_data() if r["id"] == block_id), None)
        if row is not None:
            row["hits"] = int(row.get("hits") or 1) + 1
            row["last_at"] = now_iso()
            _note_trigger(row, ctx or {})
            _save_blocks()
    _cleanup_quietly()


def find_block(block_id) -> Optional[dict]:
    want = error_refs.normalize(block_id)
    with _lock:
        row = next((r for r in _blocks_data() if r["id"] == want), None)
        return _view(row) if row else None


def list_blocks(status: Optional[str] = None, days: Optional[int] = None, ref: Optional[str] = None) -> list:
    """拦截记录，最近一次被拦的在前。"""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds") if days else None
    want = error_refs.normalize(ref) if ref else None
    with _lock:
        rows = [_view(r) for r in _blocks_data()
                if (status is None or r["status"] == status)
                and (since is None or (r.get("last_at") or r["at"]) >= since)
                and (want is None or r["id"] == want)]
    rows.sort(key=lambda r: r.get("last_at") or r["at"], reverse=True)
    return rows


def count_blocked() -> int:
    with _lock:
        return sum(1 for r in _blocks_data() if r["status"] == "blocked")


def release(block_id, admin_name: str) -> dict:
    """放行：记录改 released，结论缓存里这个 hash 改为通过且永不失效。重复放行原样返回。"""
    want = error_refs.normalize(block_id)
    with _txn():
        row = next((r for r in _blocks_data() if r["id"] == want), None)
        if row is None:
            raise NotFound.of("admin.safety.not_found", ref=want)
        if row.get("reason_code") == REFUSED:
            raise StoreError.of("admin.safety.not_releasable")
        data = _verdicts_data()
        cur = data.get(row["hash"]) or {}
        now = row.get("released_at") if row["status"] == "released" else None
        now = now or now_iso()
        # 先写结论缓存（放行通过），再写记录：中途失败时放行已生效，重试能补完记录。
        # 重复放行也写一次结论缓存：内存正确不代表盘上正确
        if not (cur.get("verdict") == "pass" and cur.get("released")):
            data[row["hash"]] = {"verdict": "pass", "released": True, "policy": policy(), "at": now}
        _save_verdicts()
        changed = row["status"] != "released"
        if changed:
            row.update(status="released", released_by=admin_name, released_at=now)
        key = (row.get("user_id"), row.get("novel_id"), row.get("chapter_id"))
        if row.get("stage") == "convert" and all(key) and _creleases.get(key, "") < now:
            _creleases[key] = now           # 章节级放行：该章未改动版本的出片也按通过处理（持久化在 blocks.json）
            changed = True
        if changed:
            _save_blocks()
        result = _view(row)
    _cleanup_quietly()
    return result


def unrelease(block_id) -> dict:
    """撤回放行（L3）：删掉放行写进结论缓存的通过结论，转换阶段的放行同时撤销章节级放行（该章若还有别的已放行转换记录，
    章节放行时间退回到它们里最晚的那个），记录回到未放行。此后同一文本再次提交时重新检查；在途任务不追溯。
    不存在抛 NotFound（404），没放行过抛 StoreError（409）。"""
    want = error_refs.normalize(block_id)
    with _txn():
        rows = _blocks_data()
        row = next((r for r in rows if r["id"] == want), None)
        if row is None:
            raise NotFound.of("admin.safety.not_found", ref=want)
        if row["status"] != "released":
            raise StoreError.of("admin.safety.not_released")
        data = _verdicts_data()
        cur = data.get(row["hash"]) or {}
        if cur.get("verdict") == "pass" and cur.get("released"):
            del data[row["hash"]]
            _save_verdicts()                     # 先撤结论缓存（放行失效），再改记录：中途失败时重试能补完
        row.update(status="blocked", released_by=None, released_at=None)
        key = (row.get("user_id"), row.get("novel_id"), row.get("chapter_id"))
        if row.get("stage") == "convert" and all(key):
            rest = [r["released_at"] for r in rows if r["status"] == "released" and r.get("stage") == "convert"
                    and (r.get("user_id"), r.get("novel_id"), r.get("chapter_id")) == key and r.get("released_at")]
            if rest:
                _creleases[key] = max(rest)
            else:
                _creleases.pop(key, None)
        _save_blocks()
        result = _view(row)
    _cleanup_quietly()
    return result


def cleanup(now: Optional[datetime] = None) -> int:
    """早于 90 天的记录清空摘录与理由（记录本身留着供统计）。返回清了几条。"""
    global _last_cleanup
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=KEEP_DAYS)).isoformat(timespec="seconds")
    n = 0
    with _txn():
        for r in _blocks_data():
            if (r.get("filled_at") or r["at"]) < cutoff and (r.get("excerpt") or r.get("reason")):
                r["excerpt"], r["reason"] = "", ""
                n += 1
        if n:
            _save_blocks()
        _last_cleanup = time.monotonic()
    return n


def maybe_cleanup() -> None:
    """距上次清理超过一天就再清一次（仓库没有定时器，挂在写记录的路上）。"""
    if time.monotonic() - _last_cleanup >= CLEANUP_EVERY_SEC:
        cleanup()


def _cleanup_quietly() -> None:
    """写拦截记录之后顺带做到期清理；清理本身失败不影响已经成功的写入。"""
    try:
        maybe_cleanup()
    except OSError as e:
        log.warning("拦截记录清理失败：%r", e)  # i18n: internal


cleanup_quietly = _cleanup_quietly      # 管理员读取列表时也触发（每天最多一次）


def purge_item(user_id: str, novel_id: str, chapter_id: str, version_id: str, clip_id: Optional[str] = None) -> int:
    """用户删了某个版本（clip_id 为空）或其中的自由节点：归属于它的拦截记录的摘录与理由清空。
    只认记录里写着版本（及节点）标识的归属；没带标识的旧记录照旧等 90 天到期。写盘失败抛 OSError（调用方据此不删）。返回清了几条。"""
    n = 0
    with _txn():
        for r in _blocks_data():
            if (r.get("user_id"), r.get("novel_id"), r.get("chapter_id"), r.get("version_id")) \
                    != (user_id, novel_id, chapter_id, version_id):
                continue
            if clip_id is not None and r.get("clip_id") != clip_id:
                continue
            if r.get("excerpt") or r.get("reason"):
                r["excerpt"], r["reason"] = "", ""
                n += 1
        if n:
            _save_blocks()
    _cleanup_quietly()
    return n


def purge(user_id: str, novel_id: Optional[str] = None, chapter_id: Optional[str] = None) -> int:
    """用户删了作品或章节：对应记录的摘录与理由清空，并把这个范围记进已删范围（持久化），
    之后迟到的拦截记录不再保存摘录与理由。写盘失败抛 OSError（调用方据此不删作品，可重试）。返回清了几条。"""
    n = 0
    with _txn():
        if novel_id:
            _scopes_data().add((user_id, novel_id, chapter_id) if chapter_id else (user_id, novel_id))
        _load()
        for k in [k for k in _creleases if k[0] == user_id and (not novel_id or k[1] == novel_id)
                  and (not chapter_id or k[2] == chapter_id)]:
            del _creleases[k]
        for r in _blocks_data():
            if r.get("user_id") != user_id or (novel_id and r.get("novel_id") != novel_id) \
                    or (chapter_id and r.get("chapter_id") != chapter_id):
                continue
            if r.get("excerpt") or r.get("reason"):
                r["excerpt"], r["reason"] = "", ""
                n += 1
        _save_blocks()
    _cleanup_quietly()
    return n

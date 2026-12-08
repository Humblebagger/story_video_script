"""HTTP 服务：小说 → 章节 → 版本的会话管理，后台转换，取分镜 IR。

启动：uvicorn server.app:app --host 0.0.0.0 --port 8000

小说级会话（总会话 = 小说，长期记忆；二级会话 = 章节；每次转换 = 一个版本，短期记忆）。
首次访问时自动把旧的转换记录（runs/）与资产库（library.json）迁到这套结构下（旧文件保留）：
  GET/POST            /novels                                   小说列表 / 新建
  GET/PATCH/DELETE    /novels/{nid}                             详情（含章节摘要与长期记忆）/ 改 / 删
  POST                /novels/{nid}/chapters                    新建章节
  GET/PATCH/DELETE    /novels/{nid}/chapters/{cid}              详情（含版本列表）/ 改 / 删
  POST                /novels/{nid}/chapters/{cid}/versions     转换本章 → {"job_id"}（进度走 /jobs）
  GET/PUT/DELETE      /novels/{nid}/chapters/{cid}/versions/{vid}        取 / 人工编辑并复验 / 删
  POST                /novels/{nid}/chapters/{cid}/versions/{vid}/adopt  采用 → 写入长期记忆
  POST                /novels/{nid}/chapters/{cid}/digest       重跑章后整理（采用后自动跑一次）
  GET                 /novels/{nid}/memory                      长期记忆
  PUT/DELETE          /novels/{nid}/memory/assets/{kind}/{id}   资产卡增改删
  POST                /novels/{nid}/memory/lifecycle            手动添加人物生命周期（死亡/永久伤病/下线）
  POST/DELETE         /novels/{nid}/memory/lifecycle/{lid}      确认 / 驳回 / 修改；删
  PUT                 /novels/{nid}/memory/plot                 全书梗概
  PUT                 /novels/{nid}/memory/plot/chapters/{cid}  改某章摘要
  POST                /novels/{nid}/memory/constraints          新增创作限制；PATCH/DELETE …/{kid}
  GET/PUT/PATCH       /me/preference、/novels/{nid}/preference   用户偏好 / 本作品镜头偏好：读、手改、开关
  POST                …/preference/suggestion/accept|dismiss、…/preference/clear   采纳或忽略建议、清空

转换耗时为分钟级（LLM 长输出），故采用异步任务模型：
  GET  /jobs             → 本人在跑/刚结束的任务摘要（关掉页面后靠它重新接上）
  GET  /jobs/{job_id}    → {"status": queued|running|succeeded|completed_with_warnings|failed,
                            "result": 分镜JSON, "quality_report": 降级交付时的质量报告, "log": [...]}
  GET  /jobs/{job_id}/partial → 已完成批次的合并结果（只读预览）
completed_with_warnings：软质量门（旁白密度/评审分）重试耗尽，产物结构合法、
逐字保真但质量未达阈值，已择优交付历次尝试中最优一版（请求置 strict=true 改为直接失败）。
任务表在内存中（进程重启后实时日志会清空），但状态与产物都落进版本记录。

渲染任务包（下游消费入口，只读、不落盘、不改 IR）：
  POST /render/plan        → 分镜 IR → 机器可读渲染任务清单 + 人读版生产包 + 费用估算
  POST /render/keyframes   → 分镜 IR → 每镜一条关键帧出图提示词（静帧预演用）

静帧预演的关键帧图（在别处出图后上传，挂在版本上、不进 IR）：
  GET                 /novels/{nid}/chapters/{cid}/versions/{vid}/keyframes            已有关键帧的镜头
  GET/PUT/DELETE      /novels/{nid}/chapters/{cid}/versions/{vid}/keyframes/{shot_id}  取图 / 上传（原始图片体）/ 删
  GET                 /novels/{nid}/style-image   取小说的风格参考图
  PUT                 /novels/{nid}/style-image   上传（原始图片体，PNG / JPEG / WebP，≤ 8MB，替换删旧）
  DELETE              /novels/{nid}/style-image   删（没有也成功）
出片（视频生成，状态在 chapters/<cid>/render/<vid>/session.json，后台线程提交/轮询/下载）：
  POST/GET/PATCH      …/versions/{vid}/render/session           建立（过验证门）/ 查询（标过期）/ 改设置
  POST                …/versions/{vid}/render/clips/{clip}/run  出这一段（试段或重做）
  POST                …/versions/{vid}/render/run               批量出剩余各段（带确认金额，不一致 409）
  PUT / PATCH         …/render/clips/{clip}/chosen、…/clips/{clip}   采用某次 / 原声静音
  GET                 …/versions/{vid}/render/files/{path}      取片段与尾帧
  GET                 …/versions/{vid}/render/export.zip        导出剪辑工程（FCPXML + 素材 + 字幕 + 说明；成片已合成且未过期才可）

助手（spec docs/specs/2026-11-01-assistant-panel-design.md）：
  GET/DELETE  /novels/{nid}/assistant            历史 / 清空
  POST        /novels/{nid}/assistant/messages   发消息（SSE）；有待确认的卡时先按取消处理
  POST        /novels/{nid}/assistant/resume     确认卡上点了确认或取消，接着跑（SSE）
  POST        /novels/{nid}/assistant/undo       撤销助手的一次修改（不调模型）

以上全部需要登录，且只能看到自己的数据：
  POST /auth/register / POST /auth/login → {"token": ...}；GET /auth/me
"""
import hashlib
import logging
import os
import re
import copy
import dataclasses
import json
import sys
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
from typing import Literal, Optional

import anyio
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.concurrency import iterate_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline import __version__
from pipeline.config import load_settings
from pipeline.convert import ConversionError, ConvertParams, convert_text
from pipeline import novel_memory, verification
from pipeline.chat import ChatInvoker, LLMError, UsageCallback, build_chat_model, replace_thinking
from assistant import events as assistant_events, graph as assistant_graph, store as assistant_store
from assistant import tools as assistant_tools
from assistant import actions as assistant_actions
from assistant import edits as assistant_edits
from langgraph.types import Command
from render import keyframes as keyframes_mod
from render import plan as render_plan_mod
from render import compose as render_compose
from render import providers as render_providers
from render import runner as render_runner
from render import tiers as render_tiers
from render import session as render_session
from render import free as render_free
from render import mix as render_mix
from render import export_fcpxml as render_export_fcpxml
from render import voice as render_voice
from render.providers import base as render_video_base
from pipeline.manifest import sum_usage
from server import admin as admin_mod
from server import audit, auth, error_refs, library, novels, preference_jobs, preference_store, pricing, public, store, summary, usage
from safety import gate as safety_gate, store as safety_store, text as safety_text
from server.messages import REPORT_MAX, UserError, compact, lines_of, money, msg, ref, render_zh, to_detail, vendor, with_ref
# 人读版生产包（Markdown）与机器可读清单共用 render/plan.py 的提示词组装
from adapters import seedance

log = logging.getLogger("render.app")

app = FastAPI(title="小说 → 分镜 IR 转换服务", version=__version__)

def _uid_of(scope) -> Optional[str]:
    """500 记录里的用户：按 Authorization 头解析，取不到就 None（不能让它挡住报错）。"""
    try:
        h = dict(scope.get("headers") or []).get(b"authorization", b"").decode("latin-1")
        token = h[7:] if h.lower().startswith("bearer ") else ""
        u = auth.verify_token(token) if token else None
        return u["id"] if u else None
    except Exception:  # noqa: BLE001
        return None


class _ErrorRefMiddleware:
    """路由里没接住的异常 → 500 + 带参考编号的消息对象（spec 子计划 3 B）。
    注册在 CORS 之内，500 也带 CORS 头；响应已开始（流式中途）时不接管，照旧抛出。
    HTTPException 由内层 ExceptionMiddleware 处理，不会到这里。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def _send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, _send)
        except Exception as e:  # noqa: BLE001
            if started:
                raise
            where = f'{scope.get("method", "")} {scope.get("path", "")}'
            # 解析 token 与写盘都是阻塞操作，放到线程里，不卡事件循环；日志走缺省的 server.errors
            m = await anyio.to_thread.run_sync(
                lambda: error_refs.unexpected(e, user_id=_uid_of(scope), where=where))
            await JSONResponse({"detail": m}, status_code=500)(scope, receive, send)


app.add_middleware(_ErrorRefMiddleware)      # 必须在 CORSMiddleware 之前注册（见类注释）

# 前端（frontend/）独立部署，跨源直连本服务；限定来源用 STORYBOARD_CORS_ORIGINS（逗号分隔）
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in
                   os.environ.get("STORYBOARD_CORS_ORIGINS", "*").split(",") if o.strip()],
    allow_methods=["*"],
    allow_headers=["*"],
)

_executor = ThreadPoolExecutor(
    max_workers=int(os.environ.get("STORYBOARD_SERVER_WORKERS", "1")))
_jobs: dict = {}
_lock = threading.Lock()

_D = ConvertParams()


# ---------- 认证 ----------

def current_user(authorization: str = Header(default="")) -> dict:
    """所有业务接口的守门人：没有合法 token 就看不到任何数据。"""
    token = authorization[7:] if authorization.lower().startswith("bearer ") else ""
    user = auth.verify_token(token)
    if user is None:
        raise HTTPException(401, detail=msg("auth.unauthenticated"))
    auth.touch_seen(user["id"])
    return user


def admin_user(user: dict = Depends(current_user)) -> dict:
    """管理接口的守门人：前端隐藏入口只是体验，权限以这里为准。"""
    if user.get("role") != "admin":
        raise HTTPException(403, detail=msg("auth.admin_only"))
    return user


class Credentials(BaseModel):
    username: str = Field(..., min_length=1)
    password: str = Field(..., min_length=1)


@app.post("/auth/register")
def register(body: Credentials):
    try:
        user = auth.register(body.username, body.password)
    except auth.AuthError as e:
        raise HTTPException(400, detail=to_detail(e))
    # 首个用户会接管单用户时代的历史记录，这些旧产物的资产卡也要一并进库，
    # 否则新账号打开资产库页会是空的（迁移只搬了历史文件）
    try:
        filled = library.backfill_from_runs(user["id"])
        if filled:
            print(f"[library] 已从接管的历史记录补齐资产库：{filled}", flush=True)  # i18n: internal
    except (OSError, ValueError) as e:
        print(f"[library] 资产库回填失败（可在资产库页手动补齐）：{e!r}", flush=True)  # i18n: internal
    return {"token": auth.issue_token(user["id"]), "user": user}


@app.post("/auth/login")
def login(body: Credentials):
    try:
        user = auth.authenticate(body.username, body.password)
    except auth.AuthError as e:
        raise HTTPException(401, detail=to_detail(e))
    return {"token": auth.issue_token(user["id"]), "user": user}


@app.get("/auth/me")
def me(user: dict = Depends(current_user)):
    return user


# ---------- 转换 ----------

def _record_usage(job: dict, manifest: dict, ok: bool, settings=None) -> None:
    """一次转换落一行用量（成功、失败都记；一次模型调用都没有就不记）。

    评审与转换共用一个用量回调，分不出模型：评审换了模型时整笔记在转换模型名下，
    并标 mixed_models，后台据此提示「金额按转换模型估算」。
    """
    try:
        totals = sum_usage((manifest or {}).get("attempts") or [])
        if not totals.get("calls"):
            return
        model = ((manifest or {}).get("contracts") or {}).get("model") \
            or (settings.model if settings else load_settings().model)
        mixed = None
        if settings is not None and settings.review_enabled and settings.review_model \
                and settings.review_model != model:
            mixed = [model, settings.review_model]
        usage.record(user_id=job["user_id"], purpose="convert", model=model, usage=totals,
                     ok=ok, chars=((manifest or {}).get("input") or {}).get("normalized_chars")
                     or job.get("chars") or 0,
                     novel_id=job.get("novel_id"), chapter_id=job.get("chapter_id"),
                     version_id=job.get("version_id") or job.get("id"), mixed_models=mixed)
    except Exception as e:  # 落账失败绝不能拖垮转换/整理本身
        print(f"[usage] 落账失败：{e!r}", flush=True)


def _record_chat_usage(user_id: str, nid: str, cid: str, chat, ok: bool) -> None:
    totals_fn = getattr(chat, "usage_totals", None)
    if totals_fn is None:
        return
    totals = totals_fn()
    if not totals.get("calls"):
        return
    try:
        usage.record(user_id=user_id, purpose="digest", model=load_settings().model,
                     usage=totals, ok=ok, novel_id=nid, chapter_id=cid)
    except Exception as e:  # 落账失败绝不能拖垮转换/整理本身
        print(f"[usage] 落账失败：{e!r}", flush=True)


DEBUG_KEEP = 400      # 版本记录里留的调试日志行数
DEBUG_MEM = 5000      # 内存任务表里每个任务最多留的行数（任务表只增不删，设计审查 M6）


def _job_debug(job: dict, line) -> None:
    """调试日志：原文、不翻译，只给管理员看（spec 子计划 4 B）。进表前抹掉密钥、数据目录换成 <data>。
    超过 DEBUG_MEM 行时丢掉最早的，第一行留一句「已截断」。"""
    lines = job.setdefault("debug_log", [])
    lines.append(error_refs.scrub_text(str(line)))
    if len(lines) > DEBUG_MEM:
        del lines[:len(lines) - DEBUG_MEM]
        lines[0] = "（更早的调试日志已截断）"  # i18n: internal


def _job_event(job: dict, m: dict) -> None:
    """给用户的进度事件：消息对象 + 时间。中文兜底由产生方写进调试日志（pipeline 的 say 已写）。"""
    job["log"].append({**m, "at": store.now_iso()})


def _job_note(job: dict, code: str, /, **params) -> None:
    """app 自己产生的进度事件：进度与调试日志各一份。"""
    m = msg(code, **params)
    _job_event(job, m)
    _job_debug(job, m["message"])


def _record_model_refusal(job: dict, text: str) -> None:
    """转换途中底层模型拒绝处理：消息照旧，另记一条拦截记录让管理员看得到（只记不缓存，放行无效）。"""
    try:
        safety_store.record_block(
            text, category="unspecified", reason_code=safety_store.REFUSED, cache=False, audit=True,
            ctx={"stage": "convert", "user_id": job.get("user_id"), "novel_id": job.get("novel_id"),
                 "chapter_id": job.get("chapter_id"), "version_id": job.get("version_id") or job.get("id")})
    except Exception as e:  # noqa: BLE001  记账失败不能影响失败收尾
        _job_debug(job, f"拦截记录写入失败：{e!r}")  # i18n: internal


def _execute(job: dict, text: str, params: ConvertParams, strict: bool,
             seed: Optional[dict], persist, after_success,
             numbering: Optional[dict] = None,
             context: Optional[novel_memory.NovelContext] = None) -> None:
    """跑一次转换并把状态/产物写回。persist(status, **fields) 把状态落到章节的
    版本记录；after_success(job, note) 做成功后的长期记忆动作（首个成功版本自动采用），
    note(code, **params) 记一条进度事件。
    进度事件进 job["log"]（给用户），细节进 job["debug_log"]（只给管理员），失败经 set_error 写 error/error_msg。"""
    job["status"] = "running"
    job.setdefault("debug_log", [])

    def note(code: str, /, **p) -> None:
        _job_note(job, code, **p)

    def save(status, **fields):
        try:
            persist(status, **fields)
            return True
        except OSError as e:
            note("job.event.persist_failed")
            _job_debug(job, f"记录落盘失败：{e!r}")  # i18n: internal
            return False

    save("running")
    settings = load_settings()
    settings.strict = settings.strict or strict

    warnings: list = []
    manifest: dict = {}
    where = f'convert {job.get("novel_id")}/{job.get("chapter_id")}/{job["id"]}'

    def fail(m: dict, *, with_verification: bool) -> None:
        job["status"] = "failed"
        render_session.set_error(job, m)
        job["manifest"] = manifest
        if manifest:
            manifest["state"] = "failed"
        fields = {"error": job["error"], "error_msg": job["error_msg"], "manifest": manifest,
                  "debug_log": job["debug_log"][-DEBUG_KEEP:]}
        if with_verification:
            job["verification"] = manifest.get("verification")
            fields["verification"] = job["verification"]
        save("failed", **fields)
        _record_usage(job, manifest, False, settings)

    def crashed(e: BaseException, code: str = "job.crashed") -> None:
        """带参考编号的失败：意外异常用 job.crashed；needs_ref 的模型错误保留映射后的代码（llm.bad_request，
        无参数，满足 unexpected 的约束），用户看到的是「AI 服务拒绝了这次请求」而不是「意外错误」（设计审查 I2）。"""
        _job_debug(job, f"转换异常：{e!r}")  # i18n: internal
        if getattr(e, "hint", ""):
            _job_debug(job, e.hint)
        cause = e.__cause__ if isinstance(e, LLMError) and e.__cause__ is not None else e
        fail(error_refs.unexpected(cause, code, user_id=job.get("user_id"), where=where),
             with_verification=isinstance(e, ConversionError))

    try:
        job["result"] = convert_text(text, params, settings=settings,
                                     log=lambda line: _job_debug(job, line),
                                     on_event=lambda m: _job_event(job, m),
                                     warnings_out=warnings,
                                     seed_assets=seed, manifest_out=manifest,
                                     progress_out=job["progress"],
                                     on_partial=lambda d, k, n: _on_partial(job, d, k, n),
                                     start_numbering=numbering,
                                     novel_context=context)
        job["manifest"] = manifest
        job["verification"] = manifest.get("verification")
        job["partial"] = None    # 整章已出，预览作废；失败时则保留，已通过的批次照样能看
        if warnings:
            # 评审意见等原文里可能有服务器路径；graph._scrub_tree 只抹密钥，这里整体换路径占位（中文兜底一起）
            warnings[:] = [error_refs.scrub_deep(w) for w in warnings]
            job["quality_msg"] = list(warnings)
            job["quality_report"] = "\n\n".join(w["message"] for w in warnings)
            job["status"] = "completed_with_warnings"
        else:
            job["status"] = "succeeded"
        # 转换慢且花钱，产物必须落盘——内存任务表重启即清空
        job["persisted"] = save(
            job["status"], result=job["result"], quality_report=job["quality_report"],
            quality_msg=job.get("quality_msg"), manifest=manifest, verification=job["verification"],
            error=None, error_msg=None, debug_log=job["debug_log"][-DEBUG_KEEP:])
        _record_usage(job, manifest, True, settings)
        try:
            after_success(job, note)
        except (OSError, ValueError, LookupError) as e:
            note("job.event.memory_failed")
            _job_debug(job, f"写入长期记忆失败：{e!r}")  # i18n: internal
        # 自动采用、整理排队、记忆失败这些行在第一次 save 之后才产生，再落一次调试日志（设计审查 M5）
        save(job["status"], debug_log=job["debug_log"][-DEBUG_KEEP:])
    except (ConversionError, LLMError) as e:
        if not error_refs.expected(e):
            # 没有代码的 ConversionError（程序错误）→ job.crashed；needs_ref 的模型错误 → 保留 llm.bad_request
            crashed(e, e.code if isinstance(e, LLMError) and e.code else "job.crashed")
            return
        m = e.as_msg()
        if getattr(e, "code", None) == "llm.content_blocked":
            _record_model_refusal(job, text)
        report = getattr(e, "report", "") or ""
        shown = getattr(e, "lines", None) or []
        if report or shown:
            # 逐条消息优先（按界面语言渲染，spec 子计划 5 C）；没有逐条的退回报告原文
            body = (lines_of(error_refs.scrub_deep(shown)) if shown
                    else vendor(error_refs.scrub_text(report), limit=REPORT_MAX))
            m = msg("job.failed_report", reason=compact(m), report=body)
        if report:
            # 失败区只有逐条；完整原文给管理员排查（只进调试日志，_job_debug 会脱敏，审查 Minor 11）
            _job_debug(job, "失败报告原文：\n" + error_refs.scrub_text(report)[:REPORT_MAX])  # i18n: internal
        _job_debug(job, f"转换失败：{e}")  # i18n: internal
        if getattr(e, "hint", ""):
            _job_debug(job, e.hint)
        fail(m, with_verification=isinstance(e, ConversionError))
    except Exception as e:  # 运行期意外：带参考编号，堆栈进错误记录
        crashed(e)


def _on_partial(job: dict, doc: dict, done: int, total: int) -> None:
    """转换线程回调：已完成批次的合并结果，供整章跑完前先审阅。"""
    job["partial"] = {"doc": doc, "batches_done": done, "batches": total}


def _progress_view(job: dict) -> Optional[dict]:
    """进度快照 + 服务端算好的已用/预计剩余秒数（不让浏览器拿自己的时钟去减）。

    预计剩余按已完成字数线性外推：第一批跑完之前没有依据，宁可不给也不瞎猜。
    """
    p = dict(job.get("progress") or {})
    if not p:
        return None
    started = p.pop("started_at", None)
    elapsed = time.time() - started if started else None
    p["elapsed_sec"] = round(elapsed) if elapsed is not None else None
    done, total = p.get("done_chars") or 0, p.get("total_chars") or 0
    running = job.get("status") in ("queued", "running") and p.get("phase") != "done"
    p["eta_sec"] = (round(elapsed / done * (total - done))
                    if running and elapsed and done and total > done else None)
    return p


_MODEL_KEYS = ("model", "review_model")      # 普通用户看不到底层模型（spec 子计划 4 E）；管理后台照旧显示


def _public_manifest(m):
    """转换清单给普通用户的视图：contracts 去掉模型名，其余（哈希、参数、尝试记录）照旧。存储不动。"""
    if not isinstance(m, dict):
        return m
    out = dict(m)
    if isinstance(out.get("contracts"), dict):
        out["contracts"] = {k: v for k, v in out["contracts"].items() if k not in _MODEL_KEYS}
    if isinstance(out.get("attempts"), list):
        # 尝试记录里的校验报告：入库时已脱敏密钥，这里再把主机路径换成占位（旧记录同样生效）
        out["attempts"] = [
            {**a, "report": public.redact(error_refs.scrub_text(a["report"]))}
            if isinstance(a, dict) and isinstance(a.get("report"), str) else a
            for a in out["attempts"]]
    return out


def _sys_error(out: dict) -> None:
    """记录顶层的系统错误（error / error_msg）过普通用户出口：有代码按登记表归一，只有文字的换通用文案。
    只动这两个键，result、input_text 等用户内容不碰。"""
    if "error" in out or "error_msg" in out:
        out["error"], out["error_msg"] = public.error_pair(out)


def _version_view(v: dict) -> dict:
    """版本记录给普通用户的视图：不给调试日志（只给管理员），清单去掉模型名。"""
    out = {k: x for k, x in v.items() if k != "debug_log"}
    _sys_error(out)
    if "manifest" in out:
        out["manifest"] = _public_manifest(out["manifest"])
    return out


def _job_where(uid: str, j: dict) -> dict:
    """任务队列里这条转换任务属于哪本小说、哪一章：名字取现在的（改名后跟着变）；小说或章节已删除时
    留提交时的名字并标 deleted。旧接口提交的任务（没有小说）原样。"""
    nid, cid = j.get("novel_id"), j.get("chapter_id")
    if not nid:
        return {"deleted": False}
    title, chapter = novels.titles(uid, nid, cid)
    return {"work_title": title or j.get("work_title"), "chapter": chapter or j.get("chapter"),
            "deleted": title is None or (bool(cid) and chapter is None)}


@app.get("/jobs")
def list_jobs(user: dict = Depends(current_user)):
    """本人在跑/刚结束的任务摘要（不含分镜正文与日志）。

    转换是分钟级任务，前端关掉页面后转换仍在后台继续；靠这个接口重新接上，
    不必守着页面等。
    """
    with _lock:
        jobs = [j for j in _jobs.values() if j.get("user_id") == user["id"]]
    return {"jobs": [{
        "id": j["id"], "status": j["status"], "created_at": j.get("created_at"),
        "work_title": j.get("work_title"), "chapter": j.get("chapter"),
        "novel_id": j.get("novel_id"), "chapter_id": j.get("chapter_id"),
        "chars": j.get("chars"), "log_lines": len(j["log"]),
        "last_log": j["log"][-1] if j["log"] else None,   # 进度事件（消息对象）
        "progress": _progress_view(j),
        "finished_at": j.get("finished_at"),
        "error_msg": _task_msg(j) if j["status"] == "failed" else None,
        **_job_where(user["id"], j),
    } for j in sorted(jobs, key=lambda x: x.get("created_at") or "", reverse=True)]}


def _jobs_view(user_id: str) -> list:
    """在跑任务的摘要（与 /jobs 同形），给助手的 jobs_running 工具用。"""
    with _lock:
        jobs = [j for j in _jobs.values() if j.get("user_id") == user_id]
    return [{"id": j["id"], "status": j["status"], "novel_id": j.get("novel_id"), "chapter": j.get("chapter"),
             "progress": _progress_view(j), "last_log": (j["log"][-1].get("message") if isinstance(j["log"][-1], dict) else j["log"][-1])
                         if j["log"] else None} for j in jobs]


assistant_tools.jobs_source = _jobs_view


@app.get("/jobs/{job_id}")
def get_job(job_id: str, user: dict = Depends(current_user)):
    with _lock:
        job = _jobs.get(job_id)
    if job is None or job.get("user_id") != user["id"]:
        raise HTTPException(404, detail=msg("job.not_found"))
    # 部分产物有几百 KB，轮询每 1.5 秒一次，只带批数；要看再走 /partial 取。调试日志只给管理员
    out = {k: v for k, v in job.items() if k not in ("user_id", "partial", "debug_log")}
    _sys_error(out)
    out["manifest"] = _public_manifest(job.get("manifest"))
    out["progress"] = _progress_view(job)
    out["partial_batches"] = (job.get("partial") or {}).get("batches_done", 0)
    return out


@app.get("/jobs/{job_id}/partial")
def get_job_partial(job_id: str, user: dict = Depends(current_user)):
    """已完成批次的合并结果（只读预览）。整章成功后不再提供，失败时保留。"""
    with _lock:
        job = _jobs.get(job_id)
    if job is None or job.get("user_id") != user["id"]:
        raise HTTPException(404, detail=msg("job.not_found"))
    if not job.get("partial"):
        raise HTTPException(404, detail=msg("job.no_partial"))
    return job["partial"]


def _frozen_of(record: dict) -> Optional[list]:
    """一条记录的冻结证据：清单里的冻结句单元；旧记录没有清单，就用它当时产物里的句单元。"""
    frozen = ((record.get("manifest") or {}).get("scope") or {}).get("units")
    if not frozen:
        frozen = [{k: unit.get(k) for k in ("id", "text", "para")}
                  for unit in ((record.get("result") or {}).get("source") or {})
                  .get("units") or []]
    return frozen or None


def _reverify(existing: dict, result: dict,
              context: Optional[novel_memory.NovelContext] = None):
    """人工编辑后的整份复验。不合格标 draft_invalid 但照样保存（不丢人的工作）。
    小说章节的版本另带长期记忆软核查（只记 MEDIUM，不影响状态）。"""
    doc = copy.deepcopy(result)
    frozen = _frozen_of(existing)
    probe = verification.verify_document(doc, frozen_units=frozen)
    verification.recompute_coverage_field(doc, probe.coverage)
    report = verification.verify_document(doc, frozen_units=frozen)
    report.findings.extend(novel_memory.soft_findings(doc, context))
    previous_status = existing.get("status")
    status = ((previous_status if previous_status in
               ("succeeded", "completed_with_warnings") else "succeeded")
              if report.ok else "draft_invalid")
    return doc, report, status, frozen


# ---------- 小说级会话：小说 → 章节 → 版本 ----------

_migrated_users: set = set()


def novel_user(user: dict = Depends(current_user)) -> dict:
    """小说接口的守门人：在 current_user 之上，首次访问时把旧数据迁到小说结构下。"""
    if user["id"] not in _migrated_users:
        try:
            r = novels.migrate_legacy(user["id"])
            if r.get("migrated") and (r.get("novels") or r.get("chapters")):
                print(f"[novels] 旧数据已迁移：{r}", flush=True)  # i18n: internal
        except OSError as e:
            print(f"[novels] 旧数据迁移失败（旧接口仍可用）：{e!r}", flush=True)  # i18n: internal
        _migrated_users.add(user["id"])
    return user


def _novel_call(fn, *args, **kwargs):
    """把存储层的业务异常翻成 HTTP 状态码。"""
    try:
        return fn(*args, **kwargs)
    except novels.NotFound as e:
        raise HTTPException(404, detail=to_detail(e))
    except novels.Busy as e:
        raise HTTPException(409, detail=to_detail(e))
    except novels.NovelError as e:
        raise HTTPException(422, detail=to_detail(e))


class NovelBody(BaseModel):
    title: Optional[str] = None
    # 小说级默认制作参数（ConvertParams 的字段，作品名/章节名除外）
    params: Optional[dict] = None


class ChapterBody(BaseModel):
    title: Optional[str] = None
    text: Optional[str] = None
    order: Optional[int] = None


class VersionRequest(BaseModel):
    # 本次转换对小说默认参数的覆写（只存在本版本里）
    overrides: dict = Field(default_factory=dict)
    strict: bool = False
    lang: Optional[str] = None      # 界面语言：偏好整理的输出语言跟随它（只收 zh / en）


_PARAM_FIELDS = set(ConvertParams.__dataclass_fields__) - {"work_title", "chapter"}


def _clean_params(params: Optional[dict]) -> dict:
    unknown = set(params or {}) - _PARAM_FIELDS
    if unknown:
        raise HTTPException(422, detail=msg("novel.unknown_params", keys=sorted(unknown)))
    return dict(params or {})


@app.get("/novels")
def novels_list(user: dict = Depends(novel_user)):
    return {"novels": novels.list_novels(user["id"])}


@app.post("/novels")
def novels_create(body: NovelBody, user: dict = Depends(novel_user)):
    return _novel_call(novels.create_novel, user["id"], body.title or "",
                       _clean_params(body.params))


@app.get("/novels/{nid}")
def novels_get(nid: str, user: dict = Depends(novel_user)):
    return _novel_call(novels.get_novel, user["id"], nid)


@app.get("/novels/{nid}/summary")
def novels_summary(nid: str, user: dict = Depends(novel_user)):
    """概览、费用表、左栏章节卡片用：花费与各章进度汇总（只读，读会话不重算指纹）。"""
    return _novel_call(summary.novel_summary, user["id"], nid)


@app.patch("/novels/{nid}")
def novels_update(nid: str, body: NovelBody, user: dict = Depends(novel_user)):
    params = _clean_params(body.params) if body.params is not None else None
    return _novel_call(novels.update_novel, user["id"], nid, title=body.title,
                       params=params)


def _purge_safety(user_id: str, nid: str, cid: Optional[str] = None) -> None:
    """用户要删作品或章节：先把拦截记录里对应的摘录与理由清空并记下已删范围（之后迟到的记录也不留摘录）。
    清理失败抛 503（safety.purge_failed），调用方不删，用户可重试。"""
    try:
        safety_store.purge(user_id, nid, cid)
    except OSError as e:
        log.warning("清空拦截摘录失败 user=%s novel=%s %s", user_id, nid, type(e).__name__)  # i18n: internal
        raise HTTPException(503, detail=msg("safety.purge_failed"))


def _purge_safety_item(user_id: str, nid: str, cid: str, vid: str, clip_id: Optional[str] = None) -> None:
    """用户要删某个版本或自由节点：先清归属于它的拦截摘录与理由；清不了抛 503（safety.purge_failed），调用方不删。"""
    try:
        safety_store.purge_item(user_id, nid, cid, vid, clip_id)
    except OSError as e:
        log.warning("清空拦截摘录失败 user=%s novel=%s %s", user_id, nid, type(e).__name__)  # i18n: internal
        raise HTTPException(503, detail=msg("safety.purge_failed"))


@app.delete("/novels/{nid}")
def novels_delete(nid: str, user: dict = Depends(novel_user)):
    _novel_call(novels.get_novel, user["id"], nid)          # 不存在先 404，不留已删范围
    _purge_safety(user["id"], nid)                           # 先清再删：清理失败作品保持不删
    _novel_call(novels.delete_novel, user["id"], nid)
    return {"deleted": nid}


@app.post("/novels/{nid}/chapters")
def chapters_create(nid: str, body: ChapterBody, user: dict = Depends(novel_user)):
    return _novel_call(novels.create_chapter, user["id"], nid, body.title or "",
                       body.text or "", body.order)


@app.get("/novels/{nid}/chapters/{cid}")
def chapters_get(nid: str, cid: str, user: dict = Depends(novel_user)):
    return _novel_call(novels.get_chapter, user["id"], nid, cid)


@app.patch("/novels/{nid}/chapters/{cid}")
def chapters_update(nid: str, cid: str, body: ChapterBody,
                    user: dict = Depends(novel_user)):
    return _novel_call(novels.update_chapter, user["id"], nid, cid,
                       title=body.title, text=body.text, order=body.order)


@app.delete("/novels/{nid}/chapters/{cid}")
def chapters_delete(nid: str, cid: str, user: dict = Depends(novel_user)):
    _novel_call(novels.get_chapter, user["id"], nid, cid)    # 不存在先 404，不留已删范围
    _purge_safety(user["id"], nid, cid)                      # 先清再删：清理失败章节保持不删
    _novel_call(novels.delete_chapter, user["id"], nid, cid)
    return {"deleted": cid}


def _strings(v) -> list:
    """任意 JSON 值里的全部字符串叶子（按出现顺序）。"""
    if isinstance(v, str):
        return [v] if v.strip() else []
    if isinstance(v, dict):
        return [s for x in v.values() for s in _strings(x)]
    if isinstance(v, (list, tuple)):
        return [s for x in v for s in _strings(x)]
    return []


def _injected_items(params: ConvertParams, seed: Optional[dict],
                    context: novel_memory.NovelContext) -> list:
    """转换时随原文一起送给模型的、用户能手写的文字，按条返回：制作参数里的全部文字
    （作品标题、章节标题、风格前缀、色调等，服务端不限定取值，一律当自由文本）、梗概、每张资产卡、
    每章标题与摘要、人物名与状态备注及所在章节标题、每条创作限制、两层偏好里注入转换提示词的文字
    （关着或为空不送；不含视频画面短句，那段只在保存时检查）。平时命中缓存、零成本；策略版本升级后旧偏好文字会重新被查。
    与 pipeline/prompt.py 的【制作参数】、novel_memory 的注入块保持同步。"""
    items = [str(getattr(params, f.name) or "") for f in dataclasses.fields(params)]
    items += [context.outline or ""]
    for group in (seed or {}).values():
        cards = group if isinstance(group, (list, tuple)) else [group]
        items += ["\n".join(_strings(card)) for card in cards]
    for title, s in context.synopses:
        items += [str(title or ""), s]
    items += [str(n or "") for n in context.names.values()]
    for e in context.lifecycle:
        since = e.get("since") or {}
        items += [str(e.get("detail") or ""), str(since.get("chapter_title") or ""), str(since.get("unit_ref") or "")]
    for c in context.constraints:
        items += [str(c.get("text") or ""), str(c.get("negative_prompt") or "")]
    items += [context.user_pref or "", context.novel_pref or ""]
    return [i.strip() for i in items if i and i.strip()]


def _run_version_job(job: dict, user_id: str, nid: str, cid: str, text: str,
                     params: ConvertParams, strict: bool) -> None:
    """新接口：转换某章，产物落成该章的一个版本；本章还没有采用版时自动采用。"""
    def after_success(job, note):
        chapter = novels.get_chapter(user_id, nid, cid)
        if chapter.get("adopted_version"):
            note("job.event.archived")
            return
        r = novels.adopt_version(user_id, nid, cid, job["id"])
        note("job.event.adopted", added=r["added"], merged=r["merged"])
        if _schedule_digest(user_id, nid, cid):
            note("job.event.digest_queued")

    try:
        # 前置读取也在保护里：排队期间章节或小说被删，这里会抛 NotFound，不能让任务永远停在进行中
        seed = novels.seed_assets(user_id, nid)
        if seed:
            _job_note(job, "job.event.seed_assets", title=params.work_title, n=sum(len(v) for v in seed.values()))
        numbering = novels.start_numbering(user_id, nid, cid)
        if numbering:
            _job_note(job, "job.event.numbering", unit=f"u{numbering['next_unit']:04d}",
                      episode=f"E{numbering['next_episode']:02d}")
        context = novels.novel_context(user_id, nid, cid)
        if context.has_memory():
            _job_note(job, "job.event.memory", lifecycle=len(context.lifecycle), synopses=len(context.synopses),
                      outline=ref("job.event.with_outline") if context.outline else "",
                      constraints=len(context.constraints))
        if context.user_pref or context.novel_pref:
            _job_note(job, "job.event.preference")
        if safety_gate.enabled():
            _job_note(job, "job.event.safety_check")
            sctx = {"stage": "convert", "user_id": user_id, "novel_id": nid, "chapter_id": cid,
                    "version_id": job["id"]}
            safety_gate.check_sync(text, sctx)                                   # 章节原文
            safety_gate.check_items_sync(_injected_items(params, seed, context), sctx)  # 用户手写的注入文本
        preference_jobs.bump(user_id, nid)          # 通过内容检查、进入执行：两层偏好的生成计数各 +1（自己吞异常）
        _execute(job, text, params, strict, seed,
                 lambda status, **f: novels.update_version_state(
                     user_id, nid, cid, job["id"], status, **f),
                 after_success, numbering, context)
    except Exception as e:      # 前置读取失败（仍是 queued），或 _execute 初始化阶段抛出（已置 running）
        was_queued = job.get("status") == "queued"      # 没进 _execute：吞掉；进了 _execute：收尾后照旧上抛
        if job.get("status") in ("queued", "running"):    # 仍是活动状态才收尾；已形成的终态不覆盖
            job["status"] = "failed"
            m = (e.as_msg() if error_refs.expected(e) else
                 error_refs.unexpected(e, "job.crashed", user_id=user_id, where=f"convert {nid}/{cid}/{job['id']}"))
            render_session.set_error(job, m)
            try:    # 章节或小说已删就没有版本记录可写；get_version 先查，不会重建目录
                novels.update_version_state(user_id, nid, cid, job["id"], "failed",
                                            error=job["error"], error_msg=job["error_msg"])
            except (OSError, ValueError, LookupError):
                pass
        if not was_queued:
            raise
    finally:
        job["finished_at"] = store.now_iso()     # 任务队列的「已结束」按它排序、显示


def _digest_chat():
    """章后整理用的模型（测试替换成 FakeChat）。"""
    return ChatInvoker(load_settings())


def _run_digest(user_id: str, nid: str, cid: str) -> None:
    """采用版本后的一次小调用：生命周期提议 + 本章摘要。失败只记在章节上，
    不影响已经采用的版本——这是锦上添花，人可以手动补。"""
    chat, ok = None, False
    try:
        vid, units, characters = novels.digest_input(user_id, nid, cid)
        chat = _digest_chat()
        proposals, synopsis, dropped = novel_memory.run_digest(chat, units, characters)
        novels.record_digest(user_id, nid, cid, vid, proposals, synopsis, dropped)
        ok = True
    except Exception as e:  # 网络/解析/章节被删——都只是这一步没做成
        fields: dict = {}
        if error_refs.expected(e):
            # 可预期的（章节被删、没有采用版、已映射的模型服务错误）：原因本身就说清楚了，不记编号
            render_session.set_error(fields, e)
        elif isinstance(e, LLMError) and e.code:
            # needs_ref 的模型服务错误：保留 llm.bad_request，带编号（设计审查 I2）
            render_session.set_error(fields, error_refs.unexpected(
                e.__cause__ or e, e.code, user_id=user_id, where=f"digest {nid}/{cid}"))
        else:
            # 日志走缺省的 server.errors（R13 只给 runner 与合成保留原 logger）
            render_session.set_error(fields, error_refs.unexpected(
                e, "chapter.digest.failed", user_id=user_id, where=f"digest {nid}/{cid}"))
        try:
            novels.set_digest_state(user_id, nid, cid, "failed", **fields)
        except (OSError, ValueError, LookupError):
            pass
    finally:
        if chat is not None:
            _record_chat_usage(user_id, nid, cid, chat, ok)


def _schedule_digest(user_id: str, nid: str, cid: str) -> bool:
    if not load_settings().chapter_digest:
        novels.set_digest_state(user_id, nid, cid, "off")
        return False
    novels.set_digest_state(user_id, nid, cid, "running")
    _executor.submit(_run_digest, user_id, nid, cid)
    return True


def _start_version(user: dict, nid: str, cid: str, overrides: dict, strict: bool) -> dict:
    """转换本章 → 新版本（接口与助手共用）。返回 job_id（即版本 id），进度/分批预览照旧走 /jobs。"""
    novel = _novel_call(novels.get_novel, user["id"], nid)
    chapter = _novel_call(novels.get_chapter, user["id"], nid, cid)
    text = chapter.get("text") or ""
    if not text.strip():
        raise HTTPException(422, detail=msg("chapter.no_text"))
    raw = auth.get_user_raw(user["id"])
    cap = raw.get("monthly_cap_usd") if raw else None
    if cap is not None and usage.month_spent(user["id"], pricing.load()) >= cap:
        raise HTTPException(429, detail=msg("usage.monthly_cap"))
    merged = {**_clean_params(novel.get("params")), **_clean_params(overrides)}
    params = ConvertParams(**{**merged, "work_title": novel["title"],
                              "chapter": chapter["title"]})
    job_id = uuid.uuid4().hex[:12]
    _novel_call(novels.create_version, user["id"], nid, cid, job_id,
                {**merged, "strict": strict}, text)
    job = {"id": job_id, "user_id": user["id"], "status": "queued", "log": [],
           "debug_log": [], "result": None, "quality_report": None, "quality_msg": None,
           "error": None, "error_msg": None, "persisted": True,
           "created_at": store.now_iso(), "work_title": novel["title"],
           "chapter": chapter["title"], "chars": len(text), "progress": {},
           "partial": None, "novel_id": nid, "chapter_id": cid, "version_id": job_id}
    with _lock:
        _jobs[job_id] = job
    _executor.submit(_run_version_job, job, user["id"], nid, cid, text, params, strict)
    return {"job_id": job_id, "version_id": job_id, "status_url": f"/jobs/{job_id}"}


@app.post("/novels/{nid}/chapters/{cid}/versions")
def versions_create(nid: str, cid: str, req: VersionRequest,
                    user: dict = Depends(novel_user)):
    """转换本章 → 新版本。返回 job_id（即版本 id），进度/分批预览照旧走 /jobs。"""
    _pref_signal(_pref_lang, user["id"], nid, req.lang)
    return _start_version(user, nid, cid, req.overrides, req.strict)


@app.get("/novels/{nid}/chapters/{cid}/versions/{vid}")
def versions_get(nid: str, cid: str, vid: str, user: dict = Depends(novel_user)):
    return _version_view(_novel_call(novels.get_version, user["id"], nid, cid, vid))


def _check_version_doc(user: dict, nid: str, cid: str, vid: str, doc: dict) -> dict:
    """人工编辑后的整份复验，不保存（助手出对比卡时预先告诉用户）：{ok, warnings（最多 5 条，隐去服务器目录，每条是 verify.finding 消息对象，detail 是该条规则的消息对象）}。"""
    existing = _novel_call(novels.get_version, user["id"], nid, cid, vid)
    context = _novel_call(novels.novel_context, user["id"], nid, cid)
    _doc, report, _status, _frozen = _reverify(existing, doc, context)
    return {"ok": report.ok,
            "warnings": [_hide_root_deep(msg("verify.finding", path=f.object_path, detail=f.as_msg()),
                                         auth.DATA_DIR) for f in report.errors][:5]}


def _pref_signal(fn, *args) -> None:
    """记偏好线索：失败只记日志，绝不影响保存、采用、选片、对话这些主流程。"""
    try:
        fn(*args)
    except Exception as e:  # noqa: BLE001
        log.warning("偏好线索写入失败 %s", type(e).__name__)  # i18n: internal


def _pref_lang(uid: str, nid: str, lang) -> None:
    """记下界面语言到两层偏好（只收 zh / en，其余忽略；不传保持原值）。"""
    preference_store.set_lang(uid, None, lang)
    preference_store.set_lang(uid, nid, lang)


def _save_version_doc(user: dict, nid: str, cid: str, vid: str, doc: dict,
                      source: str = "manual", tool_call_id: Optional[str] = None, turn: Optional[str] = None) -> dict:
    """人工编辑 + 整份复验后保存（接口与助手共用）。不合格标 draft_invalid 但照样保存；采用版被改了，长期记忆随之更新。
    source：manual 手改 / assistant 助手改 / undo 撤销助手的修改；tool_call_id 是助手那次工具调用的编号，
    turn 是那一轮对话（用户那条消息）的编号。
    保存后按改前改后的镜头记偏好线索（撤销不记，并删去被撤销的那一条）。"""
    existing = _novel_call(novels.get_version, user["id"], nid, cid, vid)
    context = _novel_call(novels.novel_context, user["id"], nid, cid)
    doc, report, status, frozen = _reverify(existing, doc, context)
    v = _novel_call(novels.update_version_result, user["id"], nid, cid, vid, doc,
                    verification=report.to_dict(), status=status, frozen_units=frozen)
    _pref_signal(preference_store.record_shot_edits, user["id"], nid, cid, vid,
                 existing.get("result") or {}, doc, source, tool_call_id, turn)
    return {"id": vid, "edited_at": v["edited_at"], "status": status,
            "verification": report.to_dict()}


def _record_adopt(uid: str, nid: str, cid: str, vid: str) -> None:
    chapter = novels.get_chapter(uid, nid, cid)
    doc = novels.get_version(uid, nid, cid, vid).get("result") or {}
    preference_store.record_adopt(uid, nid, cid, vid, len(chapter.get("versions") or []), doc)


@app.put("/novels/{nid}/chapters/{cid}/versions/{vid}")
def versions_update(nid: str, cid: str, vid: str,
                    result: dict = Body(..., embed=False),
                    user: dict = Depends(novel_user)):
    """人工编辑 + 整份复验。采用版被改了，长期记忆随之按改后的产物更新。"""
    return _save_version_doc(user, nid, cid, vid, result)


@app.delete("/novels/{nid}/chapters/{cid}/versions/{vid}")
def versions_delete(nid: str, cid: str, vid: str, user: dict = Depends(novel_user)):
    # 校验（404、采用中、出片在跑的 409）都过了才清摘录，清不了 503 不删；清理回调在删除函数的锁内执行
    _novel_call(novels.delete_version, user["id"], nid, cid, vid,
                before_delete=lambda: _purge_safety_item(user["id"], nid, cid, vid))
    return {"deleted": vid}


@app.post("/novels/{nid}/chapters/{cid}/versions/{vid}/adopt")
def versions_adopt(nid: str, cid: str, vid: str, user: dict = Depends(novel_user)):
    r = _novel_call(novels.adopt_version, user["id"], nid, cid, vid)
    if r.get("changed"):
        r["digest"] = "running" if _schedule_digest(user["id"], nid, cid) else "off"
        _pref_signal(_record_adopt, user["id"], nid, cid, vid)      # 人工采用才记；首个成功版本的自动采用不走这里
    return r


@app.post("/novels/{nid}/chapters/{cid}/digest")
def chapters_digest(nid: str, cid: str, user: dict = Depends(novel_user)):
    """手动重跑章后整理（上次失败、或关着开关时采用的）。"""
    _novel_call(novels.digest_input, user["id"], nid, cid)
    if not load_settings().chapter_digest:
        log.warning("章后整理已关闭（STORYBOARD_CHAPTER_DIGEST=0），拒绝手动重跑 user=%s novel=%s chapter=%s",  # i18n: internal
                    user["id"], nid, cid)
        raise HTTPException(422, detail=msg("chapter.digest.off"))
    _schedule_digest(user["id"], nid, cid)
    return {"digest": "running"}


@app.get("/novels/{nid}/memory")
def memory_get(nid: str, user: dict = Depends(novel_user)):
    return _novel_call(novels.get_memory, user["id"], nid)


@app.put("/novels/{nid}/memory/assets/{kind}/{card_id}")
def memory_asset_upsert(nid: str, kind: str, card_id: str,
                        card: dict = Body(..., embed=False),
                        user: dict = Depends(novel_user)):
    if card.get("id") != card_id:
        raise HTTPException(422, detail=msg("novel.asset.id_mismatch", got=str(card.get("id")), want=card_id))
    return _novel_call(novels.upsert_asset, user["id"], nid, kind, card)


@app.delete("/novels/{nid}/memory/assets/{kind}/{card_id}")
def memory_asset_delete(nid: str, kind: str, card_id: str,
                        user: dict = Depends(novel_user)):
    _novel_call(novels.delete_asset, user["id"], nid, kind, card_id)
    return {"deleted": card_id}


# ---------- 渲染任务包 ----------

def _render_gate(doc: dict, record: Optional[dict]):
    """分镜未通过独立验证禁止进入付费渲染（渲染任务包与出片共用）。会改写 doc 的覆盖率字段。"""
    frozen = _frozen_of(record) if record else None
    probe = verification.verify_document(doc, frozen_units=frozen or None)
    verification.recompute_coverage_field(doc, probe.coverage)
    report = verification.verify_document(doc, frozen_units=frozen or None)
    if not report.ok:
        # 附加字段 verification 名字与内容不变（前端 ApiError.verification 在读）
        raise HTTPException(422, detail={**msg("verify.gate.blocked"), "verification": report.to_dict()})
    return report


class RenderPlanRequest(BaseModel):
    """要渲染的分镜。传当前屏幕上的产物而不是只按 run_id 取，
    这样人工编辑还没保存也能先导出来看提示词与费用。"""
    result: dict
    max_clip_seconds: float = Field(15.0, gt=0, le=60)
    run_id: Optional[str] = None
    include_markdown: bool = True
    # 费率档位；cny_per_second 显式覆盖（拿真实账单标定后填这里最准）
    model: str = render_plan_mod.DEFAULT_TIER
    cny_per_second: Optional[float] = Field(None, gt=0, le=1000)


@app.post("/render/plan")
def render_plan(req: RenderPlanRequest, user: dict = Depends(current_user)):
    """分镜 IR → 渲染任务清单（+ 人读版生产包）。

    只读操作，不碰 IR 也不落盘：这一步的价值是让人在花钱之前，先逐条核对
    提示词、看清楚要出几张图、以及这一章大概要烧多少钱。
    """
    doc = copy.deepcopy(req.result)
    record = None
    if req.run_id:
        try:
            record = novels.find_version(user["id"], req.run_id)
        except ValueError as e:
            raise HTTPException(400, detail=to_detail(e))
        if record is None:
            raise HTTPException(404, detail=msg("chapter.version.not_found"))
    report = _render_gate(doc, record)
    try:
        plan = render_plan_mod.build_plan(doc, req.max_clip_seconds, req.run_id,
                                          req.model, req.cny_per_second)
    except (KeyError, TypeError) as e:
        raise HTTPException(422, detail=msg("film.plan.incomplete", detail=vendor(e)))

    packs = []
    if req.include_markdown:
        for ep in doc.get("episodes") or []:
            packs.append({"episode": ep.get("id"),
                          "title": ep.get("title", ""),
                          "markdown": seedance.render_episode(
                              doc, ep, req.max_clip_seconds)})
    return {"plan": plan, "packs": packs, "verification": report.to_dict()}


class KeyframesRequest(BaseModel):
    result: dict


@app.post("/render/keyframes")
def render_keyframes(req: KeyframesRequest, user: dict = Depends(current_user)):
    """每镜一条关键帧出图提示词。传屏幕上的产物（可能还没保存），改完镜头立刻能看到变化。"""
    try:
        return {"keyframes": keyframes_mod.keyframe_plan(req.result)}
    except (KeyError, TypeError, AttributeError) as e:
        raise HTTPException(422, detail=msg("film.keyframes.incomplete", detail=vendor(e)))


_KF = "/novels/{nid}/chapters/{cid}/versions/{vid}/keyframes"


@app.get(_KF)
def keyframes_list(nid: str, cid: str, vid: str, user: dict = Depends(novel_user)):
    return {"shots": _novel_call(novels.list_keyframes, user["id"], nid, cid, vid)}


@app.put(_KF + "/{shot_id}")
async def keyframes_put(nid: str, cid: str, vid: str, shot_id: str, request: Request,
                        user: dict = Depends(novel_user)):
    data = await request.body()
    return _novel_call(novels.save_keyframe, user["id"], nid, cid, vid, shot_id,
                       request.headers.get("content-type", ""), data)


@app.get(_KF + "/{shot_id}")
def keyframes_get(nid: str, cid: str, vid: str, shot_id: str,
                  user: dict = Depends(novel_user)):
    path, kind = _novel_call(novels.keyframe_file, user["id"], nid, cid, vid, shot_id)
    return FileResponse(path, media_type=kind)


@app.delete(_KF + "/{shot_id}")
def keyframes_delete(nid: str, cid: str, vid: str, shot_id: str,
                     user: dict = Depends(novel_user)):
    _novel_call(novels.delete_keyframe, user["id"], nid, cid, vid, shot_id)
    return {"deleted": shot_id}


_STYLE = "/novels/{nid}/style-image"


@app.get(_STYLE)
def style_image_get(nid: str, user: dict = Depends(novel_user)):
    path, kind = _novel_call(novels.style_image_file, user["id"], nid)
    return FileResponse(path, media_type=kind, headers={"Cache-Control": "no-store"})


@app.put(_STYLE)
async def style_image_put(nid: str, request: Request, user: dict = Depends(novel_user)):
    return _novel_call(novels.save_style_image, user["id"], nid,
                       request.headers.get("content-type", ""), await request.body())


@app.delete(_STYLE)
def style_image_delete(nid: str, user: dict = Depends(novel_user)):
    _novel_call(novels.delete_style_image, user["id"], nid)
    return {"deleted": True}


# ---------- 出片（视频生成）：会话在 chapters/<cid>/render/<vid>/，不进 IR ----------

_R = "/novels/{nid}/chapters/{cid}/versions/{vid}/render"


def _keyframe_paths(uid: str, nid: str, cid: str, vid: str) -> dict:
    return {sid: novels.keyframe_file(uid, nid, cid, vid, sid)[0]
            for sid in novels.list_keyframes(uid, nid, cid, vid)}


def _render_ctx(user: dict, nid: str, cid: str, vid: str, gate: bool = True) -> tuple:
    """(会话目录, 已保存的分镜, 关键帧, 归属)。出片只用已保存的版本内容；gate 时过验证门。"""
    uid = user["id"]
    record = _novel_call(novels.get_version, uid, nid, cid, vid)
    root = _novel_call(novels.render_dir, uid, nid, cid, vid)
    doc = record.get("result") or {}
    if gate:
        if not doc.get("episodes"):
            raise HTTPException(422, detail=msg("film.session.no_storyboard"))
        _render_gate(copy.deepcopy(doc), record)
    owner = {"user_id": uid, "nid": nid, "cid": cid, "vid": vid}
    return root, doc, _keyframe_paths(uid, nid, cid, vid), owner


def _render_call(fn, *args, **kwargs):
    """把出片会话的业务异常翻成 HTTP 状态码；带代码的给消息对象（spec §3.2）。"""
    try:
        return fn(*args, **kwargs)
    except render_session.NotFound as e:
        raise HTTPException(404, detail=_public_detail(to_detail(e)))
    except render_session.Conflict as e:
        raise HTTPException(409, detail=_public_detail(to_detail(e, expected_cny=e.expected_cny)))
    except render_session.Corrupt:
        raise HTTPException(500, detail=msg("film.session.corrupt_admin"))
    except render_session.SessionError as e:
        raise HTTPException(422, detail=_public_detail(to_detail(e)))


def _public_detail(d):
    """HTTP 错误的 detail：带代码的消息过普通用户出口（旧代码归一、原文打码），附加字段（如 expected_cny）保留。"""
    if isinstance(d, dict) and d.get("code"):
        extra = {k: v for k, v in d.items() if k not in ("code", "params", "message", "ref")}
        return {**public.public_msg(d), **extra}
    return d


def _film_view(s: dict, lenient: bool = False) -> dict:
    """出片会话给界面的视图：会话层的完整视图过一遍普通用户出口（不带厂商、模型、厂商任务号、下载地址）。
    排队中、正等内容检查结论的段与自由节点标 safety_checking。"""
    tier = render_tiers.tier_of(s.get("provider"), s.get("model"))
    v = _render_call(render_session.view, s, lenient or tier is None)      # 映射外的组合（下线的档位）走降级序列化，不抛
    out = public.film_view(v, tier=tier,
                           tiers=render_tiers.options(), rate_note=compact(msg("rate.video")))
    owner = s.get("owner")
    for key in ("clips", "free"):
        for item in out.get(key) or []:
            if item.get("state") == "queued" and _render_runner.is_checking(owner, item["id"]):
                item["safety_checking"] = True
    return out


def _style_for(uid: str, nid: str) -> Optional[dict]:
    """这部小说当前的风格参考图（data URI + 哈希）。

    以小说记录里的元数据为准（没有元数据即没有图，哪怕目录里有残留文件）；
    哈希按实际读到的字节算，data URI 也用这同一份字节，记下的就是发出去的。
    """
    try:
        path, _ = novels.style_image_file(uid, nid)
        data = path.read_bytes()
    except (novels.NotFound, OSError):
        return None
    return {"source": render_compose.data_uri_bytes(data, path), "hash": hashlib.sha256(data).hexdigest()}


def _render_request(root, s: dict, clip: dict):
    """出片线程提交前：剧本段按已保存的分镜与关键帧重建厂商请求；自由节点按它存的正文与参考组装。
    作品层偏好开着且有视频画面短句时，附在提示词末尾（不进指纹、不进内容检查的 hash，保存时已检查过）。"""
    o = s["owner"]
    record = novels.get_version(o["user_id"], o["nid"], o["cid"], o["vid"])
    provider = render_providers.get_video(s["provider"])
    kfs = _keyframe_paths(o["user_id"], o["nid"], o["cid"], o["vid"])
    style = _style_for(o["user_id"], o["nid"])
    try:
        pref = preference_store.video_phrase(o["user_id"], o["nid"])
    except Exception as e:  # noqa: BLE001  读不到偏好不能挡住出片：按没有偏好提交
        log.warning("读取画面偏好失败 %s", type(e).__name__)  # i18n: internal
        pref = ""
    if render_session.is_free(clip["id"]):
        return render_compose.request_for_free(
            record.get("result") or {}, s, clip, keyframes=kfs, tail_frame=render_free.tail_frame(root, s, clip),
            caps=provider.caps(s["model"]), rewrite=provider.rewrite_prompt, style=style,
            names=clip.get("safety_proof"),      # 检查时的资产名称凭据（内容检查关闭时为 None，按版本现读）
            pref_video=pref)
    return render_compose.request_for(
        record.get("result") or {}, s, clip,
        keyframes=kfs, relay_frame=render_session.relay_frame(root, s, clip),
        caps=provider.caps(s["model"]), rewrite=provider.rewrite_prompt, style=style, pref_video=pref)


def _render_submitted(root, s: dict, clip: dict) -> None:
    """出片线程：一段或一个自由节点提交成功、任务号写回之后，两层偏好的生成计数各 +1。"""
    o = s["owner"]
    preference_jobs.bump(o["user_id"], o["nid"])


def _render_safety(root, s: dict, clip: dict) -> str:
    """出片线程提交前的内容检查：lookup 只查结论缓存；还没有结论的（含词表命中的，词表只是线索）交给 safety 的线程池
    由分类器裁决，本轮等。
    文本用会话里存的提示词（段），或自由节点的正文加它引用的各资产名称（与请求里追加的参考行同一拼法）。
    自由节点通过时返回 ("pass", 资产 id → 名称)：组装请求只用这份检查过的名称。"""
    o = s["owner"]
    sctx = {"stage": "video", "user_id": o["user_id"], "novel_id": o["nid"], "chapter_id": o["cid"],
            "version_id": o["vid"], "clip_id": clip["id"]}
    names = None
    if render_session.is_free(clip["id"]):
        record = novels.get_version(o["user_id"], o["nid"], o["cid"], o["vid"])
        names = render_compose.free_ref_names(record.get("result") or {}, clip)
        text = render_compose.free_check_text(clip, names)
    else:
        text = clip.get("prompt") or ""
        try:    # 章节级放行：该章转换阶段被放行、且版本放行后没改过 → 提示词按通过处理（自由节点正文是手写的，不适用）
            edited_at = (novels.get_version(o["user_id"], o["nid"], o["cid"], o["vid"]) or {}).get("edited_at")
            if safety_gate.chapter_pass(text, sctx, edited_at):
                return "pass"
        except Exception as e:  # noqa: BLE001  取不到版本就按普通检查走
            log.warning("章节放行判定失败 %s", type(e).__name__)  # i18n: internal
    waiter = (o["user_id"], o["nid"], o["cid"], o["vid"], clip["id"])   # 同一个片段每轮都是同一个等待者（与 runner 的检查键一致）
    result = safety_gate.lookup(text, sctx, waiter)
    if result is None:
        safety_gate.classify_async(text, sctx, waiter)          # 重复调用只登记一次，不重复分类
        return "wait"
    if result[0] == "block":
        raise safety_gate.blocked_error(result[2], result[1])
    if result[0] == "unavailable":
        raise safety_gate.unavailable_error()
    return ("pass", names) if names is not None else "pass"


render_video_base.record_reject = lambda code, detail: error_refs.record(code, detail, where="vendor")
_render_runner = render_runner.Runner(
    _render_request,
    poll_sec=float(os.environ.get("STORYBOARD_RENDER_POLL_SEC", "10")),
    max_parallel=int(os.environ.get("STORYBOARD_RENDER_PARALLEL", "2")),
    safety_check=_render_safety, safety_forget=safety_gate.forget, on_submitted=_render_submitted)


@app.on_event("startup")
def _safety_cleanup():
    """启动时清一次早于 90 天的拦截摘录与理由；之后写拦截记录时每天最多再清一次（safety.store.maybe_cleanup）。"""
    try:
        safety_store.cleanup()
    except Exception as e:  # noqa: BLE001  清理失败不能挡住启动
        log.warning("拦截记录清理失败 %s", type(e).__name__)  # i18n: internal


@app.on_event("startup")
def _start_render_runner():
    """出片线程随服务启动，续上重启前没跑完的段。STORYBOARD_RENDER_RUNNER=0 关闭（测试里手动 tick）。"""
    if os.environ.get("STORYBOARD_RENDER_RUNNER", "1") == "0":
        for path in Path(auth.DATA_DIR).glob(render_runner.SESSIONS_GLOB):   # 中断的合成照样收尾
            render_session.recover_compose(path.parent)
        return
    n = _render_runner.recover(auth.DATA_DIR)
    if n:
        print(f"[render] 续上 {n} 个出片会话", flush=True)
    _render_runner.start()


class RenderSettingsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")       # 厂商与厂商内档位不再从接口进来；带了就 422
    tier: Optional[str] = None                      # 中性档位 id（render/tiers.py）
    resolution: Optional[str] = None
    audio_mode: Optional[str] = None
    budget_cny: Optional[float] = Field(None, gt=0, le=100000)
    confirm_over_cny: Optional[float] = Field(None, ge=0, le=100000)


def _settings_patch(body: Optional[RenderSettingsBody]) -> dict:
    """请求体 → 会话层的设置修改：档位 id 换成厂商与厂商内档位。"""
    patch = body.model_dump(exclude_none=True) if body else {}
    tier = patch.pop("tier", None)
    if tier is not None:
        try:
            patch["provider"], patch["model"] = render_tiers.resolve(tier)
        except KeyError:
            raise HTTPException(422, detail=msg("film.settings.no_model"))
    return patch


class RenderRunBody(BaseModel):
    expected_cny: Optional[float] = Field(None, ge=0)
    lang: Optional[str] = None      # 界面语言：偏好整理的输出语言跟随它（只收 zh / en）


class RenderChosenBody(BaseModel):
    attempt: int = Field(ge=0)


class RenderClipBody(BaseModel):
    mute_native: bool


@app.post(_R + "/session")
def render_session_post(nid: str, cid: str, vid: str, body: Optional[RenderSettingsBody] = None,
                        user: dict = Depends(novel_user)):
    """过验证门、按设置切段，生成或重建会话（不花钱）。"""
    root, doc, kfs, owner = _render_ctx(user, nid, cid, vid)
    patch = _settings_patch(body)
    s = _render_call(render_session.build, root, doc, owner=owner, patch=patch, keyframes=kfs,
                     style=_style_for(owner["user_id"], owner["nid"]))
    return _film_view(s)


def _gate_status(user: dict, nid: str, cid: str, vid: str) -> dict:
    """出片页签的前置检查：验证门结果。读取时只报告不拦（建会话、出片照旧过门）。"""
    record = _novel_call(novels.get_version, user["id"], nid, cid, vid)
    doc = record.get("result") or {}
    if not doc.get("episodes"):
        return {"ok": False, "message": msg("film.session.no_storyboard")}
    try:
        _render_gate(copy.deepcopy(doc), record)
    except HTTPException as e:
        d = e.detail
        if isinstance(d, dict) and d.get("code"):
            return {"ok": False, "message": {k: d[k] for k in ("code", "params", "message") if k in d}}
        return {"ok": False, "message": d.get("message") if isinstance(d, dict) else str(d)}
    return {"ok": True, "message": None}


@app.get(_R + "/session")
def render_session_get(nid: str, cid: str, vid: str, user: dict = Depends(novel_user)):
    """查询；按当前已保存的分镜重算指纹并标过期（在跑的段不动），附验证门结果（只报告）。"""
    root, doc, kfs, owner = _render_ctx(user, nid, cid, vid, gate=False)
    if render_session.load(root) is None:
        raise HTTPException(404, detail=msg("film.session.none"))
    s = _render_call(render_session.build, root, doc, owner=owner, patch={}, keyframes=kfs,
                     allow_in_flight=True, style=_style_for(owner["user_id"], owner["nid"]))
    out = _film_view(s)
    out["gate"] = _gate_status(user, nid, cid, vid)
    return out


@app.patch(_R + "/session")
def render_session_patch(nid: str, cid: str, vid: str, body: RenderSettingsBody,
                         user: dict = Depends(novel_user)):
    """改设置（厂商、档位、分辨率、声音模式、上限）。有段在跑时 409。"""
    root, doc, kfs, owner = _render_ctx(user, nid, cid, vid)
    if render_session.load(root) is None:
        raise HTTPException(404, detail=msg("film.session.none"))
    s = _render_call(render_session.build, root, doc, owner=owner,
                     patch=_settings_patch(body), keyframes=kfs,
                     style=_style_for(owner["user_id"], owner["nid"]))
    return _film_view(s)


def _film_quote(user: dict, nid: str, cid: str, vid: str, clip_ids: Optional[list]) -> dict:
    """出片确认卡的预估：要出哪几段、合计多少元（不改段状态）。厂商与档位由用户在出片那一步选，所以要求已有会话。"""
    root, doc, kfs, owner = _render_ctx(user, nid, cid, vid)
    if render_session.load(root) is None:
        raise HTTPException(404, detail=msg("film.session.none_pick"))
    s = _render_call(render_session.build, root, doc, owner=owner, patch={}, keyframes=kfs,
                     allow_in_flight=True, style=_style_for(owner["user_id"], owner["nid"]))
    targets, total = _render_call(render_session.run_quote, s, clip_ids)
    return {"amount": total, "clips": [c["id"] for c in targets]}


def _film_run(user: dict, nid: str, cid: str, vid: str, clip_ids: Optional[list],
              expected_cny: Optional[float]) -> dict:
    """排队出片（接口与助手共用）：按已保存的分镜刷新会话再排队；确认金额由 queue_run 校验。"""
    root, doc, kfs, owner = _render_ctx(user, nid, cid, vid)
    _render_call(render_session.build, root, doc, owner=owner, patch={}, keyframes=kfs,
                 allow_in_flight=True, style=_style_for(owner["user_id"], owner["nid"]))
    moved: list = []
    s = _render_runner.migrate(       # 排队与作废同一临界区；只作废本次实际迁移到排队的段（批量不碰无关的段）
        owner, lambda: _render_call(render_session.queue_run, root, clip_ids, expected_cny, migrated=moved),
        lambda _s: moved)
    _render_runner.watch(root)
    return _film_view(s)


class RenderCancelBody(BaseModel):
    expect: Optional[Literal["free", "paid"]] = None    # 用户确认时的取消种类：free 不花钱 / paid 不等了


def _film_cancel(user: dict, nid: str, cid: str, vid: str, item_id: str, expect: Optional[str] = None) -> dict:
    """取消排队或生成中的一段 / 一个自由节点。还没提交：本地取消，不花钱。已提交：先请厂商取消（只有还在厂商
    那边排队的才取消得了）；取消不了就是「不等了」——这一条立即放开，那次尝试留给出片线程在后台盯到有结果。
    厂商调用在会话锁之外；两步之间状态变了由 session.cancel 抛 409。"""
    root = _novel_call(novels.render_dir, user["id"], nid, cid, vid)
    task_id, provider_name = _render_call(render_session.cancel_target, root, item_id, expect)
    confirmed = False
    if task_id is not None:
        try:
            provider = render_providers.get_video(provider_name)
        except (KeyError, render_video_base.ProviderError):
            provider = None                     # 厂商建不起来（如密钥被撤）：按取消不了处理
        confirmed = provider is not None and render_video_base.try_cancel(provider, task_id)
    s = _render_runner.migrate(       # 取消与作废同一临界区：出片线程不会在两步之间写回失败
        {"user_id": user["id"], "nid": nid, "cid": cid, "vid": vid},
        lambda: _render_call(render_session.cancel, root, item_id, task_id, confirmed, expect), {item_id})
    _render_runner.watch(root)                  # 不等了的那次还要盯；没有要盯的，下一轮自己放下
    out = _film_view(s, True)     # 厂商建不起来也要把已落账的取消如实返回
    out["cancel_outcome"] = "dequeued" if task_id is None else "cancelled" if confirmed else "abandoned"
    return out


@app.post(_R + "/clips/{clip_id}/cancel")
def render_clip_cancel(nid: str, cid: str, vid: str, clip_id: str, body: Optional[RenderCancelBody] = None,
                       user: dict = Depends(novel_user)):
    """取消这一段。响应是会话视图加 cancel_outcome：dequeued（还没提交）/ cancelled（厂商确认，不计费）/
    abandoned（不等了，厂商可能照常完成并计费）。不在跑、正在提交、已在取回 → 409；
    带 expect 而实际种类已变（排队中变成生成中等）→ 409 film.cancel.kind_changed，不动。"""
    return _film_cancel(user, nid, cid, vid, clip_id, body.expect if body else None)


@app.post(_R + "/clips/{clip_id}/run")
def render_clip_run(nid: str, cid: str, vid: str, clip_id: str,
                    body: Optional[RenderRunBody] = None, user: dict = Depends(novel_user)):
    """出这一段（试段或重做）。超过确认线时要带 expected_cny。"""
    _pref_signal(_pref_lang, user["id"], nid, body.lang if body else None)
    return _film_run(user, nid, cid, vid, [clip_id], body.expected_cny if body else None)


@app.post(_R + "/run")
def render_run_all(nid: str, cid: str, vid: str, body: RenderRunBody,
                   user: dict = Depends(novel_user)):
    """批量出剩余各段：必须带用户确认的预估金额，服务端重算不一致 409。"""
    _pref_signal(_pref_lang, user["id"], nid, body.lang)
    return _film_run(user, nid, cid, vid, None, body.expected_cny)


def _chosen_of(root, item_id: str):
    """这一段（或自由节点）现在选用的是第几次；没有会话或没有这一项给 None。"""
    try:
        s = render_session.load(root)
    except Exception:  # noqa: BLE001  读不出来交给后面的 set_chosen 报错
        return None
    return next((x.get("chosen") for x in render_session.items(s or {"clips": [], "free": []}) if x["id"] == item_id), None)


def _record_take(uid: str, nid: str, cid: str, vid: str, s: dict, item_id: str) -> None:
    item = next((x for x in render_session.items(s) if x["id"] == item_id), None)
    if item is not None:
        preference_store.record_take(uid, nid, cid, vid, item)


@app.put(_R + "/clips/{clip_id}/chosen")
def render_clip_chosen(nid: str, cid: str, vid: str, clip_id: str, body: RenderChosenBody,
                       user: dict = Depends(novel_user)):
    root = _novel_call(novels.render_dir, user["id"], nid, cid, vid)
    before = _chosen_of(root, clip_id)
    s = _render_call(render_session.set_chosen, root, clip_id, body.attempt)
    if before != body.attempt:
        _pref_signal(_record_take, user["id"], nid, cid, vid, s, clip_id)
    return _film_view(s)


@app.patch(_R + "/clips/{clip_id}")
def render_clip_patch(nid: str, cid: str, vid: str, clip_id: str, body: RenderClipBody,
                      user: dict = Depends(novel_user)):
    root = _novel_call(novels.render_dir, user["id"], nid, cid, vid)
    s = _render_call(render_session.set_mute, root, clip_id, body.mute_native)
    return _film_view(s)


class FreeCreateBody(BaseModel):
    from_clip: Optional[str] = None


class FreePatchBody(BaseModel):
    prompt: Optional[str] = Field(None, max_length=2000)
    refs: Optional[list[str]] = Field(None, max_length=20)
    first_frame: Optional[str] = None
    duration: Optional[float] = Field(None, gt=0, le=600)
    target: Optional[str] = None


def _free_ctx(user: dict, nid: str, cid: str, vid: str, gate: bool = False) -> tuple:
    """自由节点接口的前置：要有会话；按已保存的分镜刷新一次（挂靠段、时长、预估跟着走）；
    返回 (会话目录, 校验用的分镜 / 关键帧 / 有无风格图)。生成时 gate=True 过验证门。"""
    root, doc, kfs, owner = _render_ctx(user, nid, cid, vid, gate=gate)
    if render_session.load(root) is None:
        raise HTTPException(404, detail=msg("film.session.none"))
    style = _style_for(owner["user_id"], owner["nid"])
    _render_call(render_session.build, root, doc, owner=owner, patch={}, keyframes=kfs,
                 allow_in_flight=True, style=style)
    return root, render_free.Ctx(doc, kfs, style is not None)


@app.post(_R + "/free")
def render_free_create(nid: str, cid: str, vid: str, body: Optional[FreeCreateBody] = None,
                       user: dict = Depends(novel_user)):
    """新建自由节点；带 from_clip 时从这一段派生（预填正文、参考、时长，挂靠这一段）。不花钱。"""
    root, ctx = _free_ctx(user, nid, cid, vid)
    s = _render_call(render_free.create, root, ctx, body.from_clip if body else None)
    return _film_view(s)


@app.patch(_R + "/free/{fid}")
def render_free_patch(nid: str, cid: str, vid: str, fid: str, body: FreePatchBody,
                      user: dict = Depends(novel_user)):
    """改正文、参考、首帧、时长、挂靠：只改传了的字段（显式传 null 为清掉）。在跑 409，校验不过 422。"""
    root, ctx = _free_ctx(user, nid, cid, vid)
    s = _render_call(render_free.update, root, ctx, fid, body.model_dump(exclude_unset=True))
    return _film_view(s)


@app.delete(_R + "/free/{fid}")
def render_free_delete(nid: str, cid: str, vid: str, fid: str, user: dict = Depends(novel_user)):
    """删节点与只属于它的文件。在跑或被别的节点当尾帧来源时 409。"""
    root = _novel_call(novels.render_dir, user["id"], nid, cid, vid)
    # 校验（在跑、待核计费、被当尾帧）都过了才清摘录，清不了 503 不删；回调在会话锁内执行
    s = _render_call(render_free.delete, root, fid,
                     before_delete=lambda: _purge_safety_item(user["id"], nid, cid, vid, fid))
    return _film_view(s)


@app.post(_R + "/free/{fid}/run")
def render_free_run(nid: str, cid: str, vid: str, fid: str, body: Optional[RenderRunBody] = None,
                    user: dict = Depends(novel_user)):
    """生成一次（与单段出片同一套确认线与上限）。过验证门；超过确认线要带 expected_cny。"""
    _pref_signal(_pref_lang, user["id"], nid, body.lang if body else None)
    root, ctx = _free_ctx(user, nid, cid, vid, gate=True)
    s = _render_runner.migrate(       # 重跑：排队与作废上一代登记同一临界区
        {"user_id": user["id"], "nid": nid, "cid": cid, "vid": vid},
        lambda: _render_call(render_free.queue, root, ctx, fid, body.expected_cny if body else None), {fid})
    _render_runner.watch(root)
    return _film_view(s)


@app.post(_R + "/free/{fid}/cancel")
def render_free_cancel(nid: str, cid: str, vid: str, fid: str, body: Optional[RenderCancelBody] = None,
                       user: dict = Depends(novel_user)):
    """取消这个自由节点的生成（与取消一段同一套）。"""
    return _film_cancel(user, nid, cid, vid, fid, body.expect if body else None)


@app.put(_R + "/free/{fid}/chosen")
def render_free_chosen(nid: str, cid: str, vid: str, fid: str, body: RenderChosenBody,
                       user: dict = Depends(novel_user)):
    root = _novel_call(novels.render_dir, user["id"], nid, cid, vid)
    before = _chosen_of(root, fid)
    s = _render_call(render_free.set_chosen, root, fid, body.attempt)
    if before != body.attempt:
        _pref_signal(_record_take, user["id"], nid, cid, vid, s, fid)
    return _film_view(s)


RENDER_FILE_EXTS = {".mp4", ".webm", ".mp3", ".wav", ".m4a", ".png", ".jpg", ".jpeg", ".webp", ".srt", ".zip"}


@app.get(_R + "/files/{path:path}")
def render_file(nid: str, cid: str, vid: str, path: str, user: dict = Depends(novel_user)):
    """取本版本出片目录下的媒体产物（片段、尾帧、配音、成片、字幕、导出包）。拒绝路径穿越；
    会话文件及其备份、任何 json、隐藏文件、临时文件不给（与不存在同样返回 404）。"""
    root = _novel_call(novels.render_dir, user["id"], nid, cid, vid).resolve()
    target = (root / path).resolve()
    rel = target.relative_to(root).parts if root in target.parents else ()
    if rel == ("final", "mix_report.json") and target.is_file():     # 唯一放行的 json：合成报告，过公共出口后给
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise HTTPException(404, detail=msg("film.file.not_found"))
        return JSONResponse(public.scrub_errors(data))      # 与合成预览同一个公共视图
    if (not rel or any(p.startswith(".") for p in rel) or "work" in rel[:-1]
            or re.search(r"\.part\d*(\.|$)", rel[-1]) or target.suffix.lower() not in RENDER_FILE_EXTS
            or not target.is_file()):
        raise HTTPException(404, detail=msg("film.file.not_found"))
    return FileResponse(target)


FILM_RECENT_SEC = 86400     # 任务列表里「已结束」保留多久（秒）：一天
FILM_RECENT_MAX = 30        # 已结束的最多返回多少条（最新的在前）


def _has_vendor_text(v) -> bool:
    """消息参数里有没有厂商原话（vendor(...) 包过的值）。"""
    if isinstance(v, dict):
        return v.get("t") == "vendor" or any(_has_vendor_text(x) for x in v.values())
    if isinstance(v, list):
        return any(_has_vendor_text(x) for x in v)
    return False


def _public_error(obj: dict, *names) -> Optional[dict]:
    """任务队列里给普通用户看的失败原因或步骤（消息对象，前端按语言渲染）。obj 带 error / error_msg。
    带厂商原话、或文字里出现厂商名、模型名（names：这个会话的厂商与模型）的不给：队列里只写结局，
    原因到任务所在的页面看。"""
    m, text = obj.get("error_msg"), obj.get("error") or ""
    if not m and not text:
        return None
    if _has_vendor_text((m or {}).get("params") or {}) or public.VENDOR_RE.search(text):
        return None
    if any(n and str(n).lower() in text.lower() for n in names):
        return None
    if not m:
        return {"message": text}
    out = {"code": m["code"], "params": m.get("params") or {}, "message": text}
    if isinstance(m.get("ref"), str) and re.fullmatch(r"[0-9A-Z]{1,16}", m["ref"]):
        out["ref"] = m["ref"]       # 参考编号：排障用，唯一放行的其它字段
    return out


def _task_msg(obj: dict) -> Optional[dict]:
    """任务队列里的失败原因或步骤：过普通用户出口。有代码按代码；只有文字的给通用文案；什么都没有为 None。"""
    text, m = public.error_pair(obj)
    return None if m is None else {**m, "message": text}


def _cancel_kind(c: dict) -> Optional[str]:
    """在跑的一条现在能怎么取消：free = 还没提交，取消不花钱；paid = 已提交，取消不了就是不等了；None = 现在不能取消。
    与 render_session._cancel_check 同一判断，只是不抛异常。"""
    last = c["attempts"][-1] if c.get("attempts") else None
    if c["state"] == "queued":
        return None if last and last.get("state") == "submitting" else "free"
    if c["state"] == "running" and last and last.get("task_id"):
        return "paid"
    return None


def _iso_ts(value) -> Optional[float]:
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return None


def _film_tasks(uid: str) -> list:
    """本人的出片任务：在排队 / 生成 / 取回的段与自由节点，最近 FILM_RECENT_SEC 秒内结束的，以及取消后才出结果的。
    只读两类会话：出片线程正盯着的，和文件最近改过的；不必每次读遍所有章节。给普通用户看：不带厂商与档位。
    已等时长由服务端算（不让浏览器拿自己的时钟去减）。在跑的在前，结束的按结束时间倒序。"""
    now = time.time()
    since = now - FILM_RECENT_SEC
    home = novels.novels_dir(uid)
    roots = {p for p in _render_runner.watching() if home in p.parents}
    for f in home.glob("*/chapters/*/render/*/session.json"):
        try:
            if f.stat().st_mtime >= since:
                roots.add(f.parent)
        except OSError:
            continue
    out = []
    for root in sorted(roots):
        s = render_session.load(root)
        o = (s or {}).get("owner") or {}
        if s is None or o.get("user_id") != uid:
            continue
        try:
            typical = render_video_base.typical_sec(render_providers.get_video(s["provider"]))
        except (KeyError, render_video_base.ProviderError):
            typical = list(render_video_base.DEFAULT_TYPICAL_SEC)
        title, chapter = novels.titles(uid, o.get("nid"), o.get("cid"))
        tier = render_tiers.tier_of(s.get("provider"), s.get("model"))
        for c in render_session.items(s):
            row = {"id": f'{o.get("vid")}:{c["id"]}', "tier": tier, "item_id": c["id"],
                   "kind": "free" if render_session.is_free(c["id"]) else "clip",
                   "novel_id": o.get("nid"), "chapter_id": o.get("cid"), "version_id": o.get("vid"),
                   "work_title": title, "chapter": chapter, "typical_sec": typical,
                   "ended_at": None, "elapsed_sec": None, "cost_cny": None,
                   "cancel": None, "error": None, "step": None,
                   "shot_ids": list(c.get("shots") or c.get("target_shots") or [])}
            queued, ended = _iso_ts(c.get("queued_at")), _iso_ts(c.get("ended_at"))
            if c["state"] in render_session.IN_FLIGHT:
                out.append({**row, "state": c["state"], "cancel": _cancel_kind(c),
                            "elapsed_sec": max(0, round(now - queued)) if queued else None})
            elif ended is not None and ended >= since and c.get("ended_as"):
                out.append({**row, "state": c["ended_as"], "ended_at": c["ended_at"],
                            "elapsed_sec": max(0, round(ended - queued)) if queued else None,
                            "error": _task_msg(c) if c["ended_as"] == "failed" else None})
            for a in c.get("attempts") or []:
                settled = _iso_ts(a.get("settled_at"))
                if (a.get("late") and not a.get("free_id") and a.get("state") == "succeeded"
                        and settled is not None and settled >= since):
                    out.append({**row, "id": f'{row["id"]}:{public.task_key(a["task_id"])}', "state": "late",
                                "ended_at": a["settled_at"], "cost_cny": a.get("cost_cny")})
        # 成片合成：一个版本一条。合成中带当前步骤；没有进度百分比、没有通常时长，也不能取消
        f = s.get("final") or {}
        row = {"id": f'{o.get("vid")}:compose', "tier": tier, "item_id": "compose", "kind": "compose",
               "novel_id": o.get("nid"), "chapter_id": o.get("cid"), "version_id": o.get("vid"),
               "work_title": title, "chapter": chapter, "typical_sec": None,
               "ended_at": None, "elapsed_sec": None, "cost_cny": None,
               "cancel": None, "error": None, "step": None, "shot_ids": []}
        started, finished = _iso_ts(f.get("started_at")), _iso_ts(f.get("finished_at"))
        if f.get("state") in render_session.COMPOSE_BUSY:
            out.append({**row, "state": f["state"],
                        "step": _task_msg({"error_msg": f.get("step_msg")}),
                        "elapsed_sec": max(0, round(now - started)) if started else None})
        elif f.get("state") in ("done", "failed") and finished is not None and finished >= since:
            out.append({**row, "state": f["state"], "ended_at": f["finished_at"],
                        "elapsed_sec": max(0, round(finished - started)) if started else None,
                        "error": _task_msg(f) if f["state"] == "failed" else None})
    live = [t for t in out if t["ended_at"] is None]
    past = sorted((t for t in out if t["ended_at"] is not None), key=lambda t: t["ended_at"], reverse=True)
    return live + past[:FILM_RECENT_MAX]


@app.get("/render/tasks")
def render_tasks(user: dict = Depends(novel_user)):
    """本人的出片与合成任务（任务铃铛与任务面板用；转换任务在 /jobs）。在跑的在前，已结束的保留一天、最多
    FILM_RECENT_MAX 条。每项：id、item_id、kind（clip / free / compose）、novel_id、chapter_id、version_id、
    work_title、chapter、state（queued / running / downloading / done / failed / cancelled / late）、elapsed_sec、
    typical_sec（合成没有）、ended_at、cost_cny（只有 late 有）、cancel（free / paid / null）、
    error（失败原因，消息对象，没有错误信息时为 null）、step（合成的当前步骤）、shot_ids（这一段含哪些镜头；
    自由节点为它挂靠的那一段的镜头，合成为空）。work_title、chapter 是现在的名字（改名后跟着变），读不到为 null。
    tier：所在会话的中性档位 id（不在映射表里为 null）；不带厂商名。"""
    return {"tasks": _film_tasks(user["id"]),
            "server_now": datetime.now(timezone.utc).isoformat(timespec="seconds")}


# ---------- 配音与合成：音色存在 session.json 的 voices，成片在 final/ ----------

BGM_TYPES = {"audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/wav": ".wav", "audio/x-wav": ".wav",
             "audio/wave": ".wav", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/aac": ".aac"}
BGM_MAX_BYTES = 30 * 1024 * 1024
_compose_threads: dict = {}


class RenderVoicesBody(BaseModel):
    voices: dict[str, str]          # 说话人 → 音色 id；空串为清除


class RenderComposeBody(BaseModel):
    expected_cny: Optional[float] = Field(None, ge=0)
    draft: bool = True


def _tts():
    try:
        return render_providers.get_tts()
    except KeyError as e:
        raise HTTPException(422, detail=_public_detail(to_detail(e)))
    except render_video_base.ProviderError as e:
        raise HTTPException(422, detail=_public_detail(to_detail(e)))


def _bgm_files(root) -> dict:
    d = Path(root) / "audio" / "bgm"
    return ({p.stem: p for p in sorted(d.iterdir()) if p.is_file() and not p.name.startswith(".")}
            if d.is_dir() else {})


def _session_or_404(root) -> dict:
    s = render_session.load(root)
    if s is None:
        raise HTTPException(404, detail=msg("film.session.none"))
    return s


@app.get(_R + "/voices")
def render_voices(nid: str, cid: str, vid: str, user: dict = Depends(novel_user)):
    """配音厂商的音色表、各说话人当前用的音色（选的或默认）、缺音色的说话人。"""
    root, doc, _kfs, _owner = _render_ctx(user, nid, cid, vid, gate=False)
    s = _session_or_404(root)
    lines = render_voice.tts_lines(render_voice.speech_lines(doc), s["audio_mode"])
    if not lines:       # 这个声音模式不配音：不取配音厂商，没配密钥也能看
        return {"rate_note": compact(msg("rate.tts")), "voices": [], "speakers": [], "missing": []}
    tts = _tts()
    voices, missing = render_voice.resolve_voices(doc, lines, s.get("voices") or {}, tts.caps)
    info = render_voice.speakers(doc)
    chosen = s.get("voices") or {}
    return {"rate_note": compact(msg("rate.tts")),
            "voices": [{"id": x.id, "name": x.name, "gender": x.gender} for x in tts.caps.voices],
            "speakers": [{"key": k, "name": (info.get(k) or {}).get("name") or k or compact(msg("voice.unlabeled")),
                          "hint": (info.get(k) or {}).get("hint"), "voice": voices.get(k), "chosen": chosen.get(k)}
                         for k in dict.fromkeys(x["speaker"] for x in lines)],
            "missing": missing}


@app.put(_R + "/voices")
def render_voices_put(nid: str, cid: str, vid: str, body: RenderVoicesBody,
                      user: dict = Depends(novel_user)):
    root = _novel_call(novels.render_dir, user["id"], nid, cid, vid)
    ids = {x.id for x in _tts().caps.voices}
    bad = [v for v in body.voices.values() if v and v not in ids]
    if bad:
        raise HTTPException(422, detail=msg("tts.unknown_voice_list", voices=bad))
    _render_call(render_session.set_voices, root, body.voices)
    return render_voices(nid, cid, vid, user)


def _compose_preview(user: dict, nid: str, cid: str, vid: str, draft: bool) -> tuple:
    root, doc, kfs, _owner = _render_ctx(user, nid, cid, vid, gate=False)
    s = _session_or_404(root)
    bgm = _bgm_files(root)
    lines = render_voice.tts_lines(render_voice.speech_lines(doc), s["audio_mode"])
    p = render_mix.preview(root, doc, s, tts=_tts() if lines else None, bgm=bgm, draft=draft, keyframes=kfs)
    f = s.get("final")
    if f:
        stale = False
        if f.get("files"):                      # 现有成片出自哪次合成（之后的失败不改它）就跟哪次比
            fp, made = p["fingerprint"], f.get("files_draft", f.get("draft", draft))
            if made != draft:                   # 按成片当时的草稿设置比，不随预览参数变
                fp = render_mix.compose_fingerprint(root, doc, s, p["voices"], bgm, made, kfs)
            stale = f.get("files_fingerprint", f.get("fingerprint")) != fp
        p["final"] = dict(f, stale=stale)
    else:
        p["final"] = None
    fin = p["final"]
    if fin and fin.get("state") in render_session.COMPOSE_BUSY:
        reason = "busy"
    elif not fin or not fin.get("files"):
        reason = "none"
    elif fin["stale"]:
        reason = "stale"
    elif not (Path(root) / "final" / "timeline.json").is_file():
        reason = "no_timeline"
    else:
        reason = None
    p["exportable"], p["export_reason"] = reason is None, reason
    rep = Path(root) / f["report"] if f and f.get("files") and f.get("report") else None
    try:
        p["report"] = json.loads(rep.read_text(encoding="utf-8")) if rep and rep.is_file() else None
    except (OSError, ValueError):
        p["report"] = None      # 报告坏了不影响预览
    p["final"], p["report"] = public.scrub_errors(p["final"]), public.scrub_errors(p["report"])
    p["bgm"] = sorted(bgm)
    p["tools"] = render_mix.tools() is not None
    p["music"] = {ep["id"]: ep.get("music") or {} for ep in doc.get("episodes") or []}
    return root, doc, kfs, s, p


_EXPORT_REASONS = {"none": "export.none", "stale": "export.stale",
                   "no_timeline": "export.no_timeline", "busy": "export.busy"}


def _compose_blockers(p: dict, draft: bool) -> None:
    """合成前提：有 ffmpeg、说话人都有音色、非草稿时每段都有视频。"""
    if render_mix.tools() is None:
        raise HTTPException(422, detail=msg("compose.no_ffmpeg"))
    if p["missing_voices"]:
        raise HTTPException(422, detail=msg("compose.missing_voices", speakers=[
            k or compact(msg("voice.unlabeled")) for k in p["missing_voices"]]))
    if p["no_video"] and not draft:
        raise HTTPException(422, detail=msg("compose.no_video_count", n=len(p["no_video"])))


def _compose_quote(user: dict, nid: str, cid: str, vid: str, draft: bool) -> dict:
    """合成确认卡的预估：未缓存配音的字数与金额（元）。过验证门与合成前提；合成中 409。"""
    _render_ctx(user, nid, cid, vid)          # 过验证门
    _root, _doc, _kfs, _s, p = _compose_preview(user, nid, cid, vid, draft)
    if (p.get("final") or {}).get("state") in render_session.COMPOSE_BUSY:
        raise HTTPException(409, detail=msg("compose.busy"))
    _compose_blockers(p, draft)
    return {"amount": p["tts_cny"], "chars": p["tts_chars"]}


def _compose_start(user: dict, nid: str, cid: str, vid: str, draft: bool,
                   expected_cny: Optional[float]) -> dict:
    """合成整章（后台线程，接口与助手共用）。配音金额大于 0 时必须带确认金额。"""
    _render_ctx(user, nid, cid, vid)          # 过验证门
    root, doc, kfs, s, p = _compose_preview(user, nid, cid, vid, draft)
    _compose_blockers(p, draft)
    if p["tts_cny"] > 0 and (expected_cny is None or abs(expected_cny - p["tts_cny"]) > 1e-6):
        raise HTTPException(409, detail={**msg("compose.confirm_cny", cost=money(p["tts_cny"])),
                                         "expected_cny": p["tts_cny"]})
    s = _render_call(render_session.begin_compose, root, fingerprint=p["fingerprint"],
                     tts_cny=p["tts_cny"], draft=draft, voices=s.get("voices") or {})
    t = threading.Thread(target=_compose_worker, args=(root, doc, s, kfs, draft, render_mix.tools()),
                         name=f"compose-{vid}", daemon=True)
    _compose_threads[str(root)] = t
    t.start()
    return _film_view(s)


def _export_check(user: dict, nid: str, cid: str, vid: str) -> tuple:
    """能否导出剪辑工程：成片已合成、没过期、有 ffmpeg。返回 (会话目录, ffmpeg 工具)。"""
    root, _doc, _kfs, _s, p = _compose_preview(user, nid, cid, vid, True)
    reason = p.get("export_reason")
    if reason:
        raise HTTPException(409, detail=msg(_EXPORT_REASONS[reason]))
    tools = render_mix.tools()
    if not tools:
        raise HTTPException(503, detail=msg("export.no_ffmpeg"))
    return root, tools


@app.get(_R + "/compose")
def render_compose_get(nid: str, cid: str, vid: str, draft: bool = True, user: dict = Depends(novel_user)):
    """合成预览（配音条数、未缓存字数与费用、缺音色、缺视频的段、BGM、选曲参考）、当前成片状态与合成报告。"""
    return _compose_preview(user, nid, cid, vid, draft)[4]


@app.get(_R + "/export.zip")
def render_export(nid: str, cid: str, vid: str, lang: Optional[str] = None, user: dict = Depends(novel_user)):
    """导出剪辑工程（FCPXML + 素材 + 字幕 + 说明）。只读本地文件、跑本地 ffmpeg，不花钱。"""
    root, tools = _export_check(user, nid, cid, vid)
    novel = _novel_call(novels.get_novel, user["id"], nid)
    chapter = next((c for c in novel["chapters"] if c["id"] == cid), {})
    title = f"{novel['title']}-{chapter.get('title', cid)}-{vid[:8]}"
    lang = lang if lang in ("zh", "en") else None      # 其它值视同不带：README 中英并排、文件名不带语言
    try:
        path = render_export_fcpxml.export(root, title=title, tools=tools, lang=lang)
    except render_export_fcpxml.ExportError as e:
        raise HTTPException(409, _hide_root_deep(to_detail(e), root))
    # 不让 Starlette 按名字猜：任何名字都同时给 ASCII 兜底的 filename= 和 UTF-8 的 filename*=
    ascii_name = path.name.encode("ascii", "replace").decode("ascii").replace('"', "").replace("\\", "").replace("?", "_")
    cd = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(path.name)}"
    return FileResponse(path, media_type="application/zip", headers={"Content-Disposition": cd})


def _hide_root(text: str, root) -> str:
    """存进会话的报错里隐去服务器上的目录。"""
    for r in {str(root), str(Path(root).resolve())}:
        text = text.replace(r, "…")
    return text


def _hide_root_deep(v, root):
    """消息对象（含 params 里的嵌套消息、列表）里的字符串一律隐去服务器目录。"""
    if isinstance(v, str):
        return _hide_root(v, root)
    if isinstance(v, list):
        return [_hide_root_deep(x, root) for x in v]
    if isinstance(v, dict):
        return {k: _hide_root_deep(x, root) for k, x in v.items()}
    return v


def _compose_safety(s: dict, lines: list) -> None:
    """合成前检查配音文字：只查编辑过的版本（没编辑过的，文字出自已通过检查的原文转换）。"""
    if not lines or not safety_gate.enabled():
        return
    o = s["owner"]
    record = novels.get_version(o["user_id"], o["nid"], o["cid"], o["vid"])
    if not record.get("edited_at"):
        return
    safety_gate.check_sync("\n".join(x["text"] for x in lines),
                           {"stage": "tts", "user_id": o["user_id"], "novel_id": o["nid"],
                            "chapter_id": o["cid"], "version_id": o["vid"]})


def _compose_worker(root, doc: dict, s: dict, kfs: dict, draft: bool, tools: tuple) -> None:
    def failed(err, detail: str = "") -> None:
        m = err.as_msg() if hasattr(err, "as_msg") else err
        if isinstance(m, dict) and m.get("code"):
            m = _hide_root_deep({"code": m["code"], "params": m.get("params") or {},
                                 "message": m.get("message") or render_zh(m["code"], m.get("params") or {}),
                                 **({"ref": m["ref"]} if m.get("ref") else {})}, root)
        else:
            m = _hide_root(str(err), root)
        render_session.compose_failed(root, m, _hide_root(detail or "", root))

    try:
        lines = render_voice.tts_lines(render_voice.speech_lines(doc), s["audio_mode"])
        _compose_safety(s, lines)
        tts = render_providers.get_tts() if lines else None     # 没有要配音的语音条就不需要配音密钥
        out = render_mix.compose(root, doc, s, tts=tts, keyframes=kfs,
                                 bgm=_bgm_files(root), draft=draft, tools=tools,
                                 on_cost=lambda cny: render_session.add_spent(root, cny),
                                 progress=lambda step: render_session.compose_progress(root, step))
        render_session.compose_done(root, out["files"], out["report"])
    except render_mix.MixError as e:
        failed(e, e.stderr)
    except (safety_gate.SafetyBlocked, safety_gate.SafetyUnavailable) as e:
        failed(e)
    except Exception as e:  # noqa: BLE001  任何意外都要落到失败，不能卡在「合成中」
        ref = error_refs.record_exc(e, "compose.crashed", context=f"合成异常 root={root}",  # i18n: internal
                                    user_id=error_refs.user_of_root(root), where=f"compose {root}", logger=log)
        try:
            failed(with_ref(msg("compose.crashed"), ref))
        except Exception as e2:  # noqa: BLE001
            tb2 = "".join(traceback.format_exception(type(e2), e2, e2.__traceback__))
            log.error("%s", error_refs.scrub_text(f"合成失败状态写回失败 root={root}\n{tb2}"))  # i18n: internal


@app.post(_R + "/compose")
def render_compose_post(nid: str, cid: str, vid: str, body: RenderComposeBody,
                        user: dict = Depends(novel_user)):
    """合成整章（后台线程）。过验证门；配音金额（未缓存的字数 × 单价）大于 0 时必须带确认金额。"""
    return _compose_start(user, nid, cid, vid, body.draft, body.expected_cny)


@app.put(_R + "/bgm/{episode}")
async def render_bgm_put(nid: str, cid: str, vid: str, episode: str, request: Request,
                         user: dict = Depends(novel_user)):
    """每集一段 BGM（mp3 / wav / m4a / aac，≤ 30MB）；合成时循环铺满，有人声时自动压低。"""
    root, doc, _kfs, _owner = _render_ctx(user, nid, cid, vid, gate=False)
    _session_or_404(root)
    if episode not in {ep["id"] for ep in doc.get("episodes") or []}:
        raise HTTPException(404, detail=msg("compose.bgm.no_episode", episode=episode))
    ext = BGM_TYPES.get(request.headers.get("content-type", "").split(";")[0].strip().lower())
    if ext is None:
        raise HTTPException(422, detail=msg("compose.bgm.bad_type"))
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > BGM_MAX_BYTES:
        raise HTTPException(422, detail=msg("compose.bgm.too_big"))
    d = Path(root) / "audio" / "bgm"
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f".{episode}{ext}.{uuid.uuid4().hex}.part"     # 同一集并发上传各写各的
    total = 0
    try:
        with open(tmp, "wb") as fh:
            async for chunk in request.stream():
                total += len(chunk)
                if total > BGM_MAX_BYTES:
                    break
                fh.write(chunk)
        if total == 0 or total > BGM_MAX_BYTES:
            raise HTTPException(422, detail=msg("compose.bgm.too_big"))
        tmp.replace(d / f"{episode}{ext}")
    finally:
        tmp.unlink(missing_ok=True)
    for old in d.glob(f"{episode}.*"):
        if old.name != f"{episode}{ext}":
            old.unlink()
    return {"episode": episode, "bytes": total}


@app.delete(_R + "/bgm/{episode}")
def render_bgm_delete(nid: str, cid: str, vid: str, episode: str, user: dict = Depends(novel_user)):
    root, doc, _kfs, _owner = _render_ctx(user, nid, cid, vid, gate=False)
    if episode not in {ep["id"] for ep in doc.get("episodes") or []}:
        raise HTTPException(404, detail=msg("compose.bgm.no_episode", episode=episode))
    old = _bgm_files(root).get(episode)
    if old:
        old.unlink()
    return {"deleted": episode}


# ---------- 长期记忆：人物生命周期、主线剧情、创作限制 ----------

class LifecycleBody(BaseModel):
    character_id: str
    type: str
    detail: str = ""
    chapter_id: Optional[str] = None
    unit_ref: Optional[str] = None
    evidence_quote: str = ""


class LifecyclePatch(BaseModel):
    status: Optional[str] = None
    type: Optional[str] = None
    detail: Optional[str] = None


class OutlineBody(BaseModel):
    outline: str = ""


class SynopsisBody(BaseModel):
    synopsis: str = ""


class ConstraintBody(BaseModel):
    text: Optional[str] = None
    negative_prompt: Optional[str] = None
    keywords: Optional[list] = None
    enabled: Optional[bool] = None


@app.post("/novels/{nid}/memory/lifecycle")
def lifecycle_add(nid: str, body: LifecycleBody, user: dict = Depends(novel_user)):
    return _novel_call(novels.add_lifecycle, user["id"], nid, **body.model_dump())


@app.post("/novels/{nid}/memory/lifecycle/{lid}")
def lifecycle_update(nid: str, lid: str, body: LifecyclePatch,
                     user: dict = Depends(novel_user)):
    return _novel_call(novels.update_lifecycle, user["id"], nid, lid, **body.model_dump())


@app.delete("/novels/{nid}/memory/lifecycle/{lid}")
def lifecycle_delete(nid: str, lid: str, user: dict = Depends(novel_user)):
    _novel_call(novels.delete_lifecycle, user["id"], nid, lid)
    return {"deleted": lid}


@app.put("/novels/{nid}/memory/plot")
def plot_outline(nid: str, body: OutlineBody, user: dict = Depends(novel_user)):
    return _novel_call(novels.set_outline, user["id"], nid, body.outline)


@app.put("/novels/{nid}/memory/plot/chapters/{cid}")
def plot_synopsis(nid: str, cid: str, body: SynopsisBody,
                  user: dict = Depends(novel_user)):
    return _novel_call(novels.set_synopsis, user["id"], nid, cid, body.synopsis)


@app.post("/novels/{nid}/memory/constraints")
def constraints_add(nid: str, body: ConstraintBody, user: dict = Depends(novel_user)):
    return _novel_call(novels.add_constraint, user["id"], nid,
                       body.model_dump(exclude_none=True))


@app.patch("/novels/{nid}/memory/constraints/{kid}")
def constraints_update(nid: str, kid: str, body: ConstraintBody,
                       user: dict = Depends(novel_user)):
    return _novel_call(novels.update_constraint, user["id"], nid, kid,
                       body.model_dump(exclude_none=True))


@app.delete("/novels/{nid}/memory/constraints/{kid}")
def constraints_delete(nid: str, kid: str, user: dict = Depends(novel_user)):
    _novel_call(novels.delete_constraint, user["id"], nid, kid)
    return {"deleted": kid}


# ---------- 偏好记忆（spec docs/specs/2026-11-22-preference-memory-design.md §7） ----------

class PrefTextBody(BaseModel):
    script: str = ""
    video: Optional[str] = None
    lang: Optional[str] = None


class PrefEnabledBody(BaseModel):
    enabled: bool
    lang: Optional[str] = None


class PrefLangBody(BaseModel):
    lang: Optional[str] = None


def _pref_call(fn, *args, **kwargs):
    """偏好存储的异常翻成 HTTP 状态码：内容被拦 422、检查不可用 503、没有建议 409、读写失败 503。"""
    try:
        return fn(*args, **kwargs)
    except safety_gate.SafetyBlocked as e:
        raise HTTPException(422, detail=_public_detail(to_detail(e)))
    except safety_gate.SafetyUnavailable as e:
        raise HTTPException(503, detail=_public_detail(to_detail(e)))
    except preference_store.PreferenceError as e:
        raise HTTPException(409, detail=to_detail(e))
    except OSError as e:
        log.warning("偏好读写失败 %s", type(e).__name__)  # i18n: internal
        raise HTTPException(503, detail=msg("preference.storage_failed"))


def _pref_do(user: dict, nid: Optional[str], lang, fn=None, *args, **kwargs) -> dict:
    """偏好接口的共同流程：作品层先确认小说存在且属于本人；记下界面语言；执行 fn(uid, nid, …)；返回视图。
    nid 为 None 是用户层。"""
    uid = user["id"]
    if nid is not None:
        _novel_call(novels.get_novel, uid, nid)
    _pref_call(preference_store.set_lang, uid, nid, lang)
    if fn is not None:
        _pref_call(fn, uid, nid, *args, **kwargs)
    return _pref_call(preference_store.view, uid, nid)


@app.get("/me/preference")
def my_preference_get(lang: Optional[str] = None, user: dict = Depends(current_user)):
    return _pref_do(user, None, lang)


@app.put("/me/preference")
def my_preference_put(body: PrefTextBody, user: dict = Depends(current_user)):
    return _pref_do(user, None, body.lang, preference_store.put_text, script=body.script)


@app.patch("/me/preference")
def my_preference_patch(body: PrefEnabledBody, user: dict = Depends(current_user)):
    return _pref_do(user, None, body.lang, preference_store.set_enabled, body.enabled)


@app.post("/me/preference/suggestion/accept")
def my_preference_accept(body: Optional[PrefLangBody] = None, user: dict = Depends(current_user)):
    return _pref_do(user, None, body.lang if body else None, preference_store.accept)


@app.post("/me/preference/suggestion/dismiss")
def my_preference_dismiss(body: Optional[PrefLangBody] = None, user: dict = Depends(current_user)):
    return _pref_do(user, None, body.lang if body else None, preference_store.dismiss)


@app.post("/me/preference/clear")
def my_preference_clear(body: Optional[PrefLangBody] = None, user: dict = Depends(current_user)):
    return _pref_do(user, None, body.lang if body else None, preference_store.clear)


@app.get("/novels/{nid}/preference")
def novel_preference_get(nid: str, lang: Optional[str] = None, user: dict = Depends(novel_user)):
    return _pref_do(user, nid, lang)


@app.put("/novels/{nid}/preference")
def novel_preference_put(nid: str, body: PrefTextBody, user: dict = Depends(novel_user)):
    return _pref_do(user, nid, body.lang, preference_store.put_text, script=body.script, video=body.video)


@app.patch("/novels/{nid}/preference")
def novel_preference_patch(nid: str, body: PrefEnabledBody, user: dict = Depends(novel_user)):
    return _pref_do(user, nid, body.lang, preference_store.set_enabled, body.enabled)


@app.post("/novels/{nid}/preference/suggestion/accept")
def novel_preference_accept(nid: str, body: Optional[PrefLangBody] = None, user: dict = Depends(novel_user)):
    return _pref_do(user, nid, body.lang if body else None, preference_store.accept)


@app.post("/novels/{nid}/preference/suggestion/dismiss")
def novel_preference_dismiss(nid: str, body: Optional[PrefLangBody] = None, user: dict = Depends(novel_user)):
    return _pref_do(user, nid, body.lang if body else None, preference_store.dismiss)


@app.post("/novels/{nid}/preference/clear")
def novel_preference_clear(nid: str, body: Optional[PrefLangBody] = None, user: dict = Depends(novel_user)):
    return _pref_do(user, nid, body.lang if body else None, preference_store.clear)

# ---------- 助手 ----------

# 操作工具调这些（与接口同一份）；assistant 包不能反过来导入 app
assistant_actions.ops.update(start_version=_start_version, film_quote=_film_quote, film_run=_film_run,
                             compose_quote=_compose_quote, compose_start=_compose_start,
                             export_check=_export_check, version_check=_check_version_doc,
                             version_save=_save_version_doc)

_ASSISTANT_STEPS = ("import", "storyboard", "review", "render", "compose", "download")
_ASSISTANT_MAX = 2000


def _assistant_model():
    """助手用的聊天模型：关掉 thinking（工具循环里不处理 thinking 块）。测试里替换成假模型。

    build_chat_model 故意设 max_retries=0（流水线的重试交给 with_retry）；助手不能套 with_retry——
    create_react_agent 要在模型上 bind_tools，RunnableRetry 没有这个方法——所以改回让 SDK 自己重试
    瞬时故障（529 过载、网关抖动、连接断开），否则一次抖动整轮就失败。"""
    return build_chat_model(replace_thinking(load_settings())).model_copy(update={"max_retries": 2})


def _assistant_db(user: dict, nid: str):
    try:
        return novels.assistant_db(user["id"], nid)
    except novels.NotFound:
        raise HTTPException(404, detail=msg("novel.not_found"))


_VERSION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")   # 用 fullmatch：$ 会放过结尾的换行


def _assistant_where(user_id: str, nid: str, raw: dict) -> dict:
    """只留可信的位置：chapter_id 须是这部小说的章；version_id 须形如编号且章节留下了；step 已校验。
    where 每次模型调用都进系统提示，不收原样的长串。"""
    where: dict = {}
    if isinstance(raw.get("step"), str):
        where["step"] = raw["step"]
    cid = raw.get("chapter_id")
    if isinstance(cid, str) and any(c["id"] == cid for c in novels.get_novel(user_id, nid)["chapters"]):
        where["chapter_id"] = cid
        vid = raw.get("version_id")
        if isinstance(vid, str) and _VERSION_ID.fullmatch(vid):
            where["version_id"] = vid
    return where


@app.get("/novels/{nid}/assistant")
def assistant_history(nid: str, user: dict = Depends(novel_user)):
    _assistant_db(user, nid)
    if not assistant_store.exists(user["id"], nid):
        return {"messages": []}
    with assistant_store.saver(user["id"], nid) as cp:
        agent = assistant_graph.build_agent(assistant_graph.NullModel(), cp)
        cfg = assistant_graph.run_config(user["id"], nid, {}, "zh")
        return {"messages": assistant_events.history(agent, cfg, hide=str(auth.DATA_DIR),
                                                     undone=assistant_store.undone(user["id"], nid))}


@app.delete("/novels/{nid}/assistant")
def assistant_clear(nid: str, user: dict = Depends(novel_user)):
    _assistant_db(user, nid)
    token = assistant_store.try_begin(user["id"], nid)
    if not token:
        raise HTTPException(409, detail=msg("assistant.busy_clear"))
    try:
        assistant_store.clear(user["id"], nid)
    finally:
        assistant_store.end(user["id"], nid, token)
    return {"ok": True}


def _assistant_ctx(user: dict, nid: str, body: dict) -> tuple:
    """(lang, where)：语言只收 zh / en；where 校验 step 后消毒（见 _assistant_where）。"""
    lang = body.get("lang") if body.get("lang") in ("zh", "en") else "zh"
    raw = body.get("where") or {}
    if not isinstance(raw, dict):
        raise HTTPException(422, detail=msg("assistant.bad_where"))
    if raw.get("step") is not None and raw.get("step") not in _ASSISTANT_STEPS:
        raise HTTPException(422, detail=msg("assistant.bad_step"))
    return lang, _assistant_where(user["id"], nid, raw)


def _assistant_begin(user: dict, nid: str) -> float:
    """每日上限（429）与并发锁（409）；返回锁凭据。"""
    if assistant_store.used_today(user["id"]) >= assistant_store.daily_limit():
        raise HTTPException(429, detail=msg("assistant.daily_limit"))
    token = assistant_store.try_begin(user["id"], nid)
    if not token:
        raise HTTPException(409, detail=msg("assistant.busy"))
    return token


def _assistant_pending(user_id: str, nid: str) -> dict:
    """存档里待确认的卡：中断编号 → 卡（中断的原值）。"""
    if not assistant_store.exists(user_id, nid):
        return {}
    with assistant_store.saver(user_id, nid) as cp:
        agent = assistant_graph.build_agent(assistant_graph.NullModel(), cp)
        cfg = assistant_graph.run_config(user_id, nid, {}, "zh")
        return {it.id: it.value for it in assistant_graph.pending(agent, cfg)}


def _assistant_stream(user: dict, nid: str, where: dict, lang: str, payload, token: float, model,
                      before=None, resume_tool_call: Optional[str] = None,
                      turn: Optional[str] = None) -> StreamingResponse:
    """跑一轮（发消息或确认卡恢复）→ SSE 响应。payload：用户文字或 Command。
    before(agent, cfg)：开跑前在同一份存档上做的事（发新消息时取消待确认的卡）。
    resume_tool_call：恢复时被恢复的那次工具调用（工具据此不管金额都先取回答）。
    turn：这一轮对话的编号（用户消息的 id）；恢复时不传，取存档里最后一条用户消息的 id。"""
    root = str(auth.DATA_DIR)   # 整个数据根：用户目录、密钥文件等任何服务器路径都隐去

    def gen():
        cb = UsageCallback()
        ok = False
        try:
            with assistant_store.saver(user["id"], nid) as cp:
                agent = assistant_graph.build_agent(model, cp)
                this_turn = turn
                if this_turn is None and not isinstance(payload, str):
                    this_turn = assistant_graph.last_turn(agent, assistant_graph.run_config(user["id"], nid, where, lang))
                cfg = assistant_graph.run_config(user["id"], nid, where, lang, [cb], resume_tool_call, this_turn)
                try:
                    if before:
                        before(agent, cfg)
                except Exception as e:  # 存档读写出错：给一条报错，不开新一轮
                    yield assistant_events.sse({"event": "error", "data": assistant_events._hide_deep(
                        assistant_events.error_msg(e, user["id"], f"assistant {nid}"), root)})
                    return
                for ev in assistant_events.stream(agent, cfg, payload, hide=root,
                                                  user_id=user["id"], where=f"assistant {nid}", turn=this_turn):
                    if ev["event"] == "done":
                        ok = True
                    yield assistant_events.sse(ev)
        finally:
            assistant_store.end(user["id"], nid, token)
            try:
                usage.record(user_id=user["id"], purpose=assistant_store.PURPOSE, model=load_settings().model,
                             usage=cb.usage_totals(), ok=ok, novel_id=nid, chapter_id=where.get("chapter_id"))
            except Exception as e:  # 落账失败不影响对话
                print(f"[usage] 助手落账失败：{e!r}", flush=True)

    class _Body:
        """包一层异步迭代器：客户端提前断开（含 gen 还没开始）时 aclose 也保证释放锁。
        不用 async 生成器：没开始的异步生成器 aclose 时不会进 finally。"""

        def __init__(self):
            self._it = gen()
            self._aiter = iterate_in_threadpool(self._it)
            self._closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            return await self._aiter.__anext__()

        async def aclose(self):
            if self._closed:
                return
            self._closed = True
            # 先放锁（已裁定）：下一条消息不必排在旧回答后面；凭据保证迟到的 end 不误放新锁
            assistant_store.end(user["id"], nid, token)
            # 关生成器会等 LangGraph 正在跑的模型节点结束（可能几十秒），放到线程里，别卡住事件循环；
            # shield：请求被取消时也把关闭做完（gen 的 finally 要落账）
            with anyio.CancelScope(shield=True):
                try:
                    await anyio.to_thread.run_sync(self._it.close)
                except ValueError:   # 模型还在线程里跑：gen 自己的 finally 会在它结束时落账
                    pass

    class _Resp(StreamingResponse):
        async def __call__(self, scope, receive, send):
            try:
                await super().__call__(scope, receive, send)
            finally:   # 断开、取消、正常结束都走这里；aclose 幂等
                await self.body_iterator.aclose()

    return _Resp(_Body(), media_type="text/event-stream",
                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _assistant_model_or_503(user: dict, nid: str, token: float):
    try:
        return _assistant_model()
    except Exception as e:
        assistant_store.end(user["id"], nid, token)
        if error_refs.expected(e):      # 没配置这类带代码的模型服务错误：原因说得清，不记编号
            raise HTTPException(503, detail=to_detail(e))
        raise HTTPException(503, detail=error_refs.unexpected(
            e, "assistant.unavailable", user_id=user["id"], where=f"assistant {nid}"))


def _record_ask(uid: str, nid: str, text: str, lang: str, turn: str) -> None:
    preference_store.set_lang(uid, None, lang)
    preference_store.set_lang(uid, nid, lang)
    preference_store.record_ask(uid, nid, text, turn)


@app.post("/novels/{nid}/assistant/messages")
def assistant_send(nid: str, body: dict = Body(...), user: dict = Depends(novel_user)):
    _assistant_db(user, nid)
    text = str(body.get("text") or "").strip()
    if not text or len(text) > _ASSISTANT_MAX:
        raise HTTPException(422, detail=msg("assistant.bad_text", max=_ASSISTANT_MAX))
    lang, where = _assistant_ctx(user, nid, body)
    token = _assistant_begin(user, nid)
    model = _assistant_model_or_503(user, nid, token)
    turn = uuid.uuid4().hex         # 这一轮对话的编号：同时是用户消息在存档里的 id，助手改镜头与原话线索都带它
    _pref_signal(_record_ask, user["id"], nid, text, lang, turn)      # 偏好线索：用户原话（两层都关闭时不记）
    # 有待确认的卡：先按「取消」处理（spec §7.2），再开新的一轮
    return _assistant_stream(user, nid, where, lang, text, token, model, before=assistant_graph.cancel_pending,
                             turn=turn)


# 已接受过恢复的中断 (user_id, nid, 中断编号)：第一次恢复中途断开时存档里卡还待确认，再点一次也不能再跑
_assistant_resumed: set = set()
_assistant_resumed_lock = threading.Lock()


@app.post("/novels/{nid}/assistant/resume")
def assistant_resume(nid: str, body: dict = Body(...), user: dict = Depends(novel_user)):
    """点了确认卡上的按钮：接着跑被中断的那一轮（spec §7.2）。卡以存档为准，不收前端传来的卡。"""
    _assistant_db(user, nid)
    iid, decision = body.get("id"), body.get("decision")
    if not isinstance(iid, str) or decision not in ("approve", "reject"):
        raise HTTPException(422, detail=msg("assistant.bad_decision"))
    lang, where = _assistant_ctx(user, nid, body)
    token = _assistant_begin(user, nid)
    try:
        card = _assistant_pending(user["id"], nid).get(iid)
    except Exception:
        assistant_store.end(user["id"], nid, token)
        raise
    key = (user["id"], nid, iid)
    with _assistant_resumed_lock:
        done = key in _assistant_resumed
    if card is None or done:
        assistant_store.end(user["id"], nid, token)
        raise HTTPException(409, detail=msg("assistant.card_done"))
    model = _assistant_model_or_503(user, nid, token)
    cmd = Command(resume={iid: {"decision": decision, "card": card}})
    with _assistant_resumed_lock:   # 校验都过了才记：校验失败（503 等）的还能再点
        _assistant_resumed.add(key)
    return _assistant_stream(user, nid, where, lang, cmd, token, model, resume_tool_call=card["tool_call_id"])


def _assistant_undo_data(user_id: str, nid: str, tool_call_id: str) -> Optional[dict]:
    """存档里这次修改的撤销数据：应用成功的改内容工具结果才有。"""
    if not assistant_store.exists(user_id, nid):
        return None
    with assistant_store.saver(user_id, nid) as cp:
        agent = assistant_graph.build_agent(assistant_graph.NullModel(), cp)
        msgs = agent.get_state(assistant_graph.run_config(user_id, nid, {}, "zh")).values.get("messages") or []
    # 取最后一条匹配的：按约定 tool_call_id 在一次会话里唯一，但有的网关会复用编号，以最近的为准
    for m in reversed(msgs):
        if getattr(m, "tool_call_id", None) == tool_call_id and m.name in assistant_edits.EDITS:
            a = m.artifact if m.status != "error" else None
            return a["undo"] if a and a.get("outcome") == "approved" and a.get("undo") else None
    return None


@app.post("/novels/{nid}/assistant/undo")
def assistant_undo(nid: str, body: dict = Body(...), user: dict = Depends(novel_user)):
    """对比卡上点了「撤销」：把那次应用的改动写回去（spec §8.2）。不调模型、不记用量；之后被别处改过 409。"""
    _assistant_db(user, nid)
    tcid = body.get("tool_call_id")
    if not isinstance(tcid, str) or not tcid:
        raise HTTPException(422, detail=msg("assistant.bad_tool_call"))
    token = assistant_store.try_begin(user["id"], nid)
    if not token:
        raise HTTPException(409, detail=msg("assistant.busy_undo"))
    try:
        if tcid in assistant_store.undone(user["id"], nid):
            raise HTTPException(409, detail=msg("assistant.undo.already"))
        data = _assistant_undo_data(user["id"], nid, tcid)
        if data is None:
            raise HTTPException(404, detail=msg("assistant.undo.not_found"))
        try:
            message = assistant_edits.undo(user["id"], nid, data, tcid)
        except (assistant_edits.UndoError, novels.NovelError, novels.NotFound) as e:
            raise HTTPException(409, detail=_hide_root_deep(to_detail(e), auth.DATA_DIR))
        assistant_store.mark_undone(user["id"], nid, tcid)
        return {"ok": True, "message": _hide_root_deep(message, auth.DATA_DIR),
                "task": {"kind": "edit", "chapter_id": data.get("chapter_id"), "version_id": data.get("version_id")}}
    finally:
        assistant_store.end(user["id"], nid, token)


# ---------- 探针 ----------

# ---------- 管理后台 ----------

class AdminPatch(BaseModel):
    disabled: Optional[bool] = None
    role: Optional[str] = None
    monthly_cap_usd: Optional[float] = None


class AdminPassword(BaseModel):
    password: str = Field(..., min_length=1)


def _admin_call(fn, *args):
    try:
        return fn(*args)
    except admin_mod.NotFound as e:
        raise HTTPException(404, detail=to_detail(e))
    except admin_mod.AdminError as e:
        raise HTTPException(400, detail=to_detail(e))


def _running_jobs() -> list:
    with _lock:
        return [dict(j) for j in _jobs.values()]


@app.get("/admin/overview")
def admin_overview(user: dict = Depends(admin_user)):
    running = sum(1 for j in _running_jobs() if j.get("status") in ("queued", "running"))
    return admin_mod.overview(pricing.load(), running)


@app.get("/admin/users")
def admin_users(user: dict = Depends(admin_user)):
    return {"users": admin_mod.user_rows(pricing.load())}


@app.get("/admin/users/{uid}")
def admin_user_detail(uid: str, user: dict = Depends(admin_user)):
    return _admin_call(admin_mod.user_detail, uid, pricing.load())


@app.patch("/admin/users/{uid}")
def admin_patch_user(uid: str, body: AdminPatch, user: dict = Depends(admin_user)):
    # 只取请求里真正带了的字段：「设为不限」要传 null，不能和「没传」混为一谈
    fields = body.model_dump(exclude_unset=True)
    return _admin_call(admin_mod.patch_user, user, uid, fields)


@app.post("/admin/users/{uid}/password")
def admin_reset_password(uid: str, body: AdminPassword, user: dict = Depends(admin_user)):
    _admin_call(admin_mod.reset_password, user, uid, body.password)
    return {"ok": True}


@app.get("/admin/usage")
def admin_usage(group: str = "user", days: int = Query(30),
                user: dict = Depends(admin_user)):
    if days not in (7, 30, 90):
        raise HTTPException(422, detail=msg("admin.bad_days"))
    return _admin_call(admin_mod.usage_report, group, days, pricing.load())


@app.get("/admin/usage.csv")
def admin_usage_csv(days: int = Query(30), user: dict = Depends(admin_user)):
    if days not in (7, 30, 90):
        raise HTTPException(422, detail=msg("admin.bad_days"))
    return Response(admin_mod.usage_csv(days, pricing.load()), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="usage-{days}d.csv"'})


@app.get("/admin/jobs")
def admin_jobs(user: dict = Depends(admin_user)):
    return admin_mod.jobs_view(_running_jobs())


@app.get("/admin/service")
def admin_service(user: dict = Depends(admin_user)):
    """底层模型与密钥是否配置（账号菜单只给管理员显示），以及出片线路：每个档位背后的厂商、厂商内档位与密钥状态。"""
    s = load_settings()
    review = s.review_model if s.review_enabled and s.review_model and s.review_model != s.model else None
    tts_name = render_providers.default_tts_name()
    try:
        render_providers.get_tts(tts_name)
        tts_ok = True
    except (KeyError, render_video_base.ProviderError):
        tts_ok = False
    return {"model": s.model, "review_model": review, "api_key_configured": bool(s.api_key),
            "film": {"default_provider": render_providers.default_video_name(),
                     "fell_back": render_providers.default_fell_back(),
                     "tiers": render_tiers.admin_table(),
                     "tts": {"provider": tts_name, "key_configured": tts_ok}}}


@app.get("/admin/jobs/{vid}/debug")
def admin_job_debug(vid: str, user_id: str = Query(...), user: dict = Depends(admin_user)):
    """一次转换的调试日志（原文、不翻译）：在跑或刚结束的从内存任务表取（全量），
    重启后从版本记录取（最后 DEBUG_KEEP 行）。可能带用户原文片段与接口原文，每次查看写审计。"""
    if not auth.valid_user_id(user_id) or auth.get_user_raw(user_id) is None:
        # 先校验：auth.user_dir 对非法 id 抛的是 AuthError（不是 ValueError），不挡在前面会 500（设计审查 M1）
        raise HTTPException(404, detail=msg("admin.job.not_found", id=vid))
    with _lock:
        job = _jobs.get(vid)
    if job is not None and job.get("user_id") == user_id:
        lines = list(job.get("debug_log") or [])
    else:
        try:
            v = novels.find_version(user_id, vid)
        except ValueError:          # 非法的版本 id（NovelError 是 ValueError 子类）
            v = None
        if v is None:
            raise HTTPException(404, detail=msg("admin.job.not_found", id=vid))
        lines = list(v.get("debug_log") or [])
    audit.write(user, "view_job_debug", auth.get_user_raw(user_id), None, {"version_id": vid})
    return {"id": vid, "user_id": user_id, "lines": lines}


@app.get("/admin/audit")
def admin_audit(limit: int = Query(200, ge=1, le=1000), user: dict = Depends(admin_user)):
    return {"audit": audit.read(limit)}


def _with_username(rows: list, key: str = "user_id") -> list:
    names = {u["id"]: u["username"] for u in auth.list_users_safe()}
    return [{**r, "username": names.get(r.get(key))} for r in rows]


@app.get("/admin/errors")
def admin_errors(limit: int = Query(200, ge=1, le=1000), user: dict = Depends(admin_user)):
    """最近的错误记录摘要：不含 detail（堆栈可能带用户输入的片段），看详情走单条接口并留审计。"""
    rows = [{k: v for k, v in r.items() if k != "detail"} for r in error_refs.recent(limit)]
    return {"errors": _with_username(rows)}


@app.get("/admin/errors/{ref}")
def admin_error_get(ref: str, user: dict = Depends(admin_user)):
    """单条错误记录（含脱敏后的 detail）。每次查看都写审计（商业化合约：排查要留访问日志）。"""
    row = error_refs.find(ref)
    if row is None:
        raise HTTPException(404, detail=msg("admin.error_ref.not_found", ref=error_refs.normalize(ref)))
    owner = auth.get_user_raw(row["user_id"]) if row.get("user_id") else None
    audit.write(user, "view_error_ref", owner, None, {"ref": row["ref"]})
    return _with_username([row])[0]


def _safety_row(r: dict) -> dict:
    """拦截记录给后台的形状：作品与章节名取最近一次触发的那份（已删为 None）；不给文本 hash。
    user_count 是触发过这段文本的用户数（同一文本合并成一条记录）。"""
    lu = r.get("last_user_id")
    title, chapter = novels.titles(lu, r.get("last_novel_id"), r.get("last_chapter_id")) if lu else (None, None)
    return {**{k: v for k, v in r.items() if k != "hash"}, "novel_title": title, "chapter_title": chapter}


def _safety_storage_error(e: OSError) -> HTTPException:
    log.warning("拦截记录存储失败 %s", type(e).__name__)  # i18n: internal  原文不外露
    return HTTPException(503, detail=msg("admin.safety.storage_failed"))


def _safety_audit(user: dict, action: str, target, before, after) -> None:
    """后台内容拦截操作的审计：写失败返回带代码的 503（调用方据此不执行、不返回内容）。"""
    try:
        audit.write(user, action, target, before, after)
    except OSError as e:
        log.warning("审计写入失败 action=%s %s", action, type(e).__name__)  # i18n: internal  原文不外露
        raise HTTPException(503, detail=msg("admin.safety.audit_failed"))


@app.get("/admin/safety/count")
def admin_safety_count(user: dict = Depends(admin_user)):
    """未放行的拦截条数（导航徽标用；不带摘录，不记审计）。"""
    try:
        return {"blocked": safety_store.count_blocked()}
    except OSError as e:
        raise _safety_storage_error(e)


SAFETY_PAGE = 50     # 内容拦截列表每页条数
SAFETY_VIEW_DEDUP_SEC = 600                         # 同管理员同筛选条件 10 分钟内只写一条查看审计
_safety_view_clock = time.monotonic                  # 可注入的时钟（测试用）
_safety_view_seen: dict = {}                         # (管理员, 筛选) -> 上次写审计的时刻；放内存，重启后多写一条可接受
_safety_view_lock = threading.Lock()


def _safety_view_due(admin_id: str, filters: tuple) -> bool:
    """这次查看要不要写审计：10 分钟内已写过同键就不用。只查不登记，登记在审计写成功之后（_safety_view_done）。"""
    now = _safety_view_clock()
    with _safety_view_lock:
        for k in [k for k, t in _safety_view_seen.items() if now - t >= SAFETY_VIEW_DEDUP_SEC]:
            del _safety_view_seen[k]
        return (admin_id, filters) not in _safety_view_seen


def _safety_view_done(admin_id: str, filters: tuple) -> None:
    """审计写成功后登记。并发同键请求在登记前到达会各写一条（允许偶发重复，不允许漏写）。"""
    with _safety_view_lock:
        _safety_view_seen[(admin_id, filters)] = _safety_view_clock()


@app.get("/admin/safety/blocks")
def admin_safety_blocks(status: Optional[Literal["blocked", "released"]] = None,
                        days: Optional[int] = Query(None, ge=1, le=3650),
                        ref: Optional[str] = Query(None, max_length=32),
                        offset: int = Query(0, ge=0),
                        limit: int = Query(SAFETY_PAGE, ge=1, le=200),
                        focus: Optional[str] = Query(None, max_length=32),
                        user: dict = Depends(admin_user)):
    """拦截列表（含摘录，属于用户内容），分页（offset/limit，返回总数）。
    focus=编号：落在包含这条记录的那一页（错误页的链接带编号跳进来时用，offset 随之改成那一页的起点）。
    查看审计服务端去重：同一管理员、同一组筛选（状态、天数、编号，不含 offset/limit/focus）10 分钟内只写一条，翻页不重复写。"""
    safety_store.cleanup_quietly()                      # 读取列表时也顺带做到期清理（每天最多一次）
    try:
        found = safety_store.list_blocks(status=status, days=days, ref=ref)
        total = len(found)
        if focus:
            want = error_refs.normalize(focus)
            at = next((i for i, r in enumerate(found) if r["id"] == want), None)
            if at is not None:
                offset = at // limit * limit
        rows = [_safety_row(r) for r in found[offset:offset + limit]]
    except OSError as e:
        raise _safety_storage_error(e)
    vkey = (status, days, error_refs.normalize(ref) if ref else None)     # 编号与列表筛选同一口径
    if _safety_view_due(user["id"], vkey):
        _safety_audit(user, "view_safety_blocks", None, None,
                      {"status": status, "days": days, "ref": ref, "focus": focus, "n": total,
                       "offset": offset, "limit": limit})
        _safety_view_done(user["id"], vkey)             # 写成功才登记；写失败抛 503，不占名额
    return {"blocks": _with_username(rows, "last_user_id"), "total": total, "offset": offset, "limit": limit}


@app.post("/admin/safety/blocks/{block_id}/release")
def admin_safety_release(block_id: str, user: dict = Depends(admin_user)):
    """放行：这段文本此后通过检查（全站同文本都通过）。模型服务拒绝的记录放行无效（409）。
    审计先行：先写一条 release_safety_block（结果 requested），写不进去就不放行（503 admin.safety.audit_failed）；
    再执行放行，失败 503（admin.safety.storage_failed），那条审计保持 requested，如实反映「请求过、未确认生效」；
    成功后再追加一条结果 released（这一条写失败只记日志：放行已生效，requested 那条已留下操作痕迹）。"""
    try:
        row = safety_store.find_block(block_id)
    except OSError as e:
        raise _safety_storage_error(e)
    if row is None:
        raise HTTPException(404, detail=msg("admin.safety.not_found", ref=error_refs.normalize(block_id)))
    if not row["releasable"]:
        raise HTTPException(409, detail=msg("admin.safety.not_releasable"))
    owner = auth.get_user_raw(row["user_id"]) if row.get("user_id") else None
    facts = {"id": row["id"], "category": row["category"]}
    _safety_audit(user, "release_safety_block", owner, {"status": row["status"]}, {"status": "requested", **facts})
    try:
        row = safety_store.release(row["id"], user["username"])
    except safety_store.NotFound as e:
        raise HTTPException(404, detail=to_detail(e))
    except safety_store.StoreError as e:
        raise HTTPException(409, detail=to_detail(e))
    except OSError as e:
        raise _safety_storage_error(e)
    try:
        audit.write(user, "release_safety_block", owner, {"status": "requested"}, {"status": "released", **facts})
    except OSError as e:
        log.warning("放行结果审计写入失败 id=%s %s", row["id"], type(e).__name__)  # i18n: internal
    return _with_username([_safety_row(row)], "last_user_id")[0]


@app.post("/admin/safety/blocks/{block_id}/revoke")
def admin_safety_revoke(block_id: str, user: dict = Depends(admin_user)):
    """撤回放行：同一文本此后重新检查（在途任务不追溯）；转换阶段的放行连带撤销章节级放行。
    记录不存在 404；没放行过 409（admin.safety.not_released）。审计与放行同格式：先写 revoke_safety_release（requested），
    写不进去就不撤回（503）；撤回失败 503，审计保持 requested；成功后追加一条结果 blocked。"""
    try:
        row = safety_store.find_block(block_id)
    except OSError as e:
        raise _safety_storage_error(e)
    if row is None:
        raise HTTPException(404, detail=msg("admin.safety.not_found", ref=error_refs.normalize(block_id)))
    if row["status"] != "released":
        raise HTTPException(409, detail=msg("admin.safety.not_released"))
    owner = auth.get_user_raw(row["user_id"]) if row.get("user_id") else None
    facts = {"id": row["id"], "category": row["category"]}
    _safety_audit(user, "revoke_safety_release", owner, {"status": row["status"]}, {"status": "requested", **facts})
    try:
        row = safety_store.unrelease(row["id"])
    except safety_store.NotFound as e:
        raise HTTPException(404, detail=to_detail(e))
    except safety_store.StoreError as e:
        raise HTTPException(409, detail=to_detail(e))
    except OSError as e:
        raise _safety_storage_error(e)
    try:
        audit.write(user, "revoke_safety_release", owner, {"status": "requested"}, {"status": "blocked", **facts})
    except OSError as e:
        log.warning("撤回结果审计写入失败 id=%s %s", row["id"], type(e).__name__)  # i18n: internal
    return _with_username([_safety_row(row)], "last_user_id")[0]


@app.get("/admin/pricing")
def admin_pricing(user: dict = Depends(admin_user)):
    return pricing.load()


@app.put("/admin/pricing")
def admin_pricing_put(table: dict = Body(...), user: dict = Depends(admin_user)):
    before = pricing.load()
    try:
        saved = pricing.save(table)
    except ValueError as e:
        raise HTTPException(400, detail=to_detail(e))
    audit.write(user, "update_pricing", None, {"models": before.get("models")},
                {"models": saved["models"]})
    return saved


@app.get("/healthz")
def healthz():
    """免登录探针：只给首页要用的「全新部署、先注册」判断。模型名与密钥状态在 /admin/service（spec 子计划 4 E）。"""
    return {"status": "ok", "first_run": auth.user_count() == 0}


"""后端对用户文字的消息对象（设计 docs/specs/2026-11-13-backend-i18n-design.md §3–§5）。

每个代码登记一条中文兜底模板，参数名取自模板里的 {name}。后端返回、持久化的都是
{code, params, message}：前端按代码与当前语言渲染（文案在 frontend/src/i18n 的 srv 节点），
message 是中文兜底，给旧前端、日志与测试阅读。登记表导出到 messages_codes.json，前端测试核对。

参数值允许：字符串、数字、列表、嵌套消息 {code, params}（内层原因）、
金额 {"t":"money","cny":…}、代码引用 {"t":"ref","code":…}、厂商原文 {"t":"vendor","text":…}、
逐条报告 {"t":"lines","items":[…]}。
"""
import json
import re
import sys
from pathlib import Path
from typing import Any, Optional

CODES_FILE = Path(__file__).with_name("messages_codes.json")
VENDOR_MAX = 300
LINES_MAX = 100          # lines 参数（逐条报告）最多几项；与按中文兜底累计的总长 REPORT_MAX 一起限制，超出的截掉，末尾补一项 common.more_lines
REPORT_MAX = 6000        # 报告类原文（校验报告、质量门报告）作参数时的上限
_PH = re.compile(r"\{(\w+)\}")
_REG: dict = {}          # code → (参数名元组, 中文模板)


def register(code: str, zh: str) -> None:
    if code in _REG:
        raise ValueError(f"重复登记：{code}")  # i18n: internal
    for other in _REG:
        if other.startswith(code + ".") or code.startswith(other + "."):
            raise ValueError(f"{code} 与 {other} 一个是另一个的前缀")  # i18n: internal
    _REG[code] = (tuple(dict.fromkeys(_PH.findall(zh))), zh)


def money(cny: float) -> dict:
    return {"t": "money", "cny": round(float(cny), 2)}


def ref(code: str) -> dict:
    if code not in _REG:
        raise KeyError(code)
    return {"t": "ref", "code": code}


def vendor(text: Any, limit: int = VENDOR_MAX) -> dict:
    """厂商或系统原文：原样显示、不翻译。调用方先脱敏（如 minimax.scrub），这里只截断。
    报告类原文（校验、质量门）用 limit=REPORT_MAX。"""
    return {"t": "vendor", "text": str(text)[:limit]}


def compact(m: dict) -> dict:
    """消息对象 → 只留 code、params（嵌进别的消息当原因时用）。"""
    return {"code": m["code"], "params": m.get("params") or {}}


def _zh_value(v: Any) -> str:
    if isinstance(v, list):
        return "、".join(_zh_value(x) for x in v)
    if isinstance(v, dict):
        t = v.get("t")
        if t == "money":
            return f"¥{float(v['cny']):.2f}"
        if t == "ref":
            return _REG[v["code"]][1]
        if t == "vendor":
            return str(v.get("text", ""))
        if t == "lines":
            return "\n".join(_zh_value(x) for x in v.get("items") or [])
        if "code" in v:
            return v.get("message") or render_zh(v["code"], v.get("params") or {})
        return ""
    return "" if v is None else str(v)


def render_zh(code: str, params: dict) -> str:
    tpl = _REG[code][1]
    return _PH.sub(lambda m: _zh_value(params[m.group(1)]) if m.group(1) in params else m.group(0), tpl)


def msg(code: str, /, **params) -> dict:
    if code not in _REG:
        raise KeyError(code)
    want = set(_REG[code][0])
    if set(params) != want:
        raise ValueError(f"{code} 的参数应为 {sorted(want)}，实际 {sorted(params)}")  # i18n: internal
    return {"code": code, "params": params, "message": render_zh(code, params)}


def lines_of(items, limit: int = LINES_MAX, budget: int = REPORT_MAX) -> dict:
    """逐条报告参数：前端逐项渲染、换行连接（spec 子计划 5 C）。
    消息对象压成 {code, params}；字符串与带类型的值（如厂商原文）原样。
    超过 limit 项，或中文兜底累计超过 budget 字，就截止，末尾说还有几项（原来整份报告上限 6000 字，设计审查 I3）。
    调用方把汇总放在第一项，截断时不会丢。"""
    items = [compact(x) if isinstance(x, dict) and "code" in x and "t" not in x else x for x in items]
    out, used = [], 0
    for i, x in enumerate(items):
        size = len(_zh_value(x)) + 1
        if len(out) >= limit or used + size > budget:
            out.append(compact(msg("common.more_lines", n=len(items) - i)))
            break
        out.append(x)
        used += size
    return {"t": "lines", "items": out}


class UserError:
    """混入现有异常类：带代码与参数，str() 仍是中文兜底（原有 except 链、日志、测试不受影响）。"""
    code: Optional[str] = None
    ref: Optional[str] = None

    @property
    def params(self) -> dict:
        """每个实例自己的参数字典（不共享类属性）。"""
        return self.__dict__.setdefault("_params", {})

    @params.setter
    def params(self, value: dict) -> None:
        self.__dict__["_params"] = value

    @classmethod
    def of(cls, code: str, /, *args, **params):  # code 仅位置参数：参数里可以有名叫 code 的值
        m = msg(code, **params)
        e = cls(m["message"], *args)
        e.code, e.params = code, m["params"]
        return e

    @classmethod
    def from_msg(cls, m: dict, /, *args):
        """消息对象 → 本类异常：换异常类型时保留代码、参数与参考编号。
        str() 里已经带着「（参考编号…）」，as_msg 也要带出 ref，否则界面按代码渲染时编号会丢（设计审查 M8）。"""
        params = m.get("params") or {}
        e = cls(m.get("message") or render_zh(m["code"], params), *args)
        e.code, e.params = m["code"], params
        if m.get("ref"):
            e.ref = m["ref"]
        return e

    def as_msg(self) -> Optional[dict]:
        if not self.code:
            return None
        text = self.args[0] if self.args else str(self)
        out = {"code": self.code, "params": self.params, "message": text}
        if self.ref:
            out["ref"] = self.ref
        return out


def _raw_text(e: BaseException) -> str:
    """无代码异常的原文：KeyError 的 str() 会加引号，args[0] 是 str 时取它，其余一律 str(e)。"""
    if isinstance(e, KeyError) and e.args and isinstance(e.args[0], str):
        return e.args[0]
    return str(e)


def cause_of(e: BaseException) -> dict:
    """异常 → 可嵌进外层消息的原因：带代码的给紧凑消息，其它给原文（截断）。"""
    m = e.as_msg() if isinstance(e, UserError) else None
    return compact(m) if m else vendor(_raw_text(e))


def public_cause(e: BaseException) -> dict:
    """异常 → 可嵌进给用户的消息的原因：带代码的给紧凑消息；没有代码的只说「未知原因」（原文由调用方写日志，
    里面可能有厂商接口地址）。出片与合成用它；转换管线仍用 cause_of。"""
    m = e.as_msg() if isinstance(e, UserError) else None
    if not m:
        return compact(msg("film.vendor.unknown_cause"))
    return {**compact(m), **({"ref": m["ref"]} if m.get("ref") else {})}      # 参考编号随原因走，出口处提升到外层


def recast(cls, e: BaseException):
    """下层异常换成 cls（UserError 子类）：带代码的保留代码与参数，不带代码的保留原文（子计划 3 R4 的通用写法）。"""
    m = e.as_msg() if isinstance(e, UserError) else None
    return cls.from_msg(m) if m else cls(_raw_text(e))


def to_detail(e: BaseException, **extra) -> Any:
    """HTTPException 的 detail：带代码 → 消息对象（附加字段同层）；不带代码 → 与现在一致。"""
    m = e.as_msg() if isinstance(e, UserError) else None
    if m:
        return {**m, **extra}
    text = _raw_text(e)
    return {"message": text, **extra} if extra else text


REF_SUFFIX_ZH = "（参考编号 {ref}）"     # 与前端 zh.common.refSuffix 一致


def with_ref(m: dict, ref: str) -> dict:
    """给消息对象加参考编号：顶层 ref（不进 params），中文兜底末尾附编号。已有编号时替换。"""
    base = m.get("message") or render_zh(m["code"], m.get("params") or {})
    old = m.get("ref")
    if old:
        base = base.replace(REF_SUFFIX_ZH.format(ref=old), "")
    return {**m, "message": base + REF_SUFFIX_ZH.format(ref=ref), "ref": ref}


LEGACY: dict = {}     # 旧代码 → 新代码：已有会话与错误记录里的旧代码在出口处归一（Task 3 填表）


def canonical(code: str) -> str:
    return LEGACY.get(code, code)


def registered(code: str) -> bool:
    return code in _REG


def params_of(code: str) -> tuple:
    return _REG[code][0]


def dump_codes() -> dict:
    return {c: {"params": list(p), "zh": z} for c, (p, z) in sorted(_REG.items())}


# ---------- 登记表（按域分组；改动后运行 python -m server.messages --write） ----------

register("common.unknown", "{message}")
register("common.more_lines", "…还有 {n} 行未显示")
register("common.internal", "服务器出了点问题，请稍后重试；仍失败请联系管理员")
register("common.failed_generic", "没有成功，请重试；仍失败请联系管理员")

# 费率说明（不点名厂商；前端按代码渲染）
register("rate.video", "按公开刊例价估算，未经账单核对")
register("rate.tts", "配音按字符计费，按公开刊例价估算，未经账单核对")

# 出片档位显示名（render/tiers.py）
register("tier.a_standard", "引擎 A · 标准")
register("tier.a_fast", "引擎 A · 快速")
register("tier.a_lite", "引擎 A · 经济")
register("tier.b_standard", "引擎 B · 标准")
register("tier.b_fast", "引擎 B · 快速")
register("tier.b_lite", "引擎 B · 经济")
register("tier.demo", "演示（不联网、不花钱）")
# 厂商通用
register("film.provider.failed", "厂商返回失败")
register("film.provider.generation_failed", "生成失败")
register("film.provider.task_cancelled", "任务已取消")
register("film.provider.submit_cut", "网络中断")
register("film.provider.download_retry", "下载暂时失败（HTTP {status}）")
register("film.provider.download_failed", "下载失败（HTTP {status}）")
register("film.provider.download_connect", "下载视频时连接失败")
# 假厂商
register("film.fake.throttled", "假的限流")
register("film.fake.no_task", "任务不存在：{id}")
# ---- 生成服务侧的失败：中性命名，不带厂商名（spec vendor-name-cleanup §6.1） ----
register("film.vendor.no_key", "视频生成服务还没有配置，请联系管理员")
register("film.vendor.auth", "视频生成服务鉴权失败，请联系管理员")
register("film.vendor.balance", "视频生成服务账户余额不足，暂时无法出片，请联系管理员")
register("film.vendor.access_denied", "视频生成服务拒绝访问，请联系管理员")
register("film.vendor.limit_paused", "视频生成服务已达到用量上限并暂停，请联系管理员")
register("film.vendor.quota", "额度不足或排队已满，持续失败请联系管理员")
register("film.vendor.tier_unavailable", "所选的视频档位暂时不可用，请换一个档位或联系管理员")
register("film.vendor.connect_failed", "连接视频生成服务失败")
register("film.vendor.throttled", "视频生成服务繁忙")
register("film.vendor.http_ambiguous", "视频生成服务返回 HTTP {status}")
register("film.vendor.unavailable", "视频生成服务暂时不可用（HTTP {status}）")
register("film.vendor.not_json", "视频生成服务返回了无法识别的响应")
register("film.vendor.no_task_id", "视频生成服务受理了请求却没有返回任务编号")
register("film.vendor.no_result_url", "视频生成服务没有返回结果地址")
register("film.vendor.task_expired", "任务超时")
register("film.vendor.result_expired", "结果地址已过期且重新查询失败")
register("film.vendor.input_moderated", "这一段的画面描述或参考图没通过内容审核：改写描述或换参考图后重试")
register("film.vendor.copyright", "这一段的描述可能涉及版权限制：改写后重试")
register("film.vendor.output_moderated", "生成的视频没通过内容审核：调整这一段的描述后重试")
register("film.vendor.output_copyright", "生成的视频可能涉及版权限制：调整这一段的描述后重试")
register("film.vendor.rejected", "视频生成服务拒绝了这次请求，请重试；仍失败请联系管理员")
register("film.vendor.unknown_cause", "未知原因")
register("film.fake.failed", "{detail}")
# ---- 提交前的输入检查 ----
register("film.input.label_first", "首帧")
register("film.input.label_ref", "参考图 {id}")
register("film.input.bad_image", "{label} 不是可用的图片地址")
register("film.input.unsupported_format", "{label} 的格式 {mime} 不支持（只收 JPG、PNG、WEBP、HEIC、HEIF）")
register("film.input.corrupt_image", "{label} 的图片数据损坏")
register("film.input.image_too_big", "{label} 有 {mb}MB，超过单张图片的大小上限")
register("film.input.prompt_too_long", "提示词超出上限 {max} 字（当前 {len} 字）")
register("film.input.needs_ratio", "这个档位的参考生视频必须明确画幅，不支持自适应")
register("film.input.bad_ratio", "这个档位不支持画幅 {ratio}，可选：{options}")
register("film.input.request_too_big", "请求体约 {mb}MB，超过上限：减少参考图或换小一些的图")

# 验证（子计划 5 的逐条规则在 verify.rule.*，与这里不冲突）
register("verify.gate.blocked", "分镜未通过独立验证，禁止进入付费渲染")
register("verify.finding", "{path}: {detail}")  # 编辑卡的复验原因；detail 是该条规则的消息对象（子计划 5），旧存档里是厂商原文
# 验证报告逐条（子计划 5）：代码是 verify.rule.<rule_id>；回喂模型的是 Finding.message 原文，不走这里
register("verify.rule.SCHEMA-ENGINE-001", "服务器缺少结构校验组件，无法校验分镜结构，请联系管理员")
register("verify.rule.SCHEMA-001", "不符合分镜结构定义：{detail}")
register("verify.rule.SOURCE-FROZEN-001", "原文句子数被改动：应为 {expected} 句，实际 {actual} 句")
register("verify.rule.SOURCE-FROZEN-002", "原文句子 {unit} 的 {field} 被改动（原文证据不能修改）")
register("verify.rule.SOURCE-WAIVER-001", "跳过原文句子 {unit} 时必须写明理由，方便审阅")
register("verify.rule.ID-UNIT-001", "原文句子编号重复：{id}")
register("verify.rule.ID-EPISODE-001", "分集编号重复：{id}")
register("verify.rule.ID-SHOT-001", "镜头编号重复：{id}")
register("verify.rule.ID-ASSET-001", "资产卡编号重复：{id}")
register("verify.rule.REF-UNIT-001", "镜头引用了不存在的原文句子 {unit}")
register("verify.rule.EVIDENCE-INFERENCE-001", "推断镜头必须写明具体的推断依据")
register("verify.rule.EVIDENCE-SHOT-001", "除转场镜头外，每个镜头都要引用原文依据")
register("verify.rule.EVIDENCE-RANGE-001", "一个镜头的原文依据通常应是 1–3 个相邻句子")
register("verify.rule.ORDER-001", "镜头回跳到更早的原文（上一处 {prev} 引至 {unit}）")
register("verify.rule.FID-DIALOGUE-001", "台词不是所引原文的逐字摘录")
register("verify.rule.REF-NARRATION-001", "旁白引用了不存在的原文句子 {unit}")
register("verify.rule.FID-NARRATION-001", "旁白文字不是所引原文的原句摘录")
register("verify.rule.COVERAGE-001", "有 {n} 句原文没有被旁白、台词或画面承载")
register("verify.rule.COVERAGE-DECLARED-001", "声明的未覆盖句子与程序算出的不一致")
register("verify.rule.COVERAGE-DECLARED-002", "声明的推断镜头占比与程序算出的不一致")
register("verify.rule.FID-SOURCE-001", "原文句子拼起来与归一化后的原文不一致")
register("verify.rule.NOVEL-CONSTRAINT-001", "镜头 {shot} 的画面描述含限制关键词「{keywords}」（限制：{constraint}），请人工确认是否违规")
register("verify.rule.NOVEL-LIFECYCLE-001", "镜头 {shot} 里出现了{state}的角色 {character}，"
                                            "画面描述里没有回忆/梦境等标记，请人工确认是不是闪回")
register("verify.severity.critical", "致命")
register("verify.severity.high", "严重")
register("verify.severity.medium", "提醒")
register("verify.severity.low", "提示")
register("verify.lifecycle.deceased", "已死亡")
register("verify.lifecycle.departed", "已永久离开")
register("verify.report.finding", "{severity} [{rule}] {path}：{detail}")
register("verify.report.coverage", "覆盖：选中 {selected} 句，已承载 {covered}，豁免 {waived}，未承载 {failed}")
register("verify.report.pass", "通过")
register("verify.report.fail", "未通过（{n} 条硬性问题）")
register("verify.report.tool", "工具报告的错误（原文）：")
register("verify.report.tool_error", "  {text}")
register("verify.report.lint", "分镜检查发现的错误：")
register("verify.report.lint_none", "无")
# 分镜检查（lint）逐条（子计划 5b）：代码是 verify.lint.<rule>，rule 与参数由 tools/lint_storyboard.py --json 给出；
# 回喂模型的是 lint 的文本原文，不走这里。逐条套在 verify.report.tool_error 里显示（text 是本条消息）
register("verify.lint.schema", "不符合分镜结构定义（{path}）：{detail}")
register("verify.lint.ref_image_outfit", "[{card}] 参考图标注的 outfit「{outfit}」不存在（可选：{options}）")
register("verify.lint.ref_image_state", "[{card}] 参考图标注的 state「{state}」不存在（可选：{options}）")
register("verify.lint.asset_empty_constraint", "[{card}] constraints 里有空的约束项")
register("verify.lint.curve_shot", "[{episode}] music.curve 引用了本集没有的镜头：{shot}")
register("verify.lint.curve_unit", "[{episode}] music.curve.unit_refs 引用了不存在的句子：{unit}")
register("verify.lint.curve_reversed", "[{episode}] music.curve 区间倒序：{start} 在 {end} 之后")
register("verify.lint.shot_unit", "[{shot}] source.unit_refs 引用了不存在的句子：{unit}")
register("verify.lint.inferred_no_note", "[{shot}] derivation=inferred 但缺少 inference_note")
register("verify.lint.beats_duration", "[{shot}] beats 各拍时长之和 {total}s 与镜头 duration_sec {duration}s 不符")
register("verify.lint.beat_no_action", "[{shot}] beats 第 {beat} 拍缺少 action")
register("verify.lint.shot_empty_constraint", "[{shot}] constraints 里有空的约束项")
register("verify.lint.location_ref", "[{shot}] location_ref 引用了不存在的场景：{location}")
register("verify.lint.prop_ref", "[{shot}] prop_refs 引用了不存在的道具：{prop}")
register("verify.lint.prop_state_required", "[{shot}] 道具 {prop} 有状态集，引用时必须填 state（可选：{options}）")
register("verify.lint.prop_state_unknown", "[{shot}] 道具 {prop} 没有 state「{state}」（可选：{options}）")
register("verify.lint.prop_state_unexpected", "[{shot}] 道具 {prop} 没有状态集，引用时不应填 state")
register("verify.lint.creature_outfit", "[{shot}] 生物 {creature} 的引用不应填 outfit")
register("verify.lint.character_ref", "[{shot}] characters.ref 引用了不存在的角色或生物：{character}")
register("verify.lint.outfit_unknown", "[{shot}] 角色 {character} 没有 outfit「{outfit}」（可选：{options}）")
register("verify.lint.dialogue_character", "[{shot}] dialogue.character_ref 引用了不存在的角色：{character}")
register("verify.lint.narration_unit", "[{shot}] narration.unit_refs 引用了不存在的句子：{unit}")
register("verify.lint.coverage_unmapped", "[coverage] 有 {n} 句原文没有被任何镜头的旁白覆盖，也没有标 skipped：{units}")
register("verify.attempt.unparseable", "输出无法解析为 JSON")
register("verify.attempt.no_tool_call", "这轮修复没有发起任何工具调用")
register("verify.attempt.too_many_steps", "这轮修复超过了 {max} 个工具步骤")
register("verify.quality.density", "旁白占比 {ratio}，超过阈值 {max}：选择性旁白模式下，能拍出来的内容不该再念（人工基准约 20%–35%）")
register("verify.quality.density_safe", "这些句子已有镜头画面承载，可以从旁白里拿掉：")
register("verify.quality.density_bare", "这些句子只靠旁白承载（没有镜头画面引用它们）：")
register("verify.quality.unit", "  {id} [{kind}] {text}")
register("verify.quality.speech", "{over}/{total} 个镜头（{ratio}）的时长不够念完自己的旁白与台词（按 {cps} 字/秒），"
                                  "超过阈值 {max}；名义总时长 {nominal}s，全部念完实际需要 {actual}s")
register("verify.quality.speech_shot", "  {shot} 时长 {have}s，念完需 {need}s（缺 {gap}s）")
register("verify.review.unavailable", "评审服务不可用：{cause}")
register("verify.review.call_failed", "调用出错")
register("verify.review.unverifiable", "评审输出无法核验")
register("verify.review.scored", "评审总分 {overall}（阈值 {min}）：{scores}")
register("verify.review.dim_score", "{dim} {score}")
register("verify.review.dim.narration_selection", "旁白取舍")
register("verify.review.dim.shot_language", "镜头语言")
register("verify.review.dim.asset_quality", "资产卡质量")
register("verify.review.dim.semantic_fidelity", "语义忠实")
register("verify.review.issue", "  [{where}] {problem} → 建议：{fix}")
register("verify.review.no_issues", "  无具体问题")
register("verify.review.gates", "  未通过独立门槛：{gates}")
register("verify.review.gate.overall", "总分 {overall} < {min}")
register("verify.review.gate.weak", "低分维度：{dims}")
register("verify.review.gate.semantic", "语义忠实 {score} < {min}")

# 出片会话
register("film.session.corrupt", "出片会话文件损坏：{path}，已保留原文件，请检查后再操作")
register("film.session.corrupt_admin", "出片记录文件已损坏，原文件已备份，请联系管理员处理")
register("film.session.dir_gone", "出片会话目录已不存在（版本可能已删除）")
register("film.session.none", "还没有出片会话")
register("film.session.none_pick", "还没有出片会话：先到出片那一步选好档位")
register("film.session.no_storyboard", "这个版本还没有分镜产物")
register("film.file.not_found", "文件不存在")
register("film.clip.not_found", "没有这一段：{id}")
register("film.settings.unknown", "未知的出片设置：{keys}")
register("film.settings.no_model", "所选的视频档位已不可用，请在出片设置里重新选择")
register("film.settings.bad_resolution", "这个档位不支持 {resolution}，可选：{options}")
register("film.settings.bad_audio", "未知的声音模式：{mode}")
register("film.settings.no_native_audio", "这个档位不出原声，可选：全部配音、静音")
register("film.build.no_shots", "这个版本的分镜没有镜头，无法切段")
register("film.build.in_flight", "有段在排队或生成中，等它们结束再改设置")
register("film.build.incomplete", "分镜结构不完整，无法切段：{detail}")
register("film.plan.incomplete", "分镜结构不完整，无法组装渲染任务：{detail}")
register("film.keyframes.incomplete", "分镜结构不完整，无法组装关键帧提示词：{detail}")
register("film.run.composing", "正在合成，等它结束再出片")
register("film.run.busy", "{id} 已在排队或生成中")
register("film.run.nothing", "没有要出的段")
register("film.run.confirm", "本次约 {amount}，请确认金额后再出片")
register("film.run.changed", "预估金额已变为 {amount}，请重新确认")
register("film.budget.exceeded", "超出单章上限 ¥{budget}：已花 {spent}，在跑预留 {reserved}，本次约 {total}")
register("film.choose.busy", "这一段正在生成，等它结束再换")
register("film.choose.not_success", "只能采用成功的那几次")
register("film.cancel.submitting", "正在提交，几秒后再取消")
register("film.cancel.finished", "这一段已经生成完成，正在取回，不用取消了")
register("film.cancel.not_running", "这一段不在排队或生成中")
register("film.cancel.changed", "状态刚刚变了，请再试一次")
register("film.cancel.kind_changed", "状态刚刚变了，这一段的取消方式不同了，请重新确认")
register("film.cancel.lost", "已取消的这一次一直查不到结果，无法确认是否计费")
register("film.submit.interrupted", "提交时服务中断，不确定生成服务是否已受理；请联系管理员核对后再重做")
register("film.safety_checking", "内容检查中")
register("film.submit.over_budget", "超出单章上限，没有提交")
register("film.submit.stale", "分镜或关键帧已改动，没有提交；请确认后重新出这一段")
register("film.submit.build_failed", "组装请求失败：{cause}")
register("film.submit.ambiguous", "提交时连接中断，不确定生成服务是否已受理：这一段可能已计费，请联系管理员核对后再重做（{cause}）")
register("film.submit.unavailable", "厂商暂时不可用（已重试 {retries} 次）：{cause}")
register("film.submit.crashed", "提交时出现意外错误，请重试；仍失败请联系管理员")
register("film.provider.retrying", "厂商暂时不可达，正在重试：{cause}")
register("film.poll.gave_up", "多次查询都失败，已放弃；请联系管理员核对这个任务：{cause}")
register("film.download.keeps_failing", "下载一直失败，结果地址即将过期：{cause}")
register("film.download.not_playable", "下载到的文件不是可播放的视频")
# 自由节点
register("film.free.not_found", "没有这个自由节点：{id}")
register("film.free.dup_ref", "参考里有重复的资产")
register("film.free.no_style", "这部小说还没有风格图")
register("film.free.unknown_asset", "分镜里没有这个资产：{id}")
register("film.free.no_ref_image", "{name}（{id}）没有可用的参考图")
register("film.free.over_refs", "参考超出当前档位上限（{need} / {max}）")
register("film.free.no_first_frame", "当前档位不支持指定首帧")
register("film.free.no_keyframe", "镜头 {shot} 还没有关键帧")
register("film.free.self_tail", "不能用自己的尾帧作首帧")
register("film.free.no_tail", "{id} 还没有可用的尾帧")
register("film.free.bad_first_frame", "看不懂的首帧来源：{src}")
register("film.free.bad_duration", "时长要在 1 到 {max} 秒之间")
register("film.free.prompt_too_long", "提示词不能超过 {max} 字")
register("film.free.empty_prompt", "先写提示词再生成")
register("film.free.bad_fields", "不能改这些字段：{keys}")
register("film.free.busy_edit", "这个节点正在生成，等它结束再改")
register("film.free.target_duration", "挂靠某一段的节点时长跟随那一段，不能单独改")
register("film.free.busy_delete", "这个节点正在生成，等它结束再删")
register("film.free.pending_delete", "这个节点有一次已取消的生成还没有结果，等它结束再删")
register("film.free.tail_in_use", "{id} 用它的尾帧作首帧，先改掉那边")
register("film.free.composing", "正在合成，等它结束再生成")
register("film.free.confirm", "本次约 {amount}，请确认金额后再生成")
register("film.free.busy_choose", "这个节点正在生成，等它结束再换")
register("film.free_invalid.empty_prompt", "提示词是空的")
register("film.free_invalid.style_gone", "风格图已删除，请从参考里去掉它")
register("film.free_invalid.no_ref_image", "{id} 没有可用的参考图了")
register("film.free_invalid.keyframe_gone", "首帧用的关键帧没了：{shot}")
register("film.free_invalid.tail_gone", "首帧用的尾帧找不到了：{id}")
register("film.free_invalid.ref_changed", "参考资产 {id} 在内容检查之后改了名称或被删除，请重新生成")

# 配音厂商与音色
register("tts.unknown_voice", "未知的音色：{voice}")
register("tts.unknown_voice_list", "没有这个音色：{voices}")
register("tts.concat_mismatch", "拼接的语音片段参数不一致")
register("tts.fake.failed", "{detail}")
register("tts.fake.throttled", "假的限流")
register("tts.vendor.no_key", "配音服务还没有配置，请联系管理员")
register("tts.vendor.misconfigured", "配音服务配置有误，请联系管理员")
register("tts.vendor.unavailable", "配音服务暂时不可用（HTTP {status}）")
register("tts.vendor.rejected", "配音服务拒绝了这次请求，请重试；仍失败请联系管理员")
register("tts.vendor.rejected_http", "配音服务拒绝了请求（HTTP {status}）")
register("tts.vendor.not_json", "配音服务返回了无法识别的响应")
register("tts.vendor.failed", "配音合成失败（{code}）")
register("tts.vendor.bad_audio", "配音服务返回的音频无法解码")
register("tts.vendor.cut", "配音服务中途断开")
register("tts.vendor.connect_failed", "连接配音服务失败")
register("tts.vendor.incomplete", "配音服务没有返回完整的音频")
register("voice.narrator", "旁白")
register("voice.unlabeled", "（未标说话人）")
register("compose.interrupted", "合成时服务中断，请重新合成（已合成的配音与已规整的片段会复用）")
register("compose.busy", "正在合成，等它结束再合成")
register("compose.voices_changed", "音色刚被改过，请重新确认金额")
register("compose.clips_busy", "有段在排队或生成中，等它们结束再合成")
register("compose.over_budget", "超出上限 {budget}：已花 {spent}，本次配音约 {cost}")
register("compose.step.start", "开始")
register("compose.step.voice", "配音 {n} 条")
register("compose.step.normalize", "规整 {id}")
register("compose.step.concat", "拼接 {id}")
register("compose.step.mix", "混音 {id}")
register("compose.step.done", "完成")
register("compose.ffmpeg_failed", "{what} 失败（ffmpeg 退出码 {rc}）")
register("compose.no_video", "{id} 还没有可用的视频；打开「草稿合成」可用关键帧补位")
register("compose.missing_voices", "还有说话人没选音色：{speakers}")
register("compose.line_failed", "{id}：{cause}")
register("compose.lines_failed", "有语音条合成失败，为免成片漏句已停止合成：{items}")
register("compose.voice_failed", "{cause}")
register("compose.alignment", "段内镜头切换时刻由视频模型决定，台词按计划镜头起点放置，属近似对齐")
register("compose.warning_native", "台词由视频模型生成，不保证逐字")
register("compose.confirm_cny", "本次配音约 {cost}，请确认金额后再合成")
register("compose.no_ffmpeg", "服务器缺少视频处理组件 ffmpeg，暂时无法合成，请联系管理员")
register("compose.no_video_count", "{n} 段还没有可用的视频；打开「草稿合成」可用关键帧补位")
register("compose.crashed", "合成时出现意外错误，请重试；仍失败请联系管理员")
register("compose.bgm.no_episode", "没有这一集：{episode}")
register("compose.bgm.bad_type", "BGM 只支持 mp3、wav、m4a、aac")
register("compose.bgm.too_big", "BGM 文件为空或超过 30MB")
register("export.none", "还没有合成好的成片")
register("export.stale", "成片已过期，请先重新合成")
register("export.no_timeline", "这份成片是旧版合成的，重新合成一次即可导出（会复用已有配音与规整结果，不花钱）")
register("export.voice_prerender", "预渲染配音 {line} 失败")
register("export.missing_file", "合成产物缺失（{file}），请重新合成")
register("export.busy", "正在合成，完成后再导出")
register("export.no_ffmpeg", "服务器缺少视频处理组件 ffmpeg，暂时无法导出，请联系管理员")

# 账号
register("auth.unauthenticated", "未登录或登录已过期")
register("auth.admin_only", "需要管理员权限")
register("auth.bad_username", "用户名需为 2–32 位的中英文、数字、下划线、点或连字符")
register("auth.password_short", "密码至少 {min} 位")
register("auth.username_taken", "用户名已被占用")
register("auth.disabled", "账号已停用")
register("auth.bad_credentials", "用户名或密码不正确")
register("auth.user_not_found", "用户不存在")

register("common.image_too_big", "图片为空或超过 {mb}MB")
# 小说与长期记忆
register("novel.bad_id", "非法的 ID：{id}")
register("novel.not_found", "小说不存在")
register("novel.empty_title", "小说标题不能为空")
register("novel.title_taken", "《{title}》已存在")
register("novel.unknown_params", "未知的制作参数：{keys}")
register("novel.asset.unknown_kind", "未知的资产类别：{kind}")
register("novel.asset.no_id", "资产卡必须带 id")
register("novel.asset.no_name", "资产卡必须有名称")
register("novel.asset.not_found", "资产卡不存在")
register("novel.asset.id_mismatch", "卡片 id 与路径不一致：{got} != {want}")
register("novel.lifecycle.unknown_character", "资产库里没有角色 {id}")
register("novel.lifecycle.unknown_type", "未知的状态类型：{type}（可选 {options}）")
register("novel.lifecycle.unknown_status", "未知的状态：{status}")
register("novel.lifecycle.not_found", "生命周期记录不存在")
register("novel.constraint.no_text", "限制必须写明规则（text）")
register("novel.constraint.not_found", "限制不存在")
register("novel.style.bad_type", "风格参考图只收 PNG / JPEG / WebP 图片")
register("novel.style.not_found", "这部小说还没有风格参考图")
# 章节、版本、关键帧
register("chapter.not_found", "章节不存在")
register("chapter.empty_title", "章节标题不能为空")
register("chapter.text_locked", "本章已有采用版，原文已锁定；要改原文请新建章节")
register("chapter.no_text", "本章还没有原文")
register("chapter.no_adopted", "本章还没有采用版")
register("chapter.synopsis_too_long", "每章摘要不超过 {max} 字（现在 {len} 字）")
register("chapter.version.not_found", "版本不存在")
register("chapter.version.adopted_delete", "这是本章的采用版，先采用别的版本再删")
register("chapter.version.busy", "这个版本还有片段在出，等出完或失败后再删")
register("chapter.version.not_adoptable", "这个版本还不能采用：只有转换成功、且人工编辑后仍通过复验的版本可以")
register("chapter.version.later_adopted", "后面的章节（{names}）已经接着本章的编号转换过，"
                                          "本章不能再换采用版；要换，先删掉或重转后面的章节")
register("chapter.digest.off", "章后整理功能没有开启，请联系管理员")
register("chapter.digest.failed", "没有完成，可以稍后重跑；仍失败请联系管理员")
register("chapter.keyframe.bad_type", "关键帧只收 PNG / JPEG / WebP 图片")
register("chapter.keyframe.no_shot", "这个版本里没有镜头 {shot}")
register("chapter.keyframe.not_found", "这个镜头还没有关键帧")
# 模型服务（转换、章后整理、助手共用；统一称 AI 服务，不出现模型名与厂商名）
register("llm.not_configured", "AI 服务还没有配置，请联系管理员")
register("llm.auth", "AI 服务鉴权失败，请联系管理员")
register("llm.balance", "AI 服务账户余额不足，暂时无法使用，请联系管理员")
register("llm.access_denied", "AI 服务拒绝访问，请联系管理员")
register("llm.model_unavailable", "AI 服务配置有误，暂时无法使用，请联系管理员")
register("llm.too_long", "这次要处理的内容超出了 AI 服务单次能处理的长度；"
                         "请缩短内容（助手对话可先清空）后重试，仍失败请联系管理员")
register("llm.content_blocked", "内容没有通过 AI 服务的安全审核：请检查或改写相关内容后重试")
register("llm.bad_request", "AI 服务拒绝了这次请求，请重试；仍失败请联系管理员")
register("llm.busy", "AI 服务繁忙，请稍后重试")
register("llm.unavailable", "AI 服务暂时不可用，请稍后重试")
register("llm.timeout", "AI 服务响应超时，请稍后重试")
register("llm.connect_failed", "连接 AI 服务失败，请稍后重试；仍失败请联系管理员")
register("llm.gave_up", "已重试 {retries} 次仍失败：{cause}")
register("llm.truncated", "AI 输出超出了长度上限，这次没有完成；请联系管理员调整转换设置")
register("safety.blocked", "内容不符合使用规范，已拒绝生成（类别：{category}）。"
                           "可修改内容后重试；如认为误拦，请把参考编号告诉管理员")
register("safety.blocked_plain", "内容不符合使用规范，已拒绝生成。可修改内容后重试；如认为误拦，请把参考编号告诉管理员")   # 类别为 unspecified 时
register("safety.unavailable", "暂时无法完成内容检查，请稍后再试")
register("safety.purge_failed", "暂时无法清理内容检查记录，没有删除，请稍后重试")
register("safety.category.sexual", "色情")
register("safety.category.minor_sexual", "涉及未成年人的性内容")
register("safety.category.drugs", "毒品")
register("safety.category.political", "现实政治")
register("safety.category.extremism", "恐怖与极端主义")
register("safety.category.unspecified", "不符合使用规范")
register("safety.reason.blocklist", "命中词表")
register("safety.reason.model_refused", "模型服务拒绝处理这段文本")

# ---- 偏好记忆（spec 2026-11-22-preference-memory-design） ----
register("preference.no_suggestion", "现在没有可采纳的建议")
register("preference.failed", "整理偏好时出了点问题，之后会自动重试")
register("preference.bad_output", "这次整理偏好没有得到可用的结果，之后会自动重试")
register("preference.storage_failed", "偏好暂时无法读写，请稍后再试")
register("preference.save_blocked", "偏好文字不符合使用规范，未保存（{field}；类别：{category}）")
register("preference.field.script", "转换用")
register("preference.field.video", "画面短句")
# 转换任务
register("job.not_found", "任务不存在（服务重启会清空任务表）")
register("job.no_partial", "暂无已完成的批次可预览")
register("job.batch_failed", "批 {batch} 重试 {retries} 次后仍未通过校验")
register("job.merge_failed", "分批结果合并失败（资产跨批不一致）")
register("job.final_verify_failed", "合并后结构化终检未通过")
register("job.final_check_failed", "合并后整章终检未通过")
register("job.failed_report", "{reason}\n{report}")
register("job.crashed", "转换时出现意外错误，请重试；仍失败请联系管理员")
register("job.quality.degraded", "批 {batch} 软质量门重试 {retries} 次后仍未达标，择优交付第 {attempt} 次生成"
                                 "（共 {candidates} 个合法候选）。产物结构合法、逐字保真，仅转换质量未达阈值：\n{report}")
# 转换进度事件（JobPanel、任务列表；中文兜底同时进调试日志）
register("job.event.seed_assets", "沿用《{title}》的资产库共 {n} 张卡（新分镜会沿用其编号与描述）")
register("job.event.numbering", "编号接续本书此前章节：句子从 {unit}、分集从 {episode} 起")
register("job.event.safety_check", "正在检查内容是否符合使用规范…")
register("job.event.memory", "注入长期记忆：人物状态 {lifecycle} 条、此前章节摘要 {synopses} 章{outline}、创作限制 {constraints} 条")
register("job.event.with_outline", "、全书梗概")
register("job.event.preference", "已带入偏好（只在原文和创作限制没有规定时参考）")
register("job.event.normalized", "输入归一化：剔除 {n} 个零宽/BOM 噪声字符")
register("job.event.split", "输入 {chars} 字符 → {batches} 批")
register("job.event.batch_start", "批 {batch}/{batches}（{chars} 字符）：开始生成…")
register("job.event.unparseable", "批 {batch} 第 {attempt} 次生成：输出无法解析，准备重试")
register("job.event.repair_failed", "批 {batch} 第 {attempt} 次修复没有产出新底稿")
register("job.event.fixed_curve", "批 {batch}：music.curve 有 {n} 处镜头引用写成序号或越界，已规整为本集镜头 ID")
register("job.event.fixed_slips", "批 {batch}：修正 {n} 处已知笔误（机位 reverse、运镜 whip_pan、景别 pov、空旁白字段）")
register("job.event.pruned", "批 {batch}：旁白占比超过 {max}，已把 {n} 句有画面承载的动作/描写句移出旁白")
register("job.event.fitted", "批 {batch}：{n} 个镜头时长不够念完旁白/台词，已自动拉长（单镜封顶 {cap}s）")
register("job.event.passed", "批 {batch} 校验通过（第 {attempt} 次生成）")
register("job.event.check_failed", "批 {batch} 第 {attempt} 次生成未通过校验")
register("job.event.gate_failed", "批 {batch} 第 {attempt} 次生成未通过质量门")
register("job.event.repair_patch", "批 {batch} 进入受限 JSON Patch 修复（{n}/{total}）…")
register("job.event.repair_rewrite", "批 {batch} 回喂校验报告重新输出整份（{n}/{total}）…")
register("job.event.degraded", "批 {batch} 软质量门重试耗尽，择优降级交付第 {attempt} 次生成")
register("job.event.verified", "整章终检通过")
register("job.event.soft_findings", "长期记忆软核查：{n} 条待人工审阅（创作限制关键词 / 已故角色出场）")
register("job.event.archived", "本章已有采用版，这一版仅存档；要用它请在版本列表里点「采用」")
register("job.event.adopted", "已自动采用为本章首个成功版本：资产库新增 {added} 张、合并 {merged} 张")
register("job.event.digest_queued", "章后整理已排队：提取人物生命周期提议与本章摘要（待人工确认）")
register("job.event.persist_failed", "警告：记录落盘失败，产物仍可从本次结果取走")
register("job.event.memory_failed", "警告：写入长期记忆失败")
# 用量
register("usage.monthly_cap", "本月用量已达上限，请联系管理员")
# 管理后台
register("admin.job.not_found", "没有这次转换的调试日志：{id}")
register("admin.safety.not_found", "没有这条拦截记录：{ref}")
register("admin.safety.not_releasable", "这条记录是模型服务拒绝，放行无效")
register("admin.safety.not_released", "这条记录还没有放行，无需撤回")
register("admin.safety.storage_failed", "拦截记录暂时无法读写，请稍后再试")
register("admin.safety.audit_failed", "审计记录写入失败，操作没有执行，请稍后再试")
register("admin.one_field", "一次只能修改一项")
register("admin.bad_disabled", "disabled 必须是 true 或 false")
register("admin.self_disable", "不能停用自己")
register("admin.last_admin", "至少保留一个管理员")
register("admin.bad_role", "角色只能是 admin 或 user")
register("admin.self_role", "不能修改自己的角色")
register("admin.bad_cap", "月上限必须是非负数，或留空表示不限")
register("admin.bad_field", "不支持修改 {field}")
register("admin.bad_days", "days 只能是 7、30、90")
register("admin.pricing.empty", "价格表必须包含至少一个模型")
register("admin.pricing.bad_row", "模型 {name} 的单价格式不对")
register("admin.pricing.bad_price", "模型 {name} 的 {key} 单价必须是非负数")
register("admin.error_ref.not_found", "没有这个参考编号：{ref}")
register("usage.bad_group", "不支持的分组：{group}")
# 助手工具（str() 也是给模型看的工具报错正文，与改造前一字不差）
register("assistant.tool.no_chapters", "（还没有章节）")
register("assistant.tool.truncated", "（结果过长，已省略）")
register("assistant.tool.pick_chapter", "请指明是哪一章。可选章节：{options}")
register("assistant.tool.no_such_chapter", "没有第 {n} 章。可选章节：{options}")
register("assistant.tool.ambiguous_chapter", "「{text}」对应不到唯一的章节。可选章节：{options}")
register("assistant.tool.no_version", "{chapter} 还没有可用的分镜版本")
register("assistant.tool.bad_kind", "kind 只能是 {options}")
register("assistant.tool.bad_step", "step 只能是 {options}")
register("assistant.tool.no_text", "{chapter} 还没有原文")
register("assistant.tool.job_running", "{chapter} 正在生成分镜，等它跑完再说")
register("assistant.tool.target_changed", "章节或版本变了（{before} → {after}），没有执行；要的话我再出一张新卡")
register("assistant.tool.model_cost", "按模型用量计费")
register("assistant.tool.clips_changed", "，要出的段 {before} → {after}")
register("assistant.tool.quote_changed", "预估变了（{before} → {after}，要点 {detail_before} → {detail_after}{clips}），"
                                         "没有执行；要的话我再出一张新卡")
# 助手改内容
register("assistant.edit.list_field", "列表字段要给文字列表")
register("assistant.edit.locked_shot", "不能改 {field}：旁白、台词与溯源是原文，必须逐字保留")
register("assistant.edit.bad_shot_field", "不能改 {field}：镜头只能改 {options}")
register("assistant.edit.duration_number", "duration_sec 要给数字（秒）")
register("assistant.edit.duration_range", "duration_sec 要在 0.5 到 15 秒之间")
register("assistant.edit.empty_text", "{field} 要给非空的文字")
register("assistant.edit.bad_enum", "{field} 只能是 {options}")
register("assistant.edit.no_shot", "找不到唯一的镜头「{shot}」")
register("assistant.edit.changed", "要改的内容或位置在这之后变了，没有应用；要的话我再出一张新的对比卡")
register("assistant.edit.nothing", "没有要改的地方")
register("assistant.edit.too_many", "一次最多改 {max} 处")
register("assistant.edit.already", "这些地方已经是要改成的样子，不用改")
register("assistant.edit.no_asset", "没有编号为 {id} 的资产卡")
register("assistant.edit.no_fields", "没有要改的字段")
register("assistant.edit.locked_asset", "不能改 {path}：编号、服装、状态、角度、参考图被镜头引用，改了会对不上")
register("assistant.edit.no_field", "{id} 没有 {path} 这个字段")
register("assistant.edit.need_text", "{path} 要给文字")
register("assistant.edit.empty_name", "名称不能为空")
register("assistant.edit.not_text_field", "{path} 不是文字字段，不能改")
register("assistant.edit.fields_already", "这些字段已经是要改成的样子，不用改")
register("assistant.edit.need_plot", "要给 outline 或 synopsis")
register("assistant.edit.synopsis_too_long", "章节梗概不超过 {max} 字（现在 {len} 字）")
register("assistant.edit.plot_already", "剧情已经是要改成的样子，不用改")
# 助手撤销
register("assistant.undo.version_gone", "这个版本已经不在了，不能撤销")
register("assistant.undo.shot_changed", "镜头 {id} 在这之后又被改过，不能撤销")
register("assistant.undo.asset_changed", "资产卡 {id} 在这之后又被改过，不能撤销")
register("assistant.undo.outline_changed", "全书梗概在这之后又被改过，不能撤销")
register("assistant.undo.synopsis_changed", "这一章的梗概在这之后又被改过，不能撤销")
register("assistant.undo.unsupported", "这条修改不能撤销")
register("assistant.undo.already", "这次修改已经撤销过了")
register("assistant.undo.not_found", "找不到这次修改")
register("assistant.undo.done_shots", "已撤销 {n} 个镜头的修改")
register("assistant.undo.done_asset", "已撤销 {id} 的修改")
register("assistant.undo.done_plot", "已撤销剧情的修改")
# 助手接口与事件
register("assistant.busy", "上一条还在回答")
register("assistant.busy_clear", "助手正在回答，等它说完再清空")
register("assistant.busy_undo", "助手正在回答，等它说完再撤销")
register("assistant.daily_limit", "今天的助手消息已用完，明天再来")
register("assistant.bad_text", "消息不能为空，且不超过 {max} 字")
register("assistant.bad_where", "where 不合法")
register("assistant.bad_step", "where.step 不合法")
register("assistant.bad_decision", "id 或 decision 不合法")
register("assistant.bad_tool_call", "tool_call_id 不合法")
register("assistant.card_done", "这张确认卡已经处理过")
register("assistant.unavailable", "助手暂不可用，请稍后重试；仍失败请联系管理员")
register("assistant.crashed", "助手出错了，请重试；仍失败请联系管理员")
register("assistant.too_many_steps", "步骤太多，先停在这里。可以换个更具体的问法再问我。")
register("assistant.interrupted", "（已中断）")
# 旧资产库
register("library.empty_title", "作品名不能为空")


def _legacy() -> dict:
    out = {}
    same = ("no_key", "connect_failed", "throttled", "http_ambiguous", "unavailable", "not_json", "no_task_id", "no_result_url")
    for ns in ("film.ark", "film.minimax"):
        out.update({f"{ns}.{x}": f"film.vendor.{x}" for x in same})
        out[f"{ns}.unknown_model"] = "film.settings.no_model"
    out.update({f"film.ark.{x}": f"film.vendor.{x}" for x in
                ("access_denied", "limit_paused", "quota", "task_expired", "input_moderated", "copyright",
                 "output_moderated", "output_copyright")})
    out.update({"film.ark.auth": "film.vendor.auth", "film.minimax.invalid_key": "film.vendor.auth",
                "film.ark.overdue": "film.vendor.balance", "film.minimax.insufficient_balance": "film.vendor.balance",
                "film.ark.model_unavailable": "film.vendor.tier_unavailable",
                "film.ark.download_failed": "film.provider.download_failed",
                "film.minimax.moderated": "film.vendor.input_moderated",
                "film.minimax.url_expired": "film.vendor.result_expired",
                "film.minimax.bad_resolution": "film.settings.bad_resolution",
                "film.minimax.lite_needs_ratio": "film.input.needs_ratio",
                "film.fake.unknown_model": "film.settings.no_model", "film.provider.unknown": "film.settings.no_model",
                "film.provider.rejected": "film.vendor.rejected", "film.provider.http_rejected": "film.vendor.rejected",
                "tts.volc.not_object": "tts.vendor.not_json", "tts.volc.failed_detail": "tts.vendor.failed",
                "tts.unknown_provider": "tts.vendor.misconfigured",
                "rate.ark": "rate.video", "rate.minimax": "rate.video", "rate.fake": "rate.video",
                "rate.volc_tts": "rate.tts", "rate.fake_tts": "rate.tts"})
    out.update({f"film.minimax.{x}": f"film.input.{x}" for x in
                ("label_first", "label_ref", "bad_image", "unsupported_format", "corrupt_image", "image_too_big",
                 "prompt_too_long", "bad_ratio", "request_too_big")})
    out.update({f"tts.volc.{x}": f"tts.vendor.{x}" for x in
                ("no_key", "unavailable", "rejected", "rejected_http", "not_json", "failed", "bad_audio", "cut",
                 "connect_failed", "incomplete")})
    return out


LEGACY.update(_legacy())


if __name__ == "__main__":
    if "--write" in sys.argv:
        CODES_FILE.write_text(json.dumps(dump_codes(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {CODES_FILE}")

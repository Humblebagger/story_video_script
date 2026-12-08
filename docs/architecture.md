# 系统架构（langchain 分支，2026-12-07）

> 内部文档，管理员视角，含服务商名。图用 Mermaid 写，VS Code / GitHub / Typora 可直接渲染。

## 1. 总览

```mermaid
flowchart LR
  subgraph FE["前端 frontend/（React + TS + Vite）"]
    direction TB
    Landing["落地页 / 登录"]
    Shelf["书架 · 小说 · 章节"]
    Board["分镜审阅<br/>分镜表 · 资产卡 · 原文溯源"]
    Canvas["出片画布<br/>节点图 · 自由节点"]
    Compose["合成面板<br/>配音 · BGM · 导出"]
    Assist["助手面板（墨卷）"]
    Admin["后台（懒加载块）<br/>概览 · 用户 · 任务 · 错误 · 用量 · 审计 · 内容拦截"]
  end

  subgraph BE["后端 backend/（Python 3.12 · FastAPI）"]
    direction TB
    API["server/app.py<br/>HTTP 接口 · 鉴权 · 任务表"]
    Public["server/public.py<br/>普通用户出口：去厂商名 · 错误归一"]
    Safety["safety/<br/>缓存 → 模型裁决（词表只是线索）"]
    Pipe["pipeline/<br/>LangGraph 转换流水线"]
    AsstG["assistant/<br/>LangGraph 助手"]
    Render["render/<br/>出片会话 · runner 线程 · 合成"]
    Mem["pipeline/novel_memory.py<br/>人物状态 · 主线剧情 · 创作限制"]
    Pref["偏好记忆<br/>pipeline/preference.py · server/preference_store.py · preference_jobs.py"]
  end

  subgraph EXT["外部服务"]
    LLM["底层模型 DeepSeek<br/>（Anthropic 兼容接口）"]
    Video["视频生成<br/>MiniMax 海螺 · 方舟 Seedance"]
    TTS["配音<br/>火山 TTS"]
  end

  Data[("data/<br/>文件存储（JSON / JSONL / 媒体）")]

  FE -- "REST + SSE（Bearer token）" --> API
  API --> Public
  API --> Pipe & AsstG & Render & Safety
  Pipe --> Mem
  Pipe --> Pref
  Render --> Pref
  API --> Pref
  Pref -- 偏好整理（单线程池） --> LLM
  Pipe -- 转换 / 章后整理 --> LLM
  AsstG -- 对话 / 工具调用 --> LLM
  Safety -- 分类（非流式 15s） --> LLM
  Render -- 提交 / 轮询 / 下载 --> Video
  Render -- 合成配音 --> TTS
  API & Pipe & Render & Safety --> Data
```

## 2. 后端模块

| 模块 | 职责 | 关键文件 |
|---|---|---|
| server | 接口、鉴权（自签 token）、小说与章节存储、用量与价目、审计、错误参考编号、普通用户出口、消息登记（i18n 代码） | `app.py` `auth.py` `novels.py` `usage.py` `pricing.py` `audit.py` `error_refs.py` `public.py` `messages.py` `admin.py` |
| pipeline | 小说 → 分镜 IR：切分、生成、校验、修补、终检；长期记忆注入与章后整理 | `graph.py` `convert.py` `prompt.py` `validate.py` `verification.py` `repair.py` `novel_memory.py` `chat.py` |
| preference | 偏好记忆：用户层与作品层各一段「转换用文字」，作品层另有一句视频画面短句；从改分镜、采用版本、出片取舍等线索整理，用户确认后生效。`pipeline/preference.py` 纯逻辑（清洗、提示词、整理），`server/preference_store.py` 落盘，`server/preference_jobs.py` 计数与整理任务（专用单线程池，不占转换线程池） | `pipeline/preference.py` `server/preference_store.py` `server/preference_jobs.py` |
| assistant | 助手对话：查询、发起操作（确认卡）、改分镜 / 资产 / 剧情、撤销 | `graph.py` `tools.py` `actions.py` `edits.py` `events.py` |
| render | 出片会话（每段多次尝试、指纹判过期）、提交线程、请求组装、档位、合成配音与混音、FCPXML 导出 | `session.py` `runner.py` `compose.py` `free.py` `tiers.py` `mix.py` `voice.py` `export_fcpxml.py` |
| render/providers | 厂商适配，注册表按名取用；测试用 fake | `minimax.py` `seedance.py` `tts_volc.py` `fake.py` |
| safety | 内容限制：结论缓存（带策略版本）、拦截记录、章节级放行、词表（只作线索）、分类器、判定入口（同步 / 异步票据） | `gate.py` `store.py` `classifier.py` `blocklist.py` |
| adapters / tools | 生产包导出、IR 校验与合并的命令行工具 | `adapters/seedance.py` `tools/lint_storyboard.py` |

## 3. 章节转换（异步任务）

```mermaid
flowchart TB
  A["POST /novels/{nid}/chapters/{cid}/versions<br/>（接口与助手共用 _start_version）"] --> Q["_executor 线程池排队"]
  Q --> S1["内容检查<br/>原文 + 注入文本（资产卡、限制、梗概、标题、参数、两层偏好的转换用文字）"]
  S1 -- 拦截 / 不可用 --> F["版本 failed<br/>safety.blocked + 参考编号"]
  S1 -- 通过 --> M["取长期记忆<br/>NovelContext"]
  M --> G

  subgraph G["pipeline/graph.py（LangGraph）"]
    direction LR
    gen["generate<br/>按批调 LLM"] --> chk["check<br/>结构 · 跨引用 · 覆盖率"]
    chk -- 不合格 --> plan["plan_repair"] --> ra["repair_agent"] <--> tl["tools<br/>JSON Patch"]
    chk -- 合格 --> fin["finalize<br/>合并 · 终检"]
    ra --> chk
  end

  G --> V["版本写入 novels/…/versions"]
  V --> AD["采用版本 → 章后整理<br/>（生命周期提议 + 摘要）→ 长期记忆"]
```

## 4. 出片与合成

```mermaid
flowchart TB
  U["出片 / 自由节点生成 / 取消"] --> MG["Runner.migrate<br/>生命周期锁内：排队或取消 + 作废检查票据"]
  MG --> SJ[("render/{vid}/session.json")]

  subgraph RT["runner 线程（每 tick）"]
    direction TB
    L["lookup：只查缓存（毫秒级）"]
    L -- 无结论 --> AQ["异步分类池（2 线程）<br/>词表命中也在此交模型裁决<br/>本轮跳过，显示「内容检查中」"]
    L -- 拦截 --> SF["submit_failed（不付费）"]
    L -- 通过 --> BS["begin_submit<br/>核对检查过的 hash"]
    BS --> RB["_render_request → compose.request_for / request_for_free<br/>（档位、参考图、尾帧接力）"]
    RB --> PF["追加作品层视频画面短句<br/>（偏好开着且非空；不进指纹与检查 hash）"]
    PF --> PS["provider.submit"] --> PL["轮询 → 下载 → 选定尝试"]
  end

  SJ --> RT
  PS --> VID["视频服务"]

  C["POST …/compose"] --> CW["_compose_worker 线程"]
  CW --> CS["改过的版本：台词 + 旁白内容检查"]
  CS --> TTSN["配音（火山 TTS）"] --> MX["mix：混音 · BGM · 字幕"] --> OUT["final/ 成片 · mix_report · FCPXML"]
```

## 5. 内容限制判定顺序

```mermaid
flowchart LR
  T["待检文本"] --> N["规范化 + sha256"]
  N --> C{"结论缓存<br/>verdicts.json"}
  C -- 放行 / 通过 --> P["放行"]
  C -- 拦截 --> B["拦截（同一编号，hits+1）"]
  C -- 无 --> CR{"章节级放行？<br/>（该章原文未改且词表无命中）"}
  CR -- 是 --> P
  CR -- 否 --> W["词表扫描：命中只是线索"]
  W --> K["模型分类（词表命中时带线索，由模型裁决）"]
  K -- 通过 --> P
  K -- 拦截 --> B
  K -- 模型拒答 --> R["拦截 unspecified<br/>只记录、不进缓存、不可放行"]
  K -- 超时 / 报错 / 拒答 --> FB{"词表命中？"}
  FB -- 是 --> BF["按词表兜底拦截<br/>兜底结论不缓存"]
  FB -- 否 --> X["不可用：不放行"]
  B --> AD["后台「内容拦截」页<br/>管理员放行 → 写入永久通过；转换阶段放行同时记章节级放行<br/>撤回放行 → 删通过结论并撤销章节级放行"]
```

- `lookup` 只查缓存（含临时结论），不扫词表、不调模型；无结论的交 `classify_async`，出片线程下一轮再问。
- 词表命中不直接拦截，作为线索随文本交给模型裁决；只有模型超时、报错或拒答时才按词表兜底拦截，兜底结论不进缓存。
- 缓存键含策略版本（`POLICY_VERSION=2`）与词表文件 hash，任一变化旧结论失效重判。
- 视频画面短句在偏好保存时检查，出片提交时不再检查；两层偏好的转换用文字在转换前随注入文本检查。

## 6. 数据存储（`backend/data/`，均为文件）

```text
data/
├── users.json                 账号表
├── secret.key                 token 签名密钥
├── usage.jsonl                用量明细（模型调用用量，purpose：convert / digest / assistant / safety / preference）
├── pricing.json               价目表
├── admin_audit.jsonl          管理员审计
├── error_refs.jsonl           意外错误的参考编号与原文（保留最近若干条）
├── safety/                    verdicts.json（结论缓存） · blocks.json（拦截记录 + 已删范围 + 章节级放行）
└── users/<uid>/
    ├── preference.json        用户层偏好
    ├── runs/                  旧版单次转换记录（首次访问时迁入新结构，旧文件保留）
    └── novels/<nid>/
        ├── novel.json         小说元数据 + 长期记忆（资产卡、生命周期、梗概、限制）
        ├── assistant.sqlite   助手对话存档
        ├── preference/        state.json（作品层偏好） · signals.jsonl（整理线索）
        ├── （风格参考图）
        └── chapters/<cid>/
            ├── chapter.json · versions/       章节原文与各版本分镜 IR
            ├── keyframes/                     用户上传的关键帧
            └── render/<vid>/                  session.json · 各段视频 · 配音 · final/
```

## 7. 横切约定

- **普通用户出口**：所有面向普通用户的响应经 `server/public.py`，厂商名与模型名不出现；管理员通过 `/admin/service` 单独取。守卫：`tests/server/test_vendor_guard.py`、前端 `vendor-words.test.ts` 与 `vendor-bundle.check.mjs`。
- **消息与 i18n**：后端只返回消息代码 + 参数，`messages.py` 登记，前端 `i18n/zh.ts`、`en.ts` 翻译。
- **错误**：用户可预期的错误带代码；意外错误记 `error_refs`，用户只看到参考编号，管理员在错误页查原文。
- **线程**：`_executor`（转换、章后整理）、runner 线程（出片）、合成线程、safety 分类池（2 线程）、偏好整理池（单线程）；转换与合成为分钟级后台任务，前端轮询 `/jobs`，助手走 SSE。
- **测试隔离**：`tests/_noenv.py` 禁读 `.env`、清空厂商密钥、关闭内容检查（`STORYBOARD_SAFETY=0`）。

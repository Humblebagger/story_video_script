# 小说 → AI 视频分镜脚本（忠实转换模式）

把一段/一章小说转换为 AI 视频制作可直接消费的结构化分镜文本。核心理念：**剧情属于小说，呈现属于系统**——每个镜头可溯源到原文句子，系统补的画面全部显式标记。

## 流水线

仓库分两个项目，各自独立开发与部署：

```
backend/    Python 转换流水线 + HTTP 服务（产出分镜 IR）
frontend/   React + TS 界面（提交转换任务 + 审阅分镜 IR）
```

```
小说原文
  │  backend/pipeline/                （一键编排：自动分批 → 调 LLM → 校验重试 → 合并终检）
  │    └─ prompts/novel_to_storyboard.md   （LLM 转换 prompt，忠实模式规则）
  ▼
分镜 JSON（backend/schema/storyboard.schema.json 定义的中间表示）
  │  backend/tools/lint_storyboard.py （结构 + 跨引用 + 覆盖率校验）
  ▼
  ├─ frontend/                        （审阅：分镜 / 资产卡 / 原文溯源 / 原始 JSON）
  ▼
下游消费（任意：AI 生视频 / 剪辑器 / 人工制作，不在项目范围内）
  │  backend/adapters/seedance.py     （参考实现：→ Seedance 2.0 生产包）
  ▼
素材出图清单 + 时间轴提示词(分clip) + 尾帧接力 + TTS旁白稿
```

## 快速开始

### 方式一：一键流水线（内置 LLM 调用，推荐）

需要 Python 3.12。配好密钥即可独立部署：文本进，通过三层校验的分镜 JSON 出。

```bash
cd backend
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env        # 填入 ANTHROPIC_API_KEY

# CLI：自动分批 → LLM 转换 → 校验失败回喂重试 → 合并 → 整章终检
.venv/bin/python -m pipeline convert novel.txt -o storyboard.json --title 药 --chapter 第一章

# 对已落盘的产物重新独立验证：结构 + 冻结证据 + 覆盖率重算 + 契约漂移核对
# （提示词或 schema 改版后，回头编辑/渲染旧产物就是在混用两套契约——这条命令能看出来）
.venv/bin/python -m pipeline verify storyboard.json --source novel.txt

# 或部署为 HTTP 服务（转换为分钟级任务，异步取结果）
.venv/bin/uvicorn server.app:app --host 0.0.0.0 --port 8000
H='Authorization: Bearer <token>'                             # POST /auth/login 取得
curl -X POST localhost:8000/novels -H "$H" -H 'Content-Type: application/json' \
     -d '{"title": "药"}'                                     # → 小说（总会话，长期记忆）
curl -X POST localhost:8000/novels/<nid>/chapters -H "$H" -H 'Content-Type: application/json' \
     -d '{"title": "第一章", "text": "……本章原文……"}'        # → 章节（二级会话）
curl -X POST localhost:8000/novels/<nid>/chapters/<cid>/versions -H "$H" \
     -H 'Content-Type: application/json' -d '{}'              # → {"job_id": "..."}，即版本 id
curl -H "$H" localhost:8000/jobs/<job_id>                    # → status / result / log

# 或 Docker 部署
docker build -t storyboard backend/
docker run -e ANTHROPIC_API_KEY=sk-ant-xxx -p 8000:8000 storyboard
```

离线回归（不调 LLM、不调视频厂商，用《药》归档回放）：`for t in tests/pipeline/test_*.py tests/server/test_*.py tests/render/test_*.py; do .venv/bin/python $t || break; done`（各自应打印 `ALL PASS`）

**管理后台**：先指定管理员 `cd backend && .venv/bin/python -m server.admin promote <用户名>`，
该用户登录后右上角出现「管理」：概览、用户（停用/启用、月上限、重置密码、设为或取消管理员）、
用量（按用户/天/模型汇总，每千字成本，导出 CSV，价格表）、任务（运行中与近 7 天失败）、审计。
用量记在 `data/usage.jsonl`（转换与章后整理结束时落账，删版本不影响），金额按 `data/pricing.json`
（美元，后台可改）现算。已有版本的历史用量补导一次：`.venv/bin/python -m server.admin backfill-usage`。月上限是软限制：只在提交时检查，并发提交可能都通过，未定价的模型按 $0 计；`backfill-usage` 部署时跑一次即可，之后重跑也安全，重跑会补上尚未登录的用户的旧版运行记录。
管理员看不到小说原文与分镜内容。

**出片（视频生成，后端）**：两家厂商并存，在出片设置里切换。`backend/.env` 写密钥：
- `MINIMAX_API_KEY=…`（MiniMax 海螺 H3，**缺省厂商**）；可选 `STORYBOARD_MINIMAX_BASE_URL`（缺省 `https://api.minimax.cn`，为国际站预留）、`STORYBOARD_MINIMAX_PRICE_SCALE`（按账单校准单价的系数）、`STORYBOARD_MINIMAX_NATIVE_AUDIO=1`（真跑确认成片带原声后再开，开前只给「全部配音」「静音」）。费率为 2026-11 刊例价（H3 768P 0.50、2K 0.80 元/秒；Highspeed、Lite 更便宜；每段前 5 张参考图免费，超出每张 0.20 元，Lite 0.13 元），未经账单核对。MiniMax 不返回尾帧，下载后用 ffmpeg 截取供下一段接力；参考图超出尺寸或比例限制时用 ffmpeg 补边缩放后再发。
- `ARK_API_KEY=…`（火山方舟 Seedance）。没配 MiniMax 而配了方舟时，新建的出片会话缺省用 Seedance，出片设置里会提示。想固定用某一家，写 `STORYBOARD_VIDEO_PROVIDER=minimax` 或 `seedance`（优先于上面的缺省规则；测试里用 `fake`）。首次真实出片后用 `cd backend && .venv/bin/python -m render.smoke [--provider minimax|seedance]`（花钱，上限 5 元，缺省厂商同新建会话）的用量、成片宽高与是否带音轨与账单核对。
MiniMax 手动冒烟清单：
1. `.env` 写 `MINIMAX_API_KEY`，跑 `cd backend && .venv/bin/python -m render.smoke --provider minimax`（Lite 480P 约 ¥0.64），确认提交、查询、下载、可播放。
2. 看输出是否带音轨；带则再用 H3 768P 出一段有台词的，台词与口型都对再加 `STORYBOARD_MINIMAX_NATIVE_AUDIO=1`。
3. 看实际宽高，480P、768P 各出一次（2K 选做），与设计文档 §5.1 短边表核对。
4. 带 2 个以上角色参考图的一段，看「参考图N」是否对上人物。
5. 连出同一集两段，看第二段是否接上第一段尾帧。
6. 与开放平台账单核对：一段实扣是否等于「秒数 × 单价 + 超出图片费」，失败任务是否扣费。
7. 用 3:1 的宽场景图做参考，确认补边后被接受、成片无灰边。
8. 故意用错误密钥提交一次，记下错误体结构，核对设计文档 §8.1。
9. 切到 minimax 而没配密钥时，界面应提示缺密钥且原设置不变。
画布上的出片界面、配音与合成另见后续计划。

**出片（画布）**：在时间轴画布里出片，只对存进后端的版本出现。侧栏「出片」页签先「建立出片会话（不花钱）」，之后画布上多一条「成片」泳道（每段一条横条：虚线未出片、闪动生成中、填色已完成、红框失败、黄框过期），点横条看段详情。
总览主按钮先「先试这一段」，出过后变「出剩余 N 段（约 ¥x）」；批量和单段超过确认线（默认 20 元）先弹确认框，列各段金额、执行后累计与上限、费率依据。有未保存的改动或分镜没过验证门时出片按钮禁用。
段详情里可看提示词、参考图、首帧来源、每次尝试（播放、★ 采用）、重做、原声静音；结果不明的段标「请到控制台核对」，批量跳过。工具条「播关键帧 / 播成片」切换预览窗。音色分配与合成整章在配音合成（A3）里做。

**配音与合成（后端）**：合成要 ffmpeg（macOS `brew install ffmpeg`，Ubuntu / Debian `apt install ffmpeg`；部署到服务器时装在跑后端的那台机器上）。配音走豆包语音合成 2.0：`backend/.env` 写 `VOLC_TTS_API_KEY=…`（新版控制台；旧版控制台写 `VOLC_TTS_APP_ID` 与 `VOLC_TTS_ACCESS_KEY`），`STORYBOARD_TTS_PROVIDER` 选厂商（缺省 `volc`，`fake` 为不联网的假配音）。
各说话人的音色存在出片会话里（`…/render/voices`），没选的按分镜提示的性别默认；`…/render/compose` 先预览配音字数与费用（3 元/万字符，配音费计入同一上限），确认金额后后台合成，每集出 `final/E0x.mp4`、`final/E0x.srt` 与 `final/mix_report.json`。
声画对齐：念不完先提速到 1.15 倍，再不够就定格延长；配音与已规整的段都缓存，重跑不重做。每集可上传一段 BGM（`…/render/bgm/E01`），有人声时自动压低。真实配音先用 `.venv/bin/python -m render.smoke_tts`（约 0.01 元）核对账单。画布「出片」页签最下面是「配音与合成」：选各说话人的音色、每集上传 BGM（旁边列出分镜的选曲参考）、草稿合成开关，「合成整章」按钮写配音金额（大于 0 先确认），合成完在这里播放、下载每集的 mp4 与字幕，看合成报告（提速、定格、补位）。

### 方式二：配套前端界面

```bash
cd frontend && npm install && npm run dev    # http://localhost:5173，/api 代理到 8000
```

左侧书架按「小说 → 章节」组织：建小说（可导入整本自动拆章）→ 打开一章 → 转换，日志实时回显；
每次转换是本章的一个版本，采用版写进小说的长期记忆（资产库、编号接续、人物生命周期、主线剧情、创作限制），
下一章转换时自动带上。转换完成后按「分镜 / 资产卡 / 原文溯源 / 渲染 / JSON」页签审阅。**原文溯源**页逐句标出被哪些镜头引用、是否念作旁白，未覆盖句标红——
IR 声称「每句可溯源」，这一页就是当场查证它。顶栏「打开本地 JSON」可离线审阅归档产物，不花 API 费用。
细节见 `frontend/README.md`。

**部署前端（静态托管）**：前端用普通路径路由（如 `/novels/<id>/chapters/<id>/review/canvas`）。静态托管必须配置「找不到的路径一律返回 `index.html`」，否则直接打开深链接或在深链接上刷新会 404。常见写法：
- Nginx：`try_files $uri /index.html;`
- Netlify：`_redirects` 写 `/* /index.html 200`
- Vercel、Cloudflare Pages：用各自的 rewrite 或 SPA 模式

`vite.config.ts` 的 `base` 保持默认 `/`。`npm run dev` 与 `vite preview` 已自带这个回退。

### 方式三：手动流程（自备 LLM 会话）

```bash
cd backend
# 1. 转换：把 prompts/novel_to_storyboard.md 的系统提示词 + 填好变量的用户模板发给 LLM，
#    得到 storyboard.json（示例见 examples/）

# 2. 校验
pip install jsonschema
python3 tools/lint_storyboard.py examples/example_storyboard_suspense.json

# 3. 生成 Seedance 生产包
python3 adapters/seedance.py examples/example_storyboard_suspense.json --out out/
```

## 目录

| 路径 | 内容 |
|---|---|
| `backend/pipeline/` | 一键流水线（分批/LLM 调用（LangChain + LangGraph）/校验重试/合并编排 + 质量层），CLI 入口 `python3 -m pipeline` |
| `backend/pipeline/chat.py` | LangChain 模型工厂、重试与用量回调 |
| `backend/pipeline/graph.py` | LangGraph 单批状态图：生成→校验→修复循环 |
| `backend/pipeline/tools.py` | 修复阶段的原生工具：查询 + 受限 JSON Patch |
| `backend/server/app.py` | HTTP 服务（FastAPI，异步任务模型），配合 `backend/Dockerfile` 独立部署 |
| `backend/schema/storyboard.schema.json` | NovelStoryboard v0.5 分镜 JSON Schema（严格模式：拒绝未知字段；v0.4 产物仍合法） |
| `backend/docs/schema-design.md` | schema 设计决策说明 |
| `backend/prompts/novel_to_storyboard.md` | 小说→分镜 转换 prompt（系统提示词+用户模板） |
| `backend/tools/lint_storyboard.py` | 校验器（schema 校验 + 跨引用 + 忠实性检查） |
| `backend/tools/check_fidelity.py` | 原文保真度检查（unit 拼接与原文逐字比对） |
| `backend/tools/merge_storyboard.py` | 分批转换结果合并器（资产按 ID 合并 + 一致性检查 + coverage 重算） |
| `backend/adapters/seedance.py` | Seedance 2.0 适配器（镜头自动打包 ≤15s clip） |
| `backend/examples/` | 武侠、悬疑两个完整示例及其适配器输出（`out/`） |
| `backend/tests/genre_stability/` | 多题材稳定性测试的输入与输出（言情/玄幻/古典） |
| `backend/tests/long_chapter/` | 长章节分批转换 + 资产库续传测试（81 句 / 2 批 / 4 集） |
| `backend/tests/real_text_yao/` | 真实公版文本端到端测试：鲁迅《药》全文（132 句 / 2 批 / 4 集） |
| `backend/tests/pipeline/` | 流水线离线回归测试（mock LLM 回放《药》归档，不产生 API 费用） |
| `backend/docs/genre-stability-report.md` | 稳定性测试报告与规则修订记录 |
| `frontend/src/types.ts` | 分镜 IR 的 TS 镜像（对齐 schema），前端所有渲染的类型地基 |
| `frontend/src/resolve.ts` | 溯源索引：资产 ID→名称、原文句→引用它的镜头、覆盖率/旁白占比统计 |
| `frontend/src/components/` | 转换表单 / 任务面板 / 分镜·资产·溯源·JSON 四页签视图 |

## 三个核心设计

1. **溯源锚点**：原文切成带 ID 的句子，每个镜头声明 `source.unit_refs`，覆盖率机器可查
2. **推导标记**：`derivation: explicit / inferred / transition`，系统补的画面必须写推导依据
3. **资产引用制**：外貌只存在于 C/S/P 资产卡，镜头层只写引用，从根上防角色漂移

## Roadmap

- [x] 多题材 prompt 稳定性测试（言情/玄幻/古典白话 3/3 通过，报告见 `docs/genre-stability-report.md`）
- [x] 长章节（>60 句）分批转换 + 资产库续传测试（81 句 2 批全链路通过，含 `tools/merge_storyboard.py`）
- [x] schema v0.2：收紧 `additionalProperties`（严格模式，未知字段即校验失败）；群像卡 outfit 默认值矛盾已理顺（变更记录见 `docs/schema-design.md`）
- [x] 规则 5 衣物指称专项测试（古装宫廷篇一次通过；核心裁决修入规则：原文动作句字面颜色词保留、构件名视同中性指称）
- [x] schema v0.3：episode 级 BGM 情绪标注（mood 主基调 + 情绪曲线分段 + 配器提示，段可挂 unit_refs 溯源；《玉佩》4 集验证通过）
- [x] 真实公版文本端到端测试（鲁迅《药》全文 4584 字 2 批全链路通过；暴露 25 处真实文本特有情形，16 处修入 prompt、4 处结构性缺口记入 v0.4 方向，详见报告）
- [x] schema v0.4：道具状态机（props.states + prop_refs[].state）、生物资产类别（assets.creatures，A 卡）、镜头内旁白/台词顺序（narration.order）；mood 词表评估后维持不变。《药》归档改造为实战验证件，负例测试 4/4 拦截（变更记录见 `docs/schema-design.md`）
- [x] 一键流水线与独立部署：`pipeline/`（自动分批 → 内置 LLM 调用 → 校验失败回喂重试 → 合并终检）+ CLI + HTTP 服务 + Docker；离线回归用《药》归档回放，结果与人肉实测逐字一致
- [x] 弱模型质量层：meta 确定性覆写（参数即标准答案）、selective 旁白密度质量门（占比超阈值回喂可拍句清单）、可选 LLM 评审阶段（评分卡+issues 回喂，`STORYBOARD_REVIEW=1` 开启）。实测 DeepSeek 旁白占比 100% → 三轮收敛到 27%（人工基准 18%–36%），保留句恰为心理+点题句
- [x] 失败分档处理：硬校验（schema/lint/保真）失败即产物合同破坏，重试耗尽直接报错（工作目录保留已通过批次与失败报告）；软质量门（旁白密度/评审分）失败产物仍合法可用，重试耗尽默认**择优降级交付**历次尝试中最接近达标的一版并附质量报告（CLI 落 `*.quality-report.txt`，HTTP 返回 `completed_with_warnings` + `quality_report`），`--strict`/`STORYBOARD_STRICT=1` 改为直接失败
- [x] schema v0.5：镜头内阶段 `shot.beats[]`（一镜到底里情绪/灯光逐级推进，各拍时长之和须等于镜头时长）+ 镜头级负面约束 `shot.constraints[]`。两字段皆可选，v0.4 产物原样合法；生成器暂不产出，定位为人工在编辑器里给高潮戏加拍子（变更记录见 `docs/schema-design.md`）
- [x] 时长自洽与预算控制：新增语音时长质量门（镜头时长必须够念完自己的旁白+台词，`STORYBOARD_SPEECH_OVERFLOW_MAX` 默认 0.25、`STORYBOARD_SPEECH_CPS` 默认 4.5 字/秒）。归档实测暴露系统性问题：selective 模式 13%–26% 的镜头念不完、original_text 高达 55%–64%，《药》标称 678s 实为 762s（差 12%）。渲染估算据此改为**按可播时长计价**，并支持按 clip/按集勾选只渲染选中范围——预算失真靠可见性与选范围解决，不靠回喂重试硬顶
- [x] 渲染任务包（下游接入一期）：产物页新增「渲染」页签，把分镜切成视频模型可直接消费的 clip，附出图清单与费用估算（可切 Seedance 标准/mini 档，或用真实账单标定 `STORYBOARD_RENDER_CNY_PER_SECOND`）。机器可读清单与人读版 Markdown 生产包共用 `render/plan.py` 的提示词组装——两套分叉的话，人眼核对过的提示词就不是真正发出去的那句
- [x] 设定图归属变体：`reference_images[]` 标注 `outfit`/`state`（垫图必须垫对那套衣服，lint 交叉校验）、`view` 补 `close_up`、资产卡级负面约束 `constraints`。同时修正前端 TS 镜像与 schema 的三处字段错配（此前编辑服装描述会产出 schema 非法的产物）
- [x] 分镜编辑器「@ 挂卡」：画面描述里打 @ 或点＋挂卡即可给镜头挂上角色/生物/道具/场景引用，按 lint 规则自动补齐服装与形态（生物不带 outfit、无状态道具不填 state），并可维护垫图列表 `prompts.reference_assets`。形象锁定走结构化引用，正文只留自然语句
- [x] 入口归一化：剔除原文中的零宽空格/BOM/词连接符等排版噪声后再进流水线（实测弱模型无法在 JSON 输出里逐字复制不可见字符，反复保真失败），`STORYBOARD_NORMALIZE_INPUT=0` 关闭
- [x] LLM 传输层重试：断连/超时/5xx/限流指数退避重试（实测 DeepSeek 流式响应中途被服务端掐断），`max_tokens` 截断等确定性错误不重试直接抛（`STORYBOARD_TRANSPORT_RETRIES`，默认 3）
- [x] **弱模型全链路实跑验证**：DeepSeek 跑通《药》全文（4642 字，`STORYBOARD_BATCH_CHARS=1400` 切 4 批），4 批全部真正通过校验，整章 lint + 保真终检 PASS——136 句 / 4 集 / 98 镜，**旁白占比 16%**（人工基准 18%），inferred 4%（人工 6%）。旁白密度门在批 2/批 3 触发，回喂可拍句清单后模型均自行收敛：**弱模型不会主动做「能拍出来的不念」的取舍，但给它清单让它逐句重新裁决，它改得对**。代价是重试成本（4 批共 9 次生成，约 35 分钟），要更快更稳把 `STORYBOARD_MODEL` 换强档即可

- [x] 前后端分仓：`backend/`（Python 流水线 + 服务）与 `frontend/`（React + TS 界面）各自独立部署。前端定位是 IR 的**审阅器**而非剪辑器——分镜按集折叠并铺出 BGM 情绪曲线、资产卡集中展示外貌（镜头层只写引用）、原文溯源页逐句标注引用镜头与旁白归属且未覆盖句标红，把「每句可溯源」这个核心主张变成可当场查证的界面。服务端补 CORS（`STORYBOARD_CORS_ORIGINS` 收紧白名单）

- [x] 转换历史落盘与跨章资产复用：完成的转换落盘为各章的版本（`users/<uid>/novels/<nid>/chapters/<cid>/versions/`，进程重启不丢；早期的 `backend/runs/*.json` 与 `GET /history` 已由小说 / 章节 / 版本接口取代，`runs/` 只作首次访问时的一次性迁移来源），转换慢又花钱，产物不该只活在内存里；`convert_text(seed_assets=...)` 让**首批**即带【已有资产库】，续写同一部小说的下一章时沿用已有 C/S/P/A 卡的 ID 与描述——把资产引用制的防漂移能力从批间延伸到章间
- [x] 分镜与资产卡人工编辑：呈现层字段（分镜的景别/运镜/时长/画面描述/氛围/音效/转场/角色表演/台词情绪，资产卡的名称/别名/外貌/服装/状态/描述）可改；原文 units 文本、`source.unit_refs`、`derivation`、台词与旁白文本、以及被跨引用的各级 ID（资产 ID、`outfits[].id`、`states[].id`）锁死。边界即产品主张——编辑权只开在「呈现属于系统」那一侧。前端测试对《药》全文施加编辑后交由**真实的 lint + 保真校验器**复核，确保改完仍是合法可溯源的 IR

- [x] 失败可诊断：每次生成未通过时，把校验/质量门报告**逐行打进日志流**（超 60 行截断并给出完整报告落盘路径）。此前日志只说「未通过校验」，报告仅存在于用户看不到的工作目录里——等于没说
- [x] 任务可离开与桌面通知：`GET /jobs` 列出在跑任务，前端重开页面自动接上（转换本就在后台线程池里跑，关页面不中断），完成/失败弹桌面通知；侧栏常驻显示在跑任务与最新一行日志
- [x] 章节自动识别与分段选取：支持 `第N章/回/节/卷`、`Chapter N`、`1. 标题`、独占一行的汉字序号（《药》即此形态）四类标题模式，取命中数 ≥2 且优先级最高的一套——宁可识别不出（回退全文/自定义），也不把正文句子误判成标题。可按章节多选、切前/后半章（切点落在段落边界）、或按自然段自定义范围

- [x] **可验证的确定性审查链路**：把「范围」和「评分」这两件事从模型手里收回程序。切句与编号在调 LLM 之前由 `pipeline/source_units.py` 确定性完成，模型只能引用不能改写（改一个字就是 `SOURCE-FROZEN-002` critical）；校验结果从人读字符串升级为带 `rule_id / severity / object_path(JSON Pointer) / unit_refs / evidence_quote / expected / actual` 的结构化 Finding；校验失败后的重试改走**受限工具集**——四个只读工具（`source_read` / `asset_get` / `validation_list` / `coverage_query`）加一个 `json_patch`，补丁路径白名单锁死 `/meta`、`/coverage`、`/source/units/*/(id|text|para)`，模型改不动它自己的证据；`coverage` 与评审 `overall` 一律**服务端重算后覆写**，声明值与实算不符本身记一条 Finding。每次转换落一份清单（输入哈希、每批 offset+sha、提示词/schema/model/temperature 的契约哈希、逐次尝试的 mode/status/tools/usage、产物 `artifact_sha256`）
- [x] 验证结果贯通到界面与命令行：版本保存时整份复验，不合格标 `draft_invalid` 但**照样保存**（不丢用户的工作），前端当场摊开 Finding 并把 JSON Pointer 翻成集号镜号；`/render/plan` 验证不过直接 422，拦在付费渲染之前，拦截原因逐条可读（此前结构化 detail 会退化成 `[object Object]`）。`python3 -m pipeline verify` 对已落盘产物重新独立验证并核对契约漂移——清单此前只写不读，提示词改版后回头编辑旧产物是在静默混用两套契约
- [x] 讲述顺序与口径一致性：`ORDER-001` 拦镜头回跳（原有规则只看单镜头内部相不相邻，管不到镜头之间，第 3 镜引 u0050、第 4 镜引 u0010 以前完全合法）；覆盖率的三处实现（`verification.py` / `lint_storyboard.py` / `merge_storyboard.py`）由测试钉在一起——3 份归档 × 2 种旁白模式必须同结果，否则某天两个数对不上而没人知道该信谁
- [x] token 用量按尝试归账（`STORYBOARD_REPAIR_MODE=patch|rewrite` 可切回改造前的整份重写路径做 A/B）——「受限补丁比整份重写省」在此之前只是结构推断，没有实测支撑
- [x] **降成本**：程序能算对的呈现层字段不再交给模型返工——`music.curve` 写成序号的镜头引用在校验前换成镜头 ID，念不完旁白/台词的镜头时长由程序拉长（0.5s 取整、封顶 15s，`STORYBOARD_AUTO_FIT_DURATION=0` 关闭），封顶后仍念不完的才回喂要求拆镜；修复轮单次输出设独立上限（`STORYBOARD_REPAIR_MAX_TOKENS`，默认 8000），补丁撞上限不应用、打回要求拆小。《药》全文同参数实测：调用 13→8 次、输出 token 118.5k→63.8k、耗时 343s→225s，质量警告 1→0
- [x] **进度可见**：任务面板显示「批 2/3 · 第 2 次尝试（最多 3）· 受限修复」与进度条，已用时间 + 按已完成字数外推的剩余时间（第一批跑完前不猜），侧栏给单行摘要；`verify --source` 按 convert 入口的口径清洗零宽字符再比对，不再误报 `FID-SOURCE-001`
- [x] **旁白超阈值由程序裁剪**：实测给弱模型具体句数预算无效（首次生成仍 93%–98%，已撤回），改为程序把模型自标为动作/描写、且已有画面引用的句子移出旁白，先动作后描写、裁到刚好不超阈值，旁白文本随之重建（`STORYBOARD_AUTO_PRUNE_NARRATION=0` 关闭）；另修正反复出现的笔误：机位 `reverse`→`over_shoulder`、运镜 `whip_pan`→`pan`、`narration: null`、曲线镜号越界。《药》实测两次：3 批分别 3 次与 6 次调用，未缓存输入 17k/45k（最初 145k），无质量警告；终稿旁白 43%–48%，仍高于人工基准 18%–36%，是「裁到阈值即停」的上限
- [x] **分批先看**：长章节每跑完一批（末批除外），已完成批次先合并成部分产物，任务面板给出「先审阅已完成的 k 批」——只读预览，不能编辑、保存、渲染，又跑完一批自动刷新，整章跑完自动换成完整产物；转换失败时已通过的批次照样能看。部分产物走 `GET /jobs/{id}/partial` 单独取，轮询只带批数

### 弱模型实跑的三类故障与防线

真实长文四次实跑，每次失败换来一条防线，现无已知缺口：

| 死因 | 防线 |
|---|---|
| 输出膨胀撞 32k token 上限被截断 | 调小 `STORYBOARD_BATCH_CHARS`（弱模型话多，宁可多切几批） |
| 推理模型把输出预算全烧在 thinking 块上（一字正文不产出） | `STORYBOARD_THINKING=disabled`（默认）。实测 `deepseek-v4-flash` 在 1258 字的批上烧掉 64000 个输出 token 仍未开始写正文；此时报错若只说「撞 max_tokens」会把人引去调小批长——**没用，膨胀的是推理块不是产物**，故这条路径单独诊断并明确否掉那条建议。关掉推理后同一批 17766 输出 token 产出 50447 字符正文，出厂默认的 32000 绰绰有余 |
| 模型丢失原文中的 U+200B，保真反复失败 | 入口归一化（剔除零宽噪声后再进流水线） |
| 服务端流式响应中途断连，任务崩溃 | LLM 传输层指数退避重试 |

**产品边界**：IR（分镜 JSON）仍是核心交付物——信息完整（资产/镜头/台词/旁白/溯源）、结构合法、机器可校验。在此之上项目已往下游延伸：接入视频生成厂商出片（按段提交、轮询、选定尝试，支持自由节点），合成配音与 BGM 混音、字幕，并可导出 FCPXML 交给剪辑软件继续精修；另有内容检查、偏好记忆和助手面板。`backend/adapters/seedance.py` 仍是 IR 被下游直接消费的参考实现，不再扩展适配器矩阵。`frontend/` 是转换台、审阅器与出片画布，不做逐帧的剪辑工作，精修交给 FCPXML 导出后的剪辑软件。

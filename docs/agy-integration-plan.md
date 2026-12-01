# AGY 底座双兼容接入计划书

> 创建日期：2026-12-01  
> 开发分支：`feat/agy-backend`（基线提交 `05b1cc8`，已与 `main` 同步，含词库、读书记录与睡眠补记机制；本次升级完成前 `main` 保持不动）  
> 当前阶段：**阶段 3（`AGY-10`、`AGY-11` 与 `AGY-12` 文档/回归）已完成并停留在 `feat/agy-backend`，待生图配额恢复补测一次实机 `【画图】` 后合并回 `main`**  
> 一句话目标：在保留 Codex 完整兼容与全部本地记忆、四层人格、QQ/跑团/文件能力不动的前提下，新增官方 AGY harness（`agy acp` / headless）作为可切换订阅底座，支持配置级平滑切换与回退。

---

## 一、跨对话快速接续摘要

- **当前仓库状态**：
  - 当前所在分支：`feat/agy-backend`（`main` 仍停留在基线 `05b1cc8`）。
  - 阶段 1 交付已完成并验证：`SubscriptionBackend` 抽象、[agy_backend.py](file:///e:/04AI/Agent/src/companion/models/agy_backend.py)（`agy acp`）、工厂路由、TRPG 适配、控制台设置、防泄密黑名单及 `GroupAgent` 硬门禁已全部落地。
  - 阶段 2 交付已完成并验证：[agy_mcp.py](file:///e:/04AI/Agent/src/companion/models/agy_mcp.py) 本地受控 MCP 桥接、AGY 生图（`image` 档位）与自主活动（`life` 档位 + 无额度读数时按日限次触发）、后台任务 `compact_session()` 优雅降级、群聊渠道分流开关与 `GroupAgent` 运行时硬门禁已全部落地。
  - 阶段 3 交付已完成并验证：`AGY-10` Win11 26H2 `agy acp --sandbox` 实机探针已完成（因沙箱子进程命令报 `STATUS_DLL_INIT_FAILED(-1073741502)` 且无自定义 OS 级黑名单，电脑助手配置落地 `engine = "codex"` 并彻底解耦 AGY 冷却状态）；`AGY-11` 双订阅互备（`backup_provider = "none" | "codex" | "agy"`，`AGY ↔ Codex → DeepSeek` 自动接力、共享 `ChatSessions` 按 `policy` 隔离、画图/自主活动/跑团/控制台概览联动）已全部落地；`AGY-12` 已完成 `README.md`、`config.toml`、控制台说明更新、8 轮真实聊天重放与全量回归。
- **本机前置状态（2026-12-01 已核实）**：
  - `agy` 路径：`C:\Users\Lingji\AppData\Local\agy\bin\agy.exe`（原生 `.exe`，版本 `1.5.9`，不在 `PATH` 中，[agy_backend.py](file:///e:/04AI/Agent/src/companion/models/agy_backend.py) 已内置自动探测 `%LOCALAPPDATA%\agy\bin\agy.exe`）。
  - 登录与套餐：已完成个人账号登录（`Google AI Pro` / `g1-pro-tier`），主人已确认关闭 Interactions 账号级遥测开关。
  - 系统版本：Windows 11 26H2（Build `26300`），满足 ≥24H2 原生沙箱前提。
- **下一次新对话该做什么**：
  1. 待账户生图配额重置后（预计 2026-12-01 23:05 后），补充验证一次真实 AGY `【画图】`（含多参考图）实机调用。
  2. 确认无误后将 `feat/agy-backend` 合并回 `main`，并按需在控制台切换 `models.subscription.provider = "agy"`（及可选 `backup_provider = "codex"`）投入日常使用。

---

## 二、合规依据与红线边界（2026-12-01 实测记录）

已于 2026-12-01 核对官方实时条款页 `https://antigravity.google/terms`（响应头 `Last-Modified: Tue, 01 Dec 2026 02:52:21 GMT`，即北京时间 2026-12-01 10:52），条款已正式更新：

1. **明确允许的接入形态**
   - 允许不修改地通过官方受支持接口运行 AGY harness：包括用第三方 UI 包装（如 **ACP / Agent Client Protocol**）、从另一个 harness 作为工具或子代理调用、使用 **`agy` CLI 无头模式（headless mode）**，以及通过受支持扩展机制（custom agents、MCP servers、skills、rules、hooks、plugins、supported prompt extensions）配置。
2. **必须避开的三条红线**
   - **红线 (a)**：禁止将 Antigravity 提供的权益或凭据（如 OAuth token）直接在官方 Antigravity runtime 之外的第三方软件、工具或服务中使用。  
     → *本系统对策*：绝不抽取、解析或复用 OAuth token，只通过子进程拉起官方未修改的 `agy` 二进制。
   - **红线 (b)**：禁止修改或绕过 Antigravity runtime，或将 AGY harness 改造成裸模型代理（raw model proxy）供外部 agent loop 或推理后端调用。  
     → *本系统对策*：长期形态走 `agy acp` + 官方本地 **MCP Server** 暴露白璎技能，让代理与工具循环原生运行在 AGY harness 内部；不把 `agy` 封装成 `/chat/completions` 通用代理；仅在阶段 1 MVP 调试期临时使用文本标记链，阶段 2 即切回 MCP。
   - **红线 (c)**：禁止多用户共享、拼池或转售个人权益（sharing, pooling, or reselling individual entitlements across multiple users）。  
     → *本系统对策*：本系统仅限私人非商用、亲友小群极低频自用；**群聊沙箱助手（`GroupAgent`）保持关闭且代码层硬性禁用 AGY 订阅**；架构保留按渠道路由扩展位，随时可把群聊或群任务切走。
3. **违规后果上限**
   - 条款明确写明违规仅可能导致 Antigravity 访问权限被暂停，且提供申诉恢复路径，**不会影响更广泛的 Google 账号**（Gmail、Drive 等）。
4. **隐私与遥测**
   - 个人版默认可能将交互记录（Interactions）用于评估与改进模型，上线前须在 Antigravity 设置中关闭相关遥测/数据训练开关。

---

## 三、已确定的架构决策（AD-01 ～ AD-10）

| 编号 | 决策项 | 结论与依据 |
| :--- | :--- | :--- |
| **AD-01** | **双底座兼容，不长期分叉** | 在 `feat/agy-backend` 开发，完成后合回 `main`。抽象统一 `SubscriptionBackend` Protocol，新增独立的 `src/companion/models/agy_backend.py`，通过 `models.subscription.provider = "codex" \| "agy"` 切换，不往 [codex_app_server.py](file:///e:/04AI/Agent/src/companion/models/codex_app_server.py) 里堆条件分支。 |
| **AD-02** | **群聊与受控群任务现阶段继续走订阅** | 基于 `data/run/tasks.json` 真实历史任务对 `gemini-4-hydrogen` 按量 API 测算：极限 41 轮整本核心规则书约 \$1.42～\$1.82/次、重型 40 轮模组备团约 \$0.61～\$1.00/次、大型车卡/核卡约 \$0.24～\$0.52/次，\$5/月定额在重任务下偏紧。因此现阶段群聊与受控后台任务继续走订阅，同时在网关预留按渠道路由扩展位。 |
| **AD-03** | **群聊沙箱助手（`GroupAgent`）硬禁 AGY 订阅** | 保持默认关闭；即使后续主人主动开启 [group_agent.py](file:///e:/04AI/Agent/src/companion/skills/group_agent.py)，代码层面硬性禁止使用 AGY 订阅，只允许 Codex `mxc` 沙箱或独立按量通道，且必须通过等价于 [test_group_sandbox_real.py](file:///e:/04AI/Agent/tests/test_group_sandbox_real.py) 的全盘渗透自检。 |
| **AD-04** | **主人电脑助手（`CodexAgent`）独立引擎开关** | [agent.py](file:///e:/04AI/Agent/src/companion/skills/agent.py) 与主聊天底座解耦，配置单独保留 `engine = "codex" \| "agy"`（初期默认 `"codex"`），确保日常聊天切换 AGY 时主人电脑助手零退化；阶段 3 再视 Win11 24H2+ 沙箱实测决定是否补建 `AgyAgent`。 |
| **AD-05** | **原生技能两步走** | 阶段 1 先设 `native_tools_supported = False`，直接复用白璎现有的纯文本技能标记链，快速跑通主聊天/记忆/跑团 MVP；阶段 2 将 [native.py](file:///e:/04AI/Agent/src/companion/skills/native.py) 封装为受控本地 MCP Server 接入 `agy acp`，恢复结构化技能调用、图片回传与逐次权限校验，并彻底贴合条款 (b)。 |
| **AD-06** | **持久会话指纹隔离** | [sessions.py](file:///e:/04AI/Agent/src/companion/models/sessions.py) 中的 `policy` 哈希必须把 `provider`（`"codex"` / `"agy"`）与核心配置纳入计算。切换底座时自动触发 `policy-change` 退休旧线程，由近 24 小时事件安全重建新会话，严禁把 Codex 的 `thread_id` 拿去给 AGY `resume`。 |
| **AD-07** | **配额检测与自主活动双模式** | AGY 没有 Codex 的 `account/rateLimits/read` 5h/7d 百分比 JSON-RPC 时，网关支持“被动 429 / quota 错误冷却 + 自动切兜底”；[activities.py](file:///e:/04AI/Agent/src/companion/life/activities.py) 与 [life/core.py](file:///e:/04AI/Agent/src/companion/life/core.py) 在保留 Codex 5h 窗口收尾模式的同时，新增不依赖窗口百分比的“每日次数上限 + 最小间隔 + 主通道健康”触发模式。 |
| **AD-08** | **目录隔离与黑名单扩充** | 白璎的 AGY 子进程必须与主人日常开发用的 Antigravity/AGY 配置、MCP、插件、会话彻底隔离；同步更新 [agent.py](file:///e:/04AI/Agent/src/companion/skills/agent.py) 的 `default_deny()`，将 `~/.gemini`、`%APPDATA%\Antigravity`、`%LOCALAPPDATA%\Antigravity` 加入黑名单，防止助手读取主人登录态或历史工作记忆。 |
| **AD-09** | **默认模型、思考强度与人设验收标准** | AGY 底座默认使用 **Gemini 4 Hydrogen（`gemini-4-hydrogen`）**，默认思考强度为 **中等（`medium`）**，并在本机控制台「设置」中开放模型与思考强度档位可调。切换核心动因之一是改善近期 GPT 模型回复略显生硬的问题；重放验收标准以**自然贴合白璎四层人格、熟络度分寸与末尾动作标记正确性**为准，**不强行向 GPT 历史回复对齐**。 |
| **AD-10** | **联网检索与读网页策略** | **最终拍板：现阶段联网检索（`【搜索】`、`【打开】` 及后台 `lexicon_learn` 自动查梗）全部继续走 DeepSeek Search / Fetch API，不做改动。**<br>实测依据：DeepSeek 单次 \$0.00075、1～2s 返回结构化摘要且在云端抓网页，无本机 SSRF 风险并保留 [search.py](file:///e:/04AI/Agent/src/companion/skills/search.py) 的 `touched_local` 防外泄护栏；而 `agy` 无远端网页抓取工具（读 URL 会调本机 `run_command`），且单次搜索约 12.6s、占主订阅额度。后续若仅需把 `【搜索】` 迁至订阅，再按隔离临时会话方案增量评估。 |

---

## 四、除协议差异外必须额外注意的 7 个工程细节

1. **主人日常配置与桌面端侧边栏污染隔离**
   - 如果白璎子进程直接共用主人默认的 `~/.gemini/antigravity-cli/` 配置或工作区，不仅可能误加载主人自己装的编码 MCP/插件/Hooks/Skills（造成群聊提权风险），还会因为每天的记忆抽取、睡眠反思、看图、PDF OCR 产生大量临时会话，塞满 Antigravity 桌面端侧边栏甚至膨胀本地存储。
   - **要求**：阶段 0 实测 `agy` 的配置目录/会话目录隔离环境变量或参数（类似 Codex 的 `CODEX_HOME` + `lockdown_overrides`），同时确保能完整禁用 AGY 内置所有文件读写、命令执行、联网（纯聊天进程）、浏览器、个人 MCP、个人 Skills 与内置记忆。
2. **多子进程并发与认证/状态锁冲突**
   - 白璎运行时会同时拉起多个独立的底座进程：主聊天（[factory.py](file:///e:/04AI/Agent/src/companion/models/factory.py)）、后台任务（[task_worker.py](file:///e:/04AI/Agent/src/companion/skills/task_worker.py)）、PDF 逐页 OCR（[builtin.py](file:///e:/04AI/Agent/src/companion/skills/builtin.py) 中的 `_PdfVision`）、跑团公开/KP（[narrator.py](file:///e:/04AI/Agent/src/companion/trpg/narrator.py)）、生图、自主活动（[companion.py](file:///e:/04AI/Agent/src/companion/core/companion.py)），峰值可能同时存在 2～6 个子进程。
   - **要求**：阶段 0 必须实测多个 `agy` 进程并发调用时，Windows Credential Manager 的 OAuth 刷新、本地 SQLite/会话状态文件是否会发生文件锁死或相互覆盖，以及并发下的限流表现。
3. **Windows 后台静默生命周期与 OAuth 过期处理**
   - 白璎通过 [start.bat](file:///e:/04AI/Agent/start.bat) 在后台无窗长期运行，子进程必须使用 `CREATE_NO_WINDOW`，且需像 Codex `_native_codex` 一样避开 `.cmd` / `.ps1` 包装脚本的参数引号转义坑。
   - 必须保证父进程崩溃或关闭时不会留下孤儿 `agy` 子进程占用文件锁或内存。
   - 必须明确 **OAuth 登录态过期时的行为**：后台静默进程绝不能卡死在等待浏览器弹出授权上，应在超时或识别到未登录提示后立刻抛不可重试/可切换的 `ModelError`，及时切换兜底并通知主人重新登录。
4. **隐私与敏感数据边界**
   - 上线前确认在 Antigravity 设置中关闭模型训练/数据收集。
   - 跑团 KP 私有模组（[narrator.py](file:///e:/04AI/Agent/src/companion/trpg/narrator.py) `namespace == "kp"`）、主人屏幕截图与剪贴板（[desktop.py](file:///e:/04AI/Agent/src/companion/skills/desktop.py)）必须继续走 `session_key=None` 的隔离临时会话，绝不污染日内聊天主线程。
5. **默认模型、思考强度（Thinking Level）与控制台可调**
   - AGY 主底座默认使用 **`gemini-4-hydrogen` + 中等思考强度（`medium`）**，兼顾表达自然度、推理能力与响应速度。
   - **要求**：在配置层与本机控制台「设置」中同时开放模型与思考强度档位可调（如 `low` / `medium` / `high` / `xhigh`），并保留按场景调节的扩展空间（日常聊天、后台任务、跑团、反思）。
6. **人设口吻、末尾标记与 JSON Schema 验收标准（不强行对齐 GPT）**
   - 本次切换的核心原因之一正是近期 GPT 模型在日常对话中略显生硬，因此切换后**不以强行对齐 GPT 历史回复的措辞或节奏为目标**。
   - **要求**：主通道跑通后，用 [scripts/replay.py](file:///e:/04AI/Agent/scripts/replay.py) 抽取近几天真实私聊与群聊进行重放验收，重点检查：**是否自然贴合白璎四层人格与熟络度分寸、是否压住技术助手腔、末尾动作标记（`【表情：…】【回应：…】【心情：…】【戳一戳】【不回复】`）是否准确且不泄漏、以及结构化 JSON Schema 输出是否稳定**，必要时微调底座指令后再切换日常使用。
7. **生图参考图一致性与独立配额**
   - 白璎的自画像（[appearance.py](file:///e:/04AI/Agent/src/companion/life/appearance.py)）和【画：…｜参考：…】（[image.py](file:///e:/04AI/Agent/src/companion/skills/image.py)）强依赖多张参考图输入。
   - **要求**：阶段 0 实测 `agy` 内置生图工具（`generate_image`）是否支持传入多张本地参考图、输出图片文件的落盘路径提取方式，以及生图独立配额上限是否够用。

---

## 五、代码库影响面与迁移分层

| 分层 | 涉及模块与文件 | 变动说明 |
| :--- | :--- | :--- |
| **A. 零改动复用（约 80%）** | `src/companion/memory/*`（事件日志、SQLite 混合检索、Ollama 向量、四层人格、人物档案、黑话词典）<br>`src/companion/bodies/qq/*`（NapCat WebSocket、防抖、点名、表情包、语音、OCR）<br>`src/companion/core/context.py`、`extract.py`、`sleep.py`、`retrieval.py`、`actions.py`、`lexicon_learn.py`<br>纯 Python 技能（`access.py`、`files.py`、`reader.py`、`documents.py`、`history.py`、`pictures.py`、`reminder.py`、`dice.py`、`desktop.py`、`search.py`）<br>`src/companion/models/sessions.py`、`openai_compat.py`、`usage.py`<br>`src/companion/life/days.py`、`mood.py`、`owner.py`、`reading.py`、`appearance.py`<br>`src/companion/trpg/` 规则与存档 | 无需修改（`sessions.py` 仅靠调用方传入包含 `provider` 的 `policy` 哈希即可自动隔离）。 |
| **B. 轻度接口解耦** | [config.py](file:///e:/04AI/Agent/src/companion/config.py)（`SubscriptionConfig` 增 `provider` 及 AGY 默认模型/思考强度配置）<br>[factory.py](file:///e:/04AI/Agent/src/companion/models/factory.py)（按 `provider` 实例化后端）<br>[gateway.py](file:///e:/04AI/Agent/src/companion/models/gateway.py)（抽出 `SubscriptionBackend` Protocol，去掉 `isinstance(..., CodexAppServerBackend)` 硬编码，兼容无百分比额度的被动冷却）<br>[narrator.py](file:///e:/04AI/Agent/src/companion/trpg/narrator.py)（兼容非 Codex 的 token 用量读取与无百分比额度窗口）<br>[settings.py](file:///e:/04AI/Agent/src/companion/web/settings.py) & [server.py](file:///e:/04AI/Agent/src/companion/web/server.py)（控制台切换 `provider`、调节 AGY 模型与思考强度及状态文案）<br>[agent.py](file:///e:/04AI/Agent/src/companion/skills/agent.py)（`default_deny()` 增补 Antigravity 凭据目录，增独立引擎配置） | 接口整理与兼容适配，保持默认 `"codex"` 时行为 100% 不变。 |
| **C. 核心重写与实测** | 新增 `src/companion/models/agy_backend.py`（`agy acp` / headless 客户端、安全锁定、持久会话、看图、JSON Schema、冷却切换）<br>新增本地受控 MCP 技能桥（对接 [native.py](file:///e:/04AI/Agent/src/companion/skills/native.py)）<br>[builtin.py](file:///e:/04AI/Agent/src/companion/skills/builtin.py)（按 `provider` 装配 `AgyImagePainter`）<br>[companion.py](file:///e:/04AI/Agent/src/companion/core/companion.py) & [activities.py](file:///e:/04AI/Agent/src/companion/life/activities.py) & [life/core.py](file:///e:/04AI/Agent/src/companion/life/core.py)（装配 `AgyLifeBackend` 与非窗口触发模式）<br>[task_worker.py](file:///e:/04AI/Agent/src/companion/skills/task_worker.py)（控制回调与 `steer` / `compact` 降级适配）<br>阶段 3 可选：`AgyAgent` | 协议差异集中区域，需配套 mock 单测与隔离真机集成验证。 |

---

## 六、分阶段实施清单（`AGY-00` ～ `AGY-12`）

### 阶段 0：前置准备与协议探针（不改业务代码）

- [x] **AGY-00｜本机环境与合规设置准备**
  - [x] 安装 `agy` CLI 并完成个人账号登录；确认本机 Windows 版本（`C:\Users\Lingji\AppData\Local\agy\bin\agy.exe` v1.5.9，Win11 26H2 Build 26300）。
  - [x] 主人确认已关闭 Interactions 用于训练/改进的账号级遥测开关（2026-12-01 已确认关闭；另子进程启动时也会显式附加 `--disable-telemetry`）。
- [x] **AGY-01｜独立探针脚本实测关键能力边界**（详见第八节实测记录）
  - 已完成 ACP 握手与跨进程续聊、相对路径 `--app-data-dir` 隔离、官方 `permissions.deny` 全量封锁、`-p=<prompt>` 无头 `--json-schema`、多模态图片输入、内置联网搜索、本机命令抓网页风险、`image-generator` 异步子代理行为及并发调用实测。
  - 待阶段 2 顺带补测项：`429` 真实限流/未登录错误报文细节、`image-generator` 多回合/多参考图最终落盘提取方式。

### 阶段 1：双底座抽象与主通道 MVP

- [x] **AGY-02｜抽离 `SubscriptionBackend` 接口并加固黑名单**
  - 在 [gateway.py](file:///e:/04AI/Agent/src/companion/models/gateway.py) 定义 `SubscriptionBackend` Protocol（含 `supports_runtime_hooks` / `supports_rate_limits` 能力声明），消除 `CodexAppServerBackend` 硬编码假设，支持无主动额度查询时的被动限流冷却。
  - 更新 [config.py](file:///e:/04AI/Agent/src/companion/config.py)、[factory.py](file:///e:/04AI/Agent/src/companion/models/factory.py)、[group_agent.py](file:///e:/04AI/Agent/src/companion/skills/group_agent.py)（硬禁 AGY）与 [agent.py](file:///e:/04AI/Agent/src/companion/skills/agent.py) `default_deny()`。
- [x] **AGY-03｜实现 `src/companion/models/agy_backend.py`**
  - 实现 `AgyBackend`：支持 `agy acp` 持久会话（`policy` 含 `"agy"`、接入 `ChatSessions` 按槽位去重与安全重建）、`LOCKDOWN_SETTINGS` 安全锁定、底座指令隔离、多模态图片输入、结构化 JSON、默认 `gemini-4-hydrogen` + `medium` 思考强度配置、错误分类（`ModelError`）、Windows `CREATE_NO_WINDOW` 与父进程退出清理。
  - 阶段 1 暂设 `native_tools_supported = False`，先走文本技能标记链。
- [x] **AGY-04｜适配跑团主持与本机控制台**
  - 更新 [narrator.py](file:///e:/04AI/Agent/src/companion/trpg/narrator.py)，兼容无百分比额度窗口时的运行门禁与 `usage/updated` token 统计。
  - 更新 [web/settings.py](file:///e:/04AI/Agent/src/companion/web/settings.py)、[web/server.py](file:///e:/04AI/Agent/src/companion/web/server.py) 与 [scripts/replay.py](file:///e:/04AI/Agent/scripts/replay.py)，支持在控制台切换 `provider`、调节 AGY 模型与思考强度档位（`low` / `medium` / `high` / `xhigh`）。
- [x] **AGY-05｜阶段 1 单元测试与真人聊天重放验收**
  - 新增 [tests/fake_agy_acp.py](file:///e:/04AI/Agent/tests/fake_agy_acp.py) 与 [tests/test_agy_backend.py](file:///e:/04AI/Agent/tests/test_agy_backend.py)（13 项单测全部通过）。
  - 完成隔离真机端到端冒烟与 5 轮历史聊天重放验收（详见第九节）。

### 阶段 2：完全体能力补齐

- [x] **AGY-06｜受控本地 MCP Server 桥接 `NativeSkills`**
  - 将 [native.py](file:///e:/04AI/Agent/src/companion/skills/native.py) 封装为仅向当前受控 `agy acp` 会话暴露的轻量本地 MCP Server（[agy_mcp.py](file:///e:/04AI/Agent/src/companion/models/agy_mcp.py) `LocalMcpBridge`），保持频道级工具声明恒定、调用时逐次校验发言人权限/熟络度与停止状态、支持图片回传与 `call_id` 幂等，并允许受控 `mcp_baiying_*` 权限通过。
- [x] **AGY-07｜补齐画画（`ImageGen`）与自主活动（`ActivityRunner`）**
  - 在 [agy_backend.py](file:///e:/04AI/Agent/src/companion/models/agy_backend.py) 与 [builtin.py](file:///e:/04AI/Agent/src/companion/skills/builtin.py) 中实现 `image` 档位与 `AgyBackend.generate_image()`（调用 `image-generator` 并将 `brain/<session_id>/` 内产物安全复制到工作区；拒绝脑外路径，配额/失败转 `ModelError`）。
  - 在 [companion.py](file:///e:/04AI/Agent/src/companion/core/companion.py)、[activities.py](file:///e:/04AI/Agent/src/companion/life/activities.py) 与 [core.py](file:///e:/04AI/Agent/src/companion/life/core.py) 中接入 `life` 档位与无额度接口时的按日限次触发（`daily_activity_check()` + `daily_max_without_quota`）。
- [x] **AGY-08｜后台任务控制降级与长任务测试**
  - 适配 [task_worker.py](file:///e:/04AI/Agent/src/companion/skills/task_worker.py)：取消对接 `session/cancel`；`compact_session()` 返回 `False` 时输出清晰提示并保留原上下文继续执行，中立化超时/错误回退文案，配合轮次间追加输入与检查点恢复。
- [x] **AGY-09｜群聊沙箱硬门禁与渠道路由预留**
  - 在 [group_agent.py](file:///e:/04AI/Agent/src/companion/skills/group_agent.py) 中增加运行时硬门禁禁止非 Codex 订阅进入群沙箱；在 [config.py](file:///e:/04AI/Agent/src/companion/config.py)、[gateway.py](file:///e:/04AI/Agent/src/companion/models/gateway.py)、[companion.py](file:///e:/04AI/Agent/src/companion/core/companion.py) 与 [settings.py](file:///e:/04AI/Agent/src/companion/web/settings.py) 中落盘 `group_chat_backend` 分流开关。

### 阶段 3（可选）：高阶扩展与收尾合并

- [x] **AGY-10｜主人电脑助手 `AgyAgent` 评估与实现**
  - 已于 2026-12-01 在本机 Win11 26H2 实机探针验证 `agy acp --sandbox`：虽然 `session/request_permission` 可回传完整路径/diff 与 `allow_once` / `reject_once` 选项，但子进程下无论是否 `CREATE_NO_WINDOW`，沙箱内命令均稳定触发退出码 `-1073741502`（`0xC0000142 STATUS_DLL_INIT_FAILED`）无法执行基本工作区命令，且 AGY 不支持向 AppContainer 注入白璎自定义 OS 级目录黑名单。按 AD-04 结论不上线 `AgyAgent`，在 [config.py](file:///e:/04AI/Agent/src/companion/config.py) 显式落地 `AgentSkillConfig.engine = "codex"`，并在 [builtin.py](file:///e:/04AI/Agent/src/companion/skills/builtin.py) 将电脑助手 `quota_ok` 与 AGY 冷却状态解耦（有 Codex 备援时跟随 Codex 备援额度，否则保持独立可用）。
- [x] **AGY-11｜双订阅互备（AGY ↔ Codex 自动接力）**
  - 在 [config.py](file:///e:/04AI/Agent/src/companion/config.py) 新增 `models.subscription.backup_provider`（`"none" | "codex" | "agy"`）；在 [gateway.py](file:///e:/04AI/Agent/src/companion/models/gateway.py) 与 [factory.py](file:///e:/04AI/Agent/src/companion/models/factory.py) 实现主/备双订阅独立冷却与额度检查、共享 `ChatSessions` 按 `policy` 哈希安全退休与重建（`subscription` → `backup_subscription` → `fallback` → `local`）；并同步联动画图（[builtin.py](file:///e:/04AI/Agent/src/companion/skills/builtin.py)）、自主活动（[companion.py](file:///e:/04AI/Agent/src/companion/core/companion.py) & [life/core.py](file:///e:/04AI/Agent/src/companion/life/core.py)）、跑团主持（[narrator.py](file:///e:/04AI/Agent/src/companion/trpg/narrator.py) & [host.py](file:///e:/04AI/Agent/src/companion/trpg/host.py)）以及控制台设置与概览展示（[settings.py](file:///e:/04AI/Agent/src/companion/web/settings.py)、[server.py](file:///e:/04AI/Agent/src/companion/web/server.py)、[index.html](file:///e:/04AI/Agent/src/companion/web/static/index.html)）。
- [ ] **AGY-12｜全量回归、文档更新与合并回 `main`**
  - [x] 完成 `README.md`、`config.toml` 与控制台说明更新、8 轮真实聊天重放验收、`ruff check .` 与全量 `pytest` 回归（停留在 `feat/agy-backend`）。
  - [ ] 待账户生图配额恢复后补充实机 `【画图】` 验证，随后将 `feat/agy-backend` 合并回 `main`。

---

## 七、后续新开对话直接接续提示词模板

如果以后另开新对话继续推进，可直接复制下面这段话发给新对话：

> 请先阅读 `docs/agy-integration-plan.md`（阶段 0～3 代码、双订阅互备、文档与全量回归均已完成并停留在 `feat/agy-backend`），请先执行一次真实 AGY `【画图】`（含参考图）实机验收；确认通过后将 `feat/agy-backend` 合并回 `main`。

---

## 八、阶段 0 实测记录（2026-12-01）

测试环境：`C:\Users\Lingji\AppData\Local\agy\bin\agy.exe`（v1.5.9 原生 `.exe`），Windows 11 26H2（Build 26300），账号套餐 `Google AI Pro`（`g1-pro-tier`）。全部测试在隔离临时工作区完成，未改动白璎任何源码或生产记忆。

| 实测项 | 结果 | 实测结论与关键发现 |
| :--- | :---: | :--- |
| **1. `agy acp` 握手与跨进程续聊** | ✅ 通过 | `initialize` 0.17s 完成（`protocolVersion: 1`），返回 `loadSession: true`、`promptCapabilities.image: true`、`sessionCapabilities.resume/load/close/list` 及 `_meta.antigravity.systemPrompt.append: true`。关闭进程后另起新 `agy acp`，`session/resume` 成功恢复上下文并准确回忆 turn 1 暗号。 |
| **2. 模型与思考强度调节** | ✅ 通过 | ACP `session/new` 返回 `configOptions`（`model` 与 `thought_level`），可通过 `session/set_config_option` 将 `model` 设为 `gemini-4-hydrogen`、`thought_level` 设为 `medium`（默认会带 `gemini-4-neon` + `high`）。无头模式需传聚合模型 ID `gemini-4-hydrogen-medium`。 |
| **3. 会话与配置隔离（`--app-data-dir`）** | ✅ 通过（有坑点） | `--app-data-dir` **禁止传绝对路径**（会报 `must not be absolute`），必须传相对目录名（如 `baiying-agy`），实际落盘在 `%USERPROFILE%\.gemini\baiying-agy\`，内部完整隔离 `conversations/`、`brain/`、`mcp/`、`plugin_data/`、`settings.json` 等 14 项，同时无缝复用 Windows Credential Manager 登录态，不污染日常配置与侧边栏。 |
| **4. 安全锁定（禁止读文件与执行命令）** | ✅ 通过（须用官方规则） | **踩坑**：`--include-default-customizations=false` 与默认的 `default` 预设不会阻止读取工作区内文件，必须显式写入官方规则语法：<br>`"toolPermission": "strict"` + `"permissions": {"deny": ["command(*)", "read_file(*)", "write_file(*)", "read_url(*)", "execute_url(*)", "download_url(*)", "mcp(*)"]}`。<br>实测验证：在 ACP（经 `--app-data-dir` 下的 `settings.json`）与无头 `--settings` 下均实现 `leaked_secret: False`、`tools: []`，模型明确报告被权限规则禁止，无法读取金丝雀文件也无法执行 `echo`。 |
| **5. System Prompt 与基础开销** | ✅ 需注意 | ACP 仅支持 `systemPrompt.append`（而非 Codex `baseInstructions` 全量替换）；即使锁定工具并附加短提示词，每轮基础输入仍含 ~10.7K tokens（包含底座自带引导与命令声明，但实测支持隐式缓存 `cachedReadTokens`）。阶段 1 需通过强指令 + 重放测试确认日常聊天完全压住技术助手腔。 |
| **6. 无头模式与严格 JSON Schema** | ✅ 通过（有 CLI 语法坑） | **踩坑**：`agy -p` 必须写成 **`-p=<prompt>`**（等号绑定参数），写成 `-p "prompt"` 会把后续 flag（如 `--model`）当成 prompt 而报错退出码 2。<br>修正后 `-p=... --model gemini-4-hydrogen-medium --output-format json --json-schema ... --disable-slash-commands` 约 3.6～9.7s 返回合规 JSON、`structured_output` 与准确 `usage`（含 `thinking_tokens`、`cache_read_tokens`）。 |
| **7. 多模态图片输入** | ✅ 通过 | ACP `prompt` 支持 `{"type": "image", "data": "<base64>", "mimeType": "image/png"}`，`gemini-4-hydrogen-medium` 准确识别测试图中的“蓝色背景中间有一个红色圆形”。 |
| **8. 联网搜索 vs 网页抓取** | ⚠️ 拆分处理 | **搜索**：内置网页搜索（`kind: "search"`）可直接在 AGY 订阅内运行并返回准确结果与来源网址，耗时约 12.6s（13.2K 输入中约 8.6K 命中缓存）。<br>**读网页**：`agy` **没有远端网页抓取工具**，要求读 URL 时调用了本机 `run_command`（PowerShell `Invoke-WebRequest`）。因此 `【打开：网址】` **绝不能**交给 `agy` 执行，避免内网 SSRF 或经 [search.py](file:///e:/04AI/Agent/src/companion/skills/search.py) 的 `touched_local` 场景外泄。 |
| **9. 内置生图（`generate_image`）** | ⚠️ 待阶段 2 适配 | 主会话中 `agy` 没有直接同步工具 `generate_image`，而是通过 `invoke_subagent` 异步拉起 `image-generator` 子代理后**直接结束了当前 turn**（返回“正在调用生图子代理”），15s 内尚未返回文件路径。阶段 2 实现 `AgyImagePainter` 前需专门测试多轮等待/轮询机制、多参考图传递与生图独立配额上限。 |
| **10. 多进程并发** | ✅ 通过 | 2 路并发无头调用（`gemini-4-hydrogen-low`）均退出码 0 正常返回（耗时 8.9s / 9.4s），未出现凭据或本地会话库锁冲突。 |

---

## 九、阶段 1 实施与验收记录（2026-12-01）

- **核心交付**：
  - 抽象 `SubscriptionBackend` Protocol 并消除 `ModelGateway` 对 Codex 的硬编码耦合；保持 `provider = "codex"` 默认行为不变。
  - 实现 [agy_backend.py](file:///e:/04AI/Agent/src/companion/models/agy_backend.py)（`agy acp` 持久线程、槽位增量去重、跨底座 `policy` 退休、相对 `--app-data-dir` 隔离、`LOCKDOWN_SETTINGS` 全量工具封锁、看图、取消与错误分类），并接入 [factory.py](file:///e:/04AI/Agent/src/companion/models/factory.py)。
  - 补齐 `default_deny()` Antigravity 凭据目录、`GroupAgent` 硬门禁（禁止 AGY 订阅），以及 TRPG 主持、控制台设置/概览与 `scripts/replay.py --provider` 适配。
- **验证结果**：
  - `ruff check .`：全部通过（0 错误）。
  - `pytest tests/test_agy_backend.py -q`：**13 passed**。
  - 全量 `pytest -q`（沙箱外执行，因沙箱限制读取 `.config\gh`、`Program Files` 与本地 WebSocket 端口绑定）：**958 passed, 24 skipped**；首次运行中 `test_tasks.py::test_qq_task_status_is_direct_and_completion_targets_original_group` 因 15ms `asyncio.sleep` 定时器边界偶发抖动失败，单独重跑 `pytest tests/test_tasks.py -q` **12 passed**。
  - 真实隔离 `AgyBackend` 端到端冒烟：第 1 轮自然拒绝读取金丝雀文件（7.97s，`leaked=False`）、第 2 轮跨进程 `session/resume` 准确回忆红豆糕约定、`ModelGateway.chat_json()` 3.33s 返回严格 JSON、多模态看图 3.90s 准确识别颜色与形状（已清理临时目录 `~/.gemini/baiying-agy-smoke`）。
  - 真实历史聊天 5 轮重放（`scripts/replay.py --provider agy --backend subscription --limit 5`，输出至 `data/replay/20261201-185947.md`）：私聊语气温柔自然贴合白璎人设、不显生硬、群聊正确触发`（不回复）`且无任何动作标记泄漏或技术助手腔。

---

## 十、阶段 2 实施与验收记录（2026-12-01）

- **核心交付文件**：
  - [agy_mcp.py](file:///e:/04AI/Agent/src/companion/models/agy_mcp.py)：`LocalMcpBridge` 本地回环 HTTP MCP Server（随机 Bearer 鉴权、`tools/list`、`tools/call` 文本与图片多模态转换），在 `agy_backend.py` 中接入 `mcpServers`、工具表哈希入 `policy` 及仅放行当前 `mcp_baiying_*` 工具的权限过滤。
  - [agy_backend.py](file:///e:/04AI/Agent/src/companion/models/agy_backend.py) 与 [builtin.py](file:///e:/04AI/Agent/src/companion/skills/builtin.py)：`SETTINGS_PROFILES`（`talk` / `image` / `life`）与 `AgyBackend.generate_image()`（`image-generator` 产出限制仅允许从 `brain/<session_id>/` 复制到工作区）；`provider == "agy"` 时画师技能接入 `AGY` `image` 档位。
  - [companion.py](file:///e:/04AI/Agent/src/companion/core/companion.py)、[activities.py](file:///e:/04AI/Agent/src/companion/life/activities.py)、[core.py](file:///e:/04AI/Agent/src/companion/life/core.py)、[config.py](file:///e:/04AI/Agent/src/companion/config.py) 与 [settings.py](file:///e:/04AI/Agent/src/companion/web/settings.py)：自主活动接入 `life` 档位；无 `supports_rate_limits` 后端改用 `daily_activity_check()` + `daily_max_without_quota`（默认 3 次/日）；新增 `group_chat_backend`（`auto` / `subscription` / `fallback`）与 `ModelGateway.chat(..., prefer=...)` 分流。
  - [task_worker.py](file:///e:/04AI/Agent/src/companion/skills/task_worker.py) 与 [group_agent.py](file:///e:/04AI/Agent/src/companion/skills/group_agent.py)：后台任务 `compact_session()` 返回 `False` 时保留上下文继续并写入提示、报错回退文案去 Codex 化；`GroupAgent.run()` 新增运行时硬门禁拒绝非 Codex 订阅。
  - [fake_agy_acp.py](file:///e:/04AI/Agent/tests/fake_agy_acp.py) 与 [test_agy_phase2.py](file:///e:/04AI/Agent/tests/test_agy_phase2.py)：覆盖 MCP 鉴权/多模态回传、`generate_image` 安全复制与越界拦截、自主活动日限次、`task_worker` 检查点/压缩降级、群聊门禁与渠道分流单测。
- **验证结果**：
  - `ruff check .`：全部通过（0 错误）。
  - `pytest tests/test_agy_backend.py tests/test_agy_phase2.py -q`：**20 passed**（13.48s）。
  - 全量 `pytest -q`（沙箱外运行）：**964 passed, 24 skipped**；同批次高负载下 `test_agy_cancel_via_run_control` 与 `test_qq_task_status_is_direct_and_completion_targets_original_group` 两项时间边界用例偶发超时，随后独立复跑 `tests/test_agy_backend.py`（**13 passed**）与 `tests/test_tasks.py`（**12 passed**）均全部通过。
  - **真实 `agy.exe` 阶段 2 端到端检查**：
    - `AGY-06` 原生 MCP 技能（`Dice` `1d20`）：✅ **通过**。真实 `agy.exe` 经 `LocalMcpBridge` 实际调用了 `baiying_*` 真实骰子工具（`1d20 = 5`）并在回复中准确报出结果 `'掷好了，这次 1d20 的结果是 5。'`。
    - `AGY-07` 真实 `AgyBackend.generate_image()`：⚠️ **遇到上游配额限制（代码路径已验证）**。真实 `agy.exe` 按 `image` 档位成功拉起 `image-generator` 子代理，因账户生图配额当下触发 `ResourceExhausted / HTTP 429`（提示约 3h44m34s 后重置），`generate_image()` 按预期捕获并转换为可读 `ModelError` 抛出；前期已验证真实 `agy.exe` `image-generator` 可在 `brain/<session_id>/` 落盘 `.jpg`，且阶段 2 单测完整覆盖了路径校验与复制逻辑。建议在阶段 3（`AGY-10`～`AGY-12`）配额恢复后补充一次实机 `【画图】` 验收。
  - 已清理临时隔离测试目录 `~/.gemini/baiying-agy-p2e2e*`。

---

## 十一、阶段 3 实施与验收记录（2026-12-01）

- **`AGY-10` 主人电脑助手实机沙箱探针与结论**：
  - 在本机 Win11 26H2（Build `26300`）隔离测试 `agy.exe acp --sandbox`（`v1.5.9`，`enableTerminalSandbox: true`）：
    1. **审批协议面可用**：`toolPermission: "default"` 下，`session/request_permission` 可回传完整的 `toolCall`（含 `name`、`args`、`locations`、`content[].diff`）与 `allow_once` / `reject_once` 选项。
    2. **OS 沙箱命令执行阻断**：在 `agy acp --sandbox` 子进程内（无论是否传 `CREATE_NO_WINDOW`），执行 `run_command`（`BypassSandbox=false`）稳定报退出码 `-1073741502`（`0xC0000142 STATUS_DLL_INIT_FAILED`）且无任何输出，无法完成基本工作区写入。
    3. **黑名单粒度不足**：AGY `permissions.deny` 仅作用于内置工具，不支持向 Windows AppContainer 注入白璎自定义的 OS 级目录拒绝列表（`.env`、`config.local.toml`、`data/memory`、`data/run`、`data/trpg` 等）。
  - **决策与落地**：遵循 AD-04，现阶段不上线 `AgyAgent`，在 [config.py](file:///e:/04AI/Agent/src/companion/config.py) 显式新增 `AgentSkillConfig.engine: Literal["codex"] = "codex"`，并在 [builtin.py](file:///e:/04AI/Agent/src/companion/skills/builtin.py) 将 `CodexAgent.quota_ok` 与 AGY 主通道冷却状态解耦（配置 Codex 备援时跟随 Codex 备援额度，否则保持独立可用）。已清理临时探针目录 `~/.gemini/baiying-agy-probe*`。
- **`AGY-11` 双订阅互备（`AGY ↔ Codex → DeepSeek`）核心交付**：
  - [config.py](file:///e:/04AI/Agent/src/companion/config.py) 与 [config.toml](file:///e:/04AI/Agent/config.toml)：新增 `models.subscription.backup_provider`（`"none" | "codex" | "agy"`，默认 `"none"`）。
  - [gateway.py](file:///e:/04AI/Agent/src/companion/models/gateway.py) 与 [factory.py](file:///e:/04AI/Agent/src/companion/models/factory.py)：`ModelGateway` 支持主/备双订阅独立冷却与额度检查（`subscription` → `backup_subscription` → `fallback` → `local`）；双订阅共享 `ChatSessions` 并按 `policy` 哈希安全隔离和自动重建线程；新增 `primary_subscription_available()`、`backup_subscription_available()`、`active_subscription()`；同源备援自动跳过、备订阅初始化失败不阻塞主订阅。
  - 业务与控制台联动：[builtin.py](file:///e:/04AI/Agent/src/companion/skills/builtin.py)（`_FallbackPainter` 绘图默认优先 `codex`、`agy` 留作备用并支持失败/429 自动接力，`GroupAgent` 仍硬禁 AGY）、[agy_backend.py](file:///e:/04AI/Agent/src/companion/models/agy_backend.py)（修复 `image-generator` 子代理 `brain/<subagent_id>/` 落盘白名单）、[companion.py](file:///e:/04AI/Agent/src/companion/core/companion.py) 与 [life/core.py](file:///e:/04AI/Agent/src/companion/life/core.py)（自主活动按当前活跃订阅自适应 5h 窗口/日限次）、[narrator.py](file:///e:/04AI/Agent/src/companion/trpg/narrator.py) 与 [host.py](file:///e:/04AI/Agent/src/companion/trpg/host.py)（跑团额度检查与 `agy_model` 记录对齐）、[settings.py](file:///e:/04AI/Agent/src/companion/web/settings.py) / [server.py](file:///e:/04AI/Agent/src/companion/web/server.py) / [index.html](file:///e:/04AI/Agent/src/companion/web/static/index.html)（控制台设置新增 `models.subscription.backup_provider` 与 `skills.image.provider/backup_provider`，概览动态显示主/备订阅状态与 Codex 额度窗口）。
- **`AGY-12` 文档、重放与回归验收（停留在 `feat/agy-backend`，待生图配额重置后补测再合入 `main`）**：
  - 更新 [README.md](file:///e:/04AI/Agent/README.md)、[config.toml](file:///e:/04AI/Agent/config.toml) 及控制台设置文案。
  - 新增 [tests/test_agy_phase3.py](file:///e:/04AI/Agent/tests/test_agy_phase3.py)（8 项单测），并顺手消除 [tests/test_agy_backend.py](file:///e:/04AI/Agent/tests/test_agy_backend.py)（`test_agy_cancel_via_run_control` 0.25s 定时竞态）与 [tests/test_tasks.py](file:///e:/04AI/Agent/tests/test_tasks.py)（Windows 15.6ms 定时器粒度边界）两处历史偶发抖动。
  - 真实历史聊天 8 轮重放（`scripts/replay.py --provider agy --backend subscription --limit 8`，输出至 `data/replay/20261201-200651.md`）：私聊 5 轮自然温润贴合人设，群聊引用图提问诚实克制，非点名闲聊正确触发`（不回复）`，无任何动作标记泄漏或技术助手腔。
  - 静态检查与测试：`ruff check .` 零报错；全量 `pytest -q`（沙箱外）**974 passed, 24 skipped**（修复上述两项定时抖动后，复跑 `tests/test_agy_backend.py` + `tests/test_agy_phase2.py` + `tests/test_agy_phase3.py` + `tests/test_tasks.py` **40 passed**）。

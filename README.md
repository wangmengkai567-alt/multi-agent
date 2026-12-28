# MultiAgent Search

基于 Deep Agents、LangChain 和 LangGraph 的多智能体查询与分析项目。数据库、上传材料和联网搜索助手负责取证，数据分析助手计算指标，证据核验助手复核结论。主助手按任务需要使用专家，最终正文自动保存为 Markdown。

## 环境要求

Windows、uv。项目使用 uv 管理 Python 3.11；交付支持正文和 Markdown，不提供文件格式转换。

## 快速启动

在项目根目录使用 PowerShell。

**1. 首次安装**

先确认 `uv --version` 可用。已有 `.venv` 无需重复创建，已有 `.env` 请保留。

```powershell
uv venv --python 3.11
uv pip install -r requirements-dev-win-py311.lock
$env:PLAYWRIGHT_SKIP_BROWSER_GC = "1"
uv run --no-sync python -m playwright install --only-shell chromium
Copy-Item .env.example .env
```

**2. 编辑 `.env`**

填写模型服务地址、密钥和实际可用的模型名称；使用关键词搜索时还需配置 Tavily 密钥。

```dotenv
# Main agent
LLM_MAIN_MODEL=your-main-model
LLM_MAIN_BASE_URL=https://api.openai.com/v1
LLM_MAIN_API_KEY=your-main-api-key
LLM_MAIN_EXTRA_BODY=

# Search, document, database, analysis and review agents
LLM_SUB_MODEL=your-sub-model
LLM_SUB_BASE_URL=https://api.openai.com/v1
LLM_SUB_API_KEY=your-sub-api-key
LLM_SUB_EXTRA_BODY=

TAVILY_API_KEY=your-tavily-api-key
```

PDF 和图片分析共用 `LLM_SUB_*` 的视觉模型与密钥；服务地址必须支持图片输入，并在 `config/runtime.yml` 的对应模型项配置经核实的 `max_image_tokens` 上限。当前配置提供 Qwen3.8 Max/Flash；无需另配 OCR 服务。

MySQL 为可选功能：需要时填写 `.env.example` 中的 `MYSQL_*` 配置，`MYSQL_DATABASE` 填已有库名，并在 `config/runtime.yml` 的 `sql.allowed_tables` 中配置允许查询的表名。不使用时保留账号、库名为空，表白名单为 `[]`。

**3. 配置访问认证并离线迁移**

在 `.env` 中设置独立的 `APP_ACCESS_PASSWORD`（使用密码管理器生成至少 32 字符的随机口令），保留默认 `APP_ORIGIN=http://127.0.0.1:8000`。停止所有旧服务，再执行：

```powershell
uv run --offline --no-project --python .venv\Scripts\python.exe python -B -m api.migrate_security
```

该命令先备份 `runs.db` 和 `jobs.db`，再将历史会话、运行、后台任务和上传资源显式归属到唯一持久所有者。迁移未完成时服务拒绝启动。详细的迁移边界、远程 HTTPS 配置与恢复说明见 [单人认证与资源归属](docs/implementation/26-single-owner-security.md)。

**4. 启动服务并登录**

```powershell
uv run --offline --no-project --python .venv\Scripts\python.exe python -B api\server.py
```

打开 [任务页面](http://127.0.0.1:8000)，输入访问口令登录。浏览器地址须与 `APP_ORIGIN` 完全一致；公开 API 文档入口已关闭。在终端按 `Ctrl+C` 停止服务。

会话和任务记录由 SQLite 自动保存在 `data/`，无需单独安装数据库服务；生成文件保存在 `output/`。

主助手只需提供专家和完整任务说明。程序签发独立任务 ID，控制工具权限、预算、超时和取消，并记录真实来源；子助手直接返回结论和工具依据。搜索摘要、网页正文、文档位置与数据库实际查询分别保留。

联网搜索助手用 Tavily 并行查询，每批最多 4 个关键词，按排名交替合并并按 URL 去重，默认返回 6 条。每个分工默认最多搜索 4 个不同关键词、读取 4 次网页，整轮搜索与读页各限 12 次。每批内重复的关键词只计一次，重新请求和重试重新计数。

网页读取工具 `read_web_page` 默认用 `mode="http"` 读取 HTML、纯文本和 Markdown，不执行脚本或跟随重定向。公开网页依赖 JavaScript 时，搜索助手可显式选择 `mode="browser"`。两种模式每次各计一次读页，失败不会自动切换。静态页面无正文或仅含加载提示时，工具返回 `needs_render`，不登记正文证据。已有环境需重新执行上方安装依赖和 Chromium 的命令。

浏览器模式为每次读取启动独立的无头 Chromium，不使用个人登录状态。浏览器离线渲染，由工作进程请求当前分工发现或用户提供的公开域名。只放行页面、脚本、样式和只读数据请求，每次重定向重新校验，最多跟随 3 次。第三方资源受限时页面可能不完整。默认每页最多请求 32 次、累计读取 12 MiB、向下滚动 2 次，可在 `config/runtime.yml` 的 `search` 下调整。只返回本次渲染范围，资源失败和拦截数量见 `render`。

单个响应最多读取 4 MiB。每页最多保留 20 万字符，模型先看相关片段，可用 `find_in_page` 在该分工已取得的正文中继续定位。页内查找只消耗普通工具额度，引用沿用原网页。

跨来源分析由主助手登记执行计划，运行时最多同时执行两个互不依赖的取证事项。取证槽位空闲时，运行时会启动前置证据已通过校验的取证事项，即使其他独立取证还在进行。分析和核验事项按依赖顺序单独执行。一项缺少依据时，运行时记录影响范围，报告说明已完成部分与缺口。简单查询可直接委派单个专家。技能为可选说明，权限由运行时控制。

上传 PDF 和 PNG/JPEG/WebP/BMP/TIFF 后，文档助手会保留 PDF 原生文本，识别扫描文字、图片内容及表格行列、表头和合并单元格。超过两页先查目录，每次最多识别两页；多帧图片按帧分页。页图最长边为 2048 像素，细小文字、复杂表格或遮挡可能形成缺口；结果包含页码、区域位置及识别方式，模型识别不等于事实核验。每次识别计入子模型预算，并与渲染共用单次请求时限；目录查看不调用模型，失败会直接披露。

最终正文由程序写入 `answer.md`，使用 UTF-8/CRLF；认证下载的文件字节与保存的正文一致。部分分工失败会明确标为部分完成；调查未取得有效结果时不会发布成功文件。`completion.status` 表示实际分工与交付状态，不是程序对全部自然语言结论的事实证明。

自动验证禁止联网，使用隔离存储与可控外部响应。六类验收覆盖搜索委派、多分工、上传文档、只读数据库、失败取消和 Markdown 交付。真实服务验证另见[本轮修复记录](docs/implementation/39-basic-multi-agent-repair.md)。

## 促销复盘示例

配置可查询的订单表和联网搜索后，上传活动规则及历史数据 CSV、TSV 或 Excel。可在任务页输入：

> 结合上传材料、订单数据和公开行业基准复盘这次促销。按活动条件计算前后订单总额与变化率，说明时间窗、口径和数据来源。核对行业基准是否可比，并单独说明现有证据能否支持促销造成增长。

计算结果保留具体公式、实际输入、筛选条件、返回行数和命中行数。SELECT、CSV 和 TSV 以首行作为表头。Excel 使用明确表头和所选工作表范围内的已读值。运行完成后，在最终结果下展开「结论与证据」，可查看实际计算、核验意见及其引用的 SQL、表格位置和网页。

### 复跑促销基准

基准使用固定的 Excel 数据、模拟 MySQL 和搜索结果，以及脚本模型。每轮通过项目的认证接口走完五专家流程，并核对实际计算值、核验意见和证据链接关系。

```powershell
uv run --offline --no-project --python .venv\Scripts\python.exe python -X utf8 -B -m tools.benchmark_promotion --report-dir output/verification/promotion-next --runs 3
```

报告目录须为 `output/` 下的新子目录。`report.md` 汇总端到端和分阶段中位耗时，`report.json` 保留逐轮专家排队、模型和工具数据，`evidence.json` 保存末轮证据面板的数据。离线耗时适合对比本地流程变更，真实提供商延迟需用真实服务记录衡量。

## 离线验证

日常修复只验证受改动影响的实际链路，不为简单问答调用模型，也不默认重复全量测试。以下入口供确需完整回归时使用。

在项目根目录执行以下命令。报告目录必须是 output/ 下尚不存在的子目录，避免覆盖已有证据。

```powershell
uv run --offline --no-project --python .venv\Scripts\python.exe python -X utf8 -B -m tools.verify_project --report-dir output/verification/local
```

验证入口按同一解释器运行依赖一致性、Ruff、完整 pytest 和前端 Node 用例；Node 和 uv 需在 PATH 中，也可用 --node、--uv 指定绝对路径。执行期间屏蔽真实服务凭据和 .env 加载，pytest 仍使用现有 conftest 的禁止联网规则。不迁移生产数据库、不修改测试、断言或应用权限，不自动调用真实模型和搜索。任一检查失败或未收集到用例都会返回非零退出码；第一阻塞点分类仅用于定位，不能将旧契约失败当作通过。

report.md 是汇总，report.json 和 pytest.xml 保留逐用例结果与原始失败位置，阶段日志单独保存。docs/ 中的设计、修复和验收 Markdown 可纳入版本管理；生成日志、截图和 output/ 仍被忽略。当前执行协议与验证结果见 [基本多智能体修复记录](docs/implementation/39-basic-multi-agent-repair.md)。

## 相关文档

- [环境变量模板](.env.example)
- [运行配置](config/runtime.yml)
- [执行预算与资源限制](docs/runtime-governance.md)
- [设计与验证记录](docs/implementation/)

## License

[MIT](LICENSE)。基于 [jayergood/MultiAgent-Search](https://github.com/jayergood/MultiAgent-Search) 二次开发。

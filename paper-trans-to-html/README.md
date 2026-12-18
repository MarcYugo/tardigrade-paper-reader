<div align="center">
  <table border="0" cellspacing="0" cellpadding="0" style="border: none; border-collapse: collapse; box-shadow: none;">
    <tr>
      <td align="center" valign="middle" style="border: none; padding: 0;">
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="./paper-trans-to-html/frontend/logo/tardigrade3-light.svg">
          <img src="./paper-trans-to-html/frontend/logo/tardigrade3.svg" alt="Tardigrade Logo" width="40" height="40">
        </picture>
      </td>
      <td align="left" valign="middle" style="border: none; padding: 0 0 0 8px;">
        <h2 style="border: none; padding: 0; margin: 0; font-family: 'Segoe Script', 'Ink Free', 'Bradley Hand', 'Comic Sans MS', 'DengXian', '等线', sans-serif; font-weight: 600; letter-spacing: 0.5px;">Tardigrade 论文阅读器 · PDF 转 HTML</h2>
      </td>
    </tr>
  </table>
</div>

Tardigrade 是一个面向个人和小团队的论文阅读系统。它把 PDF 解析为可在浏览器中阅读的版式页面，并提供翻译、高亮、笔记、引用跳转、目录、阅读记录、论文共享、笔记导出和 AI 阅读辅助。

完整的实现细节与排障记录请参见 [note.md](./note.md)。

## 快速开始

推荐先启动 MongoDB；没有 MongoDB 时应用会自动回退到本地 JSON。

```bash
# 启动 MongoDB（可选；位于同级 services/mongo_configuration）
cd ../services/mongo_configuration
cp .env.example .env
docker compose up -d
cd ../../paper-trans-to-html

# 安装依赖
python -m venv .venv
.venv/Scripts/activate
pip install -r requirements.txt

# 启动应用
python run.py
```

浏览器访问 `http://127.0.0.1:8000`。
首次使用需要创建管理员账号；随后可在设置中配置 LLM 服务，也可以稍后配置。但是services应用和百度智能云应用的api key需要启动前配置。

## Docker

应用和 MongoDB 可通过各自的 compose 启动；容器需要能访问本机或同一 Docker 网络中的 Surya、Unlimited-OCR、通信服务和绘图沙盒。

```bash
cd ../services/mongo_configuration
docker compose up -d

cd ../../paper-trans-to-html/docker
docker compose up -d --build
```

运行时配置通过环境变量或 compose 的 `.env` 注入。不要在公网直接暴露未配置 HTTPS 和访问控制的服务。

## 核心能力

- **版式阅读**：按 PDF 坐标还原文字、图片、公式和版面，并支持逐页加载与精确阅读位置回位。
- **多种解析后端**：本地方案（PyMuPDF + texify/OXR/SLANet）、Surya 2 和 Unlimited-OCR，可按账号切换。
- **翻译**：整段翻译、所选句翻译、本页与全文翻译；12 种目标语言与译文缓存均按账号和语言分开管理。
- **标注与笔记**：句子级高亮、多句选择、句子笔记、独立笔记，以及图片、公式、表格与公式框笔记；笔记正文支持 Markdown 与 KaTeX。
- **引用与目录**：正文引用（编号、作者-年份与上标）可定位到参考文献条目；目录优先取 PDF 书签，缺失时由目录提取技能每 10 页一批识别章节标题。
- **阅读管理**：论文上传、重命名、进度、阅读状态、标注与笔记统计。
- **账号与共享**：账号数据隔离；论文可共享为只读或可写，每位用户保留独立阅读进度。
- **AI 阅读助手**：以论文目录与笔记为固定上下文，按需读取相关章节；支持流式对话、结构化整理、图片输入，以及经确认定位论文页或笔记。阅读页选中的句子、公式、图片、表格可加入会话。
- **文献核验**：由 Agent 提取元数据并检索学术库（OpenAlex / Crossref / arXiv / 网页搜索），未配置或失败时回退机械核验，结果按论文存库。
- **笔记导出**：支持机械导出和 Agent 导出，格式包括 JSON 与图片；Agent 导出在机械导出基础上补充文献核验、代码仓库与分析报告，模型输出缺失不会丢失结构化数据。
- **外部 Agent 接入**：提供 Transfer Key（仅存摘要）和 Agent 通信桥（Redis Streams，自动托管），可读取或导出授权账号的论文与笔记。
- **界面体验**：明暗主题、批注栏、重排不跳页、逐页加载和类实体书的 3D 阅读展示方向。

## 设置与服务

右上角「⚙ 设置」通常包含：

- LLM 服务（预置服务商矩阵，每账号最多 3 套配置，可随时切换）
- 翻译目标语言
- PDF 解析后端与存储/OCR 状态
- 学术检索配置
- 绘图沙盒配置
- 账号与共享管理

LLM 统一使用兼容 OpenAI 接口（Responses API）的服务，例如 DeepSeek、OpenAI、Claude 中转、Grok、通义千问、Ollama、vLLM 或自建兼容服务。所有主要 LLM 请求异步执行，进程内并发由 `LLM_ASYNC_MAX_CONCURRENCY` 控制（默认 8）。

外部解析和辅助服务可按需要启动：

- Surya 2：默认端口 `8060`
- Unlimited-OCR：默认端口 `9010`（本地不可用时自动切换官网 API）
- 绘图沙盒：默认端口 `8090`
- Agent 通信服务：基于 Redis Streams，依赖 Redis 与同一个 MongoDB 环境

具体环境变量请以项目根目录的 `.env.example` 和各服务说明为准。

## 技术架构

### 3.1 总体分层

```text
浏览器（原生 HTML/CSS/JS，无框架、无构建；内置离线 KaTeX）
   │ fetch / SSE
   ▼
FastAPI 后端（server 统一应用层、api 按域拆分、AuthGate 登录门禁）
   ├─ 认证、账号与设置：auth.py / settings.py
   ├─ PDF 解析：pdf_parser（本地方案 / Surya 2 / Unlimited-OCR）
   ├─ 文档与引用：converter / pdf_refs
   ├─ 翻译与 AI：translate / ai_read（目录 + 笔记上下文、按需读章节、图片输入）
   ├─ Agent：LLM 接入（Responses API）、工具循环、技能（阅读 / 目录 / 核验 / 导出 / 通信）
   └─ 存储：storage / mongo_store（MongoDB 优先，JSON 回退）
   ▼
MongoDB（当前主用：records / reading / documents / doc_pages / notes / seltrans /
         refverify / users / transfer_keys / sessions / GridFS；兼容迁移：refcheck /
         highlights / translations / settings）
外部服务：LLM、Surya、Unlimited-OCR、百度在线解析、绘图沙盒、学术检索、通信网关
```

### 技术架构图

```mermaid
%%{init: {'theme':'base','themeVariables':{'fontFamily':'Inter, -apple-system, Segoe UI, PingFang SC, Microsoft YaHei, sans-serif','fontSize':'13px','lineColor':'#8fa1b3','textColor':'#243447','primaryColor':'#ffffff','primaryTextColor':'#243447','primaryBorderColor':'#cfd8e3','edgeLabelBackground':'#ffffff','clusterBkg':'#ffffff','clusterBorder':'#d8e0ea'},'flowchart':{'curve':'basis','nodeSpacing':30,'rankSpacing':44,'padding':12}}}%%
flowchart TB
    subgraph FE["① 表示层 · 浏览器 —— 原生 HTML / CSS / JS · 无框架 · 无构建"]
        FE1["登录 · 注册<br/>login.html / login.js"]
        FE2["论文列表 · 共享<br/>index.html / home.js"]
        FE3["阅读器装配<br/>reader.html / reader2.js"]
        FE4["版式渲染 · 三后端<br/>core / items"]
        FE5["切句缩放 · 选区翻译<br/>select / bar / translate"]
        FE6["笔记 · AI · 引用 · 目录<br/>r2-notes / r2-ai / r2-refs / katex"]
    end

    subgraph AG["⑤ Agent 运行时 · backend/agents"]
        AG1["运行时 agent.py<br/>工具循环 · 对话历史清理与管理"]
        AG2["LLM 接入 llm.py<br/>Responses API · 流式 · 工具调用"]
        AG3["技能 · 辅助阅读<br/>目录 + 按需读章节 · 定位"]
        AG4["技能 · 笔记导出<br/>核验文献 · 生成报告"]
        AG5["技能 · 笔记图片<br/>生成绘图代码"]
        AG6["技能 · 通信桥<br/>Transfer Key · 消费 / 回包"]
        AG7["技能 · 目录提取<br/>每 10 页识别标题"]
        AG8["技能 · 文献核验<br/>提取元数据 · 学术库检索"]
        AG1 ~~~ AG2 ~~~ AG3 ~~~ AG4 ~~~ AG5 ~~~ AG6 ~~~ AG7 ~~~ AG8
    end

    subgraph CORE[" "]
        subgraph CHAIN["⑥ 解析链 · 三后端互不牵连"]
            direction LR
            P1["本地方案<br/>pymupdf + OXR + texify + SLANet"]
            P2["Surya 2<br/>推理服务 :8060"]
            P3["Unlimited-OCR<br/>:9010 / 官网 API"]
        end
        subgraph CAP["③ 能力层 · 领域模块"]
            C1["PDF 解析统一入口 pdf_parser<br/>统一契约 parse_pdf"]
            C2["文档装配 converter<br/>documents + 插图"]
            C3["引用映射 pdf_refs<br/>三套策略 · 纯本地"]
            C4["翻译 translate<br/>批量 · 缓存 · 兜底"]
            C5["AI 阅读 ai_read<br/>摘要 · 流式对话"]
            C6["笔记导出 notes_out<br/>数据 · 图片 · 文献核验"]
            C1 ~~~ C2 ~~~ C3 ~~~ C4 ~~~ C5 ~~~ C6
        end
        subgraph APP["② 应用层 · FastAPI 单体 app.py"]
            A1["HTTP API + 静态托管<br/>AuthGate 门禁 · 302 / 401"]
            A2["账号 / 会话 / 偏好<br/>auth.py · settings.py · PBKDF2"]
            A3["server/api 按域拆分<br/>auth · papers · reading · sharing · toc<br/>ai · export · transfer · translate · system"]
            A1 ~~~ A2 ~~~ A3
        end
        subgraph STOR["④ 存储层 · storage / mongo_store"]
            S1["存储装配<br/>APP_STORAGE auto / mongo / json"]
            S2["Mongo · GridFS<br/>集合读写 · 插图存取"]
            S3["本地 JSON 回退<br/>data/ · 热切换"]
            S1 ~~~ S2
            S1 ~~~ S3
        end
    end

    subgraph INFRA["⑦ 外部服务 · 解析服务 / 沙盒 / 通信模块 / 数据库"]
        I4["LLM 服务<br/>Ollama · vLLM · SGLang"]
        I3[("MongoDB · GridFS<br/>论文 / 阅读 / 账号与插图数据")]
        I6["Surya 2 服务<br/>surya_doc_parse_service"]
        I7["Unlimited-OCR 服务<br/>unlimited_ocr_service · 官网 API"]
        I1["draw-sandbox :8090<br/>绘图沙盒"]
        I2["agent_comm_service<br/>Redis Streams · 通信网关"]
        I5["学术检索<br/>OpenAlex · Crossref · arXiv · 网页搜索"]
    end

    %% ── 表示层 → 应用层 ──
    FE1 ==>|"HTTP"| A1
    FE2 ==>|"fetch"| A1
    FE3 ==>|"fetch / SSE"| A1

    %% ── 应用层内部 ──
    A1 ==>|"鉴权 / 偏好"| A2
    A2 ==>|"路由分发"| A3

    %% ── 应用层 → 能力层 ──
    A1 ==>|"parse_pdf"| C1
    A3 -->|"引用映射"| C3
    A3 -->|"批量翻译"| C4
    A3 -->|"摘要 / 对话"| C5
    A3 -->|"笔记导出"| C6

    %% ── 应用层 → 存储层 / Agent ──
    A3 ==>|"会话 / 偏好读写"| S1
    A1 ==>|"SSE / 报告"| AG1

    %% ── 能力层内部 → 存储层 ──
    C1 ==>|"版式 JSON"| C2
    C2 -->|"documents / 插图"| S2
    S1 ==>|"读写"| S2
    S1 -.->|"自动回退"| S3

    %% ── 解析链 → 能力层（A3 ~~~ P2 仅作布局约束：把解析链整体压在能力层上方；
    %%    边的声明顺序决定链内左右次序：本地方案 / Surya 2 / Unlimited-OCR） ──
    A3 ~~~ P2
    P3 ==> C1
    P2 ==> C1
    P1 ==>|"按账号切换"| C1

    %% ── Agent 内部 ──
    AG1 ==>|"流式 / tool_calls"| AG2
    AG1 ==> AG3
    AG1 ==> AG4
    AG1 ==> AG5
    AG1 ==> AG6
    AG1 ==> AG7
    AG1 ==> AG8

    %% ── Agent 技能 → 能力层（复用） ──
    AG3 -.->|"复用 ai_read"| C5
    AG4 -.->|"复用 notes_out"| C6

    %% ── 外部服务 ──
    AG2 -.->|"chat"| I4
    P2 -.->|"调用"| I6
    P3 -.->|"调用"| I7
    AG5 -.->|"绘图代码"| I1
    AG6 -.->|"消费 / 回包"| I2
    C6 -.->|"文献核验"| I5
    S2 ==>|"落库"| I3

    %% ── 布局骨架（不可见） ──
    AG6 ~~~ I4
    C6 ~~~ I1
    C6 ~~~ I2
    C6 ~~~ I3

    classDef feN fill:#f7f9fc,stroke:#c3cfdd,stroke-width:1.2px,color:#243447
    classDef agN fill:#faf8f5,stroke:#d6c9b8,stroke-width:1.2px,color:#3d3428
    classDef capN fill:#f4f7fa,stroke:#a8bccf,stroke-width:1.2px,color:#1f3242
    classDef appN fill:#f5f7f9,stroke:#9db0c0,stroke-width:1.2px,color:#22303c
    classDef stoN fill:#f2f5f4,stroke:#9fb5ab,stroke-width:1.2px,color:#22382f
    classDef chN fill:#f3f7f4,stroke:#a3bfa8,stroke-width:1.2px,color:#26382c
    classDef infN fill:#f4f3f1,stroke:#b8b0a4,stroke-width:1.2px,color:#33302a
    classDef dbN fill:#2e3a45,stroke:#2e3a45,stroke-width:1.2px,color:#eef2f6

    class FE1,FE2,FE3,FE4,FE5,FE6 feN;
    class AG1,AG2,AG3,AG4,AG5,AG6,AG7,AG8 agN;
    class C1,C2,C3,C4,C5,C6 capN;
    class A1,A2,A3 appN;
    class S1,S2,S3 stoN;
    class P1,P2,P3 chN;
    class I4,I6,I7,I1,I2,I5 infN;
    class I3 dbN;

    style FE fill:#fbfcfe,stroke:#dfe6ee,stroke-width:1.4px,color:#33475b
    style AG fill:#fbfaf8,stroke:#e6ddcf,stroke-width:1.4px,color:#4a4034
    style CORE fill:#ffffff,stroke:#d8e0ea,stroke-width:1.4px,color:#33475b
    style CAP fill:#f8fafc,stroke:#c6d3e0,stroke-width:1.2px,color:#33475b
    style APP fill:#f8f9fb,stroke:#c9d2dd,stroke-width:1.2px,color:#33475b
    style STOR fill:#f7faf8,stroke:#c4d6cd,stroke-width:1.2px,color:#33475b
    style CHAIN fill:#f8fbf8,stroke:#cfe0d2,stroke-width:1.4px,color:#33475b
    style INFRA fill:#faf9f7,stroke:#ddd6cb,stroke-width:1.4px,color:#4a4034
```

## 3.2 目录结构

```text
paper-trans-to-html/                        ← 应用本体
├── run.py
├── .env.example
├── requirements.txt
├── note.md
├── backend/
│   ├── server/                            应用入口、路由、中间件、运行时与生命周期
│   │   ├── app.py
│   │   ├── config.py
│   │   ├── runtime.py
│   │   ├── deps.py
│   │   ├── views.py
│   │   ├── security.py
│   │   ├── lifecycle.py
│   │   ├── migrate.py
│   │   ├── parser_config.py
│   │   ├── factories.py
│   │   ├── ai_chat.py
│   │   └── api/
│   │       ├── auth.py
│   │       ├── settings.py
│   │       ├── papers.py
│   │       ├── reading.py
│   │       ├── sharing.py
│   │       ├── toc.py
│   │       ├── ai.py
│   │       ├── export.py
│   │       ├── transfer.py
│   │       ├── translate.py
│   │       └── system.py
│   ├── app.py                             兼容入口
│   ├── envfile.py
│   ├── auth.py
│   ├── keydigest.py                       Transfer Key 摘要口径
│   ├── db.py
│   ├── mongo_store.py
│   ├── storage.py
│   ├── settings.py
│   ├── pdf_parser/                        PDF 解析与版式抽取
│   │   ├── backend/
│   │   ├── surya_parser.py
│   │   ├── unlimited_ocr.py
│   │   ├── unlimited_ocr_online.py
│   │   └── local_parse_pipeline/
│   ├── converter.py
│   ├── records.py
│   ├── translate.py
│   ├── ai_read.py
│   ├── agents/
│   │   ├── llm.py
│   │   ├── agent.py
│   │   ├── skills/
│   │   └── tools/
│   ├── notes_out/
│   │   ├── note_out.py
│   │   ├── note_out_image.py
│   │   ├── ref_verify.py
│   │   └── refs_search.py
│   └── pdf_refs/
├── frontend/
│   ├── login.html
│   ├── index.html
│   ├── reader.html
│   ├── css/
│   ├── js/
│   │   ├── common.js
│   │   ├── core/
│   │   ├── items/
│   │   ├── select/
│   │   ├── layout.js
│   │   ├── r2-nav.js
│   │   ├── r2-math.js
│   │   ├── r2-md.js
│   │   ├── r2-notes.js
│   │   ├── r2-ai.js
│   │   ├── r2-refs.js
│   │   └── ref-verify.js
│   ├── vendor/katex/
│   ├── checks/
│   └── logo/
├── tools/
│   ├── make_sample_pdf.py
│   ├── selftest.py
│   ├── mongo_check.py
│   ├── migrate_to_mongo.py
│   ├── reparse_layout.py
│   ├── relink_images.py
│   ├── refresh_font_size.py
│   ├── split_ref_blocks.py
│   └── comm_worker.py
├── tests/
├── docker/
├── data/
└── samples/

同级目录：
../services/
├── mongo_configuration/
├── agent_comm_service/
├── surya_doc_parse_service/
├── unlimited_ocr_service/
└── draw_sandbox_service/
```

## 存储设计

应用优先使用 MongoDB，并在无法连接时回退到本地 JSON。MongoDB 模式下，插图存入 GridFS；切换存储后端时可热重连，不需要重启应用。

| 集合 | 用途 |
| --- | --- |
| `records` | 论文元数据、归属、共享、目录、阅读状态与 AI 数据；不是独立阅读进度的主存储 |
| `reading` | 一篇论文 × 一位用户一条的阅读进度、位置、状态和最近阅读时间 |
| `documents` | 论文卡片、版式版本、页数、元信息与当前高亮 |
| `doc_pages` | 每页版式和该页分语言译文（一页一条） |
| `notes` | 句子笔记、图片/公式/表格笔记和独立笔记 |
| `seltrans` | 所选句译文卡片及其锚点 |
| `refverify` | 阅读页与知识导出共用的参考文献核验结果 |
| `users` / `sessions` | 账号、账号偏好（含按账号保存的 LLM 配置）与登录会话 |
| `transfer_keys` | Transfer Key 摘要、使用记录与过期管理 |
| `images.files` / `images.chunks` | GridFS 插图本体 |
| `refcheck` | 旧版导出侧参考文献核验缓存，仅用于兼容读取/迁移 |
| `highlights` / `translations` | 旧版高亮、译文集合；读取时懒迁移到当前集合，不是新数据主存储 |
| `settings` | 旧版全局 LLM 配置，仅用于兼容升级 |

版式采用按页拆分的结构：`documents` 保存论文卡片和提交版本，`doc_pages` 保存每一页的版式、译文和页内内容。读取时可按页切片加载；写入时只更新发生变化的页面。译文、笔记、高亮和阅读进度分别以对应的页面、文档、记录或用户维度保存，重解析通常只更新版式，不覆盖用户数据。

存储模式由 `APP_STORAGE` 控制：`auto` 自动选择 MongoDB 或 JSON 回退，`mongo` 强制使用 MongoDB，`json` 强制使用本地 JSON。已有本地数据可用迁移工具导入 MongoDB；数据库连接参数可由环境变量或 `mongo_configuration/.env` 提供。

## 常用运维命令

```bash
python tools/make_sample_pdf.py
python tools/selftest.py
python tools/mongo_check.py
python tools/mongo_check.py --create-user
python tools/migrate_to_mongo.py --dry-run
python tools/migrate_to_mongo.py
python tools/reparse_layout.py --list
python -m unittest discover tests
```

## 使用注意

- 登录体系面向单机或可信小团队，不建议直接暴露到公网。
- 默认允许自助注册；需要关闭时设置 `ALLOW_SIGNUP=0`。
- 账号和论文数据默认隔离，共享是论文级的只读或可写权限。
- MongoDB 回退为本地 JSON 是可用性兜底，不是双写模式。
- 注销账号会永久删除账号及其论文数据，没有回收站。
- Transfer Key 明文只在生成时返回一次，库中仅存摘要；丢失后只能删除重建。
- LLM 调用全程异步，进程内并发上限由 `LLM_ASYNC_MAX_CONCURRENCY` 控制（默认 8）。
- AI 对话、图片输入、目录提取、文献核验与 Agent 导出依赖 OpenAI 兼容的 LLM；文献核验与导出在 LLM 不可用时会回退机械流程。
- 文献核验、LLM 和 Agent 导出可能产生外部请求或计费。

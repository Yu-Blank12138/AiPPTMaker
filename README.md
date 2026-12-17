<p align="center">
  <img src="frontend/public/app-icon.png" width="84" height="84" alt="AiPPTMaker">
</p>

<h1 align="center">AiPPTMaker</h1>

<p align="center">从一句主题或一份文档开始，在线编辑每一页，导出可继续修改的 PowerPoint 文件。</p>

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="#生成流程">生成流程</a> ·
  <a href="#开发指南">开发指南</a> ·
  <a href="backend/app/api/README.md">API 说明</a>
</p>

## 生成流程

AiPPTMaker 先生成一份可编辑的大纲。你可以决定每页讲什么、调整页面顺序，再让 AI 并发生成幻灯片。每完成一页就能预览，失败的页面可以单独重试。

| 阶段 | 可以做什么 |
| --- | --- |
| 准备材料 | 输入主题、粘贴长文本，或上传 PDF、DOCX、Markdown、TXT 文件。设定受众、语气、页数和内容密度。 |
| 确认大纲 | 修改每页的标题、目标和要点，增删或移动页面。时效性主题可启用网页搜索。 |
| 生成与排版 | 选择固定版式或灵活布局。灵活布局会根据内容调整空间和字号，优先保留标题、结论和证据。 |
| 在线编辑 | 在 16∶9 画布上修改文字、切换主题、替换配图，也可以用自然语言提出修改要求，预览后再应用。 |
| 检查与导出 | 检查文字溢出、元素越界和缺少来源的数字。导出后回读 PPTX，核对页数、尺寸和原生对象。文本框、表格和图表可在 PowerPoint 中继续编辑。 |

## 快速开始

以下步骤适用于全新的本地开发环境。准备好 Python 3.12+、[uv](https://docs.astral.sh/uv/)、Node.js 22.12+、npm、Make 和 Docker Compose v2。

### 1. 获取代码并配置模型

```bash
git clone https://github.com/Yu-Blank12138/AiPPTMaker.git
cd AiPPTMaker
cp backend/.env.example backend/.env
```

编辑 `backend/.env`，填写 `LLM_API_KEY`。示例默认使用 DeepSeek，请确认 `LLM_BASE_URL` 与 `LLM_MODEL` 对应你的服务和可用模型。生成大纲、正文和 AI 编辑都会调用模型服务，可能产生费用。

| 配置项 | 用途 |
| --- | --- |
| `WEB_SEARCH_ENABLED`、`TAVILY_API_KEY` | 启用 Tavily 搜索。只提供“本周新闻”等时效性主题且没有参考材料时，需要配置搜索密钥。 |
| `IMAGE_PROVIDER`、`IMAGE_API_KEY`、`IMAGE_BASE_URL`、`IMAGE_MODEL` | 可选的 AI 配图服务，支持 OpenAI 兼容接口和阿里云百炼。 |
| `UNSPLASH_ACCESS_KEY` | 可单独启用图库检索，也可在 AI 生图失败时使用。 |
| `SLIDE_CONCURRENCY` | 单份演示文稿的并发生成页数，默认为 3。遇到模型限流时可调低。 |
| `JWT_SECRET` | 示例值仅供本地开发。部署前用 `openssl rand -hex 32` 生成独立密钥。 |

完整配置见 [backend/.env.example](backend/.env.example)。请勿提交真实密钥。上传材料前，请确认其内容可以发送给所配置的模型服务。

### 2. 安装依赖并初始化数据库

在仓库根目录执行以下命令。开发用 Compose 会在本机启动 PostgreSQL 和 Redis，分别占用端口 `39432` 和 `39379`。如已配置独立的开发数据库和 Redis，可跳过第一行，并检查 `DATABASE_URL` 与 `REDIS_URL`。

```bash
docker compose up -d --wait
make install
make migrate
make fonts
```

`make fonts` 下载 Noto Sans 和 Noto Sans SC，用于测量文字宽度。缺少字体时，系统会估算文字占用空间。

### 3. 启动应用

在仓库根目录打开三个终端，分别运行下面的命令并保持运行。

| 命令 | 作用 |
| --- | --- |
| `make dev-api` | 启动 FastAPI，访问 [API 文档](http://127.0.0.1:39800/docs) |
| `make dev-worker` | 启动 ARQ Worker，处理大纲和页面生成任务 |
| `make dev-web` | 启动前端，访问 [AiPPTMaker](http://127.0.0.1:39173) |

注册并登录后，新建项目。第一次可以用下面的主题试跑完整流程，无需配置搜索和配图服务。

> 面向刚加入团队的工程师，用 6 页讲清楚一次代码评审如何进行。包含评审前的准备、常见问题、反馈示例和一页检查清单。

确认大纲并生成页面后，尝试修改一页标题，导出 PPTX，在 PowerPoint 中选中该标题继续编辑。

## 开发指南

前端通过 FastAPI 提交任务，再通过 SSE 接收逐页进度。ARQ Worker 从 Redis 获取任务，由 LangGraph 编排生成、校验和修复。PostgreSQL 保存项目与页面数据。网页预览和 `python-pptx` 导出读取同一套主题与版式定义。

| 目录 | 主要职责 |
| --- | --- |
| [frontend/src](frontend/src) | React、TypeScript、Vite 前端，包含项目管理、画布和编辑器 |
| [backend/app/api](backend/app/api) | 身份认证、项目管理、事件流和文件导出接口 |
| [backend/app/workflows](backend/app/workflows) · [worker](backend/app/worker) | LangChain 模型调用、LangGraph 工作流与异步任务调度 |
| [backend/app/domain](backend/app/domain) | 内容模型、布局求解、容量适配、留白检测和质量检查 |
| [backend/app/render](backend/app/render) | 构造 PowerPoint 原生对象，回读并验证导出文件 |
| [shared](shared) | 前后端共享的主题、固定版式、灵活布局预设和测试样例 |

### 常用命令

```bash
make lint                     # 后端 Ruff 检查
make test                     # 后端测试，涉及数据库的用例请使用独立测试环境
make regression               # 用固定语料检查排版与导出，先运行 make fonts
make gen-api                  # 根据后端 OpenAPI 更新前端类型
npm --prefix frontend run build
```

### 常见问题

- **生成进度一直为 0%**　检查 [健康接口](http://127.0.0.1:39800/api/v1/health) 返回的 `database` 和 `redis` 是否均为 `ok`。该接口不检查 Worker，请同时确认 `make dev-worker` 正在运行，且与 API 使用同一 Redis 数据库。
- **PDF 没有提取出文字**　当前解析器读取 PDF 文本层。扫描件需要先做 OCR，或将识别后的文本直接粘贴到输入框。
- **修改模型配置后仍使用旧参数**　保存 `backend/.env` 后重启 API 和 Worker，让两个进程重新加载配置。

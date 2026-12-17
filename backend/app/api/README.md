# API 目录接口说明

本目录定义前端访问后端的 HTTP 接口，负责接收请求、验证身份与输入、调用服务、组织响应。AI 工作流、文档解析、布局算法和 PPTX 渲染由对应业务模块实现。

所有路径都以 `/api/v1` 开头，由 `v1/__init__.py` 的 `api_router` 汇总，在 `app/main.py` 的 `create_app()` 中注册。下表只列本目录的业务接口，不计 FastAPI 自动提供的文档路由。

## 先理解几个对象

- **Project（项目）**：整份 PPT 的生成设置与归属，含标题、受众、语气、主题、目标页数、布局模式和内容密度。
- **Source（输入材料）**：用户填写的主题、长文本或上传文档解析结果。
- **Outline（大纲）**：每一页准备讲什么、使用什么布局；确认后才允许生成页面。
- **Deck / Slide（整份 PPT / 单页）**：页面内容与生成状态；不是已经导出的二进制文件。
- **Block（内容块）**：文字、列表、KPI、图表、图片、卡片、提示或表格等页面元素。
- **fixed / flex（固定 / 灵活布局）**：固定布局把块放到预设槽位；灵活布局用 `layout_tree` 描述容器和内容块的排布。

## 典型调用顺序

1. 注册或登录取得令牌。
2. 创建项目，添加主题、文本或上传文档材料。
3. 调用 `outline/generate` 提交任务，通过 `outline/events` 查看进度。
4. 读取并编辑大纲，再调用 `outline/confirm` 确认。
5. 调用 `deck/generate` 提交页面任务，通过 `deck/events` 查看进度。
6. 读取 deck，编辑页面、内容块、样式和布局；AI 编辑与重新排版先拿候选，再调用 apply 保存。
7. 读取 `deck/quality`，处理阻断问题后调用 `deck/export` 下载 PPTX。

生成大纲和页面会通过 Redis / ARQ 入队，返回 **202 表示已受理**；实际耗时工作由 worker 执行。AI 编辑候选和重新排版候选则在当前请求内等待计算结果。取消生成仅设置取消标记，由 worker 后续响应。

## 通用规则

- **鉴权**：注册、登录、健康检查、design 和 media 接口不要求登录；`auth/me` 及项目、大纲、deck 接口要求 `Authorization: Bearer <token>`。
- **项目隔离**：`OwnedProject → get_owned_project()` 同时校验登录用户与项目归属。不存在及他人的项目都返回 404。
- **版本号**：大纲及多数单页编辑请求携带当前 `revision`；版本不匹配返回 409。成功保存通常会递增版本，后续请求应使用返回的新版本。
- **生成保护**：生成中的页面禁止编辑，整页增删、复制和排序在页面生成期间受到限制。
- **大纲确认锁**：确认后不能修改普通项目参数或增删材料，需先取消确认；`PATCH /projects/{project_id}/theme` 专门允许在确认后改样式。
- **输入形式**：除标明查询参数或 multipart 的接口外，结构化请求体使用 JSON；DELETE 接口中，删除块需要 JSON `revision`，删除项目、材料或整页不需要请求体。
- **SSE**：`events` 返回 `text/event-stream`，先发送最近缓存事件或当前状态快照，随后转发 Redis 事件；空闲时约每 15 秒发心跳注释帧。缓存事件可能本身就是终态，因此首帧不一定名为 snapshot。订阅同样需要鉴权，前端须采用能携带令牌的连接方式。
- **常见状态码**：201 创建成功；202 任务已受理；204 成功且无响应体；401 未登录/令牌无效或登录失败；404 资源不存在；409 状态或版本冲突；422 输入/结构校验失败；503 队列或模型配置不可用。具体以各函数为准。

## 全部接口

表中列出完整路径；`{project_id}`、`{slide_id}`、`{source_id}` 是 UUID，`{block_id}` 是内容块字符串 ID。

### 健康检查（1 个）

实现：[v1/health.py](v1/health.py)。

| 方法 | 完整路径 | 用途 | 主要输入 / 条件 | 返回 / 行为 |
| --- | --- | --- | --- | --- |
| GET | `/api/v1/health` | 探测 API、数据库和 Redis 状态（`health`） | 无 | 返回 HealthResponse；依赖故障用 down 字段表示，HTTP 仍为 200 |

### 用户认证（3 个）

实现：[v1/auth.py](v1/auth.py)。

| 方法 | 完整路径 | 用途 | 主要输入 / 条件 | 返回 / 行为 |
| --- | --- | --- | --- | --- |
| POST | `/api/v1/auth/register` | 注册账号并签发登录令牌（`register`） | RegisterRequest：email、password | 返回 TokenResponse（令牌和用户）；邮箱重复返回 409 |
| POST | `/api/v1/auth/login` | 校验邮箱密码并登录（`login`） | LoginRequest：email、password | 返回 TokenResponse；凭证错误返回 401 |
| GET | `/api/v1/auth/me` | 查询当前登录用户（`me`） | `Authorization: Bearer <token>` | 返回 UserPublic，不包含密码哈希 |

### 设计资源与内置样例（5 个）

实现：[v1/design.py](v1/design.py)。

| 方法 | 完整路径 | 用途 | 主要输入 / 条件 | 返回 / 行为 |
| --- | --- | --- | --- | --- |
| GET | `/api/v1/design/layouts` | 列出系统预设布局及槽位定义（`list_layouts`） | 无 | 返回 Layout 列表，供前端选择布局和理解槽位类型 |
| GET | `/api/v1/design/themes` | 列出系统预设主题（`list_themes`） | 无 | 返回 Theme 列表，包含主题颜色、字体等设计配置 |
| GET | `/api/v1/design/sample-deck` | 读取内置示例 PPT 的结构化内容（`get_sample_deck`） | 可选查询参数 theme_id | 返回 Deck；指定主题时替换主题标识，不修改样例内容 |
| GET | `/api/v1/design/sample-deck/issues` | 检查内置示例 PPT 的内容结构（`get_sample_deck_issues`） | 无 | 返回 StructureIssue 列表，用于开发验证 |
| GET | `/api/v1/design/sample-deck/pptx` | 直接渲染并下载示例 PPTX（`export_sample_deck`） | 可选查询参数 theme_id | 返回 PPTX 文件流，不依赖用户项目 |

### 图片资源（1 个）

实现：[v1/media.py](v1/media.py)。

| 方法 | 完整路径 | 用途 | 主要输入 / 条件 | 返回 / 行为 |
| --- | --- | --- | --- | --- |
| GET | `/api/v1/media/{key:path}` | 读取已存储的图片资源（`get_media`） | 路径 key（可含斜杠，必须以 media/ 开头） | 返回图片二进制及长期缓存头；此接口不要求登录 |

### 项目与输入材料（9 个）

实现：[v1/projects.py](v1/projects.py)。

| 方法 | 完整路径 | 用途 | 主要输入 / 条件 | 返回 / 行为 |
| --- | --- | --- | --- | --- |
| POST | `/api/v1/projects` | 创建当前用户的 PPT 项目（`create_project`） | ProjectCreate：标题、受众、语气、页数、主题、布局模式、内容密度 | 返回 ProjectDetail（201）；此步骤不调用 AI |
| GET | `/api/v1/projects` | 列出当前用户的项目（`list_projects`） | 无请求体 | 返回 ProjectPublic 列表，按更新时间倒序 |
| GET | `/api/v1/projects/{project_id}` | 读取项目详情和输入材料（`get_project`） | 路径 project_id | 返回 ProjectDetail；不存在或不属于当前用户时返回 404 |
| PATCH | `/api/v1/projects/{project_id}` | 修改项目生成参数（`update_project`） | ProjectUpdate：只提交需要修改的字段 | 返回 ProjectDetail；大纲已确认时拒绝修改，换主题时清空旧覆盖 |
| PATCH | `/api/v1/projects/{project_id}/theme` | 修改项目主题预设或局部样式覆盖（`update_project_theme`） | ProjectThemeUpdate：theme_id、overrides | 返回 ProjectDetail 并刷新就绪页告警；大纲确认后仍允许调用 |
| DELETE | `/api/v1/projects/{project_id}` | 删除当前用户的项目记录（`remove_project`） | 路径 project_id | 成功返回 204，无响应体 |
| POST | `/api/v1/projects/{project_id}/sources` | 向项目添加主题或文本材料（`create_text_source`） | TextSourceCreate：kind=topic/text、content | 返回 SourcePublic（201）；大纲确认后须先取消确认 |
| POST | `/api/v1/projects/{project_id}/sources/upload` | 上传并解析项目文档材料（`upload_source`） | multipart/form-data：file | 返回 SourcePublic（201），包含解析分段和警告；不合规文件返回 422 |
| DELETE | `/api/v1/projects/{project_id}/sources/{source_id}` | 删除项目中的一份输入材料（`remove_source`） | 路径 source_id | 成功返回 204；大纲确认后须先取消确认 |

### 大纲（6 个）

实现：[v1/outlines.py](v1/outlines.py)。

| 方法 | 完整路径 | 用途 | 主要输入 / 条件 | 返回 / 行为 |
| --- | --- | --- | --- | --- |
| GET | `/api/v1/projects/{project_id}/outline` | 读取项目当前大纲（`get_outline`） | 路径 project_id | 返回 OutlinePublic（状态、页面、版本等）；尚无大纲返回 404 |
| POST | `/api/v1/projects/{project_id}/outline/generate` | 提交大纲生成任务（`generate_outline`） | 项目须有非空材料，且大纲未确认、未在生成 | 返回 OutlineGenerateAccepted（202，含 job_id）；实际生成由 worker 执行 |
| PATCH | `/api/v1/projects/{project_id}/outline` | 保存人工编辑的大纲草稿（`update_outline`） | OutlineUpdate：revision、完整 pages 列表 | 返回新版本 OutlinePublic；校验草稿状态、版本、布局和目标页数 |
| POST | `/api/v1/projects/{project_id}/outline/confirm` | 确认大纲并允许生成页面（`confirm_outline`） | OutlineRevisionRequest：revision | 校验输入指纹及页数后返回 confirmed 大纲，项目变为 outline_ready |
| POST | `/api/v1/projects/{project_id}/outline/unconfirm` | 取消大纲确认，恢复修改材料和参数（`unconfirm_outline`） | OutlineRevisionRequest：revision | 返回 draft 大纲，项目状态改回 draft |
| GET | `/api/v1/projects/{project_id}/outline/events` | 订阅大纲生成进度（`stream_outline_events`） | GET 长连接，无请求体 | 返回 SSE 事件流：当前状态及后续进度，completed/failed 后结束 |

### 整份 PPT 与导出（3 个）

实现：[v1/deck/export.py](v1/deck/export.py)。

| 方法 | 完整路径 | 用途 | 主要输入 / 条件 | 返回 / 行为 |
| --- | --- | --- | --- | --- |
| GET | `/api/v1/projects/{project_id}/deck` | 读取整份 PPT 的页面内容和生成统计（`get_deck`） | 路径 project_id | 返回 DeckPublic：slides、status、total、ready、failed 等 |
| GET | `/api/v1/projects/{project_id}/deck/quality` | 获取导出前质量检查报告（`get_deck_quality`） | 无请求体 | 返回 ExportCheckReport，包含问题分级和 export_allowed |
| GET | `/api/v1/projects/{project_id}/deck/export` | 检查、渲染、回读验证并下载项目 PPTX（`export_deck`） | 所有页面须为 ready，且通过导出质量检查 | 返回 PPTX 文件流；状态或质量不满足时返回 409，回读不通过返回 422 |

### 页面生成与进度（4 个）

实现：[v1/deck/generation.py](v1/deck/generation.py)。

| 方法 | 完整路径 | 用途 | 主要输入 / 条件 | 返回 / 行为 |
| --- | --- | --- | --- | --- |
| POST | `/api/v1/projects/{project_id}/deck/generate` | 提交整份 PPT 的页面生成任务（`generate_deck`） | DeckGenerateRequest：regenerate_all（默认 false）；须先确认大纲 | 返回 DeckGenerateAccepted（202）；默认处理待生成页，true 时整份重做 |
| POST | `/api/v1/projects/{project_id}/deck/slides/{slide_id}/retry` | 重新生成指定页面（`retry_slide`） | 路径 slide_id；须先确认大纲，目标页不能正在生成 | 返回 DeckGenerateAccepted（202）；目标页重置后交给同一生成 worker |
| POST | `/api/v1/projects/{project_id}/deck/cancel` | 请求停止当前项目的页面生成（`cancel_deck`） | 项目当前须处于 generating | 写入取消标记并返回 202；由 worker 后续响应，不代表立即停止 |
| GET | `/api/v1/projects/{project_id}/deck/events` | 订阅页面生成进度（`stream_deck_events`） | GET 长连接，无请求体 | 返回 SSE 事件流，包含完成数等；completed/cancelled/failed 后结束 |

### 整页管理（4 个）

实现：[v1/deck/pages.py](v1/deck/pages.py)。

| 方法 | 完整路径 | 用途 | 主要输入 / 条件 | 返回 / 行为 |
| --- | --- | --- | --- | --- |
| PUT | `/api/v1/projects/{project_id}/deck/slides/order` | 保存整份 PPT 的页面顺序（`reorder_slides`） | SlideOrderRequest：完整且不重复的 slide_ids | 返回排序后的 SlidePublic 列表；生成期间拒绝操作 |
| POST | `/api/v1/projects/{project_id}/deck/slides` | 插入可立即编辑的空白页（`insert_slide`） | SlideInsertRequest：可选 after_slide_id，不传则追加末尾 | 返回 DeckPageResult（201），含更新后的 deck 和新页 ID；不调用 AI |
| POST | `/api/v1/projects/{project_id}/deck/slides/{slide_id}/duplicate` | 在原页后复制一张页面（`duplicate_slide`） | 路径 slide_id | 返回 DeckPageResult（201）；复制内容并更新关联大纲、页数 |
| DELETE | `/api/v1/projects/{project_id}/deck/slides/{slide_id}` | 删除一张页面（`delete_slide`） | 路径 slide_id | 返回 DeckPageResult，slide_id 为建议聚焦的相邻页；至少保留一页 |

### 内容块编辑（5 个）

实现：[v1/deck/blocks.py](v1/deck/blocks.py)。

| 方法 | 完整路径 | 用途 | 主要输入 / 条件 | 返回 / 行为 |
| --- | --- | --- | --- | --- |
| PUT | `/api/v1/projects/{project_id}/deck/slides/{slide_id}/blocks/{block_id}/image` | 用上传图片替换指定图片块（`replace_slide_image`） | multipart/form-data：file、revision | 返回 SlidePublic；图片校验后存储，标记为 upload 并锁定，防止 AI 覆盖 |
| PATCH | `/api/v1/projects/{project_id}/deck/slides/{slide_id}/blocks/{block_id}` | 保存人工修改的内容块（`update_slide_block`） | BlockUpdate：revision、type 及该类型内容字段 | 返回 SlidePublic；支持文字、列表、KPI、图表、卡片、提示、表格，并锁定该块 |
| PATCH | `/api/v1/projects/{project_id}/deck/slides/{slide_id}/blocks/{block_id}/style` | 修改内容块的元素样式覆盖（`update_slide_block_style`） | BlockStyleUpdate：revision、style；null 或空样式用于清除覆盖 | 返回 SlidePublic；不因改样式锁定内容，图表暂不支持此接口 |
| POST | `/api/v1/projects/{project_id}/deck/slides/{slide_id}/blocks` | 在灵活布局中新增内容块（`create_slide_block`） | BlockCreateRequest：revision、type、parent_id、index | 同时插入默认内容和布局叶子，返回 SlidePublic；仅支持 flex 页 |
| DELETE | `/api/v1/projects/{project_id}/deck/slides/{slide_id}/blocks/{block_id}` | 从灵活布局中删除内容块（`delete_slide_block`） | BlockDeleteRequest：revision（DELETE 也有 JSON 请求体） | 同时删除内容与布局叶子并清理空容器，返回 SlidePublic；至少保留一个块 |

### 布局编辑（7 个）

实现：[v1/deck/layout.py](v1/deck/layout.py)。

| 方法 | 完整路径 | 用途 | 主要输入 / 条件 | 返回 / 行为 |
| --- | --- | --- | --- | --- |
| PUT | `/api/v1/projects/{project_id}/deck/slides/{slide_id}/flex-layout` | 保存灵活布局树（`update_flex_layout`） | FlexLayoutUpdateRequest：revision、layout_tree | 返回 SlidePublic；校验现有内容块都放入树中，且没有引用未知块 |
| PUT | `/api/v1/projects/{project_id}/deck/slides/{slide_id}/flex-state` | 一次保存整页内容与灵活布局，供撤销或重做（`update_flex_state`） | FlexStateUpdateRequest：revision、blocks、layout_tree | 原子提交两部分并返回 SlidePublic；内容块不能为空，且须为 flex 页 |
| POST | `/api/v1/projects/{project_id}/deck/slides/{slide_id}/relayout` | 为灵活布局页生成重新排版候选（`propose_relayout`） | RelayoutRequest：revision | 返回 RelayoutProposalPublic；结合模型与规则候选，最多三套，暂不保存 |
| POST | `/api/v1/projects/{project_id}/deck/slides/{slide_id}/relayout/apply` | 应用用户选中的重新排版方案（`apply_relayout`） | RelayoutApplyRequest：revision、layout_tree | 校验布局树后保存，返回 SlidePublic；不会重新生成文字内容 |
| POST | `/api/v1/projects/{project_id}/deck/slides/{slide_id}/unlock-flex` | 把固定布局页转换为可自由编辑的灵活布局（`unlock_flex`） | UnlockFlexRequest：revision | 按原槽位构建布局树并设为 flex，返回 SlidePublic；已经解锁则返回 409 |
| GET | `/api/v1/projects/{project_id}/deck/slides/{slide_id}/layouts` | 列出当前页可切换的预设布局及兼容性（`list_slide_layouts`） | 路径 slide_id | 返回 LayoutCandidatePublic 列表，包括 compatible、reason、current |
| PUT | `/api/v1/projects/{project_id}/deck/slides/{slide_id}/layout` | 将当前页切换到兼容的预设布局（`switch_slide_layout`） | LayoutSwitchRequest：revision、layout_id | 重新映射块的 slot_id，返回 SlidePublic；保留块内容和 locked 标记 |

### AI 页面编辑（2 个）

实现：[v1/deck/ai_edit.py](v1/deck/ai_edit.py)。

| 方法 | 完整路径 | 用途 | 主要输入 / 条件 | 返回 / 行为 |
| --- | --- | --- | --- | --- |
| POST | `/api/v1/projects/{project_id}/deck/slides/{slide_id}/ai-edit` | 根据自然语言生成页面修改建议（`propose_slide_ai_edit`） | AiEditRequest：revision、instruction、可选 history | 返回 operations、discarded、warnings；暂不保存，固定布局仅改内容，flex 支持结构操作 |
| POST | `/api/v1/projects/{project_id}/deck/slides/{slide_id}/ai-edit/apply` | 应用或撤回一条 AI 编辑操作（`apply_slide_ai_edit`） | AiEditApplyRequest：revision、op、block_id、side 及操作内容 | 返回 SlidePublic；支持 replace/add/delete/change_type，结构操作须为 flex 页 |

## 不直接暴露接口的文件

| 文件 | 职责 |
| --- | --- |
| `__init__.py` | API 包入口，本身不注册接口。 |
| `v1/__init__.py` | 汇总各业务 router，统一 `/api/v1` 前缀。 |
| `v1/deck/__init__.py` | 汇总 deck 子路由，保留正确匹配顺序。 |
| `deps.py` | `get_queue()` 提供 ARQ 队列连接；`get_current_user()` 校验 Bearer 令牌并查询用户。 |
| `sse.py` | `event_stream_response()` 封装事件首帧、Redis 订阅、心跳、终态结束及连接清理。 |
| `v1/deck/_shared.py` | `_ensure_editable()` 校验生成状态和版本；`_require_flex_tree()` 要求灵活布局；`_commit_slide_edit()` 刷新问题、递增版本并保存。 |

## 阅读代码时容易混淆的地方

- `design/layouts` 返回系统布局定义；单页 `layouts` 返回该页与各预设布局的兼容性；`relayout` 为 flex 页计算候选布局树。
- 人工改内容和换图会把块标为 `locked`，AI 内容替换会过滤受保护块；只改样式不会主动锁定内容。单页重做和整份重做属于重新生成流程，应与局部 AI 修改区分。
- AI 的 `ai-edit` 返回修改建议，不写入页面；`ai-edit/apply` 每次处理一条操作。`side=after` 表示应用操作，`side=before` 用于恢复结构操作；replace 使用请求中的替换补丁。
- `flex-layout` 只写布局树；`flex-state` 一次写 blocks 与布局树，用于整页撤销/重做。两个部分需相互对应。
- 插入、复制、删除页面会通过 `services/deck_pages.py` 同步页面记录、大纲页和项目目标页数；排序接口在当前实现中修改 Slide 的 position 与 revision。
- 项目创建页数范围为 5～20；编辑器内整页增删允许保留 1～40 页。文档上传支持的扩展名以 `ingest/registry.py` 为准。
- 图片路径形如 `/api/v1/media/media/<用户ID>/<项目ID>/<随机文件名>`，第一个 media 是路由前缀，第二个属于存储 key；此公开接口不能读取 uploads 下的原始文档。
- `health` 的 `status=ok` 表示接口能响应，数据库和 Redis 要分别看对应字段；此接口不检查 worker 心跳。
- `deck/export` 按“全部页面就绪 → 质量检查 → 渲染 → 回读验证”执行，通过后才返回文件；`design/sample-deck/pptx` 是单独的内置样例渲染路径。

请求和响应字段的完整定义见 `backend/app/schemas/auth.py`、`project.py`、`outline.py`、`deck.py`，内容块与布局结构见 `backend/app/domain/`。本文按本地源码整理，不代表已核验服务器当前版本。

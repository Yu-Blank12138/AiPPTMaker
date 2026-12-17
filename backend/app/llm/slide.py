from __future__ import annotations

import json
import re

from langchain_core.language_models.chat_models import BaseChatModel
from pydantic import ValidationError

from app.domain.content import Slide
from app.domain.content_density import density_prompt_block
from app.domain.flex_layout import iter_leaf_block_ids
from app.domain.flex_normalize import normalize
from app.domain.flex_presets import BlockRef, seed_layout_for_blocks
from app.domain.flex_vacancy import FlexVacancy
from app.domain.layout import Layout, Slot, get_layout
from app.domain.outline import WebSource
from app.domain.slide_draft import FlexSlideDraft, SlideDraft
from app.domain.theme import Theme
from app.llm.base import FlexVacancyRepairDraft, SlideGenerationInput
from app.llm.client import StructuredChatClient
from app.llm.errors import InvalidModelOutputError, InvalidSlideOutputError
from app.llm.search_tools import WebSearchClient, requires_web_research


class DeepSeekSlideGenerator:
    """把一页大纲展开成填进布局槽位的正文内容。

    槽位与容量上限直接写进提示词：布局是硬约束，与其事后裁剪
    模型写超的内容，不如一开始就把可用空间告诉它。
    """

    def __init__(
        self,
        *,
        model: BaseChatModel | None = None,
        api_key: str = "",
        chat: StructuredChatClient | None = None,
        search: WebSearchClient | None = None,
    ) -> None:
        if chat is not None:
            self._chat = chat
        elif model is not None:
            self._chat = StructuredChatClient(model=model, api_key=api_key, search=search)
        else:
            raise TypeError("需要 model 或 chat")

    async def generate(self, payload: SlideGenerationInput) -> SlideDraft | FlexSlideDraft:
        if payload.layout_mode == "flex":
            return await self._generate_flex(payload)
        return await self._generate_fixed(payload)

    async def _generate_fixed(self, payload: SlideGenerationInput) -> SlideDraft:
        layout = get_layout(payload.layout_id)
        try:
            draft, sources = await self._chat.complete_with_tools(
                SlideDraft,
                system=self._system_prompt(layout),
                user=self._user_prompt(payload, layout),
                purpose="生成页面内容",
                sources=payload.web_sources,
                require_search=self._requires_search(payload),
            )
        except (InvalidModelOutputError, ValidationError) as error:
            raise InvalidSlideOutputError("模型返回的页面 JSON 不符合约定结构") from error

        draft = _move_visible_citations_to_notes(draft)
        self._validate_draft(draft, layout)
        return self._with_sources(draft, sources)

    async def _generate_flex(self, payload: SlideGenerationInput) -> FlexSlideDraft:
        try:
            draft, sources = await self._chat.complete_with_tools(
                FlexSlideDraft,
                system=self._flex_system_prompt(payload),
                user=self._flex_user_prompt(payload),
                purpose="生成灵活布局页面",
                sources=payload.web_sources,
                require_search=self._requires_search(payload),
            )
        except (InvalidModelOutputError, ValidationError) as error:
            raise InvalidSlideOutputError("模型返回的灵活布局 JSON 不符合约定结构") from error

        draft = _move_visible_citations_to_notes(draft)
        return self._with_sources(self._finalize_flex_draft(draft, payload), sources)

    async def repair_flex_vacancy(
        self,
        payload: SlideGenerationInput,
        slide: Slide,
        vacancy: FlexVacancy,
        *,
        theme: Theme,
    ) -> FlexVacancyRepairDraft:
        """只决定是否对局部空位补一个块，不重写整页。"""
        allowed_types = vacancy.allowed_block_types(allow_callout=payload.allow_callout)
        blocks = []
        for block in slide.blocks:
            data = block.model_dump(mode="json", exclude={"style"})
            if block.type == "image":
                data.pop("url", None)
                data.pop("credit", None)
            blocks.append(data)
        body = {
            "page": {
                "title": payload.page_title,
                "objective": payload.objective,
                "key_points": payload.key_points,
                "role": payload.page_role,
                "content_density": payload.content_density,
            },
            "theme": {
                "id": theme.id,
                "name": theme.name,
                "description": theme.description,
            },
            "current_blocks": blocks,
            "local_vacancy": {
                "spacer_id": vacancy.spacer_id,
                "target_parent_id": vacancy.target_parent_id,
                "x_pt": round(vacancy.rect.x * 960, 2),
                "y_pt": round(vacancy.rect.y * 540, 2),
                "width_pt": round(vacancy.width_pt, 2),
                "height_pt": round(vacancy.height_pt, 2),
                "remaining_block_ids": list(vacancy.remaining_block_ids),
            },
            "allowed_block_types": allowed_types,
            "max_visible_characters": vacancy.max_visible_characters,
            "source_material": [
                {"ref": section.ref, "heading": section.heading, "text": section.text}
                for section in payload.sections
            ],
        }
        return await self._chat.complete(
            FlexVacancyRepairDraft,
            system=(
                "你是 PPT 局部内容补充助手。当前页已经完成容量适配和重新排版。"
                "local_vacancy 是程序根据最终布局测得的真实可用区域，不是被删块原来的尺寸。"
                "你不得重写整页、不得修改现有块、不得输出布局树。\n"
                "只能在两个动作中选一个：keep_blank 保留留白；insert_block 补充一个内容块。\n"
                "留白本身是合法设计；只有来源材料中存在支撑页面主旨、且当前页尚未表达的"
                "重要信息时才补充。不得重复当前块，不得编造数字或事实。\n"
                "遵守区域所属分组的用途和空间限制；不能清楚放下就保留留白，"
                "不得要求缩字号、挤压或移动现有内容。\n"
                "block.type 只能使用 allowed_block_types；id 写 supplement；"
                "semantic_role 只能是 evidence/explanation/example/context；"
                "importance 应与对主旨的贡献相符。可见文字总量不得超过 max_visible_characters。\n"
                "若 image 在允许类型中，可以用一个图片块辅助理解本页主旨，"
                "不得仅为填空而配图，不得重复已有图片。图片与文字块二选一。"
                "image 只提供清晰具体的 alt 画面描述，不生成网址或来源；"
                "实际图片由后续流程获取。具体人物、文物、史料应描述为可检索的真实对象，"
                "不能把想象画面当作史实证据。\n"
                "只输出 JSON，reason 用一句中文说明选择原因；keep_blank 时 block=null，"
                "insert_block 时提供一个完整块。最终尺寸、重叠与溢出由程序验收。\n"
                "来源、引用、网址不得写进可见块。若不能确保内容有价值且简短，选 keep_blank。"
            ),
            user=json.dumps(body, ensure_ascii=False),
            purpose="修复页面局部空位",
        )

    @staticmethod
    def _requires_search(payload: SlideGenerationInput) -> bool:
        return requires_web_research(
            payload.deck_title + " " + payload.page_title,
            has_material=any(s.text.strip() and s.locator != "主题" for s in payload.sections),
        )

    @staticmethod
    def _with_sources[T: SlideDraft | FlexSlideDraft](draft: T, sources: list[WebSource]) -> T:
        if not sources:
            return draft
        citations = "\n".join(
            f"- {s.title}：{s.url}（检索时间：{s.retrieved_at}）" for s in sources
        )
        return draft.model_copy(
            update={"speaker_notes": (draft.speaker_notes or "") + "\n\n网页来源：\n" + citations}
        )

    def _finalize_flex_draft(
        self, draft: FlexSlideDraft, payload: SlideGenerationInput
    ) -> FlexSlideDraft:
        """规范化布局树并校验叶子与块 id；不一致或规范化异常时回退为预设种子树。"""
        block_ids = {block.id for block in draft.blocks}
        if len(block_ids) != len(draft.blocks):
            raise InvalidSlideOutputError("内容块 id 重复")

        def with_seeded_tree() -> FlexSlideDraft:
            refs = [BlockRef(id=block.id, type=block.type) for block in draft.blocks]
            seeded = seed_layout_for_blocks(
                refs,
                page_role=payload.page_role,
                key_points=list(payload.key_points),
            )
            return draft.model_copy(update={"layout_tree": seeded})

        try:
            # normalize 是纯变换，无稳定领域异常类型；宽捕获以保留「树异常 → 种子」降级
            tree = normalize(draft.layout_tree)
        except Exception:
            return with_seeded_tree()

        leaf_ids = set(iter_leaf_block_ids(tree))
        if leaf_ids != block_ids:
            return with_seeded_tree()
        return draft.model_copy(update={"layout_tree": tree})

    def _system_prompt(self, layout: Layout) -> str:
        return (
            "你是 PPT 正文撰写助手。可调用搜索工具，最终通过结构化响应提交页面。\n"
            'result 结构必须为：{"blocks":[...],"speaker_notes":"..."}\n'
            "blocks 中每个元素都必须带 slot_id 与 type，并按类型提供对应字段：\n"
            '- text: {"slot_id":"title","type":"text","text":"..."}\n'
            '- bullets: {"slot_id":"body","type":"bullets","items":["...","..."]}\n'
            '- image: {"slot_id":"visual","type":"image","alt":"这张图应该表达什么"}\n'
            '- kpi: {"slot_id":"kpi_1","type":"kpi","value":"37%","label":"...","note":"..."}\n'
            '- table: {"slot_id":"body","type":"table","header":["..."],"rows":[["..."]]}\n'
            '- chart: {"slot_id":"visual","type":"chart","chart_type":"bar",'
            '"categories":["..."],"series":[{"name":"...","values":[1,2]}],"unit":"%"}\n'
            '- cards: {"slot_id":"body","type":"cards",'
            '"items":[{"title":"...","desc":"...","icon":"💡"}]}\n'
            '- callout: {"slot_id":"note","type":"callout","text":"...","icon":null,'
            '"variant":"note"}\n'
            "硬性约束：\n"
            "1. 只能使用下面列出的 slot_id，每个槽位最多出现一次，必填槽位不得缺失。\n"
            "2. 每个槽位只能使用它声明接受的 type。\n"
            "3. 严格遵守每个槽位的字数与条目上限；在上限内尽量写满支撑细节，贴近容量中上沿。\n"
            "4. 正文使用中文，写具体结论与事实，不写「本页介绍……」这类空话。\n"
            "5. 数字必须来自给定来源，缺少数据时不要编造，改用文字表述。\n"
            "6. speaker_notes 用 2–3 句话给出讲稿提示；所有引用、出处和来源说明只写在"
            " speaker_notes，禁止写入任何可见 blocks 字段。\n"
            "7. callout 只用于结论、提醒或注解，不得用于来源和出处。\n"
            f"本页布局为 {layout.id}（{layout.name}）：{layout.usage}"
        )

    def _flex_system_prompt(self, payload: SlideGenerationInput) -> str:
        return _FLEX_SYSTEM_PROMPT + _page_directives(payload)

    def _user_prompt(self, payload: SlideGenerationInput, layout: Layout) -> str:
        body = {
            "deck_title": payload.deck_title,
            "audience": payload.audience,
            "tone": payload.tone,
            "content_density": payload.content_density,
            "page_role": payload.page_role,
            "page": {
                "position": payload.position,
                "total_pages": payload.total_pages,
                "title": payload.page_title,
                "objective": payload.objective,
                "key_points": payload.key_points,
            },
            "neighbor_titles": payload.neighbor_titles,
            "slots": [_slot_spec(slot) for slot in layout.slots],
            "sections": [
                {"ref": s.ref, "heading": s.heading, "text": s.text} for s in payload.sections
            ],
        }
        prompt = (
            "请为以下页面生成正文 JSON。\n"
            f"{density_prompt_block(payload.content_density, payload.page_role)}\n"
            f"{json.dumps(body, ensure_ascii=False)}"
        )
        if payload.issues:
            prompt += (
                "\n上一次生成存在以下问题，请只修正这些问题并保持其余内容稳定："
                "若问题是内容过瘦或空话，请充实到密度带，勿超槽位上限；"
                "不要为消除溢出而删光支撑细节。\n"
                + "\n".join(f"- {issue}" for issue in payload.issues)
            )
        return prompt

    def _flex_user_prompt(self, payload: SlideGenerationInput) -> str:
        body = {
            "deck_title": payload.deck_title,
            "audience": payload.audience,
            "tone": payload.tone,
            "content_density": payload.content_density,
            "page_role": payload.page_role,
            "page": {
                "position": payload.position,
                "total_pages": payload.total_pages,
                "title": payload.page_title,
                "objective": payload.objective,
                "key_points": payload.key_points,
            },
            "neighbor_titles": payload.neighbor_titles,
            "hint_layout_id": payload.layout_id,
            "visual": payload.visual_hint,
            "sections": [
                {"ref": s.ref, "heading": s.heading, "text": s.text} for s in payload.sections
            ],
        }
        prompt = (
            "请为以下页面生成灵活布局正文 JSON（blocks + layout_tree）。\n"
            f"{density_prompt_block(payload.content_density, payload.page_role)}\n"
            f"{json.dumps(body, ensure_ascii=False)}"
        )
        if payload.issues:
            prompt += (
                "\n上一次生成存在以下问题，请只修正这些问题并保持其余内容稳定："
                "若问题是内容过瘦或空话，请充实到密度带并保持多块结构；"
                "不要为消除溢出而合并/删掉内容块。\n"
                + "\n".join(f"- {issue}" for issue in payload.issues)
            )
        return prompt

    def _validate_draft(self, draft: SlideDraft, layout: Layout) -> None:
        # 结构性错误在这里就拦掉，避免把非法槽位写进数据库再靠渲染兜底
        seen: set[str] = set()
        for block in draft.blocks:
            slot = layout.slot_by_id(block.slot_id)
            if slot is None:
                raise InvalidSlideOutputError(f"布局 {layout.id} 不存在槽位 {block.slot_id}")
            if block.slot_id in seen:
                raise InvalidSlideOutputError(f"槽位 {block.slot_id} 被重复填充")
            if block.type not in slot.accepts:
                raise InvalidSlideOutputError(
                    f"槽位 {slot.id} 只接受 {'、'.join(slot.accepts)}，实际为 {block.type}"
                )
            seen.add(block.slot_id)

        missing = [slot.id for slot in layout.slots if slot.required and slot.id not in seen]
        if missing:
            raise InvalidSlideOutputError(f"必填槽位缺少内容：{'、'.join(missing)}")


_FLEX_SYSTEM_PROMPT = (
    "你是 PPT 正文与灵活排版助手。可调用搜索工具，最终通过结构化响应提交页面。\n"
    'result 结构必须为：{"blocks":[...],"layout_tree":{...},"speaker_notes":"..."}\n'
    "blocks 使用本地 id（如 b1、title、body），每个元素都必须带 id、type、"
    "semantic_role 与 importance。semantic_role 只能是 title/thesis/evidence/"
    "explanation/example/context/decoration；importance 为 0–100 整数，表示该块对"
    "本页主旨的贡献，不表示视觉大小。示例：\n"
    '- text: {"id":"title","type":"text","semantic_role":"title",'
    '"importance":100,"text":"..."}\n'
    '- bullets: {"id":"body","type":"bullets","semantic_role":"evidence",'
    '"importance":82,"items":["...","..."]}\n'
    '- image: {"id":"visual","type":"image","semantic_role":"evidence",'
    '"importance":75,"alt":"这张图应该表达什么"}\n'
    '- kpi: {"id":"kpi_1","type":"kpi","semantic_role":"evidence",'
    '"importance":88,"value":"37%","label":"...","note":"..."}\n'
    '- table: {"id":"table","type":"table","header":["..."],"rows":[["..."]]}\n'
    '- chart: {"id":"chart","type":"chart","chart_type":"bar",'
    '"categories":["..."],"series":[{"name":"...","values":[1,2]}],"unit":"%"}\n'
    '- cards: {"id":"cards","type":"cards",'
    '"items":[{"title":"...","desc":"...","icon":"💡"}]}\n'
    '- callout: {"id":"note","type":"callout","text":"...","icon":null,'
    '"variant":"note"}\n'
    "callout 是可见的强调注解，只写结论、行动建议或提醒，不得写来源和出处，"
    "用量以本页约束为准。cards 适合「小标题+描述」要点组。\n"
    "layout_tree 是嵌套的 row/column/block 树，不含坐标：\n"
    '- 容器: {"type":"row"|"column","id":"...","gap_pt":16,"grow":1,'
    '"ratios":[50,50],"children":[...]}\n'
    '- 叶子: {"type":"block","id":"leaf-xxx","block_id":"<对应 blocks[].id>",'
    '"grow":1,"text_style":"title"|"body"|"bullet"|null,"bleed":false}\n'
    "内容默认渲染在页面安全区内（四周留边）；bleed 只给封面/章节页贴边的整幅"
    "image/chart 使用，让它顶到画布边缘，文字块一律不得设 bleed。\n"
    "硬性约束：\n"
    "1. layout_tree 所有叶子的 block_id 必须与 blocks[].id 一一对应，不多不少。\n"
    "2. ratios 仅用于 row，且取值来自 {33,38,50,62,67}，两列之和应为 100。\n"
    "3. 嵌套深度不超过 3；同一 row 最多 4 个子节点。\n"
    "4. grow 建议在 0.25–4；标题类 text_style 用 title/subtitle，grow 宜偏小。\n"
    "5. 正文使用中文，写具体结论与事实；数字须来自给定来源。\n"
    "6. speaker_notes 用 2–3 句话给出讲稿提示；所有引用、出处和来源说明只写在"
    " speaker_notes，禁止写入 text、bullets、kpi、table、cards、callout 等可见块。\n"
    "7. 一页必须用多个内容块丰富表达（标题 + 要点 + KPI/图/表等），"
    "禁止只有一个大块；按用户给定的文字量档位与页型组织块数与组合。\n"
    "8. importance 必须拉开梯度：标题=100；直接表达本页主旨的 thesis=90–98；"
    "关键证据=75–89；解释=55–74；例子/背景=35–60；纯装饰=0–30。"
    "不要把所有块都标成高重要度。"
)


def _page_directives(payload: SlideGenerationInput) -> str:
    """逐页追加的硬约束。

    配图与版式骨架都是"整份看才成立"的节奏，各页并发生成时互相看不见，
    所以由编排层提前分配好、在这里落成本页不可商量的命令。
    """
    rules: list[str] = []
    if payload.visual_hint:
        rules.append(
            f"本页必须包含且仅包含一个 image 块，alt 严格写成「{payload.visual_hint}」，"
            "且不得设 bleed。"
        )
    if payload.skeleton_hint:
        rules.append(f"本页版式必须按此骨架组织：{payload.skeleton_hint}。")
    if not payload.allow_callout:
        rules.append("本页不得出现 callout 块；来源和出处只写入 speaker_notes。")
    else:
        rules.append(
            "本页最多使用一个 callout 块，且只能作为结论、提醒或注解；"
            "来源和出处只写入 speaker_notes。"
        )
    return "".join(f"\n{index}. {rule}" for index, rule in enumerate(rules, start=8))


_BRACKETED_CITATION_SUFFIX = re.compile(
    r"(?P<citation>"
    r"[（(]\s*(?:据(?!此)|(?:数据|资料|信息|参考)?(?:来源|出处)\s*[:：])"
    r"[^（）()]{1,300}[）)]"
    r"|[【\[]\s*(?:据(?!此)|(?:数据|资料|信息|参考)?(?:来源|出处)\s*[:：])"
    r"[^【】\[\]]{1,300}[】\]]"
    r")\s*$"
)
_DIRECT_CITATION = re.compile(
    r"^\s*(?:"
    r"(?:数据|资料|信息|参考)?(?:来源|出处)\s*[:：].+"
    r"|据(?!此).*(?:《[^》]+》|https?://|维基|百科|官网|报告|论文|文章|新闻|条目)"
    r")\s*$",
    re.IGNORECASE,
)


def _move_visible_citations_to_notes[T: SlideDraft | FlexSlideDraft](draft: T) -> T:
    """将模型误写进可见块尾部的出处移入演讲者备注。"""
    raw = draft.model_dump(mode="python")
    moved: list[str] = []

    def clean(value: str | None, *, required: bool = True) -> str | None:
        if value is None or not value.strip():
            return value
        current = value.strip()
        citations: list[str] = []
        while match := _BRACKETED_CITATION_SUFFIX.search(current):
            citations.insert(0, match.group("citation").strip())
            current = current[: match.start()].rstrip(" \t\r\n，,；;。")
        if _DIRECT_CITATION.fullmatch(current):
            citations.insert(0, current)
            current = ""
        if not citations:
            return value
        if required and not current:
            raise InvalidSlideOutputError("可见内容块不能只包含来源或出处")
        moved.extend(citations)
        return current or None

    for block in raw["blocks"]:
        block_type = block["type"]
        if block_type == "text":
            block["text"] = clean(block["text"])
        elif block_type == "bullets":
            cleaned_items = [clean(item) for item in block["items"]]
            block["items"] = [item for item in cleaned_items if item]
            if not block["items"]:
                raise InvalidSlideOutputError("要点块不能只包含来源或出处")
        elif block_type == "kpi":
            block["label"] = clean(block["label"])
            block["note"] = clean(block.get("note"), required=False)
        elif block_type == "table":
            block["header"] = [clean(cell) or "" for cell in block["header"]]
            block["rows"] = [
                [clean(cell, required=False) or "" for cell in row] for row in block["rows"]
            ]
        elif block_type == "cards":
            for item in block["items"]:
                item["title"] = clean(item["title"])
                item["desc"] = clean(item["desc"], required=False) or ""
        elif block_type == "callout":
            block["text"] = clean(block["text"])

    if moved:
        unique = list(dict.fromkeys(moved))
        source_notes = "\n".join(f"- {citation}" for citation in unique)
        current_notes = (raw.get("speaker_notes") or "").strip()
        raw["speaker_notes"] = (
            f"{current_notes}\n\n正文出处：\n{source_notes}"
            if current_notes
            else f"正文出处：\n{source_notes}"
        )
    return type(draft).model_validate(raw)


def _slot_spec(slot: Slot) -> dict:
    capacity = slot.capacity.model_dump(exclude_none=True)
    return {
        "slot_id": slot.id,
        "accepts": list(slot.accepts),
        "required": slot.required,
        "capacity": capacity,
    }

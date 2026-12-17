from __future__ import annotations

import logging
import uuid
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from app.domain.content import Slide
from app.domain.flex_capacity import (
    FlexCapacityResult,
    adapt_flex_slide_capacity,
    flex_overflowing_block_ids,
)
from app.domain.flex_vacancy import (
    detect_flex_vacancies,
    fill_flex_vacancy,
    rectangles_overlap,
)
from app.domain.quality import check_slide_richness, is_repair_worthy
from app.domain.slide_draft import (
    FlexSlideDraft,
    SlideDraft,
    draft_to_slide,
    flex_content_to_block,
    flex_draft_to_slide,
)
from app.domain.slide_geometry import placed_by_block_id
from app.domain.theme import Theme, resolve_theme
from app.domain.validation import StructureIssue, validate_slide
from app.llm.base import SlideGenerationInput, SlideGenerator
from app.llm.errors import InvalidSlideOutputError

# 只修一轮：结构 error 或过瘦/空话；溢出/容量 warning 不触发砍块重写。
# generate 节点内部由 Agent 完成工具调用与结构化输出；校验与条件修复留在 Graph。
MAX_REPAIR_ROUNDS = 1

MAX_SECTION_CHARS = 1_500
MAX_TOTAL_SOURCE_CHARS = 6_000

logger = logging.getLogger(__name__)


class SlideWorkflowState(TypedDict, total=False):
    input: SlideGenerationInput
    slide_id: str
    theme_id: str
    theme_overrides: dict[str, Any]
    draft: SlideDraft | FlexSlideDraft
    slide: Slide
    issues: list[StructureIssue]
    repairs: int


def prepare_slide_input(
    payload: SlideGenerationInput,
    *,
    max_total_chars: int = MAX_TOTAL_SOURCE_CHARS,
    max_section_chars: int = MAX_SECTION_CHARS,
) -> SlideGenerationInput:
    """裁剪单页可见的来源片段。

    单页只需要它引用到的少量证据，配额比大纲阶段小得多：
    上下文越短，模型越不容易把别页的内容混进来。
    """
    sections = []
    used = 0
    for section in payload.sections:
        text = " ".join(section.text.split())[:max_section_chars]
        if not text and not section.heading:
            continue
        remaining = max_total_chars - used
        if remaining <= 0:
            break
        text = text[:remaining]
        sections.append(section.model_copy(update={"text": text}))
        used += len(text)
    return payload.model_copy(update={"sections": sections})


def build_slide_workflow(generator: SlideGenerator):
    """编译「准备 → 生成 → 校验 →（必要时）修复」的单页工作流。

    校验放进图里而不是调用方，是为了让修复轮次能拿到结构问题，
    形成一个自纠正回路而不是简单的重试。
    """

    async def prepare(state: SlideWorkflowState) -> dict:
        return {"input": prepare_slide_input(state["input"]), "repairs": 0}

    async def generate(state: SlideWorkflowState) -> dict:
        draft = await generator.generate(state["input"])
        return {"draft": draft}

    async def check(state: SlideWorkflowState) -> dict:
        slide_id = uuid.UUID(state["slide_id"])
        draft = state["draft"]
        if isinstance(draft, FlexSlideDraft) or state["input"].layout_mode == "flex":
            if not isinstance(draft, FlexSlideDraft):
                raise InvalidSlideOutputError("灵活布局生成未返回 FlexSlideDraft")
            slide = flex_draft_to_slide(
                slide_id,
                draft,
                fallback_layout_id=state["input"].layout_id or "bullets",
            )
        else:
            if not isinstance(draft, SlideDraft):
                raise InvalidSlideOutputError("固定布局生成未返回 SlideDraft")
            slide = draft_to_slide(slide_id, state["input"].layout_id, draft)
        theme = resolve_theme(state.get("theme_id") or "ivory", state.get("theme_overrides"))
        payload = state["input"]
        # Flex 容量适配先定列宽/自然高度，再按需缩字号并移出低重要度块。
        # 适配器异常时会保留原页，容量问题不会升级为整页生成失败。
        if slide.layout_mode == "flex" and slide.layout_tree is not None:
            capacity = adapt_flex_slide_capacity(
                slide,
                theme=theme,
                content_density=payload.content_density,
                page_role=payload.page_role,
            )
            try:
                slide = await _repair_local_vacancies(
                    generator,
                    payload=payload,
                    capacity=capacity,
                    theme=theme,
                )
            except Exception:
                logger.exception("Flex vacancy evaluation failed; keeping fitted slide")
                slide = capacity.slide
        issues = validate_slide(slide, theme=theme)
        issues.extend(
            check_slide_richness(
                slide,
                content_density=payload.content_density,
                page_role=payload.page_role,
            )
        )
        return {
            "slide": slide,
            "issues": issues,
        }

    async def repair(state: SlideWorkflowState) -> dict:
        repairable = [issue for issue in state["issues"] if is_repair_worthy(issue)]
        messages = [_describe(issue) for issue in repairable]
        repaired = state["input"].model_copy(update={"issues": messages})
        return {"input": repaired, "repairs": state.get("repairs", 0) + 1}

    def route(state: SlideWorkflowState) -> str:
        if state.get("repairs", 0) >= MAX_REPAIR_ROUNDS:
            return END
        if any(is_repair_worthy(issue) for issue in state["issues"]):
            return "repair"
        return END

    graph = StateGraph(SlideWorkflowState)
    graph.add_node("prepare", prepare)
    graph.add_node("generate", generate)
    graph.add_node("check", check)
    graph.add_node("repair", repair)
    graph.add_edge(START, "prepare")
    graph.add_edge("prepare", "generate")
    graph.add_edge("generate", "check")
    graph.add_conditional_edges("check", route, {"repair": "repair", END: END})
    graph.add_edge("repair", "generate")
    return graph.compile()


async def run_slide_workflow(
    workflow,
    payload: SlideGenerationInput,
    slide_id: uuid.UUID,
    *,
    theme_id: str | None = None,
    theme_overrides: dict[str, Any] | None = None,
) -> tuple[Slide, list[StructureIssue]]:
    result = await workflow.ainvoke(
        {
            "input": payload,
            "slide_id": str(slide_id),
            "theme_id": theme_id or "ivory",
            "theme_overrides": theme_overrides or {},
        }
    )
    slide = result.get("slide")
    if not isinstance(slide, Slide):
        raise InvalidSlideOutputError("页面工作流未产出内容")
    return slide, list(result.get("issues") or [])


def _describe(issue: StructureIssue) -> str:
    scope = f"槽位 {issue.slot_id}" if issue.slot_id else "本页"
    return f"{scope}：{issue.message}"


async def _repair_local_vacancies(
    generator: SlideGenerator,
    *,
    payload: SlideGenerationInput,
    capacity: FlexCapacityResult,
    theme: Theme,
) -> Slide:
    """最终排版后按真实可用区域补块；不依赖删块数量，也不改变已有块几何。"""
    slide = capacity.slide
    repair = getattr(generator, "repair_flex_vacancy", None)
    if repair is None or slide.layout_tree is None:
        return slide
    if flex_overflowing_block_ids(slide, theme=theme):
        return slide
    visited: set[tuple[str, str]] = set()
    # 一页只评估面积最大的三个区域，避免复杂树产生过多模型请求。
    for _ in range(3):
        vacancies = [
            vacancy
            for vacancy in detect_flex_vacancies(slide, page_role=payload.page_role)
            if (vacancy.target_parent_id, vacancy.spacer_id) not in visited
        ]
        if not vacancies:
            break
        vacancy = vacancies[0]
        visited.add((vacancy.target_parent_id, vacancy.spacer_id))
        try:
            proposal = await repair(payload, slide, vacancy, theme=theme)
        except Exception:
            logger.exception(
                "Flex vacancy repair failed; keeping blank space: slide_id=%s parent_id=%s",
                slide.id,
                vacancy.target_parent_id,
            )
            continue
        if proposal.action != "insert_block" or proposal.block is None:
            continue
        if proposal.block.type not in vacancy.allowed_block_types(
            allow_callout=payload.allow_callout
        ):
            continue
        if proposal.block.semantic_role not in {"evidence", "explanation", "example", "context"}:
            continue
        block_id = f"{slide.id}-supplement-{uuid.uuid4().hex[:8]}"
        block = flex_content_to_block(block_id, proposal.block)
        if block.type == "image" and not 4 <= len(block.alt.strip()) <= 240:
            continue
        texts = _visible_texts(block.model_dump())
        if block.type != "image" and sum(map(len, texts)) > vacancy.max_visible_characters:
            continue
        existing = {
            text.strip().casefold()
            for current in slide.blocks
            for text in _visible_texts(current.model_dump())
        }
        if not texts or all(
            not text.strip() or text.strip().casefold() in existing for text in texts
        ):
            continue
        candidate = fill_flex_vacancy(slide, vacancy, block, theme=theme)
        if candidate is None:
            continue
        issues = validate_slide(candidate, theme=theme)
        if any(issue.severity == "error" for issue in issues):
            continue
        if flex_overflowing_block_ids(candidate, theme=theme):
            continue
        before = placed_by_block_id(slide)
        after = placed_by_block_id(candidate)
        if any(after.get(key) != placed for key, placed in before.items()):
            continue
        added = after[block_id].rect
        if any(rectangles_overlap(added, placed.rect) for placed in before.values()):
            continue
        if (
            added.x < vacancy.rect.x - 1e-8
            or added.y < vacancy.rect.y - 1e-8
            or added.right > vacancy.rect.right + 1e-8
            or added.bottom > vacancy.rect.bottom + 1e-8
        ):
            continue
        slide = candidate
        logger.info(
            "Flex vacancy filled: slide_id=%s spacer_id=%s type=%s",
            slide.id,
            vacancy.spacer_id,
            block.type,
        )
    return slide


def _visible_texts(data: dict) -> list[str]:
    texts = [
        data[key]
        for key in ("text", "value", "label", "note", "alt", "icon")
        if isinstance(data.get(key), str)
    ]
    for item in data.get("items", []):
        if isinstance(item, str):
            texts.append(item)
        elif isinstance(item, dict):
            texts.extend(
                item[key] for key in ("title", "desc", "icon") if isinstance(item.get(key), str)
            )
    return texts

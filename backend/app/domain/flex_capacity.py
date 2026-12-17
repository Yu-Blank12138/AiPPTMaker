"""Flex 页面容量适配：先缩字号，再按重要度移出低价值块。

本模块只在生成期运行，不改变 fixed 页，也不把容量问题升级为生成失败。
任何度量或布局异常都会返回原页，保证适配器自身不会阻断页面生成。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from app.domain.block_style import BlockStyle
from app.domain.content import Block, Slide
from app.domain.content_density import normalize_density, normalize_page_role
from app.domain.flex_fit import fit_tree_to_content
from app.domain.flex_layout import (
    FlexContainer,
    FlexLeaf,
    FlexNode,
    iter_leaf_block_ids,
)
from app.domain.flex_reflow import (
    compact_tree_to_content,
    content_height_pt,
    remove_fitted_block,
)
from app.domain.geometry import CANVAS_HEIGHT_PT, CANVAS_WIDTH_PT
from app.domain.slide_geometry import placed_by_block_id
from app.domain.theme import Theme
from app.domain.validation import validate_slide

logger = logging.getLogger(__name__)

_ROLE_FLOORS = {
    "title": 100,
    "thesis": 90,
    "evidence": 75,
    "explanation": 55,
    "example": 40,
    "context": 35,
    "decoration": 0,
}

_MIN_FONT_SCALE = {"concise": 0.96, "medium": 0.92, "detailed": 0.84}
_ABSOLUTE_MIN_FONT_SCALE = 0.75
_SCALE_STEP = 0.04


@dataclass(frozen=True)
class FlexCapacityResult:
    slide: Slide
    removed_block_ids: tuple[str, ...] = ()
    scaled_block_ids: tuple[str, ...] = ()
    used_safe_fallback: bool = False


def adapt_flex_slide_capacity(
    slide: Slide,
    *,
    theme: Theme,
    content_density: str | None,
    page_role: str | None,
) -> FlexCapacityResult:
    """让 flex 页在容量内尽量保留高价值信息，异常时原样降级。"""
    if slide.layout_mode != "flex" or slide.layout_tree is None:
        return FlexCapacityResult(slide=slide)

    original = slide
    try:
        current = _normalize_priorities(slide)
        density = normalize_density(content_density)
        role = normalize_page_role(page_role)
        removed: list[Block] = []

        min_scale = _MIN_FONT_SCALE[density]
        current = _fit_fonts(current, theme=theme, page_role=role, floor=min_scale)

        # 只有真实溢出才进入删块。候选优先限定在拥挤块所在的最小分支，
        # 并通过试排确认删除确实降低溢出，避免左侧文字过长却删掉右侧图片。
        while _overflowing_block_ids(current, theme=theme):
            trial = _best_improving_removal(
                current,
                theme=theme,
                page_role=role,
                floor=min_scale,
            )
            if trial is None:
                break
            candidate, updated = trial
            current = updated
            removed.append(candidate)

        used_safe_fallback = False
        if _overflowing_block_ids(current, theme=theme):
            # 最后只对未人工锁定、未手工设字号的块开放更低的安全比例。
            # 这条路径不删除主旨，且仍不把页面判为失败。
            updated = [
                _scale_block(block, floor=_ABSOLUTE_MIN_FONT_SCALE)
                if _can_auto_scale(block)
                else block
                for block in current.blocks
            ]
            current = _refit(
                current.model_copy(update={"blocks": updated}),
                theme=theme,
                page_role=role,
            )
            used_safe_fallback = True

        if removed:
            current = current.model_copy(
                update={"speaker_notes": _append_removed_to_notes(current.speaker_notes, removed)}
            )
        return FlexCapacityResult(
            slide=current,
            removed_block_ids=tuple(block.id for block in removed),
            scaled_block_ids=tuple(
                sorted(block.id for block in current.blocks if _current_scale(block) < 1)
            ),
            used_safe_fallback=used_safe_fallback,
        )
    except Exception:
        logger.exception("Flex capacity adaptation failed; keeping original slide")
        return FlexCapacityResult(slide=original, used_safe_fallback=True)


def _normalize_priorities(slide: Slide) -> Slide:
    assert slide.layout_tree is not None
    styles = _leaf_styles(slide.layout_tree)
    normalized: list[Block] = []
    for block in slide.blocks:
        role = block.semantic_role
        text_style = styles.get(block.id)
        if text_style in {"display", "title"}:
            role = "title"
        elif text_style == "subtitle" and role not in {"title", "thesis"}:
            role = "thesis"

        importance = max(block.importance, _ROLE_FLOORS[role])
        if role == "decoration":
            importance = min(importance, 30)
        normalized.append(
            block.model_copy(update={"semantic_role": role, "importance": importance})
        )
    return slide.model_copy(update={"blocks": normalized})


def _leaf_styles(node: FlexNode) -> dict[str, str | None]:
    if isinstance(node, FlexLeaf):
        return {node.block_id: node.text_style}
    result: dict[str, str | None] = {}
    for child in node.children:
        result.update(_leaf_styles(child))
    return result


def _refit(slide: Slide, *, theme: Theme, page_role: str) -> Slide:
    assert slide.layout_tree is not None
    if page_role in {"cover", "section"}:
        fitted = fit_tree_to_content(
            slide.layout_tree,
            slide.blocks,
            theme=theme,
            page_role=page_role,
        )
    else:
        fitted = compact_tree_to_content(slide.layout_tree, slide.blocks, theme=theme)
    return slide.model_copy(update={"layout_tree": fitted})


def refit_flex_slide(slide: Slide, *, theme: Theme, page_role: str) -> Slide:
    """在局部补块后按现有内容重算 flex 几何。"""
    if slide.layout_mode != "flex" or slide.layout_tree is None:
        return slide
    return _refit(slide, theme=theme, page_role=normalize_page_role(page_role))


def _fit_fonts(slide: Slide, *, theme: Theme, page_role: str, floor: float) -> Slide:
    # 删块后从主题字号重新评估，避免继续携带已不必要的缩小比例。
    blocks = [
        block.model_copy(update={"style": block.style.model_copy(update={"auto_font_scale": None})})
        if _can_auto_scale(block) and block.style is not None
        else block
        for block in slide.blocks
    ]
    current = _refit(slide.model_copy(update={"blocks": blocks}), theme=theme, page_role=page_role)
    for _ in range(7):
        overflowing = _overflowing_block_ids(current, theme=theme)
        updated = [
            _scale_block(block, floor=floor) if block.id in overflowing else block
            for block in current.blocks
        ]
        if updated == current.blocks:
            break
        current = _refit(
            current.model_copy(update={"blocks": updated}),
            theme=theme,
            page_role=page_role,
        )
    return current


def _overflowing_block_ids(slide: Slide, *, theme: Theme) -> set[str]:
    overflowing = {
        issue.slot_id
        for issue in validate_slide(slide, theme=theme)
        if issue.code == "overflow" and issue.slot_id is not None
    }
    placements = placed_by_block_id(slide)
    for block in slide.blocks:
        placed = placements.get(block.id)
        if placed is None:
            continue
        height_pt = placed.rect.h * CANVAS_HEIGHT_PT
        if block.type not in {"image", "chart"}:
            needed = content_height_pt(
                block,
                width_pt=placed.rect.w * CANVAS_WIDTH_PT,
                text_style=placed.text_style,
                theme=theme,
            )
            if needed > height_pt + 0.5:
                overflowing.add(block.id)
    return overflowing


def flex_overflowing_block_ids(slide: Slide, *, theme: Theme) -> set[str]:
    """供局部修复验收使用的实际溢出块集合。"""
    if slide.layout_mode != "flex" or slide.layout_tree is None:
        return set()
    return _overflowing_block_ids(slide, theme=theme)


def _can_auto_scale(block: Block) -> bool:
    return not block.locked and (block.style is None or block.style.size_pt is None)


def _current_scale(block: Block) -> float:
    if block.style is None or block.style.auto_font_scale is None:
        return 1.0
    return block.style.auto_font_scale


def _scale_block(block: Block, *, floor: float) -> Block:
    if not _can_auto_scale(block):
        return block
    current = _current_scale(block)
    next_scale = max(floor, round(current - _SCALE_STEP, 2))
    if next_scale >= current:
        return block
    style = block.style or BlockStyle()
    return block.model_copy(
        update={"style": style.model_copy(update={"auto_font_scale": next_scale})}
    )


def _minimum_kept(page_role: str) -> int:
    return 2 if page_role in {"cover", "section"} else 3


def _deletable_candidates(
    slide: Slide,
    *,
    page_role: str,
    overflowing_ids: set[str],
) -> list[Block]:
    if len(slide.blocks) <= _minimum_kept(page_role):
        return []
    protected_roles = {"title", "thesis"}
    candidates = [
        block
        for block in slide.blocks
        if not block.locked
        and block.semantic_role not in protected_roles
        and block.type not in {"image", "chart"}
    ]
    if not candidates:
        return []

    # 对每个溢出块，从直接父容器向上找第一个有可删候选的局部。
    # 只有所有拥挤分支都找不到候选时，才回退到整页候选。
    local_ids: set[str] = set()
    tree = slide.layout_tree
    if tree is not None:
        candidate_ids = {block.id for block in candidates}
        for block_id in overflowing_ids:
            path = _container_path_for_block(tree, block_id)
            for container in reversed(path):
                scoped = set(iter_leaf_block_ids(container)) & candidate_ids
                if scoped:
                    local_ids.update(scoped)
                    break
    if local_ids:
        candidates = [block for block in candidates if block.id in local_ids]

    order = {block.id: index for index, block in enumerate(slide.blocks)}
    return sorted(
        candidates,
        key=lambda block: (
            block.importance,
            _ROLE_FLOORS[block.semantic_role],
            -order[block.id],
        ),
    )


def _best_improving_removal(
    slide: Slide,
    *,
    theme: Theme,
    page_role: str,
    floor: float,
) -> tuple[Block, Slide] | None:
    overflowing = _overflowing_block_ids(slide, theme=theme)
    before = _overflow_score(slide, theme=theme)
    for candidate in _deletable_candidates(
        slide,
        page_role=page_role,
        overflowing_ids=overflowing,
    ):
        trial = _remove_block(slide, candidate.id)
        trial = _fit_fonts(trial, theme=theme, page_role=page_role, floor=floor)
        if _overflow_score(trial, theme=theme) < before:
            return candidate, trial
    return None


def _overflow_score(slide: Slide, *, theme: Theme) -> tuple[int, float]:
    """返回可比较的溢出分数：先比溢出块数，再比总超高。"""
    overflowing = _overflowing_block_ids(slide, theme=theme)
    placements = placed_by_block_id(slide)
    excess = 0.0
    for block in slide.blocks:
        if block.id not in overflowing or block.type in {"image", "chart"}:
            continue
        placed = placements.get(block.id)
        if placed is None:
            continue
        needed = content_height_pt(
            block,
            width_pt=placed.rect.w * CANVAS_WIDTH_PT,
            text_style=placed.text_style,
            theme=theme,
        )
        excess += max(0.0, needed - placed.rect.h * CANVAS_HEIGHT_PT)
    return len(overflowing), round(excess, 3)


def _container_path_for_block(tree: FlexNode, block_id: str) -> list[FlexContainer]:
    if isinstance(tree, FlexLeaf):
        return []
    for child in tree.children:
        if isinstance(child, FlexLeaf):
            if child.block_id == block_id:
                return [tree]
            continue
        nested = _container_path_for_block(child, block_id)
        if nested:
            return [tree, *nested]
    return []


def _remove_block(slide: Slide, block_id: str) -> Slide:
    assert slide.layout_tree is not None
    tree = remove_fitted_block(slide.layout_tree, block_id)
    blocks = [block for block in slide.blocks if block.id != block_id]
    return slide.model_copy(update={"blocks": blocks, "layout_tree": tree})


def _append_removed_to_notes(notes: str | None, removed: list[Block]) -> str:
    lines = ["自动移至讲稿的补充内容："]
    lines.extend(f"- {_block_summary(block)}" for block in removed)
    supplement = "\n".join(lines)
    return f"{notes.strip()}\n\n{supplement}" if notes and notes.strip() else supplement


def _block_summary(block: Block) -> str:
    if block.type == "text":
        text = block.text
    elif block.type == "bullets":
        text = "；".join(block.items)
    elif block.type == "kpi":
        text = " / ".join(part for part in (block.value, block.label, block.note) if part)
    elif block.type == "cards":
        text = "；".join(f"{item.title}：{item.desc}" for item in block.items)
    elif block.type == "callout":
        text = block.text
    elif block.type == "table":
        text = f"表格：{' / '.join(block.header)}（{len(block.rows)} 行）"
    elif block.type == "chart":
        text = f"图表：{' / '.join(block.categories)}"
    else:
        text = f"配图：{block.alt}"
    compact = " ".join(text.split())
    return compact if len(compact) <= 240 else compact[:237] + "..."

"""保留 AI 布局骨架的内容收紧；用现有 spacer 表达留白，双端无需新协议。"""

from __future__ import annotations

from app.domain.block_style import merge_text_style, resolve_box
from app.domain.content import Block
from app.domain.flex_layout import PRESET_INSET_PT, FlexContainer, FlexLeaf, FlexNode, is_spacer
from app.domain.flex_solve import solve
from app.domain.geometry import CANVAS_WIDTH_PT, SAFE_AREA_HEIGHT_PT
from app.domain.text_metrics import measure_bullets, measure_text
from app.domain.theme import Theme

_CELL_PREFIX = "fit-cell--"
_SPACE_PREFIX = "spacer-fit-compact--"


def clean_fitted_tree(node: FlexContainer) -> FlexContainer:
    """重新度量前只清除自动适配的包装和空白，保留 AI/人工指定的分组。"""
    children: list[FlexNode] = []
    indices: list[int] = []
    for index, child in enumerate(node.children):
        if isinstance(child, FlexContainer):
            if is_spacer(child) and child.id.startswith("spacer-fit"):
                continue
            child = clean_fitted_tree(child)
            if child.id.startswith(_CELL_PREFIX) and len(child.children) == 1:
                child = child.children[0].model_copy(update={"grow": child.grow})
            elif not child.children and not is_spacer(child):
                continue
        children.append(child)
        indices.append(index)
    ratios = node.ratios
    if node.type == "row" and ratios and len(ratios) == len(node.children):
        kept = [ratios[index] for index in indices]
        total = sum(kept)
        ratios = [value / total * 100 for value in kept] if total else None
    return node.model_copy(update={"children": children, "ratios": ratios})


def remove_fitted_block(tree: FlexContainer, block_id: str) -> FlexContainer:
    """只删除对应叶子及空祖先，按幸存列原有权重归一化比例。"""

    def remove(node: FlexContainer) -> FlexContainer:
        children: list[FlexNode] = []
        indices: list[int] = []
        for index, child in enumerate(node.children):
            if isinstance(child, FlexLeaf):
                if child.block_id == block_id:
                    continue
            else:
                child = remove(child)
                if not child.children and not is_spacer(child):
                    continue
            children.append(child)
            indices.append(index)
        ratios = node.ratios
        if node.type == "row" and ratios and len(ratios) == len(node.children):
            ratios = [ratios[index] for index in indices]
            total = sum(ratios)
            ratios = [value / total * 100 for value in ratios] if total else None
        return node.model_copy(update={"children": children, "ratios": ratios})

    return remove(clean_fitted_tree(tree))


def compact_tree_to_content(
    tree: FlexContainer, blocks: list[Block], *, theme: Theme
) -> FlexContainer:
    """不交换/合并原分组，只回填纵向权重及行内短块的尾部留白。"""
    tree = clean_fitted_tree(tree)
    widths = {p.block_id: p.rect.w * CANVAS_WIDTH_PT for p in solve(tree)}
    block_map = {block.id: block for block in blocks}

    def natural(node: FlexNode) -> float:
        if isinstance(node, FlexLeaf):
            block = block_map.get(node.block_id)
            return (
                content_height_pt(
                    block,
                    width_pt=widths.get(node.block_id, 400),
                    text_style=node.text_style,
                    theme=theme,
                )
                if block is not None
                else 36.0
            )
        if not node.children:
            return 0.0
        inset = 2 * PRESET_INSET_PT.get(node.preset, 0)
        heights = [natural(child) + inset for child in node.children]
        return (
            max(heights)
            if node.type == "row"
            else (sum(heights) + max(0, len(heights) - 1) * node.gap_pt)
        )

    def spacer(node_id: str, height: float) -> FlexContainer:
        return FlexContainer(
            type="column",
            id=_SPACE_PREFIX + node_id,
            children=[],
            gap_pt=0,
            grow=height,
        )

    def fit(node: FlexContainer, available: float) -> FlexContainer:
        if not node.children:
            return node
        inset = 2 * PRESET_INSET_PT.get(node.preset, 0)
        if node.type == "row":
            children: list[FlexNode] = []
            content_h = max(1.0, available - inset)
            for child in node.children:
                if isinstance(child, FlexContainer):
                    children.append(fit(child, content_h))
                    continue
                block = block_map.get(child.block_id)
                needed = min(content_h, natural(child))
                if (
                    block is None
                    or block.locked
                    or block.type in {"image", "chart"}
                    or content_h - needed < 8
                ):
                    children.append(child)
                    continue
                children.append(
                    FlexContainer(
                        type="column",
                        id=_CELL_PREFIX + child.id,
                        gap_pt=0,
                        grow=child.grow,
                        children=[
                            child.model_copy(update={"grow": 2 * needed / content_h}),
                            spacer(child.id, 2 * (content_h - needed) / content_h),
                        ],
                    )
                )
            return node.model_copy(update={"children": children})

        gaps = max(0, len(node.children) - 1) * node.gap_pt
        room = max(1.0, available - gaps)
        # 人工拉伸生成的零高度 spacer 必须保持为零，否则每次都会偷走内容高度，
        # 形成“越缩字仍差一点高度”的误报，并触发不必要的裁剪。
        targets = [
            max(
                0.0 if isinstance(child, FlexContainer) and is_spacer(child) else 1.0,
                natural(child) + inset,
            )
            for child in node.children
        ]
        total = sum(targets)
        if total <= 0:
            return node
        # 超载时仍保持相对权重；交给外层容量适配做缩字/裁剪，不在这里换结构。
        ratio = min(1.0, room / total)
        targets = [target * ratio for target in targets]
        children = []
        for child, target in zip(node.children, targets, strict=True):
            fitted = (
                fit(child, max(1.0, target - inset)) if isinstance(child, FlexContainer) else child
            )
            children.append(fitted.model_copy(update={"grow": target}))
        surplus = room - sum(targets)
        if surplus > 0.5:
            # 自动留白不增加真实内容间距，也不把剩余高度强塞回文字/KPI。
            # 最后一道 gap 已由 surplus 扣除；不足一道 gap 时并入最后一项。
            if surplus > node.gap_pt:
                children.append(spacer(node.id, surplus - node.gap_pt))
            else:
                children[-1] = children[-1].model_copy(update={"grow": children[-1].grow + surplus})
        # 相对权重直接保存，避免美学 normalize 再次钳制真实内容高度。
        weight = sum(child.grow for child in children) / len(children)
        return node.model_copy(
            update={
                "children": [
                    child.model_copy(update={"grow": child.grow / weight}) for child in children
                ],
            }
        )

    return fit(tree, SAFE_AREA_HEIGHT_PT)


def content_height_pt(
    block: Block, *, width_pt: float, text_style: str | None, theme: Theme
) -> float:
    """按真实列宽估算内容高度；内边距/字号层级与现有渲染器对齐。"""

    def height(text: str, name: str, width: float) -> float:
        return measure_text(
            text,
            style=merge_text_style(theme, name, block.style),
            width_pt=max(1.0, width),
            height_pt=100_000,
        ).height_pt

    pad = resolve_box(theme, block.style).padding_pt
    width = max(1.0, width_pt - 2 * pad)
    if block.type == "text":
        used = height(block.text, text_style or "body", width) + 2 * pad
    elif block.type == "bullets":
        used = (
            measure_bullets(
                block.items,
                style=merge_text_style(theme, text_style or "bullet", block.style),
                width_pt=max(1.0, width - 12),
                height_pt=100_000,
            ).height_pt
            + 2 * pad
        )
    elif block.type == "kpi":
        parts = [(block.value, "kpi_value"), (block.label, "kpi_label")]
        if block.note:
            parts.append((block.note, "kpi_note"))
        used = sum(height(text, name, width_pt - 28) for text, name in parts)
        used += 16 + 8 * (len(parts) - 1)
    elif block.type == "cards":
        cell = max(1.0, (width - 16 * (len(block.items) - 1)) / len(block.items) - 24)
        used = (
            max(
                height(item.title, "subtitle", cell - (26 if item.icon else 0))
                + height(item.desc, "body", cell)
                + 30
                for item in block.items
            )
            + 2 * pad
        )
    elif block.type == "callout":
        used = (
            height(
                block.text,
                "caption" if block.variant == "source" else "body",
                width_pt - 24 - (26 if block.icon else 0),
            )
            + 18
        )
    elif block.type == "table":
        cell = max(1.0, width_pt / max(1, len(block.header)) - 24)
        used = max((height(s, "table_header", cell) for s in block.header), default=18) + 18
        used += sum(
            max((height(s, "table_cell", cell) for s in row), default=18) + 18 for row in block.rows
        )
    else:
        return 224.0 if block.type == "image" else 240.0
    return max(24.0, used * 1.08)

"""从最终布局检测可安全接管的自动留白，不改变已有块的宽高和位置。"""

from __future__ import annotations

from dataclasses import dataclass

from app.domain.content import Block, Slide
from app.domain.flex_edit import default_text_style_for_type
from app.domain.flex_layout import FlexContainer, FlexLeaf, iter_leaf_block_ids
from app.domain.flex_reflow import content_height_pt
from app.domain.flex_solve import _apply_preset_inset, _split_area
from app.domain.geometry import CANVAS_HEIGHT_PT, CANVAS_WIDTH_PT, SAFE_AREA, Rect
from app.domain.slide_geometry import placed_by_block_id
from app.domain.theme import Theme

_FILL_PREFIX = "vacancy-fill--"
_GUTTER_PT = 12.0


@dataclass(frozen=True)
class FlexVacancy:
    spacer_id: str
    target_parent_id: str
    rect: Rect
    remaining_block_ids: tuple[str, ...]

    @property
    def width_pt(self) -> float:
        return self.rect.w * CANVAS_WIDTH_PT

    @property
    def height_pt(self) -> float:
        return self.rect.h * CANVAS_HEIGHT_PT

    @property
    def max_visible_characters(self) -> int:
        return max(24, min(160, int(self.width_pt / 18 * self.height_pt / 24)))

    def allowed_block_types(self, *, allow_callout: bool = True) -> list[str]:
        types = ["text"]
        if allow_callout:
            types.append("callout")
        if self.height_pt >= 80 and self.width_pt >= 180:
            types.extend(["bullets", "kpi"])
        if self.height_pt >= 112 and self.width_pt >= 320:
            types.append("cards")
        if self.height_pt >= 72 and self.width_pt >= 96:
            if self.width_pt / min(self.height_pt, 224) >= 0.5:
                types.append("image")
        return types


def rectangles_overlap(a: Rect, b: Rect) -> bool:
    return (
        min(a.right, b.right) - max(a.x, b.x) > 0.5 / CANVAS_WIDTH_PT
        and min(a.bottom, b.bottom) - max(a.y, b.y) > 0.5 / CANVAS_HEIGHT_PT
    )


def detect_flex_vacancies(slide: Slide, *, page_role: str) -> list[FlexVacancy]:
    """只读取最终几何；人工 spacer 和封面居中所需的上下留白受保护。"""
    if slide.layout_mode != "flex" or slide.layout_tree is None:
        return []
    occupied = [placed.rect for placed in placed_by_block_id(slide).values()]
    vacancies: list[FlexVacancy] = []

    def walk(node: FlexContainer, area: Rect) -> None:
        for child, outer in zip(node.children, _split_area(node, area), strict=True):
            inner = _apply_preset_inset(node, outer)
            if not isinstance(child, FlexContainer):
                continue
            if child.children:
                walk(child, inner)
                continue
            if not child.id.startswith("spacer-fit") or node.preset is not None:
                continue
            if page_role in {"cover", "section"} and child.id in {
                "spacer-fit-lead",
                "spacer-fit-trail",
            }:
                # 保留封面居中构图的边缘空间，只尝试利用较大的内部余量。
                guard = 48.0
            else:
                guard = _GUTTER_PT
            height = inner.h * CANVAS_HEIGHT_PT - 2 * guard
            width = inner.w * CANVAS_WIDTH_PT
            if width < 120 or height < 48:
                continue
            rect = Rect(
                x=inner.x,
                y=inner.y + guard / CANVAS_HEIGHT_PT,
                w=inner.w,
                h=height / CANVAS_HEIGHT_PT,
            )
            if any(rectangles_overlap(rect, used) for used in occupied):
                continue
            vacancies.append(
                FlexVacancy(
                    spacer_id=child.id,
                    target_parent_id=node.id,
                    rect=rect,
                    remaining_block_ids=tuple(iter_leaf_block_ids(node)),
                )
            )

    walk(slide.layout_tree, SAFE_AREA)
    return sorted(vacancies, key=lambda v: v.width_pt * v.height_pt, reverse=True)


def fill_flex_vacancy(
    slide: Slide, vacancy: FlexVacancy, block: Block, *, theme: Theme
) -> Slide | None:
    """把候选放进现有留白，使用精确权重，避免全页 refit 再次挪动已有内容。"""
    if slide.layout_tree is None:
        return None
    width, height = vacancy.width_pt, vacancy.height_pt
    text_style = default_text_style_for_type(block.type)
    if block.type == "image":
        height = min(height, 224.0)
        width = min(width, height * 2)
        if width < 96 or height < 72 or width / height < 0.5:
            return None
    else:
        height = content_height_pt(block, width_pt=width, text_style=text_style, theme=theme)
        if height > vacancy.height_pt + 0.5:
            return None
    used = Rect(
        x=vacancy.rect.right - width / CANVAS_WIDTH_PT,
        y=vacancy.rect.y,
        w=width / CANVAS_WIDTH_PT,
        h=height / CANVAS_HEIGHT_PT,
    )
    tree = slide.layout_tree.model_copy(deep=True)
    replaced = False

    def spacer(node_id: str, grow: float) -> FlexContainer:
        return FlexContainer(type="column", id=node_id, children=[], grow=grow, gap_pt=0)

    def replace(node: FlexContainer, area: Rect) -> None:
        nonlocal replaced
        for index, (child, outer) in enumerate(
            zip(node.children, _split_area(node, area), strict=True)
        ):
            if not isinstance(child, FlexContainer):
                continue
            inner = _apply_preset_inset(node, outer)
            if node.id == vacancy.target_parent_id and child.id == vacancy.spacer_id:
                if child.children:
                    return
                leaf = FlexLeaf(
                    id=f"leaf-{block.id}", block_id=block.id, text_style=text_style, grow=used.h
                )
                middle: FlexContainer | FlexLeaf = leaf
                if used.x > inner.x + 1e-9:
                    middle = FlexContainer(
                        type="row",
                        id=f"vacancy-row-{block.id}",
                        gap_pt=0,
                        ratios=[used.x - inner.x, used.w],
                        grow=used.h,
                        children=[spacer(f"spacer-vacancy-left-{block.id}", 1), leaf],
                    )
                children = []
                if used.y > inner.y + 1e-9:
                    children.append(spacer(f"spacer-vacancy-top-{block.id}", used.y - inner.y))
                children.append(middle)
                if inner.bottom > used.bottom + 1e-9:
                    children.append(
                        spacer(f"spacer-vacancy-bottom-{block.id}", inner.bottom - used.bottom)
                    )
                node.children[index] = child.model_copy(
                    update={
                        "id": _FILL_PREFIX + child.id,
                        "children": [
                            FlexContainer(
                                type="column",
                                id=f"vacancy-content-{block.id}",
                                gap_pt=0,
                                children=children,
                            )
                        ],
                    }
                )
                replaced = True
                return
            replace(child, inner)

    replace(tree, SAFE_AREA)
    if not replaced:
        return None
    return slide.model_copy(update={"layout_tree": tree, "blocks": [*slide.blocks, block]})


def restore_failed_supplement_image(slide: Slide, block_id: str) -> Slide:
    """补图失败时还原原 spacer；普通规划图片仍沿用原来的占位降级策略。"""
    if slide.layout_tree is None:
        return slide
    tree = slide.layout_tree.model_copy(deep=True)
    restored = False

    def restore(node: FlexContainer) -> None:
        nonlocal restored
        for index, child in enumerate(node.children):
            if not isinstance(child, FlexContainer):
                continue
            if child.id.startswith(_FILL_PREFIX) and block_id in iter_leaf_block_ids(child):
                node.children[index] = child.model_copy(
                    update={
                        "id": child.id.removeprefix(_FILL_PREFIX),
                        "children": [],
                    }
                )
                restored = True
                return
            restore(child)

    restore(tree)
    if not restored:
        return slide
    return slide.model_copy(
        update={
            "layout_tree": tree,
            "blocks": [b for b in slide.blocks if b.id != block_id],
        }
    )

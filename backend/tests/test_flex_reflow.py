import pytest

from app.domain.block_style import BlockStyle
from app.domain.content import CardItem, CardsBlock, KpiBlock, Slide, TextBlock
from app.domain.flex_capacity import adapt_flex_slide_capacity
from app.domain.flex_layout import FlexContainer, FlexLeaf, find_node_by_id, iter_leaf_block_ids
from app.domain.flex_reflow import (
    clean_fitted_tree,
    compact_tree_to_content,
    content_height_pt,
    remove_fitted_block,
)
from app.domain.flex_solve import solve
from app.domain.geometry import CANVAS_HEIGHT_PT, CANVAS_WIDTH_PT, SAFE_AREA
from app.domain.theme import get_theme

THEME = get_theme("ivory")


def _fixture():
    blocks = [
        TextBlock(id="body", slot_id="body", text="这是保留在左侧的主要内容。" * 12),
        KpiBlock(id="kpi", slot_id="kpi", value="4", label="个讲解部分", note="名称与阅读"),
        TextBlock(id="note", slot_id="note", text="可选说明"),
        CardsBlock(
            id="cards",
            slot_id="cards",
            items=[CardItem(title="章节" * 4, desc="展开说明" * 14) for _ in range(4)],
        ),
    ]
    tree = FlexContainer(
        type="column",
        id="root",
        children=[
            FlexContainer(
                type="row",
                id="hero",
                ratios=[62, 38],
                children=[
                    FlexLeaf(id="leaf-body", block_id="body", text_style="body"),
                    FlexContainer(
                        type="column",
                        id="details",
                        children=[
                            FlexLeaf(id="leaf-kpi", block_id="kpi"),
                            FlexLeaf(id="leaf-note", block_id="note", text_style="body"),
                        ],
                    ),
                ],
            ),
            FlexLeaf(id="leaf-cards", block_id="cards"),
        ],
    )
    return tree, blocks


def test_delete_inside_column_keeps_row_width_and_design_groups():
    tree, blocks = _fixture()
    before = tree.model_dump()
    pruned = remove_fitted_block(tree, "note")
    fitted = compact_tree_to_content(pruned, blocks[:-2] + blocks[-1:], theme=THEME)
    cleaned = clean_fitted_tree(fitted)
    assert tree.model_dump() == before
    assert iter_leaf_block_ids(cleaned) == ["body", "kpi", "cards"]
    hero = find_node_by_id(cleaned, "hero")
    assert isinstance(hero, FlexContainer)
    assert hero.ratios == [62, 38]
    assert [child.id for child in hero.children] == ["leaf-body", "details"]
    assert find_node_by_id(cleaned, "details") is not None


def test_delete_empty_column_preserves_surviving_ratio_and_preset():
    tree = FlexContainer(
        type="row",
        id="group",
        ratios=[50, 25, 25],
        preset="solid_boxes",
        children=[
            FlexLeaf(id="a", block_id="a"),
            FlexContainer(type="column", id="b", children=[FlexLeaf(id="b1", block_id="b")]),
            FlexLeaf(id="c", block_id="c"),
        ],
    )
    result = remove_fitted_block(tree, "b")
    assert [child.id for child in result.children] == ["a", "c"]
    assert result.ratios == pytest.approx([100 * 2 / 3, 100 / 3])
    assert result.preset == "solid_boxes"


def test_kpi_shrinks_while_card_height_accounts_for_wrapped_content():
    tree, blocks = _fixture()
    fitted = compact_tree_to_content(tree, blocks, theme=THEME)
    placements = {p.block_id: p for p in solve(fitted)}
    kpi = placements["kpi"]
    needed = content_height_pt(
        blocks[1], width_pt=kpi.rect.w * CANVAS_WIDTH_PT, text_style=None, theme=THEME
    )
    assert kpi.rect.h * CANVAS_HEIGHT_PT <= needed + 0.5
    assert kpi.rect.h < placements["body"].rect.h
    assert placements["cards"].rect.y >= placements["body"].rect.bottom
    assert all(p.rect.bottom <= SAFE_AREA.bottom + 1e-6 for p in placements.values())


def test_refitting_is_idempotent_without_accumulating_wrappers():
    tree, blocks = _fixture()
    once = compact_tree_to_content(tree, blocks, theme=THEME)
    twice = compact_tree_to_content(once, blocks, theme=THEME)
    for before, after in zip(solve(once), solve(twice), strict=True):
        assert before.block_id == after.block_id
        assert after.rect.model_dump() == pytest.approx(before.rect.model_dump())
    assert once.model_dump() == twice.model_dump()


def test_free_space_restores_auto_font_without_overwriting_manual_size():
    blocks = [
        TextBlock(
            id="title",
            slot_id="title",
            text="标题",
            semantic_role="title",
            style=BlockStyle(auto_font_scale=0.84),
        ),
        TextBlock(
            id="body", slot_id="body", text="一句短正文", style=BlockStyle(auto_font_scale=0.84)
        ),
        TextBlock(
            id="manual",
            slot_id="manual",
            text="人工字号",
            locked=True,
            style=BlockStyle(size_pt=18),
        ),
    ]
    tree = FlexContainer(
        type="column",
        id="root",
        children=[FlexLeaf(id=block.id, block_id=block.id, text_style="body") for block in blocks],
    )
    result = adapt_flex_slide_capacity(
        Slide(id="s", layout_id="flex", layout_mode="flex", layout_tree=tree, blocks=blocks),
        theme=THEME,
        content_density="medium",
        page_role="content",
    )
    assert result.slide.blocks[0].style.auto_font_scale is None
    assert result.slide.blocks[1].style.auto_font_scale is None
    assert result.slide.blocks[2].style == blocks[2].style


def test_zero_height_manual_spacer_does_not_steal_card_height():
    tree, blocks = _fixture()
    cards = tree.children[-1]
    tree.children[-1] = FlexContainer(
        type="column",
        id="manual-cell",
        gap_pt=0,
        children=[
            cards,
            FlexContainer(type="column", id="spacer-manual", children=[], grow=0),
        ],
    )
    fitted = compact_tree_to_content(tree, blocks, theme=THEME)
    placed = next(p for p in solve(fitted) if p.block_id == "cards")
    needed = content_height_pt(
        blocks[-1],
        width_pt=placed.rect.w * CANVAS_WIDTH_PT,
        text_style=None,
        theme=THEME,
    )
    assert placed.rect.h * CANVAS_HEIGHT_PT == pytest.approx(needed)

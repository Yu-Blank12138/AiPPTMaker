from __future__ import annotations

from app.domain.block_style import BlockStyle, merge_text_style
from app.domain.content import BulletsBlock, ImageBlock, Slide, TextBlock
from app.domain.flex_capacity import _deletable_candidates, adapt_flex_slide_capacity
from app.domain.flex_layout import FlexContainer, FlexLeaf, iter_leaf_block_ids
from app.domain.theme import get_theme

THEME = get_theme("ivory")


def _slide(blocks: list[TextBlock | BulletsBlock]) -> Slide:
    leaves = [
        FlexLeaf(
            id=f"leaf-{block.id}",
            block_id=block.id,
            text_style="title" if block.semantic_role == "title" else "body",
        )
        for block in blocks
    ]
    return Slide(
        id="slide-1",
        layout_id="flex",
        layout_mode="flex",
        layout_tree=FlexContainer(type="column", id="root", children=leaves),
        blocks=blocks,
        speaker_notes="原讲稿",
    )


def _many_blocks() -> list[TextBlock | BulletsBlock]:
    return [
        TextBlock(
            id="title",
            slot_id="title",
            text="核心结论",
            semantic_role="title",
            importance=100,
        ),
        TextBlock(
            id="thesis",
            slot_id="thesis",
            text="本页主旨",
            semantic_role="thesis",
            importance=94,
        ),
        *[
            TextBlock(
                id=f"b{index}",
                slot_id=f"b{index}",
                text=f"支撑内容 {index}",
                semantic_role="evidence" if index <= 3 else "context",
                importance=90 - index * 8,
            )
            for index in range(1, 8)
        ],
    ]


def test_medium_keeps_all_blocks_when_page_fits() -> None:
    result = adapt_flex_slide_capacity(
        _slide(_many_blocks()),
        theme=THEME,
        content_density="medium",
        page_role="content",
    )

    assert len(result.slide.blocks) == len(_many_blocks())
    assert {"title", "thesis"}.issubset(block.id for block in result.slide.blocks)
    assert result.removed_block_ids == ()
    assert "自动移至讲稿的补充内容" not in (result.slide.speaker_notes or "")
    assert result.slide.layout_tree is not None
    assert set(iter_leaf_block_ids(result.slide.layout_tree)) == {
        block.id for block in result.slide.blocks
    }


def test_density_does_not_change_block_count_without_overflow() -> None:
    medium = adapt_flex_slide_capacity(
        _slide(_many_blocks()),
        theme=THEME,
        content_density="medium",
        page_role="content",
    )
    detailed = adapt_flex_slide_capacity(
        _slide(_many_blocks()),
        theme=THEME,
        content_density="detailed",
        page_role="content",
    )

    assert len(detailed.slide.blocks) == len(medium.slide.blocks) == len(_many_blocks())


def test_relative_scale_preserves_text_hierarchy() -> None:
    style = BlockStyle(auto_font_scale=0.84)

    title = merge_text_style(THEME, "title", style)
    body = merge_text_style(THEME, "body", style)
    kpi = merge_text_style(THEME, "kpi_value", style)

    assert title.size_pt == THEME.text_styles["title"].size_pt * 0.84
    assert body.size_pt == THEME.text_styles["body"].size_pt * 0.84
    assert kpi.size_pt == THEME.text_styles["kpi_value"].size_pt * 0.84
    assert kpi.size_pt > title.size_pt > body.size_pt


def test_manual_font_size_wins_over_auto_scale() -> None:
    style = BlockStyle(size_pt=18, auto_font_scale=0.75)
    assert merge_text_style(THEME, "title", style).size_pt == 18


def test_overflowing_block_is_scaled_without_deleting_core_blocks() -> None:
    blocks: list[TextBlock | BulletsBlock] = [
        TextBlock(
            id="title",
            slot_id="title",
            text="容量自适应",
            semantic_role="title",
            importance=100,
        ),
        TextBlock(
            id="thesis",
            slot_id="thesis",
            text="核心块应保留",
            semantic_role="thesis",
            importance=95,
        ),
        BulletsBlock(
            id="evidence",
            slot_id="evidence",
            items=["这是一条很长的支撑论述，用于验证文字过多时会自动缩小字号。" * 3] * 12,
            semantic_role="evidence",
            importance=85,
        ),
    ]

    result = adapt_flex_slide_capacity(
        _slide(blocks),
        theme=THEME,
        content_density="medium",
        page_role="content",
    )

    assert result.removed_block_ids == ()
    assert {block.id for block in result.slide.blocks} == {"title", "thesis", "evidence"}
    evidence = next(block for block in result.slide.blocks if block.id == "evidence")
    assert evidence.style is not None
    assert evidence.style.auto_font_scale is not None
    assert evidence.style.auto_font_scale < 1.0


def test_adapter_failure_returns_original_slide(monkeypatch) -> None:
    original = _slide(_many_blocks())

    def fail(*args, **kwargs):
        raise UnicodeDecodeError("utf-8", b"x", 0, 1, "broken font")

    monkeypatch.setattr("app.domain.flex_capacity._refit", fail)
    result = adapt_flex_slide_capacity(
        original,
        theme=THEME,
        content_density="medium",
        page_role="content",
    )

    assert result.slide == original
    assert result.used_safe_fallback is True


def test_visual_blocks_are_not_ordinary_deletion_candidates() -> None:
    blocks = [
        TextBlock(
            id="title",
            slot_id="title",
            text="核心结论",
            semantic_role="title",
            importance=100,
        ),
        TextBlock(
            id="thesis",
            slot_id="thesis",
            text="本页主旨",
            semantic_role="thesis",
            importance=95,
        ),
        ImageBlock(
            id="visual",
            slot_id="visual",
            alt="关键证据图",
            source="placeholder",
            semantic_role="context",
            importance=35,
        ),
        TextBlock(
            id="detail",
            slot_id="detail",
            text="可裁剪的背景说明",
            semantic_role="context",
            importance=40,
        ),
    ]
    slide = _slide(blocks)

    candidates = _deletable_candidates(
        slide,
        page_role="content",
        overflowing_ids={"detail"},
    )

    assert [block.id for block in candidates] == ["detail"]

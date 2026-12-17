import json
import uuid
from unittest.mock import AsyncMock

import pytest

from app.domain.content import ImageBlock, Slide, TextBlock
from app.domain.flex_layout import FlexContainer, FlexLeaf
from app.domain.flex_vacancy import (
    detect_flex_vacancies,
    fill_flex_vacancy,
    rectangles_overlap,
    restore_failed_supplement_image,
)
from app.domain.slide_geometry import placed_by_block_id
from app.domain.theme import get_theme
from app.llm.base import FlexVacancyRepairDraft, SlideGenerationInput
from app.llm.slide import DeepSeekSlideGenerator
from app.services.slide_images import resolve_slide_images


def blank_slide(spacer_id="spacer-fit-compact--root", *, spacer_grow=2) -> Slide:
    return Slide(
        id="slide",
        layout_id="flex",
        layout_mode="flex",
        blocks=[TextBlock(id="body", slot_id="body", text="已有文字")],
        layout_tree=FlexContainer(
            type="column",
            id="root",
            children=[
                FlexLeaf(id="leaf-body", block_id="body", text_style="body"),
                FlexContainer(type="column", id=spacer_id, children=[], grow=spacer_grow),
            ],
        ),
    )


def test_detects_final_space_not_text_box_whitespace() -> None:
    slide = blank_slide()
    region = detect_flex_vacancies(slide, page_role="content")[0]
    placed = placed_by_block_id(slide)["body"]
    assert region.rect.y > placed.rect.bottom
    assert region.width_pt == pytest.approx(856)
    assert "image" in region.allowed_block_types()


@pytest.mark.parametrize("spacer_id", ["spacer-manual", "not-a-spacer"])
def test_preserves_manual_and_unallocated_blank(spacer_id) -> None:
    assert not detect_flex_vacancies(blank_slide(spacer_id), page_role="content")


def test_preserves_small_gaps_and_cover_composition() -> None:
    assert not detect_flex_vacancies(blank_slide(spacer_grow=0.05), page_role="content")
    slide = blank_slide("spacer-fit-lead", spacer_grow=0.3)
    assert detect_flex_vacancies(slide, page_role="content")
    assert not detect_flex_vacancies(slide, page_role="cover")


def test_skips_spacer_obscured_by_offset_content() -> None:
    slide = blank_slide()
    slide.layout_tree.children[0].offset_y_pt = 180
    assert not detect_flex_vacancies(slide, page_role="content")


def test_image_fill_and_rollback_preserve_existing_geometry() -> None:
    slide = blank_slide()
    vacancy = detect_flex_vacancies(slide, page_role="content")[0]
    image = ImageBlock(
        id="new-image", slot_id="new-image", alt="古籍封面实物照片", source="placeholder"
    )
    filled = fill_flex_vacancy(slide, vacancy, image, theme=get_theme("ivory"))
    assert filled is not None
    before, after = placed_by_block_id(slide), placed_by_block_id(filled)
    assert before["body"] == after["body"]
    assert not rectangles_overlap(after["body"].rect, after["new-image"].rect)
    restored = restore_failed_supplement_image(filled, image.id)
    assert restored == slide
    assert restore_failed_supplement_image(slide, "body") == slide


@pytest.mark.asyncio
async def test_prompt_uses_final_geometry_and_constrained_image_contract() -> None:
    slide = blank_slide()
    vacancy = detect_flex_vacancies(slide, page_role="content")[0]
    chat = AsyncMock()
    chat.complete.return_value = FlexVacancyRepairDraft()
    generator = DeepSeekSlideGenerator(chat=chat)
    payload = SlideGenerationInput(
        deck_title="主题",
        tone="professional",
        position=1,
        total_pages=2,
        page_title="当前页",
        objective="说明主旨",
        key_points=["事实"],
        layout_id="flex",
        allow_callout=False,
    )
    await generator.repair_flex_vacancy(payload, slide, vacancy, theme=get_theme("ivory"))
    args = chat.complete.call_args.kwargs
    body = json.loads(args["user"])
    assert body["local_vacancy"]["spacer_id"] == vacancy.spacer_id
    assert "removed_block_type" not in body["local_vacancy"]
    assert "image" in body["allowed_block_types"]
    assert "callout" not in body["allowed_block_types"]
    assert "最终布局" in args["system"]
    assert "keep_blank" in args["system"]


@pytest.mark.asyncio
@pytest.mark.parametrize("succeeds", [True, False])
async def test_image_resolution_restores_only_failed_supplement(monkeypatch, succeeds) -> None:
    slide = blank_slide()
    vacancy = detect_flex_vacancies(slide, page_role="content")[0]
    image = ImageBlock(
        id="supplement-image",
        slot_id="supplement-image",
        alt="古籍封面实物照片",
        source="placeholder",
    )
    filled = fill_flex_vacancy(slide, vacancy, image, theme=get_theme("ivory"))
    resolved = image.model_copy(update={"url": "/api/v1/media/example.png", "source": "stock"})
    resolver = AsyncMock(return_value=resolved if succeeds else image)
    monkeypatch.setattr("app.services.slide_images._resolve_one", resolver)
    result = await resolve_slide_images(
        object(),
        user_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        deck_title="古典文学",
        page_title="版本",
        slide=filled,
    )
    assert resolver.await_count == 1
    if succeeds:
        assert result.blocks[-1].url == resolved.url
        assert result.layout_tree == filled.layout_tree
    else:
        assert result == slide

import uuid

import pytest
from pydantic import ValidationError

from app.domain.flex_layout import FlexContainer, FlexLeaf, iter_leaf_block_ids
from app.domain.flex_normalize import normalize
from app.domain.slide_draft import (
    FlexBulletsContent,
    FlexCalloutContent,
    FlexKpiContent,
    FlexSlideDraft,
    FlexTextContent,
    KpiContent,
    SlideDraft,
    TextContent,
    draft_to_slide,
    flex_draft_to_slide,
)
from app.llm.slide import _move_visible_citations_to_notes


def test_flex_draft_to_slide_rewrites_ids_and_normalizes() -> None:
    slide_id = uuid.uuid4()
    draft = FlexSlideDraft(
        blocks=[
            FlexTextContent(id="title", text="本页标题"),
            FlexBulletsContent(id="body", items=["要点一", "要点二"]),
        ],
        layout_tree=FlexContainer(
            type="column",
            id="root",
            gap_pt=16,
            children=[
                FlexLeaf(id="leaf-title", block_id="title", grow=0.5, text_style="title"),
                FlexLeaf(id="leaf-body", block_id="body", grow=1.5, text_style="bullet"),
            ],
        ),
        speaker_notes="讲稿",
    )

    slide = flex_draft_to_slide(slide_id, draft, fallback_layout_id="bullets")

    assert slide.layout_mode == "flex"
    assert slide.layout_id == "bullets"
    assert slide.layout_tree is not None
    assert {block.id for block in slide.blocks} == {
        f"{slide_id}-title",
        f"{slide_id}-body",
    }
    assert set(iter_leaf_block_ids(slide.layout_tree)) == {
        f"{slide_id}-title",
        f"{slide_id}-body",
    }
    # normalize 幂等：再 normalize 一次应等价
    again = normalize(slide.layout_tree)
    assert again.model_dump(mode="json") == slide.layout_tree.model_dump(mode="json")


def test_flex_draft_to_slide_falls_back_when_tree_mismatches() -> None:
    slide_id = uuid.uuid4()
    draft = FlexSlideDraft(
        blocks=[
            FlexTextContent(id="title", text="标题"),
            FlexBulletsContent(id="body", items=["一"]),
        ],
        # 故意漏掉 body
        layout_tree=FlexContainer(
            type="column",
            id="root",
            children=[FlexLeaf(id="leaf-title", block_id="title")],
        ),
    )

    slide = flex_draft_to_slide(slide_id, draft)

    assert slide.layout_tree is not None
    assert set(iter_leaf_block_ids(slide.layout_tree)) == {
        f"{slide_id}-title",
        f"{slide_id}-body",
    }


def test_draft_to_slide_keeps_fixed_mode() -> None:
    slide_id = uuid.uuid4()
    draft = SlideDraft(blocks=[TextContent(slot_id="title", text="标题")])
    slide = draft_to_slide(slide_id, "cover", draft)
    assert slide.layout_mode == "fixed"
    assert slide.layout_tree is None


def test_generated_callout_only_accepts_note_variant() -> None:
    with pytest.raises(ValidationError):
        FlexCalloutContent(id="source", text="来源：示例", variant="source")  # type: ignore[arg-type]


def test_visible_citations_are_moved_to_speaker_notes() -> None:
    draft = FlexSlideDraft(
        blocks=[
            FlexTextContent(id="title", text="核心结论"),
            FlexKpiContent(
                id="kpi",
                value="100 回",
                label="世德堂本规模",
                note="约五十八万字（据维基百科《西游记》条目）",
            ),
            FlexCalloutContent(
                id="note",
                text="阅读时区分史实与文学表达（出处：课程讲义）",
            ),
        ],
        layout_tree=FlexContainer(
            type="column",
            id="root",
            children=[
                FlexLeaf(id="leaf-title", block_id="title"),
                FlexLeaf(id="leaf-kpi", block_id="kpi"),
                FlexLeaf(id="leaf-note", block_id="note"),
            ],
        ),
        speaker_notes="先概括本页结论。",
    )

    cleaned = _move_visible_citations_to_notes(draft)

    kpi = next(block for block in cleaned.blocks if block.id == "kpi")
    note = next(block for block in cleaned.blocks if block.id == "note")
    assert isinstance(kpi, FlexKpiContent)
    assert isinstance(note, FlexCalloutContent)
    assert kpi.note == "约五十八万字"
    assert note.text == "阅读时区分史实与文学表达"
    assert "据维基百科《西游记》条目" in (cleaned.speaker_notes or "")
    assert "出处：课程讲义" in (cleaned.speaker_notes or "")


def test_fixed_kpi_citation_is_moved_to_speaker_notes() -> None:
    draft = SlideDraft(
        blocks=[
            TextContent(slot_id="title", text="版本规模"),
            KpiContent(
                slot_id="kpi1",
                value="100 回",
                label="世德堂本",
                note="明代刊行（来源：版本研究报告）",
            ),
        ]
    )

    cleaned = _move_visible_citations_to_notes(draft)

    kpi = next(block for block in cleaned.blocks if block.slot_id == "kpi1")
    assert isinstance(kpi, KpiContent)
    assert kpi.note == "明代刊行"
    assert "来源：版本研究报告" in (cleaned.speaker_notes or "")

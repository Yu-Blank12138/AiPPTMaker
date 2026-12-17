import uuid

import pytest

from app.domain.content import Slide, TextBlock
from app.domain.flex_capacity import FlexCapacityResult
from app.domain.flex_layout import FlexContainer, FlexLeaf
from app.domain.flex_vacancy import detect_flex_vacancies
from app.domain.slide_draft import (
    BulletsContent,
    FlexBulletsContent,
    FlexImageContent,
    FlexKpiContent,
    SlideDraft,
    TextContent,
)
from app.domain.slide_geometry import placed_by_block_id
from app.domain.theme import get_theme
from app.llm.base import FlexVacancyRepairDraft, OutlineSourceSection, SlideGenerationInput
from app.workflows.slide import (
    _repair_local_vacancies,
    build_slide_workflow,
    prepare_slide_input,
    run_slide_workflow,
)


def _payload(**overrides) -> SlideGenerationInput:
    base = {
        "deck_title": "平台化复盘",
        "tone": "professional",
        "position": 2,
        "total_pages": 5,
        "page_title": "现状与问题",
        "objective": "让听众认清当前瓶颈",
        "key_points": ["交付慢", "重复建设"],
        "layout_id": "bullets",
        "layout_mode": "fixed",
        "content_density": "medium",
        "page_role": "content",
    }
    return SlideGenerationInput(**{**base, **overrides})


class ScriptedGenerator:
    def __init__(self, drafts: list[SlideDraft]) -> None:
        self._drafts = drafts
        self.prompts: list[list[str]] = []

    async def generate(self, payload: SlideGenerationInput) -> SlideDraft:
        self.prompts.append(list(payload.issues))
        return self._drafts[min(len(self.prompts) - 1, len(self._drafts) - 1)]


def _draft(items: list[str], *, title: str = "现状与问题") -> SlideDraft:
    return SlideDraft(
        blocks=[
            TextContent(slot_id="title", text=title),
            BulletsContent(slot_id="body", items=items),
        ]
    )


def test_prepare_trims_sections_within_budget() -> None:
    payload = _payload(
        sections=[
            OutlineSourceSection(ref="S1:1", level=1, text="内容" * 5_000, locator="p1"),
            OutlineSourceSection(ref="S1:2", level=1, text="补充" * 5_000, locator="p2"),
        ]
    )

    prepared = prepare_slide_input(payload)

    total = sum(len(section.text) for section in prepared.sections)
    assert total <= 6_000
    assert [section.ref for section in prepared.sections] == ["S1:1", "S1:2"]


@pytest.mark.asyncio
async def test_workflow_skips_repair_for_capacity_overflow() -> None:
    """容量/溢出 warning 只提示，不触发整页重写。"""
    too_long = ["超出容量的要点" * 12] * 9
    generator = ScriptedGenerator([_draft(too_long)])
    workflow = build_slide_workflow(generator)

    slide, issues = await run_slide_workflow(workflow, _payload(), uuid.uuid4())

    assert len(generator.prompts) == 1
    assert generator.prompts[0] == []
    assert any(issue.code == "capacity" for issue in issues)
    assert slide.blocks[1].items == too_long


@pytest.mark.asyncio
async def test_workflow_repairs_thin_content_once() -> None:
    thin = ["短", "也短"]
    rich = [
        "交付周期从六周缩短到三周，瓶颈在评审排队",
        "重复建设占比过高，跨团队接口缺少统一契约",
        "线上故障平均恢复时间仍超过四小时，需专人值班",
    ]
    generator = ScriptedGenerator([_draft(thin), _draft(rich)])
    workflow = build_slide_workflow(generator)

    slide, issues = await run_slide_workflow(workflow, _payload(), uuid.uuid4())

    assert generator.prompts[0] == []
    assert generator.prompts[1]
    assert any("偏" in msg or "过短" in msg or "空话" in msg for msg in generator.prompts[1])
    assert slide.blocks[1].items == rich
    assert not any(issue.code == "thin_content" for issue in issues)


@pytest.mark.asyncio
async def test_workflow_gives_up_after_one_thin_repair() -> None:
    thin = ["短", "也短"]
    generator = ScriptedGenerator([_draft(thin)])
    workflow = build_slide_workflow(generator)

    _, issues = await run_slide_workflow(workflow, _payload(), uuid.uuid4())

    assert len(generator.prompts) == 2
    assert any(issue.code == "thin_content" for issue in issues)


class VacancyGenerator:
    def __init__(self, proposal: FlexVacancyRepairDraft) -> None:
        self.proposal = proposal
        self.calls = []

    async def repair_flex_vacancy(self, payload, slide, vacancy, *, theme):
        self.calls.append(vacancy)
        return self.proposal


def _vacancy_slide() -> Slide:
    blocks = [
        TextBlock(
            id="title",
            slot_id="title",
            text="平台化复盘",
            semantic_role="title",
            importance=100,
        ),
        TextBlock(
            id="body",
            slot_id="body",
            text="当前瓶颈集中在评审排队",
            semantic_role="evidence",
            importance=80,
        ),
    ]
    tree = FlexContainer(
        type="column",
        id="root",
        children=[
            FlexLeaf(id="leaf-title", block_id="title", text_style="title"),
            FlexLeaf(id="leaf-body", block_id="body", text_style="body"),
            FlexContainer(type="column", id="spacer-fit-compact--root", children=[], grow=2),
        ],
    )
    return Slide(
        id="slide-1",
        layout_id="flex",
        layout_mode="flex",
        layout_tree=tree,
        blocks=blocks,
    )


def _capacity_with_vacancy(slide: Slide) -> FlexCapacityResult:
    return FlexCapacityResult(
        slide=slide,
        removed_block_ids=("removed",),
    )


@pytest.mark.asyncio
async def test_local_vacancy_repair_accepts_only_layout_safe_supplement() -> None:
    slide = _vacancy_slide()
    proposal = FlexVacancyRepairDraft(
        action="insert_block",
        block=FlexKpiContent(
            id="supplement",
            value="3 周",
            label="目标交付周期",
            semantic_role="evidence",
            importance=78,
        ),
    )

    repaired = await _repair_local_vacancies(
        VacancyGenerator(proposal),
        payload=_payload(layout_mode="flex"),
        capacity=_capacity_with_vacancy(slide),
        theme=get_theme("ivory"),
    )

    assert len(repaired.blocks) == 3
    assert repaired.blocks[-1].type == "kpi"
    before, after = placed_by_block_id(slide), placed_by_block_id(repaired)
    assert all(after[key] == value for key, value in before.items())


@pytest.mark.asyncio
async def test_local_vacancy_repair_rejects_supplement_that_overflows() -> None:
    slide = _vacancy_slide()
    proposal = FlexVacancyRepairDraft(
        action="insert_block",
        block=FlexBulletsContent(
            id="supplement",
            items=["过长内容" * 300] * 8,
            semantic_role="evidence",
            importance=78,
        ),
    )

    repaired = await _repair_local_vacancies(
        VacancyGenerator(proposal),
        payload=_payload(layout_mode="flex"),
        capacity=_capacity_with_vacancy(slide),
        theme=get_theme("ivory"),
    )

    assert repaired.blocks == slide.blocks


@pytest.mark.asyncio
async def test_removed_records_without_real_space_do_not_call_model() -> None:
    slide = _vacancy_slide()
    slide.layout_tree.children.pop()
    generator = VacancyGenerator(FlexVacancyRepairDraft())
    repaired = await _repair_local_vacancies(
        generator,
        payload=_payload(layout_mode="flex"),
        capacity=_capacity_with_vacancy(slide),
        theme=get_theme("ivory"),
    )
    assert not generator.calls
    assert repaired == slide


@pytest.mark.asyncio
async def test_actual_space_without_deletion_can_accept_image() -> None:
    slide = _vacancy_slide()
    generator = VacancyGenerator(
        FlexVacancyRepairDraft(
            action="insert_block",
            block=FlexImageContent(
                id="supplement",
                alt="展示评审流程的看板实物照片",
                semantic_role="example",
                importance=50,
            ),
        )
    )
    repaired = await _repair_local_vacancies(
        generator,
        payload=_payload(layout_mode="flex"),
        capacity=FlexCapacityResult(slide=slide),
        theme=get_theme("ivory"),
    )
    assert len(generator.calls) == 1
    assert repaired.blocks[-1].type == "image"
    assert repaired.blocks[-1].url is None
    assert not detect_flex_vacancies(repaired, page_role="content")
    before, after = placed_by_block_id(slide), placed_by_block_id(repaired)
    assert all(after[key] == value for key, value in before.items())


@pytest.mark.asyncio
async def test_keep_blank_preserves_tree() -> None:
    slide = _vacancy_slide()
    generator = VacancyGenerator(FlexVacancyRepairDraft(reason="现有信息已经完整"))
    repaired = await _repair_local_vacancies(
        generator,
        payload=_payload(layout_mode="flex"),
        capacity=FlexCapacityResult(slide=slide),
        theme=get_theme("ivory"),
    )
    assert len(generator.calls) == 1
    assert repaired == slide


@pytest.mark.asyncio
async def test_small_real_space_rejects_image_even_if_model_proposes_it() -> None:
    slide = _vacancy_slide()
    slide.layout_tree.children[-1].grow = 0.5
    vacancy = detect_flex_vacancies(slide, page_role="content")[0]
    assert vacancy.height_pt < 72
    generator = VacancyGenerator(
        FlexVacancyRepairDraft(
            action="insert_block",
            block=FlexImageContent(id="supplement", alt="评审看板照片", semantic_role="example"),
        )
    )
    repaired = await _repair_local_vacancies(
        generator,
        payload=_payload(layout_mode="flex"),
        capacity=FlexCapacityResult(slide=slide),
        theme=get_theme("ivory"),
    )
    assert len(generator.calls) == 1
    assert repaired == slide


@pytest.mark.asyncio
async def test_model_failure_preserves_tree() -> None:
    slide = _vacancy_slide()
    generator = VacancyGenerator(FlexVacancyRepairDraft())

    async def failed(*args, **kwargs):
        raise RuntimeError("Model unavailable")

    generator.repair_flex_vacancy = failed
    repaired = await _repair_local_vacancies(
        generator,
        payload=_payload(layout_mode="flex"),
        capacity=FlexCapacityResult(slide=slide),
        theme=get_theme("ivory"),
    )
    assert repaired == slide

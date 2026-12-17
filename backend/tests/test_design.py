import pytest
from httpx import ASGITransport, AsyncClient

from app.domain.layout import load_layouts
from app.domain.sample import load_sample_deck
from app.domain.theme import load_themes
from app.domain.validation import has_blocking_issue, validate_deck
from app.main import app


@pytest.fixture
async def client() -> AsyncClient:
    """提供直接调用 FastAPI 应用的异步测试客户端，供设计接口测试复用。"""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


def test_themes_are_complete() -> None:
    """验证每套主题都定义了全部布局引用的文字样式，避免换主题后缺少样式。"""
    layouts = load_layouts()
    themes = load_themes()

    assert len(themes) >= 3

    # 每个布局用到的文本样式，三套主题都必须定义，
    # 否则换主题时会出现某个槽位无样式可用
    required_styles = {
        slot.text_style
        for layout in layouts.values()
        for slot in layout.slots
        if slot.text_style is not None
    }
    for theme in themes.values():
        missing = required_styles - set(theme.text_styles)
        assert not missing, f"主题 {theme.id} 缺少文本样式：{missing}"


def test_slots_stay_inside_canvas() -> None:
    """验证所有固定布局槽位的右边缘和下边缘都没有超出画布。"""
    for layout in load_layouts().values():
        for slot in layout.slots:
            assert slot.rect.x + slot.rect.w <= 1.0001, f"{layout.id}/{slot.id} 水平越界"
            assert slot.rect.y + slot.rect.h <= 1.0001, f"{layout.id}/{slot.id} 垂直越界"


def test_sample_deck_covers_every_layout() -> None:
    """验证样本文稿使用了全部固定布局，避免回归检查遗漏某类页面。"""
    deck = load_sample_deck()
    used = {slide.layout_id for slide in deck.slides}
    assert used == set(load_layouts()), "示例文稿必须覆盖全部布局，否则回归集会漏掉页面类型"


def test_sample_deck_covers_every_block_type() -> None:
    """验证样本文稿覆盖当前支持的八种内容块。"""
    deck = load_sample_deck()
    used = {block.type for slide in deck.slides for block in slide.blocks}
    assert used == {
        "text",
        "bullets",
        "image",
        "chart",
        "table",
        "kpi",
        "cards",
        "callout",
    }


def test_sample_deck_has_no_structure_error() -> None:
    """验证样本文稿通过结构检查，允许存在不阻断使用的警告。"""
    issues = validate_deck(load_sample_deck())
    assert not has_blocking_issue(issues), [issue.message for issue in issues]


@pytest.mark.asyncio
async def test_switching_theme_keeps_content_and_order(client: AsyncClient) -> None:
    """验证通过接口切换样本主题时，仅更换主题 ID，页面内容和顺序保持不变。"""
    original = (await client.get("/api/v1/design/sample-deck")).json()
    switched = (await client.get("/api/v1/design/sample-deck?theme_id=midnight")).json()

    assert switched["theme_id"] == "midnight"
    assert [slide["id"] for slide in switched["slides"]] == [
        slide["id"] for slide in original["slides"]
    ]
    assert switched["slides"] == original["slides"]


@pytest.mark.asyncio
async def test_unknown_theme_returns_404(client: AsyncClient) -> None:
    """验证请求不存在的主题时，设计接口返回 404。"""
    response = await client.get("/api/v1/design/sample-deck?theme_id=nope")
    assert response.status_code == 404

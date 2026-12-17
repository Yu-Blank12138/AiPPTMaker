# 设计资源接口：预设布局、主题和示例 PPT；不要求用户登录。

from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.responses import StreamingResponse

from app.domain.content import Deck
from app.domain.layout import Layout, load_layouts
from app.domain.sample import load_sample_deck
from app.domain.theme import Theme, load_themes
from app.domain.validation import StructureIssue, validate_deck
from app.render.pptx import PPTX_MEDIA_TYPE, render_deck_to_pptx

router = APIRouter(prefix="/design", tags=["design"])


# GET /api/v1/design/layouts
# 职责：列出系统预设布局及槽位定义。
# 输入：无。
# 结果：返回 Layout 列表，供前端选择布局和理解槽位类型。
@router.get("/layouts", response_model=list[Layout])
def list_layouts() -> list[Layout]:
    """下发布局定义。

    前端本可直接读 shared/ 下的同一批文件，这个接口的作用是让两端
    在运行时校验读到的是同一份数据，也让 OpenAPI 里带上布局的类型定义。
    """
    return list(load_layouts().values())


# GET /api/v1/design/themes
# 职责：列出系统预设主题。
# 输入：无。
# 结果：返回 Theme 列表，包含主题颜色、字体等设计配置。
@router.get("/themes", response_model=list[Theme])
def list_themes() -> list[Theme]:
    return list(load_themes().values())


# GET /api/v1/design/sample-deck
# 职责：读取内置示例 PPT 的结构化内容。
# 输入：可选查询参数 theme_id。
# 结果：返回 Deck；指定主题时替换主题标识，不修改样例内容。
@router.get("/sample-deck", response_model=Deck)
def get_sample_deck(theme_id: str | None = Query(default=None)) -> Deck:
    deck = load_sample_deck()
    if theme_id is None:
        return deck

    if theme_id not in load_themes():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"未知主题：{theme_id}",
        )
    # 换主题只替换 theme_id，内容与页序原样保留
    return deck.model_copy(update={"theme_id": theme_id})


# GET /api/v1/design/sample-deck/issues
# 职责：检查内置示例 PPT 的内容结构。
# 输入：无。
# 结果：返回 StructureIssue 列表，用于开发验证。
@router.get("/sample-deck/issues", response_model=list[StructureIssue])
def get_sample_deck_issues() -> list[StructureIssue]:
    return validate_deck(load_sample_deck())


# GET /api/v1/design/sample-deck/pptx
# 职责：直接渲染并下载示例 PPTX。
# 输入：可选查询参数 theme_id。
# 结果：返回 PPTX 文件流，不依赖用户项目。
@router.get("/sample-deck/pptx")
def export_sample_deck(theme_id: str | None = Query(default=None)) -> StreamingResponse:
    deck = load_sample_deck()
    if theme_id is not None and theme_id not in load_themes():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"未知主题：{theme_id}",
        )

    buffer = render_deck_to_pptx(deck, theme_id)
    # 文件名含中文，必须用 RFC 5987 的 filename* 形式，否则部分浏览器会存成乱码
    filename = quote(f"{deck.title}.pptx")
    return StreamingResponse(
        buffer,
        media_type=PPTX_MEDIA_TYPE,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )

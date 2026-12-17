"""定义整份 PPT、单页和内容块的数据结构，供生成、编辑、校验与双端渲染使用。"""

from typing import Annotated, Literal

from pydantic import BaseModel, Field

from app.domain.block_style import BlockStyle
from app.domain.flex_layout import FlexContainer

BlockType = Literal[
    "text", "bullets", "image", "chart", "table", "kpi", "cards", "callout"
]
ImageSource = Literal["generated", "stock", "upload", "placeholder"]
ChartKind = Literal["bar", "column", "line", "pie"]
CalloutVariant = Literal["note", "source"]
SemanticRole = Literal[
    "title",
    "thesis",
    "evidence",
    "explanation",
    "example",
    "context",
    "decoration",
]


class BlockBase(BaseModel):
    """所有内容块的公共基类，统一保存块身份、槽位关联、编辑保护标记和样式覆盖。

    id 用来定位具体元素；固定布局下，slot_id 关联布局中同名的槽位，
    决定元素使用哪个预留位置。灵活布局下的位置由布局树关联内容块后计算。
    """

    id: str
    slot_id: str
    # 人工编辑过的内容默认受保护，AI 局部修改必须绕开它
    locked: bool = False
    # 语义角色与重要度供 flex 容量适配使用；旧数据缺字段时保持兼容。
    semantic_role: SemanticRole = "explanation"
    importance: int = Field(default=60, ge=0, le=100)
    # 相对主题的元素级样式覆盖；None / 空对象表示纯主题
    style: BlockStyle | None = None


class TextBlock(BlockBase):
    """保存一段文字，可用于标题、副标题或正文，具体视觉样式由布局和主题决定。"""

    type: Literal["text"] = "text"
    text: str


class BulletsBlock(BlockBase):
    """保存要点列表，每个 items 元素是一条文案，列表标记和样式由渲染器结合主题绘制。"""

    type: Literal["bullets"] = "bullets"
    items: list[str]


class ImageBlock(BlockBase):
    """描述图片的地址、替代文本、来源和署名，也支持图片缺失时的占位表示。"""

    type: Literal["image"] = "image"
    # source 为 placeholder 时没有真实图源，两端各自按主题色绘制几何占位图。
    # 这条降级路径保证图片获取失败不会阻断整份文稿。
    url: str | None = None
    # 可访问性要求图片必须有替代文本，因此不设默认空值
    alt: str
    source: ImageSource
    # 图库要求标注作者，署名信息必须随内容一起保存，否则界面无从展示
    credit: str | None = None


class ChartSeries(BaseModel):
    """保存图表中的一组数据，例如“收入”系列；values 按图表 categories 的顺序排列。"""

    name: str
    values: list[float]


class ChartBlock(BlockBase):
    """保存图表类型、分类标签、多组数值和单位，供网页与 PPTX 渲染器分别构造图表。"""

    type: Literal["chart"] = "chart"
    chart_type: ChartKind
    categories: list[str]
    series: list[ChartSeries]
    unit: str | None = None


class TableBlock(BlockBase):
    """保存表头和逐行的单元格文字，供渲染器生成网页表格或可编辑的 PPTX 表格。"""

    type: Literal["table"] = "table"
    header: list[str]
    rows: list[list[str]]


class KpiBlock(BlockBase):
    """保存一个关键指标的展示值、名称和可选说明，例如“37% / 收入增长率 / 同比”。"""

    type: Literal["kpi"] = "kpi"
    value: str
    label: str
    note: str | None = None


class CardItem(BaseModel):
    """描述卡片组中的单张卡片，包含小标题、说明文字和可选图标。"""

    title: str
    desc: str
    icon: str | None = None


class CardsBlock(BlockBase):
    """将至少一张卡片组织成一个内容块，用于表达并列要点或步骤等成组信息。"""

    type: Literal["cards"] = "cards"
    items: list[CardItem] = Field(min_length=1)


class CalloutBlock(BlockBase):
    """保存强调说明及可选图标，variant 区分普通提醒 note 和来源标注 source。"""

    type: Literal["callout"] = "callout"
    text: str
    icon: str | None = None
    variant: CalloutVariant = "note"


# 根据 JSON 中的 type 字段选择对应的块类型解析，例如 text 对应 TextBlock。
Block = Annotated[
    TextBlock
    | BulletsBlock
    | ImageBlock
    | ChartBlock
    | TableBlock
    | KpiBlock
    | CardsBlock
    | CalloutBlock,
    Field(discriminator="type"),
]


class Slide(BaseModel):
    """描述一页幻灯片，汇总内容块、布局选择、演讲备注和用于编辑冲突检查的版本号。

    fixed 模式按 layout_id 查找固定布局，再用块的 slot_id 匹配槽位；
    flex 模式通过 layout_tree 描述排布关系，由求解器计算各块的位置。
    """

    id: str
    layout_id: str
    blocks: list[Block]
    speaker_notes: str | None = None
    # 乐观锁版本号：AI 修改提交时带上它，不一致即判定冲突而非后写覆盖
    revision: int = 1
    # 缺省 fixed，兼容未写该字段的样本；flex 页须显式带 layout_tree
    layout_mode: Literal["fixed", "flex"] = "fixed"
    layout_tree: FlexContainer | None = None


class Deck(BaseModel):
    """PPT 的统一内容模型。

    内容、布局、主题三者分离：这里描述页面块内容；
    fixed 页几何来自布局槽位，flex 页几何来自 layout_tree，视觉表现来自主题。
    """

    id: str
    title: str
    theme_id: str
    slides: list[Slide]

    def slide_by_id(self, slide_id: str) -> Slide | None:
        """按页面 ID 查找文稿中的幻灯片，找不到时返回 None。"""
        return next((slide for slide in self.slides if slide.id == slide_id), None)

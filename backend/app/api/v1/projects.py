# 项目与输入材料接口；OwnedProject 依赖统一校验登录及项目归属。

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, Path, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.db import get_session
from app.domain.theme import (
    dump_overrides,
    empty_overrides,
    fonts_are_whitelisted,
    load_themes,
    resolve_project_theme,
)
from app.ingest.base import UnsupportedDocument
from app.ingest.upload import UploadRejected
from app.models.project import Project, ProjectSource
from app.models.user import User
from app.schemas.project import (
    ProjectCreate,
    ProjectDetail,
    ProjectPublic,
    ProjectThemeUpdate,
    ProjectUpdate,
    SourcePublic,
    TextSourceCreate,
)
from app.services.deck import load_slides, refresh_slide_issues
from app.services.sources import add_document_source, add_text_source, delete_source

router = APIRouter(prefix="/projects", tags=["projects"])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]


def _ensure_known_theme(theme_id: str | None) -> None:
    if theme_id is not None and theme_id not in load_themes():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"未知主题：{theme_id}",
        )


def _ensure_outline_unlocked(project: Project) -> None:
    # 已确认大纲对应一组确定的输入与参数；允许它们静默变化会让确认失去意义。
    if project.outline is not None and project.outline.status == "confirmed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="请先取消确认大纲",
        )


async def get_owned_project(
    project_id: Annotated[uuid.UUID, Path()],
    session: SessionDep,
    current_user: CurrentUser,
) -> Project:
    """按用户隔离取项目。

    别人的项目一律返回 404 而非 403，否则响应码本身就泄露了
    "该 id 存在" 这一信息。
    """
    result = await session.execute(
        select(Project).where(Project.id == project_id, Project.user_id == current_user.id)
    )
    project = result.scalar_one_or_none()
    if project is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="项目不存在")
    return project


OwnedProject = Annotated[Project, Depends(get_owned_project)]


# POST /api/v1/projects
# 职责：创建当前用户的 PPT 项目。
# 输入：ProjectCreate：标题、受众、语气、页数、主题、布局模式、内容密度。
# 结果：返回 ProjectDetail（201）；此步骤不调用 AI。
@router.post("", response_model=ProjectDetail, status_code=status.HTTP_201_CREATED)
async def create_project(
    body: ProjectCreate, session: SessionDep, current_user: CurrentUser
) -> Project:
    _ensure_known_theme(body.theme_id)

    project = Project(user_id=current_user.id, **body.model_dump())
    session.add(project)
    await session.commit()
    await session.refresh(project)
    return project


# GET /api/v1/projects
# 职责：列出当前用户的项目。
# 输入：无请求体。
# 结果：返回 ProjectPublic 列表，按更新时间倒序。
@router.get("", response_model=list[ProjectPublic])
async def list_projects(session: SessionDep, current_user: CurrentUser) -> list[Project]:
    result = await session.execute(
        select(Project)
        .where(Project.user_id == current_user.id)
        .order_by(Project.updated_at.desc())
    )
    return list(result.scalars())


# GET /api/v1/projects/{project_id}
# 职责：读取项目详情和输入材料。
# 输入：路径 project_id。
# 结果：返回 ProjectDetail；不存在或不属于当前用户时返回 404。
@router.get("/{project_id}", response_model=ProjectDetail)
async def get_project(project: OwnedProject) -> Project:
    return project


# PATCH /api/v1/projects/{project_id}
# 职责：修改项目生成参数。
# 输入：ProjectUpdate：只提交需要修改的字段。
# 结果：返回 ProjectDetail；大纲已确认时拒绝修改，换主题时清空旧覆盖。
@router.patch("/{project_id}", response_model=ProjectDetail)
async def update_project(
    body: ProjectUpdate, project: OwnedProject, session: SessionDep
) -> Project:
    _ensure_outline_unlocked(project)
    _ensure_known_theme(body.theme_id)

    data = body.model_dump(exclude_unset=True)
    if "theme_id" in data and data["theme_id"] != project.theme_id:
        project.theme_overrides = empty_overrides()
    for field, value in data.items():
        setattr(project, field, value)

    await session.commit()
    await session.refresh(project)
    return project


# PATCH /api/v1/projects/{project_id}/theme
# 职责：修改项目主题预设或局部样式覆盖。
# 输入：ProjectThemeUpdate：theme_id、overrides。
# 结果：返回 ProjectDetail 并刷新就绪页告警；大纲确认后仍允许调用。
@router.patch("/{project_id}/theme", response_model=ProjectDetail)
async def update_project_theme(
    body: ProjectThemeUpdate, project: OwnedProject, session: SessionDep
) -> Project:
    """更新主题预设或细粒度覆盖；大纲确认后仍可用。"""
    fields = body.model_fields_set
    if not fields:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="请提供 theme_id 或 overrides",
        )

    if "theme_id" in fields and body.theme_id is not None:
        _ensure_known_theme(body.theme_id)
        if body.theme_id != project.theme_id:
            project.theme_id = body.theme_id
            project.theme_overrides = empty_overrides()

    if "overrides" in fields:
        if body.overrides is None:
            project.theme_overrides = empty_overrides()
        else:
            if body.overrides.fonts is not None and not fonts_are_whitelisted(body.overrides.fonts):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="字体须选自系统提供的字体对",
                )
            project.theme_overrides = dump_overrides(body.overrides)

    theme = resolve_project_theme(project)
    slides = await load_slides(session, project.id)
    for slide in slides:
        if slide.status == "ready" and slide.blocks:
            refresh_slide_issues(slide, theme=theme)

    await session.commit()
    await session.refresh(project)
    return project


# DELETE /api/v1/projects/{project_id}
# 职责：删除当前用户的项目记录。
# 输入：路径 project_id。
# 结果：成功返回 204，无响应体。
@router.delete("/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_project(project: OwnedProject, session: SessionDep) -> None:
    await session.delete(project)
    await session.commit()


# POST /api/v1/projects/{project_id}/sources
# 职责：向项目添加主题或文本材料。
# 输入：TextSourceCreate：kind=topic/text、content。
# 结果：返回 SourcePublic（201）；大纲确认后须先取消确认。
@router.post(
    "/{project_id}/sources",
    response_model=SourcePublic,
    status_code=status.HTTP_201_CREATED,
)
async def create_text_source(
    body: TextSourceCreate, project: OwnedProject, session: SessionDep
) -> ProjectSource:
    _ensure_outline_unlocked(project)
    return await add_text_source(session, project, body)


# POST /api/v1/projects/{project_id}/sources/upload
# 职责：上传并解析项目文档材料。
# 输入：multipart/form-data：file。
# 结果：返回 SourcePublic（201），包含解析分段和警告；不合规文件返回 422。
@router.post(
    "/{project_id}/sources/upload",
    response_model=SourcePublic,
    status_code=status.HTTP_201_CREATED,
)
async def upload_source(
    project: OwnedProject,
    session: SessionDep,
    file: Annotated[UploadFile, File()],
) -> ProjectSource:
    _ensure_outline_unlocked(project)
    data = await file.read()
    try:
        return await add_document_source(
            session, project, file.filename or "", file.content_type, data
        )
    except (UploadRejected, UnsupportedDocument) as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(error)
        ) from error


# DELETE /api/v1/projects/{project_id}/sources/{source_id}
# 职责：删除项目中的一份输入材料。
# 输入：路径 source_id。
# 结果：成功返回 204；大纲确认后须先取消确认。
@router.delete(
    "/{project_id}/sources/{source_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_source(source_id: uuid.UUID, project: OwnedProject, session: SessionDep) -> None:
    _ensure_outline_unlocked(project)
    result = await session.execute(
        select(ProjectSource).where(
            ProjectSource.id == source_id, ProjectSource.project_id == project.id
        )
    )
    source = result.scalar_one_or_none()
    if source is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="输入材料不存在")

    await delete_source(session, source)

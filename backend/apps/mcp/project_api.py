"""MCP 专用业务路由。复用网页会话处理器，在读取和写入前额外校验项目成员。"""

from fastapi import APIRouter, Depends, Request

from apps.chat.models.chat_model import ChatQuestionBase, CreateChat
from apps.mcp.personal import available_workspaces
from apps.mcp.project_access import member_projects, require_chat_project, require_project
from apps.system.crud.tenant import attach_tenant_context
from apps.system.schemas.business_access import require_chatbi_business_user
from common.core.deps import CurrentUser, SessionDep

router = APIRouter(
    prefix="/project-mcp",
    dependencies=[Depends(require_chatbi_business_user)],
    include_in_schema=False,
)


@router.get("/datasource/accessible/list")
def list_projects(request: Request, session: SessionDep, current_user: CurrentUser):
    fields = {"id", "name", "description", "type", "status"}
    if getattr(request.state, "personal_mcp", False):
        items = []
        for workspace in available_workspaces(session, current_user):
            scoped_user = attach_tenant_context(current_user, workspace)
            for project in member_projects(session, scoped_user):
                items.append({
                    **project.model_dump(include=fields),
                    "workspace_id": workspace.public_id,
                    "workspace_name": workspace.name,
                })
        return sorted(items, key=lambda item: (item["workspace_name"], item["workspace_id"], item["name"], item["id"]))
    return [project.model_dump(include=fields) for project in member_projects(session, current_user)]


def check_list(session: SessionDep, current_user: CurrentUser, datasource_id: int):
    require_project(session, current_user, datasource_id)


def check_start(session: SessionDep, current_user: CurrentUser, create_chat_obj: CreateChat):
    require_project(session, current_user, create_chat_obj.datasource)


def check_history(session: SessionDep, current_user: CurrentUser, chart_id: int, record_id: int | None = None):
    require_chat_project(session, current_user, chart_id, record_id=record_id)


def check_question(
    request: Request, session: SessionDep, current_user: CurrentUser, request_question: ChatQuestionBase,
):
    request.state.mcp_datasource_id = require_chat_project(session, current_user, request_question.chat_id)


def check_task(session: SessionDep, current_user: CurrentUser, chat_record_id: int, chat_id: int):
    require_chat_project(session, current_user, chat_id, record_id=chat_record_id)

"""
脚本说明：这个脚本放MCP 服务相关的代码，把具体功能拆成清楚的函数和类供其他地方使用。
"""
# 作者：Junjun
# 日期：2025/7/1
import ipaddress
import json
import socket
from datetime import timedelta
from typing import Optional
from urllib.parse import urlsplit

import jwt
from fastapi import HTTPException, status, APIRouter
# from fastapi.security import OAuth2PasswordBearer
from jwt.exceptions import InvalidTokenError
from pydantic import ValidationError
from apps.chat.api.chat import create_chat, question_answer_inner
from apps.chat.models.chat_model import ChatMcp, CreateChat, ChatStart, McpQuestion, McpAssistant, ChatQuestion, \
    ChatFinishStep, McpDs
from apps.mcp.project_access import member_projects, require_chat_project
from apps.system.crud.user import apply_user_role_flags, authenticate
from apps.system.crud.user import get_db_user
from apps.system.models.user import UserModel
from apps.system.schemas.system_schema import BaseUserDTO, AssistantHeader
from apps.system.schemas.system_schema import UserInfoDTO
from common.core import security
from common.core.config import settings
from common.core.deps import SessionDep, Trans
from common.core.schemas import TokenPayload, XOAuth2PasswordBearer, Token
from common.core.security import create_access_token

reusable_oauth2 = XOAuth2PasswordBearer(
    tokenUrl=f"{settings.API_V1_STR}/login/access-token"
)

router = APIRouter(tags=["mcp"], prefix="/mcp")


_BLOCKED_MCP_ASSISTANT_HOSTS = {"localhost", "localhost.localdomain"}


def _is_forbidden_network_address(value: str) -> bool:
    """
    是什么：_is_forbidden_network_address 判断 MCP 外部助手 URL 是否指向内网或特殊地址。
    """
    try:
        address = ipaddress.ip_address(value.strip("[]"))
    except ValueError:
        return False
    return any(
        (
            address.is_loopback,
            address.is_private,
            address.is_link_local,
            address.is_multicast,
            address.is_reserved,
            address.is_unspecified,
        )
    )


def validate_mcp_assistant_url(url: str) -> str:
    """
    是什么：validate_mcp_assistant_url 在旧 MCP assistant 入口阻断 SSRF 高危地址。
    """
    parsed = urlsplit((url or "").strip())
    if parsed.scheme not in {"http", "https"}:
        raise HTTPException(status_code=400, detail="MCP assistant URL must use http or https")
    if not parsed.hostname:
        raise HTTPException(status_code=400, detail="MCP assistant URL host is required")
    if parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="MCP assistant URL userinfo is not allowed")

    hostname = parsed.hostname.strip().lower()
    if hostname in _BLOCKED_MCP_ASSISTANT_HOSTS or _is_forbidden_network_address(hostname):
        raise HTTPException(status_code=400, detail="MCP assistant URL host is not allowed")

    try:
        resolved_addresses = {
            item[4][0]
            for item in socket.getaddrinfo(hostname, parsed.port, type=socket.SOCK_STREAM)
            if item and len(item) >= 5 and item[4]
        }
    except socket.gaierror as exc:
        raise HTTPException(status_code=400, detail="MCP assistant URL host cannot be resolved") from exc

    if not resolved_addresses:
        raise HTTPException(status_code=400, detail="MCP assistant URL host cannot be resolved")
    if any(_is_forbidden_network_address(address) for address in resolved_addresses):
        raise HTTPException(status_code=400, detail="MCP assistant URL host is not allowed")
    return url


# @router.post("/access_token", operation_id="access_token")
# def local_login(
#         session: SessionDep,
#         form_data: Annotated[OAuth2PasswordRequestForm, Depends()]
# ) -> Token:
#     user = authenticate(session=session, account=form_data.username, password=form_data.password)
#     if not user:
#         raise HTTPException(status_code=400, detail="Incorrect account or password")
#     access_token_expires = timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
#     user_dict = user.to_dict()
#     return Token(access_token=create_access_token(
#         user_dict, expires_delta=access_token_expires
#     ))


def get_user(session: SessionDep, token: str):
    """
    是什么：get_user 是一个可以复用的小步骤，负责MCP 服务相关的一件事。
    谁调用：后端其他代码在需要这个功能时会调用它。
    做了什么：把MCP 服务需要的数据找出来，整理成后面好用的样子。
    """
    try:
        payload = jwt.decode(
            token, settings.SECRET_KEY, algorithms=[security.ALGORITHM]
        )
        token_data = TokenPayload(**payload)
    except (InvalidTokenError, ValidationError):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Could not validate credentials",
        )
    # session_user = await get_user_info(session=session, user_id=token_data.id)

    db_user: UserModel = get_db_user(session=session, user_id=token_data.id)
    session_user = UserInfoDTO.model_validate(db_user.model_dump())
    session_user = apply_user_role_flags(session_user)
    session_user.language = 'zh-CN'

    session_user = UserInfoDTO.model_validate(session_user)
    if not session_user:
        raise HTTPException(status_code=404, detail="User not found")

    if session_user.status != 1:
        raise HTTPException(status_code=400, detail="Inactive user")
    return session_user


@router.post("/mcp_start", operation_id="mcp_start")
async def mcp_start(session: SessionDep, chat: ChatStart):
    """
    是什么：mcp_start 是一个接口入口，负责接住MCP 服务相关请求。
    谁调用：前端或外部系统调用对应接口时，FastAPI 会把请求交给它。
    做了什么：把MCP 服务里这一步需要处理的内容整理好，交给后面的代码继续用。
    """
    user: BaseUserDTO = authenticate(session=session, account=chat.username, password=chat.password)
    if not user:
        raise HTTPException(status_code=400, detail="Incorrect account or password")

    access_token_expires = timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    user_dict = user.to_dict()
    t = Token(access_token=create_access_token(
        user_dict, expires_delta=access_token_expires
    ))
    c = create_chat(session, user, CreateChat(origin=1), False)
    return {"access_token": t.access_token, "chat_id": c.id}


@router.post("/mcp_ds_list", operation_id="mcp_datasource_list")
async def datasource_list(session: SessionDep, trans: Trans, mcp_ds: McpDs):
    """
    是什么：datasource_list 是一个接口入口，负责接住MCP 服务相关请求。
    谁调用：前端或外部系统调用对应接口时，FastAPI 会把请求交给它。
    做了什么：把MCP 服务里这一步需要处理的内容整理好，交给后面的代码继续用。
    """
    session_user = get_user(session, mcp_ds.token)
    ds_list = member_projects(session, session_user)
    result = []
    for item in ds_list:
        dic = item.model_dump()
        dic.pop('embedding', None)
        dic.pop('table_relation', None)
        dic.pop('recommended_config', None)
        dic.pop('configuration', None)
        result.append(dic)
    return result


#
#
# @router.get("/model_list", operation_id="get_model_list")
# async def get_model_list(session: SessionDep):
#     return session.query(AiModelDetail).all()


@router.post("/mcp_question", operation_id="mcp_question")
async def mcp_question(session: SessionDep, trans: Trans, chat: McpQuestion):
    """
    是什么：mcp_question 是一个接口入口，负责接住MCP 服务相关请求。
    谁调用：前端或外部系统调用对应接口时，FastAPI 会把请求交给它。
    做了什么：把MCP 服务里这一步需要处理的内容整理好，交给后面的代码继续用。
    """
    session_user = get_user(session, chat.token)
    lang = chat.lang
    if lang in ["zh-CN", "zh-TW", "en", "ko-KR"]:
        session_user.language = lang
    ds_id: Optional[int] = None
    if chat.datasource_id:
        if isinstance(chat.datasource_id, str):
            if chat.datasource_id.strip() == "":
                ds_id = None
            else:
                try:
                    ds_id = int(chat.datasource_id.strip())
                except ValueError:
                    raise HTTPException(status_code=400, detail="Invalid datasource ID")
        elif isinstance(chat.datasource_id, int):
            ds_id = chat.datasource_id
        else:
            raise HTTPException(status_code=400, detail="Invalid datasource ID")

    ds_id = require_chat_project(session, session_user, chat.chat_id, initial_project_id=ds_id)
    mcp_chat = ChatMcp(token=chat.token, chat_id=chat.chat_id, question=chat.question, datasource_id=ds_id)

    return await question_answer_inner(session=session, current_user=session_user, request_question=mcp_chat,
                                       in_chat=False, stream=chat.stream, return_img=chat.return_img)


# 外部助手接口
@router.post("/mcp_assistant", operation_id="mcp_assistant")
async def mcp_assistant(session: SessionDep, chat: McpAssistant):
    """
    是什么：mcp_assistant 是一个接口入口，负责接住MCP 服务相关请求。
    谁调用：前端或外部系统调用对应接口时，FastAPI 会把请求交给它。
    做了什么：把MCP 服务里这一步需要处理的内容整理好，交给后面的代码继续用。
    """
    session_user = get_user(session, chat.token)
    validate_mcp_assistant_url(chat.url)
    c = create_chat(session, session_user, CreateChat(origin=1), False)

    # 构建助手参数
    configuration = {"endpoint": chat.url}
    # authorization = [{"key": "x-de-token",
    #                 "value": "eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.eyJ1aWQiOjEsIm9pZCI6MSwiZXhwIjoxNzU4NTEyMDA2fQ.3NR-pgnADLdXZtI3dXX5-LuxfGYRvYD9kkr2de7KRP0",
    #                 "target": "header"}]
    mcp_assistant_header = AssistantHeader(id=1, name='mcp_assist', domain='', type=1,
                                           configuration=json.dumps(configuration),
                                           certificate=chat.authorization)

    # 助手问题
    mcp_chat = ChatQuestion(chat_id=c.id, question=chat.question)
    # 提问
    return await question_answer_inner(session=session, current_user=session_user, request_question=mcp_chat,
                                       current_assistant=mcp_assistant_header,
                                       in_chat=False, stream=chat.stream, finish_step=ChatFinishStep.QUERY_DATA)

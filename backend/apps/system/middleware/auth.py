"""
脚本说明：这个脚本放系统管理的请求中间件，在接口真正执行前处理登录、租户或请求上下文。
"""

import base64
from urllib.parse import quote

import jwt
from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi.security.utils import get_authorization_scheme_param
from sqlmodel import Session
from starlette.middleware.base import BaseHTTPMiddleware

from apps.system.crud.apikey_manage import get_api_key
from apps.system.crud.assistant import get_assistant_info, get_assistant_user
from apps.system.crud.tenant import (
    DEFAULT_TENANT_ID,
    DEFAULT_TENANT_NAME,
    TENANT_ROLE_MEMBER,
    TenantContext,
    auto_assign_tenants_by_email_domain,
    attach_tenant_context,
    ensure_user_sample_workspace_membership,
    get_active_tenant,
    resolve_current_tenant,
    user_belongs_to_tenant,
    validate_tenant_security_policy,
)
from apps.system.crud.user import get_user_by_account, get_user_info
from apps.system.crud.user import is_platform_admin
from apps.system.models.system_model import ApiKeyModel, AssistantModel
from apps.system.schemas.access_context import require_tenant_id
from apps.system.schemas.system_schema import AssistantHeader, UserInfoDTO
from apps.system.workbench.session import decode_bi_token, session_valid
from common.core import security
from common.core.config import settings
from common.core.db import engine
from common.core.deps import get_i18n
from common.core.response_middleware import cors_headers_for_request
from common.core.schemas import TokenPayload
from common.utils.locale import I18n
from common.utils.utils import AppLogUtil, get_origin_from_referer
from common.utils.whitelist import whiteUtils

TENANT_CONTEXT_RESPONSE_HEADERS = {
    "id": "X-SHUZHI-CURRENT-TENANT-ID",
    "public_id": "X-SHUZHI-CURRENT-TENANT-PUBLIC-ID",
    "name": "X-SHUZHI-CURRENT-TENANT-NAME",
    "role": "X-SHUZHI-CURRENT-TENANT-ROLE",
    "status": "X-SHUZHI-CURRENT-WORKSPACE-STATUS",
}


class TokenMiddleware(BaseHTTPMiddleware):



    """
    类说明：TokenMiddleware 用来在请求进入接口前先做一层处理，比如登录、租户或响应格式。
    """
    def __init__(self, app):
        """
        是什么：TokenMiddleware.__init__ 是 TokenMiddleware 里的一个步骤，帮它完成系统管理相关的一件事。
        谁调用：创建 TokenMiddleware 这个对象时，Python 会先调用它。
        做了什么：把这个对象刚创建时需要的信息先放好。
        """
        super().__init__(app)

    async def dispatch(self, request, call_next):

        """
        是什么：TokenMiddleware.dispatch 是 TokenMiddleware 里的一个步骤，帮它完成系统管理相关的一件事。
        谁调用：每个请求经过这个中间件时，FastAPI 会调用它。
        做了什么：把系统管理的主要流程跑起来，一步步调用需要的处理。
        """
        if self.is_options(request) or whiteUtils.is_whitelisted(request.url.path):
            return await call_next(request)
        assistantTokenKey = settings.ASSISTANT_TOKEN_KEY
        assistantToken = request.headers.get(assistantTokenKey)
        askToken = request.headers.get("X-SHUZHI-ASK-TOKEN")
        trans = await get_i18n(request)
        if askToken:
            validate_pass, data = await self.validateAskToken(request, askToken, trans)
            if validate_pass:
                request.state.current_user = data
                response = await call_next(request)
                return self._with_tenant_context_headers(request, response)
            message = trans('i18n_permission.authenticate_invalid', msg = data)
            return JSONResponse(message, status_code=401, headers=cors_headers_for_request(request))
        #if assistantToken and assistantToken.lower().startswith("assistant "):
        if assistantToken:
            validator: tuple[any] = await self.validateAssistant(request, assistantToken, trans)
            if validator[0]:
                request.state.current_user = validator[1]
                if request.state.current_user and trans.lang:
                    request.state.current_user.language = trans.lang
                request.state.assistant = validator[2]
                origin = request.headers.get("X-SHUZHI-HOST-ORIGIN") or get_origin_from_referer(request)
                if origin and validator[2]:
                    request.state.assistant.request_origin = origin
                response = await call_next(request)
                return self._with_tenant_context_headers(request, response)
            message = trans('i18n_permission.authenticate_invalid', msg = validator[1])
            return JSONResponse(message, status_code=401, headers=cors_headers_for_request(request))
        # 校验通过
        tokenkey = settings.TOKEN_KEY
        token = request.headers.get(tokenkey)
        validate_pass, data = await self.validateToken(request, token, trans)
        if validate_pass:
            request.state.current_user = data
            response = await call_next(request)
            return self._with_tenant_context_headers(request, response)

        message = trans('i18n_permission.authenticate_invalid', msg = data)
        return JSONResponse(message, status_code=401, headers=cors_headers_for_request(request))

    def is_options(self, request: Request):
        """
        是什么：TokenMiddleware.is_options 是 TokenMiddleware 里的一个步骤，帮它完成系统管理相关的一件事。
        谁调用：拿到 TokenMiddleware 对象的代码，需要完成这个动作时会调用它。
        做了什么：把系统管理里这一步需要处理的内容整理好，交给后面的代码继续用。
        """
        return request.method == "OPTIONS"

    def _tenant_id_from_request(
        self,
        request: Request,
        token_tenant_id: int | None = None,
        *,
        allow_header_override: bool = True,
    ) -> int | None:
        """
        是什么：TokenMiddleware._tenant_id_from_request 是 TokenMiddleware 里的一个步骤，帮它完成系统管理相关的一件事。
        谁调用：拿到 TokenMiddleware 对象的代码，需要完成这个动作时会调用它。
        做了什么：把系统管理里这一步需要处理的内容整理好，交给后面的代码继续用。
        """
        if not allow_header_override:
            return token_tenant_id
        raw = request.headers.get("X-SHUZHI-TENANT-ID")
        if not raw:
            return token_tenant_id
        try:
            return int(raw)
        except (TypeError, ValueError):
            return token_tenant_id

    def _with_tenant_context_headers(self, request: Request, response):
        """
        是什么：TokenMiddleware._with_tenant_context_headers 是 TokenMiddleware 里的一个步骤，帮它完成系统管理相关的一件事。
        谁调用：拿到 TokenMiddleware 对象的代码，需要完成这个动作时会调用它。
        做了什么：把系统管理里这一步需要处理的内容整理好，交给后面的代码继续用。
        """
        tenant = getattr(request.state, "current_tenant", None)
        user = getattr(request.state, "current_user", None)
        tenant_id = getattr(tenant, "id", None) or getattr(user, "tenant_id", None)
        if tenant_id is None:
            return response

        values = {
            "id": tenant_id,
            "public_id": quote(str(getattr(tenant, "public_id", None) or getattr(user, "tenant_public_id", None) or "")),
            "name": quote(str(getattr(tenant, "name", None) or getattr(user, "tenant_name", None) or "")),
            "role": quote(str(getattr(tenant, "role", None) or getattr(user, "tenant_role", None) or "")),
            "status": quote(str(getattr(user, "workspace_status", None) or "active")),
        }
        for key, header in TENANT_CONTEXT_RESPONSE_HEADERS.items():
            response.headers[header] = str(values.get(key) or "")

        exposed = response.headers.get("Access-Control-Expose-Headers")
        exposed_values = {item.strip() for item in (exposed or "").split(",") if item.strip()}
        exposed_values.update(TENANT_CONTEXT_RESPONSE_HEADERS.values())
        response.headers["Access-Control-Expose-Headers"] = ", ".join(sorted(exposed_values))
        return response

    def _apply_session_auth_origin(self, user: UserInfoDTO, auth_origin: int | None) -> UserInfoDTO:
        """
        是什么：TokenMiddleware._apply_session_auth_origin 是 TokenMiddleware 里的一个步骤，帮它完成系统管理相关的一件事。
        谁调用：拿到 TokenMiddleware 对象的代码，需要完成这个动作时会调用它。
        做了什么：把系统管理里这一步需要处理的内容整理好，交给后面的代码继续用。
        """
        if auth_origin is None:
            return user
        user.origin = int(auth_origin)
        return user

    def _attach_tenant(
        self,
        request: Request,
        session: Session,
        user: UserInfoDTO,
        token_tenant_id: int | None = None,
        *,
        allow_header_tenant_override: bool = True,
    ) -> UserInfoDTO:
        """
        是什么：TokenMiddleware._attach_tenant 是 TokenMiddleware 里的一个步骤，帮它完成系统管理相关的一件事。
        谁调用：拿到 TokenMiddleware 对象的代码，需要完成这个动作时会调用它。
        做了什么：把系统管理里这一步需要处理的内容整理好，交给后面的代码继续用。
        """
        platform_workspace_delegate = (
            request.headers.get("X-SHUZHI-PLATFORM-WORKSPACE-DELEGATE") == "1"
            and is_platform_admin(user)
        )
        requested_tenant_id = self._tenant_id_from_request(
            request,
            token_tenant_id,
            allow_header_override=allow_header_tenant_override,
        )
        if is_platform_admin(user) and not platform_workspace_delegate:
            requested_tenant_id = None
        tenant = resolve_current_tenant(
            session,
            user,
            requested_tenant_id=requested_tenant_id,
            platform_workspace_delegate=platform_workspace_delegate,
        )
        if tenant is not None:
            validate_tenant_security_policy(
                session,
                tenant_id=int(tenant.id),
                user=user,
            )
        request.state.current_tenant = tenant
        return attach_tenant_context(
            user,
            tenant,
            platform_workspace_delegate=platform_workspace_delegate,
        )

    def _assistant_tenant_id_from_payload(self, payload: dict, assistant_info: AssistantModel) -> int:
        """
        是什么：TokenMiddleware._assistant_tenant_id_from_payload 是 TokenMiddleware 里的一个步骤，帮它完成系统管理相关的一件事。
        谁调用：拿到 TokenMiddleware 对象的代码，需要完成这个动作时会调用它。
        做了什么：把系统管理里这一步需要处理的内容整理好，交给后面的代码继续用。
        """
        assistant_tenant_id = require_tenant_id(getattr(assistant_info, "tenant_id", None))
        payload_tenant_id = payload.get("tenant_id")
        if payload_tenant_id and int(payload_tenant_id) != assistant_tenant_id:
            raise PermissionError("Token tenant payload mismatch!")
        return assistant_tenant_id

    def _attach_assistant_tenant(
        self,
        request: Request,
        session: Session,
        user: UserInfoDTO,
        assistant_info: AssistantModel,
    ) -> UserInfoDTO:
        """
        是什么：TokenMiddleware._attach_assistant_tenant 是 TokenMiddleware 里的一个步骤，帮它完成系统管理相关的一件事。
        谁调用：拿到 TokenMiddleware 对象的代码，需要完成这个动作时会调用它。
        做了什么：把系统管理里这一步需要处理的内容整理好，交给后面的代码继续用。
        """
        tenant_id = require_tenant_id(getattr(assistant_info, "tenant_id", None))
        try:
            tenant = get_active_tenant(session, tenant_id=tenant_id)
        except Exception:
            tenant = None
        if tenant:
            context = TenantContext(
                id=int(tenant.id),
                public_id=getattr(tenant, "public_id", None),
                name=tenant.name,
                role=TENANT_ROLE_MEMBER,
            )
        elif tenant_id == DEFAULT_TENANT_ID:
            context = TenantContext(
                id=DEFAULT_TENANT_ID,
                public_id=None,
                name=DEFAULT_TENANT_NAME,
                role=TENANT_ROLE_MEMBER,
            )
        else:
            raise PermissionError("Assistant tenant is disabled or does not exist")
        request.state.current_tenant = context
        return attach_tenant_context(user, context)

    def _api_key_workspace(self, request: Request, session: Session, user: UserInfoDTO,
                           key: ApiKeyModel, bound_tenant_id: int | None):
        is_mcp = request.scope.get("path", "").startswith(f"{settings.API_V1_STR}/project-mcp/")
        personal = request.scope.get("shuzhi.personal_mcp") if is_mcp else None
        tenant_id = bound_tenant_id
        if personal is not None:
            # 签名仍绑定原密钥。只有进程内的个人 MCP 能选择目标空间，不能自动加入空间。
            verified_uid, target = personal
            if target is not None:
                tenant_id = target
            if (verified_uid != key.uid or user.id != key.uid or is_platform_admin(user)
                    or not user_belongs_to_tenant(session, user.id, tenant_id)):
                return False, "MCP workspace access denied!"
            request.state.personal_mcp = True
        else:
            changed = bool(auto_assign_tenants_by_email_domain(session, user))
            changed = bool(ensure_user_sample_workspace_membership(session, user)) or changed
            if changed:
                session.commit()
        user = self._attach_tenant(
            request, session, user, tenant_id, allow_header_tenant_override=not bool(key.tenant_id),
        )
        expected = tenant_id if personal is not None else key.tenant_id
        if is_mcp and user.tenant_id != expected:
            return False, "MCP credential workspace mismatch!"
        return True, user

    async def validateAskToken(self, request: Request, askToken: str | None, trans: I18n):
        """
        是什么：TokenMiddleware.validateAskToken 是 TokenMiddleware 里的一个步骤，帮它完成系统管理相关的一件事。
        谁调用：拿到 TokenMiddleware 对象的代码，需要完成这个动作时会调用它。
        做了什么：检查系统管理里的数据、权限或配置是否合法，不对就及时拦住。
        """
        if not askToken:
            return False, "Miss Token[X-SHUZHI-ASK-TOKEN]!"
        schema, param = get_authorization_scheme_param(askToken)
        if schema.lower() != "sk":
            return False, "Token schema error!"
        try:
            unverified_payload = jwt.decode(
                param, options={"verify_signature": False, "verify_exp": False}, algorithms=[security.ALGORITHM]
            )
            access_key = unverified_payload.get('access_key', None)

            if not access_key:
                return False, "Miss access_key payload error!"
            with Session(engine) as session:
                unverified_tenant_id = unverified_payload.get("tenant_id") or self._tenant_id_from_request(request, None)
                api_key_model = await get_api_key(session, access_key, tenant_id=unverified_tenant_id)
                api_key_model = ApiKeyModel.model_validate(api_key_model) if api_key_model else None
                if not api_key_model:
                    api_key_model = await get_api_key(session, access_key)
                    api_key_model = ApiKeyModel.model_validate(api_key_model) if api_key_model else None
                if not api_key_model:
                    return False, "Invalid access_key!"
                if not api_key_model.status:
                    return False, "Disabled access_key!"
                payload = jwt.decode(
                    param, api_key_model.secret_key, algorithms=[security.ALGORITHM]
                )
                if payload.get('access_key') != access_key:
                    return False, "Token access_key payload mismatch!"
                api_key_tenant_id = getattr(api_key_model, "tenant_id", None)
                payload_tenant_id = payload.get("tenant_id")
                header_tenant_id = self._tenant_id_from_request(request, None)
                bound_tenant_id = api_key_tenant_id or payload_tenant_id or header_tenant_id
                if api_key_tenant_id and payload_tenant_id and int(payload_tenant_id) != int(api_key_tenant_id):
                    return False, "Token tenant payload mismatch!"
                if api_key_tenant_id and header_tenant_id and int(header_tenant_id) != int(api_key_tenant_id):
                    return False, "Token tenant header mismatch!"
                uid = api_key_model.uid
                session_user = await get_user_info(session = session, user_id = uid, tenant_id=bound_tenant_id)
                if not session_user:
                    message = trans('i18n_not_exist', msg = trans('i18n_user.account'))
                    raise Exception(message)
                session_user = UserInfoDTO.model_validate(session_user)
                if session_user.status != 1:
                    message = trans('i18n_login.user_disable', msg = trans('i18n_concat_admin'))
                    raise Exception(message)
                return self._api_key_workspace(request, session, session_user, api_key_model, bound_tenant_id)
        except Exception as e:
            msg = str(e)
            AppLogUtil.exception(f"Token validation error: {msg}")
            if 'expired' in msg:
                return False, jwt.ExpiredSignatureError(trans('i18n_permission.token_expired'))
            return False, e

    async def validateToken(self, request: Request, token: str | None, trans: I18n):
        """
        是什么：TokenMiddleware.validateToken 是 TokenMiddleware 里的一个步骤，帮它完成系统管理相关的一件事。
        谁调用：拿到 TokenMiddleware 对象的代码，需要完成这个动作时会调用它。
        做了什么：检查系统管理里的数据、权限或配置是否合法，不对就及时拦住。
        """
        if not token:
            return False, f"Miss Token[{settings.TOKEN_KEY}]!"
        schema, param = get_authorization_scheme_param(token)
        if schema.lower() != "bearer":
            return False, "Token schema error!"
        try:
            payload = decode_bi_token(param)
            if "aud" in payload and not await session_valid(payload):
                return False, "工作台登录已失效，请重新打开应用"
            token_data = TokenPayload(**payload)
            with Session(engine) as session:
                session_user = await get_user_info(
                    session=session,
                    user_id=token_data.id,
                    tenant_id=token_data.tenant_id,
                )
                if not session_user:
                    message = trans('i18n_not_exist', msg = trans('i18n_user.account'))
                    raise Exception(message)
                session_user = UserInfoDTO.model_validate(session_user)
                if session_user.status != 1:
                    message = trans('i18n_login.user_disable', msg = trans('i18n_concat_admin'))
                    raise Exception(message)
                if "aud" in payload and is_platform_admin(session_user) != bool(payload.get("wb_admin")):
                    return False, "工作台登录权限已变更，请重新登录"
                session_user = self._apply_session_auth_origin(session_user, token_data.auth_origin)
                # Workbench provisions new members at account creation. Reusing an
                # existing account must not add or reactivate workspace memberships.
                if "aud" not in payload:
                    changed = bool(auto_assign_tenants_by_email_domain(session, session_user))
                    changed = bool(ensure_user_sample_workspace_membership(session, session_user)) or changed
                    if changed:
                        session.commit()
                session_user = self._attach_tenant(request, session, session_user, token_data.tenant_id)
                return True, session_user
        except Exception as e:
            msg = str(e)
            AppLogUtil.exception(f"Token validation error: {msg}")
            if 'expired' in msg:
                return False, jwt.ExpiredSignatureError(trans('i18n_permission.token_expired'))
            return False, e


    async def validateAssistant(self, request: Request, assistantToken: str | None, trans: I18n) -> tuple[any]:
        """
        是什么：TokenMiddleware.validateAssistant 是 TokenMiddleware 里的一个步骤，帮它完成系统管理相关的一件事。
        谁调用：拿到 TokenMiddleware 对象的代码，需要完成这个动作时会调用它。
        做了什么：检查系统管理里的数据、权限或配置是否合法，不对就及时拦住。
        """
        if not assistantToken:
            return False, f"Miss Token[{settings.TOKEN_KEY}]!"
        schema, param = get_authorization_scheme_param(assistantToken)

        try:
            if schema.lower() == 'embedded':
                return await self.validateEmbedded(request, param, trans)
            if schema.lower() != "assistant":
                return False, "Token schema error!"
            payload = jwt.decode(
                param, settings.SECRET_KEY, algorithms=[security.ALGORITHM]
            )
            if not payload['assistant_id']:
                return False, "Miss assistant payload error!"
            with Session(engine) as session:
                """ session_user = await get_user_info(session = session, user_id = token_data.id)
                session_user = UserInfoDTO.model_validate(session_user) """
                token_data = TokenPayload(**payload)
                assistant_info = await get_assistant_info(
                    session=session,
                    assistant_id=payload['assistant_id'],
                    tenant_id=payload.get("tenant_id"),
                )
                assistant_info = AssistantModel.model_validate(assistant_info)
                self._assistant_tenant_id_from_payload(payload, assistant_info)
                session_user = get_assistant_user(id = token_data.id)
                session_user = self._attach_assistant_tenant(request, session, session_user, assistant_info)
                assistant_info = AssistantHeader.model_validate(assistant_info.model_dump(exclude_unset=True))
                assistant_info.online = bool(payload.get("assistant_online", False))

                return True, session_user, assistant_info
        except Exception as e:
            AppLogUtil.exception(f"Assistant validation error: {str(e)}")
            # Return False and the exception message
            return False, e

    async def validateEmbedded(self, request: Request, param: str, trans: I18n) -> tuple[any]:
        """
        是什么：TokenMiddleware.validateEmbedded 是 TokenMiddleware 里的一个步骤，帮它完成系统管理相关的一件事。
        谁调用：拿到 TokenMiddleware 对象的代码，需要完成这个动作时会调用它。
        做了什么：检查系统管理里的数据、权限或配置是否合法，不对就及时拦住。
        """
        try:
            unverified_payload: dict = jwt.decode(
                param,
                options={"verify_signature": False, "verify_exp": False},
                algorithms=[security.ALGORITHM]
            )
            app_key = unverified_payload.get('appId', '')
            embeddedId = unverified_payload.get('embeddedId', None)
            if not embeddedId:
                embeddedId = xor_decrypt(app_key)
            with Session(engine) as session:
                assistant_info = await get_assistant_info(
                    session=session,
                    assistant_id=embeddedId,
                    tenant_id=unverified_payload.get("tenant_id"),
                )
                assistant_info = AssistantModel.model_validate(assistant_info)
                payload = jwt.decode(
                    param, assistant_info.app_secret, algorithms=[security.ALGORITHM]
                )
                self._assistant_tenant_id_from_payload(payload, assistant_info)
                verified_embedded_id = payload.get('embeddedId', None)
                if not verified_embedded_id and payload.get('appId'):
                    verified_embedded_id = xor_decrypt(payload.get('appId'))
                if str(verified_embedded_id) != str(embeddedId):
                    return False, "Token embeddedId payload mismatch!"
                account = payload.get('account')
                if not account:
                    return False, "Miss account payload error!"
                assistant_info = AssistantHeader.model_validate(assistant_info.model_dump(exclude_unset=True))
                """ session_user = await get_user_info(session = session, user_id = token_data.id)
                session_user = UserInfoDTO.model_validate(session_user) """
                session_user = get_user_by_account(session = session, account=account)
                if not session_user:
                    message = trans('i18n_not_exist', msg = trans('i18n_user.account'))
                    raise Exception(message)
                session_user = await get_user_info(
                    session=session,
                    user_id=session_user.id,
                    tenant_id=getattr(assistant_info, "tenant_id", None),
                )

                session_user = UserInfoDTO.model_validate(session_user)
                if session_user.status != 1:
                    message = trans('i18n_login.user_disable', msg = trans('i18n_concat_admin'))
                    raise Exception(message)
                session_user = self._attach_assistant_tenant(request, session, session_user, assistant_info)
                return True, session_user, assistant_info
        except Exception as e:
            AppLogUtil.exception(f"Embedded validation error: {str(e)}")
            # Return False and the exception message
            return False, e

def xor_decrypt(encrypted_str: str, key: int = 0xABCD1234) -> int:
    """
    是什么：xor_decrypt 是一个可以复用的小步骤，负责系统管理相关的一件事。
    谁调用：后端其他代码在需要这个功能时会调用它。
    做了什么：把系统管理里这一步需要处理的内容整理好，交给后面的代码继续用。
    """
    encrypted_bytes = base64.urlsafe_b64decode(encrypted_str)
    hex_str = encrypted_bytes.hex()
    encrypted_num = int(hex_str, 16)
    return encrypted_num ^ key

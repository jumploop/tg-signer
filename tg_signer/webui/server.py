"""FastAPI 后端：为 Vue 前端提供 REST API 并托管静态产物。

复用 ``tg_signer.webui`` 下不依赖 UI 框架的逻辑模块（``data`` /
``account`` / ``runner`` / ``auth``），将原 NiceGUI 页面改造成
前后端分离架构。后端只提供 API 与静态文件服务，前端为
``tg_signer/webui/frontend/``（Vue 3 + Vite），构建产物位于
``tg_signer/webui/static``。
"""

from __future__ import annotations

import asyncio
import logging
import os
import pathlib
import secrets
import threading
import time
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from tg_signer.ai_tools import OpenAIConfigManager, test_openai_connection
from tg_signer.automation.engine import UserAutomation
from tg_signer.webui import account as account_mod
from tg_signer.webui import auth as auth_helpers
from tg_signer.webui import data as data_mod
from tg_signer.webui import runner as runner_mod

AUTH_CODE_ENV = "TG_SIGNER_GUI_AUTHCODE"

logger = logging.getLogger("tg-signer")

LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}

_auth_storage: Dict[str, Any] = {}
_auth_storage_lock = threading.Lock()

_STATE_SWITCH_LOCK = threading.Lock()

_AUTH_LOGIN_LOCK = threading.Lock()
_AUTH_LOGIN_LAST: Dict[str, float] = {}
_AUTH_LOGIN_MIN_INTERVAL = 1.0

state = data_mod.UIState(create=False)

SIGNER_TEMPLATE: Dict[str, object] = {
    "chats": [
        {
            "chat_id": "@channel_or_user",
            "message_thread_id": None,
            "name": "示例任务",
            "delete_after": None,
            "actions": [{"action": 1, "text": "签到"}],
            "action_interval": 1,
        }
    ],
    "sign_at": "0 6 * * *",
    "random_seconds": 0,
    "sign_interval": 1,
}


def _expected_auth_code() -> Optional[str]:
    return os.environ.get(AUTH_CODE_ENV) or None


class StateBody(BaseModel):
    workdir: str


class LmConfigBody(BaseModel):
    api_key: str
    base_url: Optional[str] = None
    model: Optional[str] = None


class AccountBody(BaseModel):
    account: str


class LoginCodeBody(BaseModel):
    account: str
    phone: str


class LoginCompleteBody(BaseModel):
    account: str
    code: str
    password: Optional[str] = None


class QrPasswordBody(BaseModel):
    account: str
    password: str


class RunStartBody(BaseModel):
    kind: str
    tasks: List[str]
    account: str
    proxy: Optional[str] = None


class RunStopBody(BaseModel):
    kind: str
    account: str


class AuthBody(BaseModel):
    code: str


def require_auth(
    authorization: Optional[str] = Header(default=None),
) -> None:
    expected = _expected_auth_code()
    if not expected:
        return
    with _auth_storage_lock:
        provided = (authorization or "").encode("utf-8")
        wanted = f"Bearer {expected}".encode("utf-8")
        if secrets.compare_digest(provided, wanted):
            return
        auth_helpers.record_auth_failure(_auth_storage)
        remaining = auth_helpers.auth_lock_remaining(_auth_storage)
        if remaining > 0:
            raise HTTPException(
                status_code=429,
                detail=f"尝试次数过多，请 {remaining:.0f} 秒后再试",
            )
        raise HTTPException(status_code=401, detail="未授权或授权码错误")


async def _reap_login_sessions_forever() -> None:
    """定期回收过期 / 被放弃的登录会话。

    登录会话持有 ``<account>.session``（含 -journal）。用户关掉登录弹窗后
    不会再调用任何登录接口，TTL 就没有触发点 —— WebUI 进程会一直握着该文件，
    随后「获取最近对话 / 登出」直接撞 ``database is locked``。
    """
    while True:
        await asyncio.sleep(30)
        try:
            closed = await asyncio.to_thread(account_mod.prune_login_sessions)
        except Exception:  # noqa: BLE001
            logger.warning("回收登录会话失败", exc_info=True)
            continue
        if closed:
            logger.info("已回收过期的登录会话: %s", closed)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    data_mod._setup_webui_logger(state.workdir)
    reaper = asyncio.create_task(_reap_login_sessions_forever())
    try:
        yield
    finally:
        reaper.cancel()
        try:
            await reaper
        except asyncio.CancelledError:
            pass
        try:
            account_mod.close_all_login_sessions()
        except Exception:  # noqa: BLE001
            logger.warning("关闭登录会话失败", exc_info=True)
        stopped = runner_mod.shutdown_all()
        if stopped:
            print(f"WebUI 关闭，已停止任务进程: {stopped}")


protected = APIRouter(dependencies=[Depends(require_auth)])

app = FastAPI(
    title="tg-signer WebUI",
    lifespan=_lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


def _config_entry_payload(entry: data_mod.ConfigEntry) -> Dict[str, Any]:
    return {
        "name": entry.name,
        "path": str(entry.path),
        "updated_from_old": entry.updated_from_old,
        "payload": entry.payload,
    }


def _sign_records_payload(
    records: List[data_mod.SignRecord],
) -> List[Dict[str, Any]]:
    return [
        {
            "task": record.task,
            "user_id": record.user_id,
            "path": str(record.path),
            "records": [
                {"sign_date": sign_date, "signed_at": signed_at}
                for sign_date, signed_at in record.records
            ],
        }
        for record in records
    ]


def _user_infos_payload(infos: List[data_mod.UserInfo]) -> List[Dict[str, Any]]:
    return [
        {
            "user_id": info.user_id,
            "path": str(info.path),
            "data": info.data,
            "latest_chats": info.latest_chats,
        }
        for info in infos
    ]


@protected.get("/api/state")
def get_state() -> Dict[str, Any]:
    return {
        "workdir": str(state.workdir),
        "log_path": str(state.log_path),
        "auth_required": bool(_expected_auth_code()),
    }


@protected.post("/api/state")
def set_state(body: StateBody) -> Dict[str, str]:
    with _STATE_SWITCH_LOCK:
        previous = state.workdir
        previous_log = state.log_path
        try:
            state.set_workdir(body.workdir)
            data_mod._setup_webui_logger(state.workdir)
        except Exception as exc:  # noqa: BLE001
            state.workdir = previous
            state.log_path = previous_log
            try:
                data_mod._setup_webui_logger(state.workdir)
            except Exception:  # noqa: BLE001
                pass
            raise HTTPException(status_code=400, detail=f"切换工作目录失败: {exc}")
        account_mod.close_all_login_sessions()
        return {"workdir": str(state.workdir), "log_path": str(state.log_path)}


@protected.get("/api/configs/{kind}")
def list_configs(kind: str) -> Dict[str, List[str]]:
    if kind == "automation":
        return {"names": data_mod.list_automation_names(state.workdir)}
    if not data_mod.uses_dir_layout(kind):
        raise HTTPException(status_code=400, detail=f"不支持的配置类型: {kind}")
    return {"names": data_mod.list_task_names(kind, state.workdir)}


@protected.get("/api/configs/{kind}/template")
def config_template(kind: str) -> Dict[str, Any]:
    if kind == "signer":
        return {"payload": SIGNER_TEMPLATE}
    if kind == "automation":
        return {"payload": UserAutomation.template_config().to_jsonable()}
    raise HTTPException(status_code=400, detail=f"不支持的配置类型: {kind}")


@protected.get("/api/configs/{kind}/suggest-name")
def config_suggest_name(
    kind: str,
    chat_id: str = Query(default=""),
    title: str = Query(default=""),
    username: str = Query(default=""),
) -> Dict[str, str]:
    """为「群组/频道 → 复制到配置」生成一个未被占用的默认配置名。"""
    if kind not in data_mod.CONFIG_KINDS:
        raise HTTPException(status_code=400, detail=f"不支持的配置类型: {kind}")
    chat = {"id": chat_id, "title": title, "username": username}
    return {"name": data_mod.generate_random_config_name(kind, chat, state.workdir)}


@protected.get("/api/configs/{kind}/{name}")
def get_config(kind: str, name: str) -> Dict[str, Any]:
    try:
        if kind == "automation":
            entry = data_mod.load_automation_config(name, workdir=state.workdir)
        else:
            if not data_mod.uses_dir_layout(kind):
                raise HTTPException(status_code=400, detail=f"不支持的配置类型: {kind}")
            entry = data_mod.load_config(kind, name, workdir=state.workdir)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _config_entry_payload(entry)


@protected.post("/api/configs/{kind}/{name}")
def save_config(
    kind: str,
    name: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    try:
        if kind == "automation":
            data_mod.save_automation_config(name, payload, workdir=state.workdir)
            entry = data_mod.load_automation_config(name, workdir=state.workdir)
        else:
            if not data_mod.uses_dir_layout(kind):
                raise HTTPException(status_code=400, detail=f"不支持的配置类型: {kind}")
            data_mod.save_config(kind, name, payload, workdir=state.workdir)
            entry = data_mod.load_config(kind, name, workdir=state.workdir)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"配置校验失败: {exc}")
    return _config_entry_payload(entry)


@protected.delete("/api/configs/{kind}/{name}")
def delete_config(kind: str, name: str) -> Dict[str, bool]:
    try:
        if kind == "automation":
            data_mod.delete_automation_config(name, workdir=state.workdir)
        else:
            if not data_mod.uses_dir_layout(kind):
                raise HTTPException(status_code=400, detail=f"不支持的配置类型: {kind}")
            data_mod.delete_config(kind, name, workdir=state.workdir)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=409, detail=f"删除失败: {exc}")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True}


@protected.get("/api/records")
def list_records() -> List[Dict[str, Any]]:
    return _sign_records_payload(data_mod.load_sign_records(state.workdir))


@protected.get("/api/users")
def list_users() -> List[Dict[str, Any]]:
    return _user_infos_payload(data_mod.load_user_infos(state.workdir))


def _safe_llm_config(
    manager: OpenAIConfigManager, *, effective: bool
) -> Dict[str, Any]:
    """读取 LLM 配置，损坏的文件视为「未配置」而不是让三个端点全部 500。

    ``OpenAIConfigManager.load_file_config()`` 会直接抛出底层错误：文件被截断时
    是 ``json.JSONDecodeError``，内容是 ``{}`` / ``"api_key": null`` 时是 pydantic
    ``ValidationError``（两者都是 ``ValueError`` 子类）。GET/POST/连通性测试此前
    都没有兜底，``<workdir>/.openai_config.json`` 一旦损坏，UI 里连「重新填一个
    Key 保存」这条修复路径也走不通 —— 于是永远修不回来。返回空配置后 POST 仍可
    正常覆写该文件。

    ``effective=True`` 取「环境变量优先」的有效配置，否则只读本地文件配置。
    """
    try:
        cfg = manager.load_config() if effective else manager.load_file_config()
    except (ValueError, OSError) as exc:
        logger.warning(
            "读取 LLM 配置失败，按未配置处理: %s: %s", type(exc).__name__, exc
        )
        return {}
    return dict(cfg or {})


def _mask_api_key(api_key: str) -> str:
    """把密钥渲染成仅供展示的掩码,明文不出服务端。"""
    key = (api_key or "").strip()
    if not key:
        return ""
    if len(key) <= 8:
        return "****"
    return f"****{key[-4:]}"


@protected.get("/api/llm-config")
def get_llm_config() -> Dict[str, Any]:
    manager = OpenAIConfigManager(state.workdir)
    has_env = manager.has_env_config()
    cfg = _safe_llm_config(manager, effective=True)
    return {
        "has_env": has_env,
        "config": {
            "api_key": _mask_api_key(cfg.get("api_key") or ""),
            "base_url": cfg.get("base_url") or "",
            "model": cfg.get("model") or "",
        },
    }


@protected.post("/api/llm-config")
def save_llm_config(body: LmConfigBody) -> Dict[str, Any]:
    """保存 LLM 配置。

    ``api_key`` 为空、或恰好是服务端回显的掩码时都视为「不修改已有密钥」,
    这样前端即使把回显值原样提交回来也不会覆盖真实密钥。
    """
    manager = OpenAIConfigManager(state.workdir)
    stored_key = (
        _safe_llm_config(manager, effective=False).get("api_key") or ""
    ).strip()
    effective_key = (
        _safe_llm_config(manager, effective=True).get("api_key") or ""
    ).strip()

    posted = (body.api_key or "").strip()
    if posted and posted not in (
        _mask_api_key(stored_key),
        _mask_api_key(effective_key),
    ):
        api_key = posted
    elif stored_key:
        api_key = stored_key
    elif effective_key:
        api_key = effective_key
    else:
        raise HTTPException(status_code=400, detail="API Key 不能为空")

    manager.save_config(
        api_key,
        base_url=(body.base_url or "").strip() or None,
        model=(body.model or "").strip() or None,
    )
    return {"ok": True, "api_key_unchanged": api_key != posted}


@protected.post("/api/llm-config/test")
async def test_llm_config(body: LmConfigBody) -> Dict[str, Any]:
    manager = OpenAIConfigManager(state.workdir)
    effective_key = (
        _safe_llm_config(manager, effective=True).get("api_key") or ""
    ).strip()
    api_key = (body.api_key or "").strip()
    if not api_key or api_key == _mask_api_key(effective_key):
        api_key = effective_key
    if not api_key:
        raise HTTPException(status_code=400, detail="API Key 不能为空")
    ok, message = await test_openai_connection(
        api_key,
        base_url=(body.base_url or "").strip() or None,
        model=(body.model or "").strip() or None,
    )
    return {"ok": ok, "message": message}


@protected.get("/api/accounts")
def list_accounts() -> List[Dict[str, Any]]:
    return account_mod.list_accounts(state.workdir)


@protected.post("/api/accounts/send-code")
async def account_send_code(body: LoginCodeBody) -> Dict[str, Any]:
    try:
        result, message = await asyncio.to_thread(
            account_mod.send_login_code, body.account, body.phone, state.workdir
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "result": result,
        "message": message,
        **account_mod.login_code_status(body.account),
    }


@protected.post("/api/accounts/resend-code")
async def account_resend_code(body: AccountBody) -> Dict[str, Any]:
    try:
        result, message = await asyncio.to_thread(
            account_mod.resend_login_code, body.account
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "result": result,
        "message": message,
        **account_mod.login_code_status(body.account),
    }


@protected.post("/api/accounts/complete-login")
async def account_complete_login(body: LoginCompleteBody) -> Dict[str, Any]:
    result, message = await asyncio.to_thread(
        account_mod.complete_login, body.account, body.code, body.password
    )
    return {"result": result, "message": message}


@protected.post("/api/accounts/qr-start")
async def account_qr_start(body: AccountBody) -> Dict[str, Any]:
    try:
        return await asyncio.to_thread(
            account_mod.start_qr_login, body.account, state.workdir
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@protected.get("/api/accounts/qr-status")
async def account_qr_status(account: str = Query(...)) -> Dict[str, Any]:
    try:
        return await asyncio.to_thread(account_mod.qr_login_status, account)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@protected.post("/api/accounts/qr-password")
async def account_qr_password(body: QrPasswordBody) -> Dict[str, Any]:
    result, message = await asyncio.to_thread(
        account_mod.submit_qr_password, body.account, body.password
    )
    return {"result": result, "message": message}


@protected.get("/api/accounts/{account}/authorized")
async def account_authorized(account: str) -> Dict[str, Any]:
    try:
        ok, message = await account_mod.is_account_authorized(account, state.workdir)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": ok, "message": message}


@protected.post("/api/accounts/logout")
async def account_logout(body: AccountBody) -> Dict[str, Any]:
    try:
        has_session = account_mod._session_file_usable(body.account, state.workdir)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not has_session:
        return {
            "ok": False,
            "message": f"{body.account} 未登录或 session 不存在，无需登出",
        }
    try:
        message = await account_mod.logout_account(body.account, state.workdir)
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "message": message}


@protected.get("/api/chats")
def list_chats() -> List[Dict[str, Any]]:
    return data_mod.load_group_chats(state.workdir)


@protected.post("/api/chats/fetch")
async def fetch_chats(body: AccountBody) -> Dict[str, Any]:
    try:
        ok, message, chats = await account_mod.fetch_dialogs(
            body.account, state.workdir, 50
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": ok, "message": message, "chats": chats}


@protected.get("/api/run")
def run_status() -> Dict[str, Any]:
    return {
        "tasks": runner_mod.running_tasks(state.workdir),
        "task_names": runner_mod.running_task_names(state.workdir),
    }


@protected.post("/api/run/start")
def run_start(body: RunStartBody) -> Dict[str, Any]:
    ok, message = runner_mod.start(
        body.kind,
        body.tasks,
        state.workdir,
        body.account,
        proxy=body.proxy,
    )
    return {"ok": ok, "message": message}


@protected.post("/api/run/stop")
def run_stop(body: RunStopBody) -> Dict[str, Any]:
    ok, message = runner_mod.stop(body.kind, body.account, state.workdir)
    return {"ok": ok, "message": message}


@protected.post("/api/run/shutdown")
def run_shutdown() -> Dict[str, Any]:
    stopped = runner_mod.shutdown_all()
    return {"stopped": stopped}


@protected.get("/api/logs/files")
def list_logs() -> Dict[str, List[str]]:
    log_dir = state.log_path.parent
    return {"files": [str(p) for p in data_mod.list_log_files(log_dir)]}


@protected.get("/api/logs")
def read_logs(
    path: Optional[str] = Query(default=None),
    limit: int = Query(default=200, ge=1, le=5000),
) -> Dict[str, Any]:
    try:
        resolved, lines = data_mod.load_logs(
            limit=limit,
            log_path=path,
            log_dir=state.log_path.parent,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"path": str(resolved), "lines": lines}


app.include_router(protected)


@app.get("/api/auth/status")
def auth_status() -> Dict[str, Any]:
    with _auth_storage_lock:
        locked_remaining = auth_helpers.auth_lock_remaining(_auth_storage)
    return {
        "required": bool(_expected_auth_code()),
        "locked_until": locked_remaining,
    }


@app.post("/api/auth/login")
def auth_login(body: AuthBody) -> Dict[str, Any]:
    expected = _expected_auth_code()
    if not expected:
        return {"ok": True, "message": "未启用授权码"}
    now = time.monotonic()
    with _AUTH_LOGIN_LOCK:
        last = _AUTH_LOGIN_LAST.get(body.code, 0.0)
        wait = _AUTH_LOGIN_MIN_INTERVAL - (now - last)
        if wait > 0:
            time.sleep(wait)
        _AUTH_LOGIN_LAST[body.code] = time.monotonic()
        if len(_AUTH_LOGIN_LAST) > 256:
            for key in list(_AUTH_LOGIN_LAST)[:128]:
                _AUTH_LOGIN_LAST.pop(key, None)
    with _auth_storage_lock:
        if secrets.compare_digest(body.code.encode("utf-8"), expected.encode("utf-8")):
            auth_helpers.clear_auth_failures(_auth_storage)
            return {"ok": True, "message": "登录成功"}
        auth_helpers.record_auth_failure(_auth_storage)
        remaining = auth_helpers.auth_lock_remaining(_auth_storage)
        if remaining > 0:
            raise HTTPException(
                status_code=429, detail=f"尝试次数过多，请 {remaining:.0f} 秒后再试"
            )
    return {"ok": False, "message": "授权码错误"}


STATIC_DIR = pathlib.Path(__file__).resolve().parent / "static"


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    index_file = STATIC_DIR / "index.html"
    if not index_file.is_file():
        raise HTTPException(
            status_code=503,
            detail="前端产物缺失，请先在 tg_signer/webui/frontend/ 执行 npm run build",
        )
    return FileResponse(
        index_file,
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


class ImmutableStaticFiles(StaticFiles):
    def file_response(self, *args, **kwargs) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


if STATIC_DIR.is_dir() and (STATIC_DIR / "assets").is_dir():
    app.mount(
        "/assets",
        ImmutableStaticFiles(directory=STATIC_DIR / "assets"),
        name="assets",
    )


def main(
    host: str = None,
    port: int = None,
    workdir: str = None,
) -> None:
    """启动后端服务：``tg-signer webgui`` 入口。"""
    import uvicorn

    host = host or "127.0.0.1"
    port = int(port or 8080)
    if workdir:
        state.init_workdir(str(workdir))
    if host not in LOOPBACK_HOSTS and not _expected_auth_code():
        raise SystemExit(
            f"拒绝启动：监听 {host} 会让 WebUI 对整个网络开放，"
            f"请通过 --auth-code 或环境变量 {AUTH_CODE_ENV} 设置授权码。"
        )
    data_mod._setup_webui_logger(state.workdir)
    uvicorn.run(app, host=host, port=port, log_level="info")


__all__ = ["AUTH_CODE_ENV", "app", "main", "require_auth"]

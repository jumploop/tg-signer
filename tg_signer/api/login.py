"""Telegram 登录只在等待验证码、扫码或两步验证密码时保留临时连接。"""

import asyncio
import logging
import time
from contextlib import suppress
from dataclasses import dataclass
from uuid import uuid4

from pyrogram import errors
from pyrogram.qrlogin import QRLogin
from pyrogram.types import User

from tg_signer.core import UserSigner, forget_client
from tg_signer.locks import session_resource_key
from tg_signer.task_manager import WorkerRuntime

from .security import ApiError

logger = logging.getLogger("tg-signer")

QR_LOGIN_TTL_SECONDS = 600
QR_PASSWORD_TTL_SECONDS = 600
QR_RESULT_TTL_SECONDS = 60


@dataclass
class PendingLogin:
    worker: UserSigner
    replace: bool
    phone: str
    code_hash: str
    password_needed: bool = False


@dataclass
class PendingQrLogin:
    worker: UserSigner
    replace: bool
    qr: QRLogin
    state: str = "pending"
    message: str = ""
    url: str = ""
    svg: str = ""
    expires_at: float = 0.0
    task: asyncio.Task | None = None


def _qr_svg(url: str) -> str:
    """把 ``tg://login?token=...`` 渲染成内联 SVG，前端直接插入页面。"""
    import qrcode

    qr = qrcode.QRCode(border=2, box_size=1)
    qr.add_data(url)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    size = len(matrix)
    parts: list[str] = []
    for y, row in enumerate(matrix):
        x = 0
        while x < size:
            if not row[x]:
                x += 1
                continue
            start = x
            while x < size and row[x]:
                x += 1
            parts.append(f"M{start},{y}h{x - start}v1h{start - x}z")
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" '
        'shape-rendering="crispEdges" role="img" aria-label="Telegram login QR">'
        f'<rect width="{size}" height="{size}" fill="#fff"/>'
        f'<path fill="#000" d="{"".join(parts)}"/></svg>'
    )


def _login_error_message(exc: Exception) -> str:
    if isinstance(exc, errors.FloodWait):
        return f"请在 {exc.value} 秒后重试"
    if isinstance(exc, errors.AuthTokenExpired):
        return "二维码已过期，请重新生成"
    if isinstance(exc, errors.SessionRevoked | errors.AuthKeyUnregistered):
        return "登录会话已失效，请重新登录"
    return str(exc) or exc.__class__.__name__


class LoginManager:
    def __init__(self, runtime: WorkerRuntime):
        self.runtime = runtime
        self.pending: dict[str, PendingLogin] = {}
        self.timers: dict[str, asyncio.TimerHandle] = {}
        self.qr: dict[str, PendingQrLogin] = {}
        self.qr_timers: dict[str, asyncio.TimerHandle] = {}

    def _wait(self, key: str, login: PendingLogin):
        self.pending[key] = login
        self.timers[key] = asyncio.get_running_loop().call_later(
            300, lambda: asyncio.create_task(self.cancel(key))
        )
        return {
            "login_id": key,
            "step": "password" if login.password_needed else "code",
        }

    async def cancel(self, key: str):
        login = self.pending.pop(key, None)
        if login:
            self.timers.pop(key).cancel()
            await login.worker.app.disconnect()

    async def shutdown(self):
        for key in list(self.qr):
            await self.cancel_qr(key)
        for key in list(self.pending):
            await self.cancel(key)
        for name, session in self.runtime.sessions.items():
            forget_client(session_resource_key(self.runtime.session_dir, name, session))
        self.runtime.sessions.clear()

    def _refresh_qr(self, pending: PendingQrLogin) -> None:
        pending.url = pending.qr.url
        pending.expires_at = float(getattr(pending.qr.r, "expires", 0) or 0)
        pending.svg = _qr_svg(pending.url)

    def _qr_view(self, key: str, pending: PendingQrLogin) -> dict:
        remaining = 0
        if pending.state == "pending" and pending.expires_at:
            remaining = max(0, int(pending.expires_at - time.time() + 0.999))
        return {
            "qr_id": key,
            "state": pending.state,
            "message": pending.message,
            "url": pending.url if pending.state == "pending" else "",
            "svg": pending.svg if pending.state == "pending" else "",
            "expires_in": remaining,
        }

    def _schedule_qr_cleanup(self, key: str, delay: float = QR_RESULT_TTL_SECONDS):
        timer = self.qr_timers.pop(key, None)
        if timer is not None:
            timer.cancel()
        self.qr_timers[key] = asyncio.get_running_loop().call_later(
            delay, lambda: asyncio.create_task(self.cancel_qr(key))
        )

    async def _close_qr_client(self, pending: PendingQrLogin) -> None:
        try:
            await pending.worker.app._rollback_start()
        except Exception:  # noqa: BLE001
            logger.warning("关闭扫码登录连接失败", exc_info=True)

    async def start_qr(self, worker: UserSigner, replace: bool):
        app = worker.app
        key = uuid4().hex
        await app.connect()
        try:
            qr = QRLogin(app, [])
            await worker._call_telegram_api(
                "auth.ExportLoginToken", qr.recreate, retry_on_floodwait=False
            )
            pending = PendingQrLogin(worker=worker, replace=replace, qr=qr)
            self._refresh_qr(pending)
            self.qr[key] = pending
            pending.task = asyncio.create_task(self._qr_wait_loop(key, pending))
            self._schedule_qr_cleanup(key, QR_LOGIN_TTL_SECONDS)
            return self._qr_view(key, pending)
        except BaseException:
            await app._rollback_start()
            raise

    async def _qr_wait_loop(self, key: str, pending: PendingQrLogin) -> None:
        worker = pending.worker
        try:
            while pending.state == "pending" and self.qr.get(key) is pending:
                timeout = max(1.0, pending.expires_at - time.time())
                try:
                    user = await worker._call_telegram_api(
                        "auth.ImportLoginToken",
                        lambda timeout=timeout: pending.qr.wait(timeout=timeout),
                        retry_on_floodwait=False,
                    )
                except (TimeoutError, errors.AuthTokenExpired):
                    await worker._call_telegram_api(
                        "auth.ExportLoginToken",
                        pending.qr.recreate,
                        retry_on_floodwait=False,
                    )
                    self._refresh_qr(pending)
                    continue
                except errors.SessionPasswordNeeded:
                    logger.info("扫码登录需要两步验证密码")
                    pending.message = "该账号启用了两步验证，请输入两步验证密码"
                    pending.svg = ""
                    self._schedule_qr_cleanup(key, QR_PASSWORD_TTL_SECONDS)
                    pending.state = "password_needed"
                    return
                except Exception as exc:  # noqa: BLE001
                    await self._qr_fail(key, pending, exc)
                    return
                if user is None:
                    continue
                try:
                    await worker.save_login(
                        user,
                        replace_existing=pending.replace,
                        sessions=self.runtime.sessions,
                    )
                except Exception as exc:  # noqa: BLE001
                    await self._qr_fail(key, pending, exc)
                    return
                pending.state = "ok"
                pending.message = "登录成功"
                pending.svg = ""
                await self._close_qr_client(pending)
                self._schedule_qr_cleanup(key)
                return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            await self._qr_fail(key, pending, exc)

    async def _qr_fail(self, key: str, pending: PendingQrLogin, exc: Exception) -> None:
        logger.warning("扫码登录失败: %s %s", type(exc).__name__, exc)
        pending.state = "error"
        pending.message = _login_error_message(exc)
        pending.svg = ""
        await self._close_qr_client(pending)
        self._schedule_qr_cleanup(key)

    def qr_status(self, key: str):
        pending = self.qr.get(key)
        if pending is None:
            raise ApiError(410, "login_expired", "登录已过期，请重新登录")
        return self._qr_view(key, pending)

    async def qr_password(self, key: str, password: str):
        pending = self.qr.get(key)
        if pending is None:
            raise ApiError(410, "login_expired", "登录已过期，请重新登录")
        if pending.state != "password_needed":
            raise ApiError(409, "login_state", "当前登录步骤不需要输入密码")
        worker = pending.worker
        try:
            me = await worker._call_telegram_api(
                "auth.CheckPassword",
                lambda: pending.qr.client.check_password(password),
                retry_on_floodwait=False,
            )
        except errors.PasswordHashInvalid as exc:
            raise ApiError(422, "invalid_login", "两步验证密码不正确，请重试") from exc
        except errors.PasswordTooFresh as exc:
            raise ApiError(429, "flood_wait", "尝试次数过多，请稍后再试") from exc
        if not isinstance(me, User):
            raise ApiError(422, "not_registered", "请先在 Telegram 注册账户")
        await worker.save_login(
            me,
            replace_existing=pending.replace,
            sessions=self.runtime.sessions,
        )
        pending.state = "ok"
        pending.message = "登录成功"
        await self._close_qr_client(pending)
        self._schedule_qr_cleanup(key)
        return self._qr_view(key, pending)

    async def cancel_qr(self, key: str) -> None:
        pending = self.qr.pop(key, None)
        timer = self.qr_timers.pop(key, None)
        if timer is not None:
            timer.cancel()
        if pending is None:
            return
        task = pending.task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        await self._close_qr_client(pending)

    async def logout(self, worker: UserSigner):
        try:
            await worker.logout()
        except (
            errors.SessionRevoked,
            errors.SessionExpired,
            errors.AuthKeyInvalid,
            errors.AuthKeyUnregistered,
        ):
            if not self.runtime.in_memory:
                raise
        # Telegram 撤销的是整份授权，使用同一授权的别名也随之失效。
        for name, session in list(self.runtime.sessions.items()):
            if session == worker.app.session_string:
                del self.runtime.sessions[name]

    async def start(self, worker: UserSigner, replace: bool, phone: str | None):
        app = worker.app
        key = uuid4().hex
        try:
            if phone is None:
                with worker.session_lease(exclusive=True):
                    await app.connect()
                    me = await worker._call_telegram_api(
                        "users.GetFullUser", app.get_me
                    )
                await worker.save_login(
                    me, replace_existing=replace, sessions=self.runtime.sessions
                )
                return {"step": "done"}

            await app.connect()
            sent = await worker._call_telegram_api(
                "auth.SendCode", lambda: app.send_code(phone), retry_on_floodwait=False
            )
            return self._wait(
                key, PendingLogin(worker, replace, phone, sent.phone_code_hash)
            )
        finally:
            if key not in self.pending:
                await app._rollback_start()

    async def verify(self, key: str, value: str):
        login = self.pending.pop(key, None)
        if not login:
            raise ApiError(410, "login_expired", "登录已过期，请重新登录")
        self.timers.pop(key).cancel()
        worker = login.worker
        app = worker.app
        try:
            if login.password_needed:
                me = await worker._call_telegram_api(
                    "auth.CheckPassword",
                    lambda: app.check_password(value),
                    retry_on_floodwait=False,
                )
            else:
                me = await worker._call_telegram_api(
                    "auth.SignIn",
                    lambda: app.sign_in(login.phone, login.code_hash, value),
                    retry_on_floodwait=False,
                )
            if not isinstance(me, User):
                raise ApiError(422, "not_registered", "请先在 Telegram 注册账户")
            await worker.save_login(
                me, replace_existing=login.replace, sessions=self.runtime.sessions
            )
            return {"step": "done"}
        except errors.SessionPasswordNeeded:
            login.password_needed = True
            return self._wait(key, login)
        except (errors.PhoneCodeInvalid, errors.PasswordHashInvalid) as exc:
            self._wait(key, login)
            raise ApiError(
                422, "invalid_login", "验证码或两步验证密码不正确，请重试"
            ) from exc
        finally:
            if key not in self.pending:
                await app._rollback_start()

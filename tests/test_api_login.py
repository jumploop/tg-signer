import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from pyrogram import errors, raw
from pyrogram.client import Auth
from pyrogram.types import User

from tests.api import AUTH, auth_client
from tg_signer import core
from tg_signer.api import create_app
from tg_signer.api import login as login_module
from tg_signer.locks import acquire_session_lease

LOGIN = "/api/v1/accounts/login"
QR_LOGIN = "/api/v1/accounts/qr-login"
ACCOUNT = {"account": "alice"}


@pytest.fixture
def settings(api_settings):
    return replace(api_settings, in_memory=True)


@pytest.mark.parametrize("memory", [True, False])
def test_session_import_check_and_logout(settings, memory, telegram_server):
    settings = replace(settings, in_memory=memory)
    telegram_server.responses[raw.functions.auth.LogOut] = raw.types.auth.LoggedOut()
    session = telegram_server.session_string
    payload = {**ACCOUNT, "session_string": session}
    settings.session_dir.mkdir()
    legacy = settings.session_dir / "alice.session_string"
    legacy.write_text("existing")
    with TestClient(create_app(settings)) as client:
        assert client.post(LOGIN, json=payload).status_code == 401
        client.headers.update(AUTH)
        response = client.post(LOGIN, json=payload)
        assert response.json() == {"step": "done"}
        assert legacy.read_text() == "existing"
        assert client.post(LOGIN, json=payload).status_code == 409
        accounts = client.get("/api/v1/accounts")
        assert session not in accounts.text
        assert accounts.json()["profiles"]["alice"]["user_id"] == telegram_server.me.id
        assert (
            client.post("/api/v1/accounts/check", json=ACCOUNT).json()["name"] == "Test"
        )
        with acquire_session_lease(
            settings.session_dir, "alice", session if memory else None
        ):
            for path, data in [
                ("logout", ACCOUNT),
                ("login", {**payload, "replace": True}),
            ]:
                r = client.post("/api/v1/accounts/" + path, json=data)
                assert r.status_code == 409
                assert r.json()["error"]["code"] == "session_busy"
        assert client.post("/api/v1/accounts/logout", json=ACCOUNT).status_code == 204
        assert client.get("/api/v1/accounts").json()["accounts"] == []
    assert legacy.read_text() == "existing"
    assert telegram_server.started == telegram_server.stopped


def test_login_permissions_and_failed_replacement(settings, telegram_server):
    fixed = replace(settings, session_string=telegram_server.session_string)
    with auth_client(fixed) as client:
        assert client.post(LOGIN, json={**ACCOUNT, "phone": "+123"}).status_code == 409
        assert client.post("/api/v1/accounts/logout", json=ACCOUNT).status_code == 409
    settings.session_dir.mkdir()
    path = settings.session_dir / "alice.session_string"
    path.write_text(telegram_server.session_string)
    with auth_client(settings) as client:
        assert (
            client.post(LOGIN, json={"account": "../bad", "phone": "1"}).status_code
            == 422
        )
        r = client.post(
            LOGIN, json={**ACCOUNT, "replace": True, "session_string": "secret"}
        )
        assert r.status_code == 409
        assert "secret" not in r.text
        assert path.read_text() == telegram_server.session_string


@pytest.mark.parametrize("mode", ["code", "password", "cancel", "shutdown"])
@pytest.mark.parametrize("memory", [False, True])
def test_phone_login(settings, telegram_server, monkeypatch, mode, memory):
    settings = replace(settings, in_memory=memory)
    monkeypatch.setattr(Auth, "create", AsyncMock(return_value=bytes(256)))
    telegram_server.responses[raw.functions.auth.SendCode] = raw.types.auth.SentCode(
        type=raw.types.auth.SentCodeTypeApp(length=5), phone_code_hash="secret"
    )
    app = create_app(settings)
    with TestClient(app, headers=AUTH) as client:
        r = client.post(LOGIN, json={**ACCOUNT, "phone": "+1234567"})
        assert r.json()["step"] == "code"
        assert "secret" not in r.text
        path = LOGIN + "/" + r.json()["login_id"]
        assert client.get("/api/v1/accounts").json()["accounts"] == []
        if mode == "cancel":
            assert client.delete(path).status_code == 204
            assert client.post(path, json={"value": "12345"}).status_code == 410
        elif mode != "shutdown":
            telegram_server.responses[raw.functions.auth.SignIn] = (
                errors.PhoneCodeInvalid()
            )
            r = client.post(path, json={"value": "23456"})
            assert r.status_code == 422 and "23456" not in r.text
            if mode == "password":
                telegram_server.responses[raw.functions.auth.SignIn] = (
                    errors.SessionPasswordNeeded()
                )
                assert (
                    client.post(path, json={"value": "12345"}).json()["step"]
                    == "password"
                )

                async def check_password(app, password):
                    assert password == "pass"
                    await app.storage.user_id(telegram_server.me.id)
                    await app.storage.is_bot(False)
                    return await app.get_me()

                monkeypatch.setattr(core.Client, "check_password", check_password)
            telegram_server.responses[raw.functions.auth.SignIn] = (
                raw.types.auth.Authorization(user=telegram_server.me)
            )
            value = "pass" if mode == "password" else "12345"
            assert client.post(path, json={"value": value}).json() == {"step": "done"}
            assert (
                client.post("/api/v1/accounts/check", json=ACCOUNT).status_code == 200
            )
    assert not (settings.session_dir / "alice.session_string").exists()
    if memory:
        assert not (settings.session_dir / ".tg-signer-locks").exists()
    assert (settings.session_dir / "alice.session").exists() == (
        not memory and mode in ("code", "password")
    )
    assert not app.state.logins.pending
    assert telegram_server.started == telegram_server.stopped


@pytest.mark.parametrize("memory", [False, True])
def test_relogin_succeeds_when_user_cache_is_unwritable(
    settings, telegram_server, memory, monkeypatch, caplog
):
    settings = replace(settings, in_memory=memory)
    payload = {**ACCOUNT, "session_string": telegram_server.session_string}
    with auth_client(settings) as client:
        assert client.post(LOGIN, json=payload).status_code == 200
        monkeypatch.setattr(
            core.UserSigner, "get_user_dir", Mock(side_effect=PermissionError)
        )
        telegram_server.me.first_name = "Updated"
        response = client.post(LOGIN, json={**payload, "replace": True})
        assert response.json() == {"step": "done"}
        assert "无法更新用户缓存" in caplog.text
        assert (
            client.post("/api/v1/accounts/check", json=ACCOUNT).json()["name"]
            == "Updated"
        )


def test_memory_login_ignores_same_name_file_lease(settings, telegram_server):
    payload = {**ACCOUNT, "session_string": telegram_server.session_string}
    with auth_client(settings) as client:
        with acquire_session_lease(settings.session_dir, "alice"):
            assert client.post(LOGIN, json=payload).status_code == 200


def test_memory_login_cannot_replace_busy_session(settings, telegram_server):
    app = create_app(settings)
    with TestClient(app, headers=AUTH) as client:
        app.state.runtime.sessions["alice"] = "old-session"
        with acquire_session_lease(settings.session_dir, "alice", "old-session"):
            payload = {
                **ACCOUNT,
                "replace": True,
                "session_string": telegram_server.session_string,
            }
            response = client.post(LOGIN, json=payload)
            assert response.status_code == 409
            assert response.json()["error"]["code"] == "session_busy"
            assert app.state.runtime.session_for("alice") == "old-session"


def test_memory_logout_preserves_session_on_network_error(settings, telegram_server):
    telegram_server.responses[raw.functions.auth.LogOut] = ConnectionError()
    with auth_client(settings) as client:
        payload = {**ACCOUNT, "session_string": telegram_server.session_string}
        assert client.post(LOGIN, json=payload).status_code == 200
        assert client.post("/api/v1/accounts/logout", json=ACCOUNT).status_code == 502
        assert client.get("/api/v1/accounts").json()["accounts"] == ["alice"]


@pytest.mark.parametrize(
    "result",
    [raw.types.auth.LoggedOut(), errors.SessionRevoked(), errors.AuthKeyUnregistered()],
)
def test_logout_revokes_all_aliases_of_same_memory_session(
    settings, telegram_server, result
):
    telegram_server.responses[raw.functions.auth.LogOut] = result
    with auth_client(settings) as client:
        for account in ("alice", "bob"):
            r = client.post(
                LOGIN,
                json={
                    "account": account,
                    "session_string": telegram_server.session_string,
                },
            )
            assert r.status_code == 200
        assert client.post("/api/v1/accounts/check", json=ACCOUNT).status_code == 200
        assert (
            client.post("/api/v1/accounts/logout", json={"account": "bob"}).status_code
            == 204
        )
        assert client.get("/api/v1/accounts").json()["accounts"] == []
        assert not core._CLIENT_INSTANCES


class FakeQrLogin:
    def __init__(self, client, except_ids=None):
        self.client = client
        self.r = SimpleNamespace(expires=time.time() + 30)
        self.url = "tg://login?token=fake-token"
        self.outcomes = []

    async def recreate(self):
        self.r = SimpleNamespace(expires=time.time() + 30)

    async def wait(self, timeout=None):
        deadline = time.monotonic() + (timeout or 30)
        while not self.outcomes:
            if time.monotonic() >= deadline:
                raise TimeoutError
            await asyncio.sleep(0.01)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        user = await User._parse(self.client, outcome)
        await self.client.storage.user_id(user.id)
        await self.client.storage.is_bot(False)
        return user


@pytest.fixture
def fake_qr(monkeypatch):
    created = []
    monkeypatch.setattr(Auth, "create", AsyncMock(return_value=bytes(256)))

    def factory(client, except_ids=None):
        qr = FakeQrLogin(client, except_ids)
        created.append(qr)
        return qr

    monkeypatch.setattr(login_module, "QRLogin", factory)
    return created


def wait_qr_state(client, qr_id, state, *, timeout=3):
    deadline = time.monotonic() + timeout
    while True:
        response = client.get(f"{QR_LOGIN}/{qr_id}")
        assert response.status_code == 200
        view = response.json()
        if view["state"] == state:
            return view
        if time.monotonic() >= deadline:
            pytest.fail(f"等待二维码状态 {state} 超时，最后状态: {view['state']}")
        time.sleep(0.02)


@pytest.mark.parametrize("memory", [False, True])
def test_qr_login_generates_and_completes(settings, telegram_server, fake_qr, memory):
    settings = replace(settings, in_memory=memory)
    with auth_client(settings) as client:
        response = client.post(QR_LOGIN, json=ACCOUNT)
        assert response.status_code == 200
        view = response.json()
        assert view["qr_id"]
        assert view["state"] == "pending"
        assert view["url"] == "tg://login?token=fake-token"
        assert view["svg"].startswith("<svg")
        assert view["expires_in"] > 0
        assert fake_qr[0].outcomes == []
        fake_qr[0].outcomes.append(telegram_server.me)
        done = wait_qr_state(client, view["qr_id"], "ok")
        assert done["svg"] == ""
        assert done["url"] == ""
        assert client.get("/api/v1/accounts").json()["accounts"] == ["alice"]
        assert client.post("/api/v1/accounts/check", json=ACCOUNT).status_code == 200
    assert (settings.session_dir / "alice.session").exists() == (not memory)
    assert not (settings.session_dir / "alice.session_string").exists()
    assert telegram_server.started == telegram_server.stopped


def test_qr_login_rejects_password_until_two_step(settings, telegram_server, fake_qr):
    with auth_client(settings) as client:
        view = client.post(QR_LOGIN, json=ACCOUNT).json()
        response = client.post(f"{QR_LOGIN}/{view['qr_id']}", json={"password": "pass"})
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "login_state"
        assert client.get("/api/v1/accounts").json()["accounts"] == []


def test_qr_login_two_step_password(settings, telegram_server, fake_qr, monkeypatch):
    app = create_app(settings)
    with TestClient(app, headers=AUTH) as client:
        view = client.post(QR_LOGIN, json=ACCOUNT).json()
        original = app.state.logins.qr_timers[view["qr_id"]]
        fake_qr[0].outcomes.append(errors.SessionPasswordNeeded())
        wait_qr_state(client, view["qr_id"], "password_needed")
        assert app.state.logins.qr_timers[view["qr_id"]] is not original

        async def reject(client, password):
            raise errors.PasswordHashInvalid()

        monkeypatch.setattr(core.Client, "check_password", reject)
        response = client.post(
            f"{QR_LOGIN}/{view['qr_id']}", json={"password": "wrong"}
        )
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "invalid_login"
        assert "wrong" not in response.text
        assert client.get("/api/v1/accounts").json()["accounts"] == []

        async def accept(client, password):
            assert password == "pass"
            await client.storage.user_id(telegram_server.me.id)
            await client.storage.is_bot(False)
            return await client.get_me()

        monkeypatch.setattr(core.Client, "check_password", accept)
        response = client.post(f"{QR_LOGIN}/{view['qr_id']}", json={"password": "pass"})
        assert response.status_code == 200
        assert response.json()["state"] == "ok"
        assert client.get("/api/v1/accounts").json()["accounts"] == ["alice"]
    assert telegram_server.started == telegram_server.stopped


def test_qr_login_failure_and_cancel(settings, telegram_server, fake_qr):
    app = create_app(settings)
    with TestClient(app, headers=AUTH) as client:
        view = client.post(QR_LOGIN, json=ACCOUNT).json()
        fake_qr[0].outcomes.append(errors.AuthKeyUnregistered())
        failed = wait_qr_state(client, view["qr_id"], "error")
        assert failed["message"]
        assert failed["svg"] == ""
        assert client.get("/api/v1/accounts").json()["accounts"] == []
        assert client.delete(f"{QR_LOGIN}/{view['qr_id']}").status_code == 204
        assert client.get(f"{QR_LOGIN}/{view['qr_id']}").status_code == 410
        pending = client.post(QR_LOGIN, json=ACCOUNT).json()
        assert pending["state"] == "pending"
        assert client.delete(f"{QR_LOGIN}/{pending['qr_id']}").status_code == 204
        assert client.get(f"{QR_LOGIN}/{pending['qr_id']}").status_code == 410
        assert not app.state.logins.qr
    assert telegram_server.started == telegram_server.stopped


def test_qr_login_shutdown_cancels_pending(settings, telegram_server, fake_qr):
    app = create_app(settings)
    with TestClient(app, headers=AUTH) as client:
        view = client.post(QR_LOGIN, json=ACCOUNT).json()
        assert view["state"] == "pending"
        assert app.state.logins.qr
    assert not app.state.logins.qr
    assert telegram_server.started == telegram_server.stopped


def test_qr_login_permissions_and_existing_account(settings, telegram_server, fake_qr):
    fixed = replace(settings, session_string=telegram_server.session_string)
    with auth_client(fixed) as client:
        response = client.post(QR_LOGIN, json=ACCOUNT)
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "fixed_account"
    with auth_client(settings) as client:
        assert client.post(QR_LOGIN, json={"account": "../bad"}).status_code == 422
        assert (
            client.post(QR_LOGIN, json={**ACCOUNT, "session_string": "x"}).status_code
            == 422
        )
    app = create_app(settings)
    with TestClient(app, headers=AUTH) as client:
        app.state.runtime.sessions["alice"] = "old-session"
        response = client.post(QR_LOGIN, json=ACCOUNT)
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "account_exists"
        response = client.post(QR_LOGIN, json={**ACCOUNT, "replace": True})
        assert response.status_code == 200
        client.delete(f"{QR_LOGIN}/{response.json()['qr_id']}")

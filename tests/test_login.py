"""--login の登録やり直し: 開始時に退避して捨て、失敗したら戻す。"""

import asyncio
import json
import os
import stat
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mori_fetch  # noqa: E402
from auth_store import FileTokenStorage  # noqa: E402

OLD = {
    "tokens": {"access_token": "old-access", "token_type": "Bearer", "expires_in": 3600, "refresh_token": "old-refresh"},
    "client_info": {
        "client_id": "old-client",
        "redirect_uris": ["http://localhost:8976/callback"],
        "token_endpoint_auth_method": "none",
    },
    "obtained_at": 1.0,
}
NEW = {"tokens": {"access_token": "new-access", "token_type": "Bearer"}, "client_info": {"client_id": "new-client"}}


@pytest.fixture
def token_path(tmp_path, monkeypatch):
    """do_login が開くトークン置き場を一時ファイルに固定する。"""
    path = tmp_path / "tokens.json"
    monkeypatch.setattr(mori_fetch, "FileTokenStorage", lambda p=None: FileTokenStorage(p or str(path)))
    return path


def _backups(path) -> list:
    return sorted(p.name for p in path.parent.iterdir() if p.name.startswith(path.name + ".bak-"))


def _fake_client(monkeypatch, token_path, seen: dict, error: BaseException | None = None):
    """MoriClient の代役。接続時点で見えた保存内容を記録し、成功なら新しい登録を書き込む。"""

    class Tools:
        tools = []

    class Session:
        async def list_tools(self):
            return Tools()

    class FakeClient:
        session = Session()

        def __init__(self, interactive=False):
            seen["interactive"] = interactive

        async def __aenter__(self):
            seen["stored_at_connect"] = json.loads(token_path.read_text()) if token_path.exists() else None
            seen["backups_at_connect"] = _backups(token_path)
            if seen["backups_at_connect"]:
                seen["backup_mode"] = stat.S_IMODE((token_path.parent / seen["backups_at_connect"][0]).stat().st_mode)
            if error is not None:
                raise error
            token_path.write_text(json.dumps(NEW))
            return self

        async def __aexit__(self, *exc):
            pass

    monkeypatch.setattr(mori_fetch, "MoriClient", FakeClient)


class TestLoginReregisters:
    def test_login_discards_saved_registration_before_connecting(self, token_path, monkeypatch):
        # 無効になった登録を使い回すと、--login をやり直しても同じ失敗を繰り返す
        token_path.write_text(json.dumps(OLD))
        seen: dict = {}
        _fake_client(monkeypatch, token_path, seen)

        rc = asyncio.run(mori_fetch.do_login())

        assert rc == 0
        assert seen["interactive"] is True
        assert not (seen["stored_at_connect"] or {}).get("client_info")
        assert not (seen["stored_at_connect"] or {}).get("tokens")
        assert json.loads(token_path.read_text()) == NEW

    def test_backup_exists_during_login_with_private_permissions(self, token_path, monkeypatch):
        token_path.write_text(json.dumps(OLD))
        seen: dict = {}
        _fake_client(monkeypatch, token_path, seen)

        asyncio.run(mori_fetch.do_login())

        assert len(seen["backups_at_connect"]) == 1
        assert seen["backup_mode"] == 0o600

    def test_successful_login_leaves_no_backup_behind(self, token_path, monkeypatch):
        # 古いトークンを置きっぱなしにしない
        token_path.write_text(json.dumps(OLD))
        _fake_client(monkeypatch, token_path, {})

        asyncio.run(mori_fetch.do_login())

        assert _backups(token_path) == []

    @pytest.mark.parametrize(
        "error",
        [mori_fetch.AuthRequiredError("denied"), OSError("port in use"), KeyboardInterrupt(), BaseExceptionGroup("tg", [RuntimeError("x")])],
    )
    def test_failed_login_restores_the_previous_tokens(self, token_path, monkeypatch, error):
        # ログインをやり直そうとして失敗・中断しただけで、動いていた認証を失わない
        token_path.write_text(json.dumps(OLD))
        _fake_client(monkeypatch, token_path, {}, error=error)

        with pytest.raises(type(error)):
            asyncio.run(mori_fetch.do_login())

        assert json.loads(token_path.read_text()) == OLD
        assert _backups(token_path) == []

    def test_first_login_without_saved_tokens_works(self, token_path, monkeypatch):
        seen: dict = {}
        _fake_client(monkeypatch, token_path, seen)

        rc = asyncio.run(mori_fetch.do_login())

        assert rc == 0
        assert seen["backups_at_connect"] == []
        assert json.loads(token_path.read_text()) == NEW

    def test_failed_first_login_leaves_no_token_file(self, token_path, monkeypatch):
        _fake_client(monkeypatch, token_path, {}, error=OSError("port in use"))

        with pytest.raises(OSError):
            asyncio.run(mori_fetch.do_login())

        assert not token_path.exists()
        assert _backups(token_path) == []


class TestScheduledRunsKeepRegistration:
    def test_rejected_refresh_does_not_discard_registration(self, tmp_path):
        # 定時実行は、拒否されても保存済みの登録を捨てない（一過性の拒否で有効な登録を失わないため）
        import httpx2

        path = tmp_path / "tokens.json"
        path.write_text(json.dumps(OLD))
        transport = httpx2.MockTransport(
            lambda r: httpx2.Response(404) if ".well-known" in str(r.url) else httpx2.Response(400, json={"error": "invalid_client"})
        )

        with pytest.raises(mori_fetch.AuthRequiredError):
            asyncio.run(mori_fetch.ensure_fresh_token(storage=FileTokenStorage(str(path)), transport=transport))

        assert json.loads(path.read_text()) == OLD

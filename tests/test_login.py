"""--login の登録やり直し: 別の置き場でログインし、成功した時だけ tokens.json を置き換える。"""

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


def _staging(path) -> list:
    return sorted(p.name for p in path.parent.iterdir() if p.name.startswith(path.name + ".login-"))


def _fake_client(monkeypatch, token_path, seen: dict, error: BaseException | None = None, error_after_auth: BaseException | None = None):
    """MoriClient の代役。渡された置き場の中身を記録し、認可成功なら新しい登録をそこへ書く。"""

    class Tools:
        tools = []

    class Session:
        async def list_tools(self):
            if error_after_auth is not None:
                raise error_after_auth
            return Tools()

    class FakeClient:
        session = Session()

        def __init__(self, interactive=False, storage=None):
            seen["interactive"] = interactive
            self.storage = storage

        async def __aenter__(self):
            seen["storage_path"] = self.storage.path
            seen["stored_at_connect"] = json.loads(open(self.storage.path).read()) if os.path.exists(self.storage.path) else None
            # ログインの途中でも、動いている認証は元の場所にそのまま残っている
            seen["live_during_login"] = json.loads(token_path.read_text()) if token_path.exists() else None
            if error is not None:
                self.storage._save({"client_info": {"client_id": "half-registered"}})  # 登録だけ済んで認可前に失敗
                raise error
            self.storage._save(dict(NEW))
            return self

        async def __aexit__(self, *exc):
            pass

    monkeypatch.setattr(mori_fetch, "MoriClient", FakeClient)


def _stored(token_path) -> dict:
    data = json.loads(token_path.read_text())
    data.pop("obtained_at", None)
    return data


class TestLoginReregisters:
    def test_login_starts_from_an_empty_store_so_registration_is_redone(self, token_path, monkeypatch):
        # 無効になった登録を使い回すと、--login をやり直しても同じ失敗を繰り返す
        token_path.write_text(json.dumps(OLD))
        seen: dict = {}
        _fake_client(monkeypatch, token_path, seen)

        rc = asyncio.run(mori_fetch.do_login())

        assert rc == 0
        assert seen["interactive"] is True
        assert seen["stored_at_connect"] is None
        assert _stored(token_path) == NEW

    def test_live_tokens_are_untouched_until_login_succeeds(self, token_path, monkeypatch):
        # 途中でプロセスが落ちても（ターミナルを閉じた・電源断）、動いていた認証はそのまま残る
        token_path.write_text(json.dumps(OLD))
        seen: dict = {}
        _fake_client(monkeypatch, token_path, seen)

        asyncio.run(mori_fetch.do_login())

        assert seen["live_during_login"] == OLD
        assert seen["storage_path"] != str(token_path)

    def test_successful_login_leaves_no_extra_token_files(self, token_path, monkeypatch):
        token_path.write_text(json.dumps(OLD))
        _fake_client(monkeypatch, token_path, {})

        asyncio.run(mori_fetch.do_login())

        assert sorted(p.name for p in token_path.parent.iterdir()) == ["tokens.json"]
        assert stat.S_IMODE(token_path.stat().st_mode) == 0o600

    @pytest.mark.parametrize(
        "error",
        [
            mori_fetch.AuthRequiredError("denied"),
            OSError("port in use"),
            KeyboardInterrupt(),
            asyncio.CancelledError(),
            BaseExceptionGroup("tg", [RuntimeError("x")]),
        ],
    )
    def test_failed_login_keeps_the_previous_tokens(self, token_path, monkeypatch, error):
        # ログインをやり直そうとして失敗・中断しただけで、動いていた認証を失わない
        token_path.write_text(json.dumps(OLD))
        _fake_client(monkeypatch, token_path, {}, error=error)

        with pytest.raises(type(error)):
            asyncio.run(mori_fetch.do_login())

        assert json.loads(token_path.read_text()) == OLD
        assert _staging(token_path) == []

    def test_failure_after_authorization_keeps_the_new_tokens(self, token_path, monkeypatch):
        # 認可は済んで新しいトークンを受け取った後に接続確認で失敗しても、古い認証へ巻き戻さない
        token_path.write_text(json.dumps(OLD))
        _fake_client(monkeypatch, token_path, {}, error_after_auth=RuntimeError("list_tools failed"))

        with pytest.raises(RuntimeError):
            asyncio.run(mori_fetch.do_login())

        assert _stored(token_path) == NEW
        assert _staging(token_path) == []

    def test_leftovers_of_an_interrupted_login_are_cleaned_up(self, token_path, monkeypatch):
        token_path.write_text(json.dumps(OLD))
        leftover = token_path.parent / "tokens.json.login-99999"
        leftover.write_text(json.dumps({"client_info": {"client_id": "half"}}))
        _fake_client(monkeypatch, token_path, {})

        asyncio.run(mori_fetch.do_login())

        assert not leftover.exists()

    def test_first_login_without_saved_tokens_works(self, token_path, monkeypatch):
        _fake_client(monkeypatch, token_path, {})

        rc = asyncio.run(mori_fetch.do_login())

        assert rc == 0
        assert _stored(token_path) == NEW

    def test_failed_first_login_leaves_no_token_file(self, token_path, monkeypatch):
        _fake_client(monkeypatch, token_path, {}, error=OSError("port in use"))

        with pytest.raises(OSError):
            asyncio.run(mori_fetch.do_login())

        assert list(token_path.parent.iterdir()) == []


class TestStoragePlumbing:
    def test_client_hands_its_storage_to_the_oauth_provider(self, tmp_path, monkeypatch):
        # --login 用の置き場が、実際に SDK へ渡る（渡らなければ元の登録を使い回してしまう）
        storage = FileTokenStorage(str(tmp_path / "tokens.json.login-1"))

        provider = mori_fetch.build_oauth_provider(interactive=True, storage=storage)

        assert provider.context.storage is storage

    def test_real_client_passes_its_storage_down_to_the_provider(self, tmp_path, monkeypatch):
        # 実物の MoriClient に入って確かめる（ここが切れると、--login が動いている tokens.json を直接使う）
        from contextlib import asynccontextmanager

        storage = FileTokenStorage(str(tmp_path / "tokens.json.login-1"))
        received = []
        real_build = mori_fetch.build_oauth_provider

        def spy(interactive, storage=None):
            received.append((interactive, storage))
            return real_build(interactive, storage)

        @asynccontextmanager
        async def fake_transport(url, http_client=None):
            yield object(), object()

        class FakeSession:
            def __init__(self, read, write):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                pass

            async def initialize(self):
                pass

        monkeypatch.setattr(mori_fetch, "build_oauth_provider", spy)
        monkeypatch.setattr(mori_fetch, "streamable_http_client", fake_transport)
        monkeypatch.setattr(mori_fetch, "ClientSession", FakeSession)

        async def enter():
            async with mori_fetch.MoriClient(interactive=True, storage=storage):
                pass

        asyncio.run(enter())

        assert received == [(True, storage)]

    def test_provider_defaults_to_the_live_store(self, token_path):
        provider = mori_fetch.build_oauth_provider(interactive=False)

        assert provider.context.storage.path == str(token_path)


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

"""ensure_fresh_token / auth_store / _atomic_write のユニットテスト。"""

import asyncio
import json
import os
import stat
import sys
import time

import httpx2
import pytest
from mcp.shared.auth import OAuthToken

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mori_fetch  # noqa: E402
from auth_store import FileTokenStorage  # noqa: E402
from mori_fetch import AuthRequiredError, _atomic_write, ensure_fresh_token  # noqa: E402

CLIENT_INFO = {
    "client_id": "test-client",
    "redirect_uris": ["http://localhost:8976/callback"],
    "token_endpoint_auth_method": "none",
}
OLD_TOKENS = {"access_token": "old-access", "token_type": "Bearer", "expires_in": 3600, "refresh_token": "old-refresh"}


def _seed_storage(tmp_path, obtained_at: float | None = None) -> FileTokenStorage:
    data = {"tokens": OLD_TOKENS, "client_info": CLIENT_INFO}
    if obtained_at is not None:
        data["obtained_at"] = obtained_at
    path = tmp_path / "tokens.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return FileTokenStorage(str(path))


def _transport(token_status: int, token_body: dict | str = "", discovery_status: int = 404):
    """.well-known とトークンエンドポイントを演じる MockTransport。"""
    calls = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append((request.method, str(request.url)))
        if ".well-known" in str(request.url):
            return httpx2.Response(discovery_status, json={"token_endpoint": mori_fetch.TOKEN_ENDPOINT})
        if isinstance(token_body, dict):
            return httpx2.Response(token_status, json=token_body)
        return httpx2.Response(token_status, text=token_body)

    return httpx2.MockTransport(handler), calls


class TestEnsureFreshToken:
    def test_success_rotates_tokens_and_persists(self, tmp_path):
        # Arrange
        storage = _seed_storage(tmp_path)
        transport, _ = _transport(
            200, {"access_token": "new-access", "token_type": "Bearer", "expires_in": 3600, "refresh_token": "new-refresh"}
        )

        # Act
        asyncio.run(ensure_fresh_token(storage=storage, transport=transport))

        # Assert
        saved = json.loads((tmp_path / "tokens.json").read_text())
        assert saved["tokens"]["access_token"] == "new-access"
        assert saved["tokens"]["refresh_token"] == "new-refresh"
        assert saved["obtained_at"] == pytest.approx(time.time(), abs=10)

    def test_keeps_old_refresh_token_when_not_rotated(self, tmp_path):
        storage = _seed_storage(tmp_path)
        transport, _ = _transport(200, {"access_token": "new-access", "token_type": "Bearer", "expires_in": 3600})

        asyncio.run(ensure_fresh_token(storage=storage, transport=transport))

        saved = json.loads((tmp_path / "tokens.json").read_text())
        assert saved["tokens"]["refresh_token"] == "old-refresh"

    def test_400_raises_auth_required(self, tmp_path):
        storage = _seed_storage(tmp_path)
        transport, _ = _transport(400, {"error": "invalid_grant"})

        with pytest.raises(AuthRequiredError):
            asyncio.run(ensure_fresh_token(storage=storage, transport=transport))

    @pytest.mark.parametrize("error,label", [("invalid_client", "クライアント登録"), ("invalid_grant", "リフレッシュトークン")])
    def test_rejection_reason_is_distinguished(self, tmp_path, error, label):
        # invalid_client（登録が拒否）と invalid_grant（トークンが無効）は直し方の見立てが違うので言い分ける
        storage = _seed_storage(tmp_path)
        transport, _ = _transport(400, {"error": error})

        with pytest.raises(AuthRequiredError) as exc_info:
            asyncio.run(ensure_fresh_token(storage=storage, transport=transport))

        assert exc_info.value.reason == error
        assert label in str(exc_info.value)
        assert mori_fetch.LOGIN_HINT in str(exc_info.value)

    def test_rejection_without_json_body_still_raises_auth_required(self, tmp_path):
        storage = _seed_storage(tmp_path)
        transport, _ = _transport(401, "unauthorized")

        with pytest.raises(AuthRequiredError) as exc_info:
            asyncio.run(ensure_fresh_token(storage=storage, transport=transport))

        assert exc_info.value.reason is None

    @pytest.mark.parametrize("error", ["temporarily_unavailable", "server_error", "slow_down"])
    def test_transient_oauth_error_codes_are_not_auth_expiry(self, tmp_path, error):
        # 400 でも、サーバー都合の一時的な拒否なら再ログインを求めない
        storage = _seed_storage(tmp_path)
        transport, _ = _transport(400, {"error": error})

        with pytest.raises(RuntimeError):
            asyncio.run(ensure_fresh_token(storage=storage, transport=transport))

    def test_503_is_transient_not_auth_error(self, tmp_path):
        storage = _seed_storage(tmp_path)
        transport, _ = _transport(503, "service unavailable")

        with pytest.raises(RuntimeError):
            asyncio.run(ensure_fresh_token(storage=storage, transport=transport))

    def test_missing_tokens_raises_auth_required(self, tmp_path):
        storage = FileTokenStorage(str(tmp_path / "tokens.json"))

        with pytest.raises(AuthRequiredError):
            asyncio.run(ensure_fresh_token(storage=storage, transport=httpx2.MockTransport(lambda r: httpx2.Response(500))))


class TestRefreshIfStale:
    """長時間実行中の再更新。スリープを挟んでも、切れたアクセストークンを使い続けない。"""

    def _refresh_ok(self, tmp_path):
        storage = _seed_storage(tmp_path)
        transport, _ = _transport(
            200, {"access_token": "new-access", "token_type": "Bearer", "expires_in": 3600, "refresh_token": "new-refresh"}
        )
        asyncio.run(ensure_fresh_token(storage=storage, transport=transport))

    def _count_refreshes(self, monkeypatch):
        calls = []

        async def counting():
            calls.append(1)

        monkeypatch.setattr(mori_fetch, "ensure_fresh_token", counting)
        return calls

    def test_refreshes_after_wall_clock_time_passed_while_asleep(self, tmp_path, monkeypatch):
        # 反例（実際に発生）: 取得中に Mac が1時間スリープ。スリープ中は monotonic の時計が進まないため
        # 「まだ新しい」と判定して再更新せず、切れたトークンで 401 → 全日が認証失効扱いになった
        clock = {"wall": 1_000_000.0, "mono": 50.0}
        monkeypatch.setattr(mori_fetch.time, "time", lambda: clock["wall"])
        monkeypatch.setattr(mori_fetch.time, "monotonic", lambda: clock["mono"])
        self._refresh_ok(tmp_path)
        calls = self._count_refreshes(monkeypatch)

        clock["wall"] += 66 * 60  # スリープで実時間だけが進む
        asyncio.run(mori_fetch.refresh_if_stale())

        assert calls == [1]

    def test_refreshes_when_the_clock_went_backwards(self, tmp_path, monkeypatch):
        # 時計が巻き戻ると経過時間が負になる。「まだ新しい」と決めつけず、安全側に倒して更新する
        clock = {"wall": 1_000_000.0}
        monkeypatch.setattr(mori_fetch.time, "time", lambda: clock["wall"])
        self._refresh_ok(tmp_path)
        calls = self._count_refreshes(monkeypatch)

        clock["wall"] -= 3600
        asyncio.run(mori_fetch.refresh_if_stale())

        assert calls == [1]

    def test_does_not_refresh_while_token_is_still_fresh(self, tmp_path, monkeypatch):
        clock = {"wall": 1_000_000.0}
        monkeypatch.setattr(mori_fetch.time, "time", lambda: clock["wall"])
        self._refresh_ok(tmp_path)
        calls = self._count_refreshes(monkeypatch)

        clock["wall"] += 10 * 60
        asyncio.run(mori_fetch.refresh_if_stale())

        assert calls == []


class TestFileTokenStorage:
    def test_expires_in_reflects_remaining_lifetime(self, tmp_path):
        # Arrange: 1000 秒前に取得した 3600 秒トークン
        storage = _seed_storage(tmp_path, obtained_at=time.time() - 1000)

        # Act
        tokens = asyncio.run(storage.get_tokens())

        # Assert
        assert tokens.expires_in == pytest.approx(2600, abs=10)

    def test_expired_token_reports_zero(self, tmp_path):
        storage = _seed_storage(tmp_path, obtained_at=time.time() - 7200)
        tokens = asyncio.run(storage.get_tokens())
        assert tokens.expires_in == 0

    def test_corrupted_file_returns_none(self, tmp_path):
        path = tmp_path / "tokens.json"
        path.write_text("{not json", encoding="utf-8")
        assert asyncio.run(FileTokenStorage(str(path)).get_tokens()) is None


class TestAtomicWrite:
    def test_writes_content_with_0600_and_no_tmp_left(self, tmp_path):
        target = tmp_path / "out.txt"

        _atomic_write(str(target), "こんにちは")

        assert target.read_text(encoding="utf-8") == "こんにちは"
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert list(tmp_path.glob("*.tmp*")) == []


class TestSchemaInvalidTokens:
    def test_schema_invalid_tokens_are_quarantined(self, tmp_path):
        path = tmp_path / "tokens.json"
        path.write_text(json.dumps({"tokens": "not-an-object"}), encoding="utf-8")

        result = asyncio.run(FileTokenStorage(str(path)).get_tokens())

        assert result is None
        assert (tmp_path / "tokens.json.corrupt").exists()


class TestTokenPersistenceIsDurable:
    """サーバーがリフレッシュトークンを回転させた後は、新しいトークンが失われると再ログインが必要になる。
    保存はディスクへ同期してから置換し、電源断で空や旧内容に戻る窓を最小にする（formal/TokenRefresh.tla）。"""

    def test_save_syncs_file_before_replacing(self, tmp_path, monkeypatch):
        storage = _seed_storage(tmp_path)
        events: list[str] = []
        real_fsync, real_replace = os.fsync, os.replace

        def spy_fsync(fd):
            events.append("fsync")
            return real_fsync(fd)

        def spy_replace(src, dst):
            events.append("replace")
            return real_replace(src, dst)

        monkeypatch.setattr(os, "fsync", spy_fsync)
        monkeypatch.setattr(os, "replace", spy_replace)

        asyncio.run(storage.set_tokens(OAuthToken.model_validate({**OLD_TOKENS, "refresh_token": "rotated"})))

        assert events[:2] == ["fsync", "replace"]
        assert events.count("fsync") >= 2  # ファイル本体と、置換後のディレクトリ
        assert json.loads((tmp_path / "tokens.json").read_text())["tokens"]["refresh_token"] == "rotated"

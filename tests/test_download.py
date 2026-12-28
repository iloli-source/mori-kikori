"""download_single_date のデータ安全性分岐の統合テスト（MoriClient をスタブ化）。"""

import asyncio
import os
import sys
from datetime import date

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mori_fetch  # noqa: E402
from mori_fetch import download_single_date  # noqa: E402

DAY = date(2026, 8, 21)
SESSION = {
    "id": "mori://session/abc",
    "started_at": "2026-08-21T10:00:00+09:00",
    "title": "テスト会話",
}
TRANSCRIPT = {
    "object": {
        "transcript": {
            "title": "テスト会話",
            "utterances": [{"started_at": "2026-08-21T10:00:00+09:00", "text": "こんにちは"}],
        }
    }
}


class StubClient:
    """MoriClient の代役。list_sessions / fetch の応答を注入する。"""

    def __init__(self, list_response=None, fetch_response=None, fetch_error=None):
        self.list_response = list_response
        self.fetch_response = fetch_response
        self.fetch_error = fetch_error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def call_tool_json(self, name, args):
        if name == "list_sessions":
            return self.list_response
        if name == "fetch":
            if self.fetch_error:
                raise self.fetch_error
            return self.fetch_response
        raise AssertionError(f"unexpected tool: {name}")


@pytest.fixture
def stubbed(monkeypatch):
    """MoriClient と refresh_if_stale を差し替え、sleep を殺すフィクスチャ。"""
    holder = {}

    def apply(client: StubClient):
        monkeypatch.setattr(mori_fetch, "MoriClient", lambda interactive=False: client)

        async def no_refresh():
            pass

        monkeypatch.setattr(mori_fetch, "refresh_if_stale", no_refresh)
        monkeypatch.setattr(mori_fetch, "TRANSCRIPT_FETCH_INTERVAL_SEC", 0)
        holder["client"] = client
        return client

    return apply


def _out(tmp_path):
    return tmp_path / f"mori_transcript_{DAY.isoformat()}.txt"


class TestEmptyMarkerSafety:
    def test_no_sessions_creates_empty_marker(self, tmp_path, stubbed):
        stubbed(StubClient(list_response={"sessions": []}))

        rc = asyncio.run(download_single_date(DAY, str(tmp_path)))

        assert rc == 2
        assert _out(tmp_path).exists() and _out(tmp_path).stat().st_size == 0

    def test_no_sessions_never_overwrites_existing_data(self, tmp_path, stubbed):
        _out(tmp_path).write_text("既存の実データ", encoding="utf-8")
        stubbed(StubClient(list_response={"sessions": []}))

        rc = asyncio.run(download_single_date(DAY, str(tmp_path)))

        assert rc == 0
        assert _out(tmp_path).read_text(encoding="utf-8") == "既存の実データ"

    def test_all_empty_transcripts_preserve_existing_data(self, tmp_path, stubbed):
        _out(tmp_path).write_text("既存の実データ", encoding="utf-8")
        empty = {"object": {"transcript": {"title": "T", "utterances": []}}}
        stubbed(StubClient(list_response={"sessions": [SESSION]}, fetch_response=empty))

        rc = asyncio.run(download_single_date(DAY, str(tmp_path)))

        assert rc == 0
        assert _out(tmp_path).read_text(encoding="utf-8") == "既存の実データ"

    def test_all_empty_transcripts_without_existing_marks_done(self, tmp_path, stubbed):
        empty = {"object": {"transcript": {"title": "T", "utterances": []}}}
        stubbed(StubClient(list_response={"sessions": [SESSION]}, fetch_response=empty))

        rc = asyncio.run(download_single_date(DAY, str(tmp_path)))

        assert rc == 2
        assert _out(tmp_path).stat().st_size == 0


class TestStrictShapes:
    def test_missing_sessions_key_is_error_not_empty_success(self, tmp_path, stubbed):
        stubbed(StubClient(list_response={}))

        rc = asyncio.run(download_single_date(DAY, str(tmp_path)))

        assert rc == 1
        assert not _out(tmp_path).exists()

    def test_null_sessions_is_error(self, tmp_path, stubbed):
        stubbed(StubClient(list_response={"sessions": None}))

        rc = asyncio.run(download_single_date(DAY, str(tmp_path)))

        assert rc == 1
        assert not _out(tmp_path).exists()

    def test_session_without_id_fails_day(self, tmp_path, stubbed):
        bad = {"started_at": "2026-08-21T10:00:00+09:00", "title": "idなし"}
        stubbed(StubClient(list_response={"sessions": [bad]}))

        rc = asyncio.run(download_single_date(DAY, str(tmp_path)))

        assert rc == 1
        assert not _out(tmp_path).exists()


class TestFetchOutcomes:
    def test_successful_fetch_writes_formatted_file(self, tmp_path, stubbed):
        stubbed(StubClient(list_response={"sessions": [SESSION]}, fetch_response=TRANSCRIPT))

        rc = asyncio.run(download_single_date(DAY, str(tmp_path)))

        assert rc == 0
        assert _out(tmp_path).read_text(encoding="utf-8") == "# テスト会話\n[10:00:00] こんにちは"

    def test_fetch_error_leaves_no_file(self, tmp_path, stubbed):
        stubbed(StubClient(list_response={"sessions": [SESSION]}, fetch_error=RuntimeError("boom")))

        rc = asyncio.run(download_single_date(DAY, str(tmp_path)))

        assert rc == 1
        assert not _out(tmp_path).exists()


class TestShrinkGuard:
    def test_smaller_refetch_does_not_overwrite_larger_existing(self, tmp_path, stubbed):
        # Arrange: 既存は大きな完全データ
        big = "# 完全データ\n" + "[10:00:00] 発話\n" * 100
        _out(tmp_path).write_text(big, encoding="utf-8")
        stubbed(StubClient(list_response={"sessions": [SESSION]}, fetch_response=TRANSCRIPT))

        # Act: 再取得は小さな部分データしか返さない
        rc = asyncio.run(download_single_date(DAY, str(tmp_path)))

        # Assert: 既存を保持
        assert rc == 0
        assert _out(tmp_path).read_text(encoding="utf-8") == big

    def test_larger_refetch_overwrites(self, tmp_path, stubbed):
        _out(tmp_path).write_text("小", encoding="utf-8")
        stubbed(StubClient(list_response={"sessions": [SESSION]}, fetch_response=TRANSCRIPT))

        rc = asyncio.run(download_single_date(DAY, str(tmp_path)))

        assert rc == 0
        assert "こんにちは" in _out(tmp_path).read_text(encoding="utf-8")


class TestDownloadWithRetry:
    def test_transient_failure_then_success(self, tmp_path, stubbed, monkeypatch):
        from mori_fetch import download_with_retry

        calls = {"n": 0}

        class FlakyClient(StubClient):
            async def call_tool_json(self, name, args):
                if name == "list_sessions":
                    calls["n"] += 1
                    if calls["n"] == 1:
                        raise RuntimeError("Server disconnected")
                    return {"sessions": [SESSION]}
                return TRANSCRIPT

        stubbed(FlakyClient())

        rc = asyncio.run(download_with_retry(DAY, str(tmp_path), retries=1, wait_sec=0))

        assert rc == 0
        assert _out(tmp_path).exists()

    def test_persistent_failure_returns_1(self, tmp_path, stubbed):
        from mori_fetch import download_with_retry

        stubbed(StubClient(list_response={"sessions": [SESSION]}, fetch_error=RuntimeError("down")))

        rc = asyncio.run(download_with_retry(DAY, str(tmp_path), retries=1, wait_sec=0))

        assert rc == 1
        assert not _out(tmp_path).exists()

    def test_default_retries_is_two(self, tmp_path, stubbed):
        from mori_fetch import download_with_retry

        calls = {"n": 0}

        class AlwaysFail(StubClient):
            async def call_tool_json(self, name, args):
                calls["n"] += 1
                raise RuntimeError("down")

        stubbed(AlwaysFail())

        rc = asyncio.run(download_with_retry(DAY, str(tmp_path), wait_sec=0))

        # 初回 + 既定リトライ2回 = list_sessions 呼び出し3回
        assert rc == 1
        assert calls["n"] == 3


class TestNonDictSessionEntries:
    def test_none_entry_is_error_not_empty_success(self, tmp_path, stubbed):
        stubbed(StubClient(list_response={"sessions": [None]}))

        rc = asyncio.run(download_single_date(DAY, str(tmp_path)))

        assert rc == 1
        assert not _out(tmp_path).exists()


class TestAuthExitCode:
    """認証にユーザー操作が要る失敗は、一時障害(1)と区別して 77 で伝える。"""

    def test_auth_error_returns_77_and_leaves_no_file(self, tmp_path, stubbed):
        stubbed(StubClient(list_response={"sessions": [SESSION]}, fetch_error=mori_fetch.AuthRequiredError("expired")))

        rc = asyncio.run(download_single_date(DAY, str(tmp_path)))

        assert rc == mori_fetch.AUTH_EXIT == 77
        assert not _out(tmp_path).exists()

    def test_auth_error_inside_exception_group_returns_77(self, tmp_path, stubbed):
        group = BaseExceptionGroup("tg", [mori_fetch.AuthRequiredError("expired")])
        stubbed(StubClient(list_response={"sessions": [SESSION]}, fetch_error=group))

        rc = asyncio.run(download_single_date(DAY, str(tmp_path)))

        assert rc == 77

    def _expired_client(self, stubbed, heal_after: int | None = None):
        """認証エラーを返す MCP セッションの代役。heal_after 回目の呼び出しから正常に戻る。"""
        calls = {"n": 0}

        class Expired(StubClient):
            async def call_tool_json(self, name, args):
                calls["n"] += 1
                if heal_after is not None and calls["n"] > heal_after:
                    return await StubClient.call_tool_json(self, name, args)
                raise mori_fetch.AuthRequiredError("expired")

        stubbed(Expired(list_response={"sessions": [SESSION]}, fetch_response=TRANSCRIPT))
        return calls

    def _token_endpoint(self, monkeypatch, outcome):
        asked = []

        async def fake_refresh():
            asked.append(1)
            if outcome is not None:
                raise outcome

        monkeypatch.setattr(mori_fetch, "ensure_fresh_token", fake_refresh)
        return asked

    def test_really_expired_auth_is_not_retried_with_backoff(self, tmp_path, stubbed, monkeypatch):
        # トークンエンドポイントも拒否 = 本当の失効。待っても直らないので、一時障害用の再試行に入れない
        from mori_fetch import download_with_retry

        calls = self._expired_client(stubbed)
        asked = self._token_endpoint(monkeypatch, mori_fetch.AuthRequiredError("rejected"))

        rc = asyncio.run(download_with_retry(DAY, str(tmp_path), wait_sec=0))

        assert rc == 77
        assert calls["n"] == 1
        assert asked == [1]

    def test_expired_access_token_is_refreshed_and_the_day_is_fetched(self, tmp_path, stubbed, monkeypatch):
        # 反例（実際に発生）: スリープ明けにアクセストークンだけが切れていた。リフレッシュトークンは
        # 生きているので、更新して取り直せば取れる。これを認証失効（77）にしない
        from mori_fetch import download_with_retry

        self._expired_client(stubbed, heal_after=1)
        asked = self._token_endpoint(monkeypatch, None)

        rc = asyncio.run(download_with_retry(DAY, str(tmp_path), wait_sec=0))

        assert rc == 0
        assert asked == [1]
        assert _out(tmp_path).read_text(encoding="utf-8") == "# テスト会話\n[10:00:00] こんにちは"

    def test_token_endpoint_unreachable_is_transient_not_auth_expiry(self, tmp_path, stubbed, monkeypatch):
        # 確かめられなかっただけの時は、利用者に再ログインを求めない
        from mori_fetch import download_with_retry

        self._expired_client(stubbed)
        self._token_endpoint(monkeypatch, RuntimeError("network down"))

        rc = asyncio.run(download_with_retry(DAY, str(tmp_path), retries=0, wait_sec=0))

        assert rc == 1

    def test_auth_error_during_a_backoff_retry_is_also_confirmed(self, tmp_path, stubbed, monkeypatch):
        # 1回目は通信断、待って再試行したらアクセストークンが切れていた、という順でも取り直す
        from mori_fetch import download_with_retry

        calls = {"n": 0}

        class DownThenExpired(StubClient):
            async def call_tool_json(self, name, args):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("down")
                if calls["n"] == 2:
                    raise mori_fetch.AuthRequiredError("expired")
                return await StubClient.call_tool_json(self, name, args)

        stubbed(DownThenExpired(list_response={"sessions": [SESSION]}, fetch_response=TRANSCRIPT))
        asked = self._token_endpoint(monkeypatch, None)

        rc = asyncio.run(download_with_retry(DAY, str(tmp_path), retries=1, wait_sec=0))

        assert rc == 0
        assert asked == [1]

    def test_refetch_that_stalled_for_long_is_transient_not_auth_expiry(self, tmp_path, stubbed, monkeypatch):
        # 反例: 取り直しの最中に再びスリープし、更新したトークンがその間に切れた。失効と決めつけない
        from mori_fetch import download_with_retry

        clock = {"wall": 1_000_000.0}
        monkeypatch.setattr(mori_fetch.time, "time", lambda: clock["wall"])
        calls = {"n": 0}

        class ExpiredAndSlow(StubClient):
            async def call_tool_json(self, name, args):
                calls["n"] += 1
                if calls["n"] == 2:
                    clock["wall"] += 66 * 60  # 取り直しの途中で実時間だけが進む
                raise mori_fetch.AuthRequiredError("expired")

        stubbed(ExpiredAndSlow())
        self._token_endpoint(monkeypatch, None)

        rc = asyncio.run(download_with_retry(DAY, str(tmp_path), retries=0, wait_sec=0))

        assert rc == 1

    def test_still_rejected_after_a_successful_refresh_is_auth_expiry(self, tmp_path, stubbed, monkeypatch):
        from mori_fetch import download_with_retry

        calls = self._expired_client(stubbed)
        self._token_endpoint(monkeypatch, None)

        rc = asyncio.run(download_with_retry(DAY, str(tmp_path), wait_sec=0))

        assert rc == 77
        assert calls["n"] == 2  # 更新後の取り直しは1回だけ


class TestBackfillStopsOnAuthError:
    def _run_main(self, monkeypatch, tmp_path, argv, results):
        import sys as _sys
        from datetime import timedelta

        today = date(2026, 9, 1)
        seen = []

        async def fake_download(target_day, data_dir, **kw):
            seen.append(target_day)
            return results[len(seen) - 1]

        monkeypatch.setattr(mori_fetch, "DATA_DIR", str(tmp_path))
        monkeypatch.setattr(mori_fetch, "_today_jst", lambda: today)
        monkeypatch.setattr(mori_fetch, "_refresh_or_exit", lambda: None)
        monkeypatch.setattr(mori_fetch, "download_with_retry", fake_download)
        monkeypatch.setattr(mori_fetch, "BACKFILL_DAY_INTERVAL_SEC", 0)
        monkeypatch.setattr(_sys, "argv", ["mori_fetch.py", *argv])
        with pytest.raises(SystemExit) as exc_info:
            mori_fetch.main()
        return exc_info.value.code, seen, today - timedelta(days=3)

    def test_backfill_exits_77_and_skips_remaining_days(self, monkeypatch, tmp_path, capsys):
        code, seen, first = self._run_main(monkeypatch, tmp_path, ["--days-back", "3"], [77, 0, 0])

        assert code == 77
        assert seen == [first]
        assert "3 日分を中断" in capsys.readouterr().err

    def test_backfill_reports_earlier_failures_when_it_stops(self, monkeypatch, tmp_path, capsys):
        code, seen, first = self._run_main(monkeypatch, tmp_path, ["--days-back", "3"], [1, 77, 0])

        assert code == 77
        assert len(seen) == 2
        err = capsys.readouterr().err
        assert "2 日分を中断" in err
        assert f"それまでに失敗した日付: {first}" in err

    def test_backfill_with_only_transient_failures_still_exits_1(self, monkeypatch, tmp_path):
        code, seen, _ = self._run_main(monkeypatch, tmp_path, ["--days-back", "3"], [1, 0, 0])

        assert code == 1
        assert len(seen) == 3


class TestListToolsAuthExitCode:
    @pytest.mark.parametrize("wrap", [False, True])
    def test_list_tools_exits_77_on_auth_expiry(self, monkeypatch, wrap):
        # 実際の MCP SDK では、セッション内の認証エラーは ExceptionGroup に包まれて出てくる
        import sys as _sys

        error = mori_fetch.AuthRequiredError("expired")

        async def failing():
            raise BaseExceptionGroup("tg", [error]) if wrap else error

        monkeypatch.setattr(mori_fetch, "do_list_tools", failing)
        monkeypatch.setattr(_sys, "argv", ["mori_fetch.py", "--list-tools"])

        with pytest.raises(SystemExit) as exc_info:
            mori_fetch.main()

        assert exc_info.value.code == 77


class TestRefreshOrExit:
    def test_auth_required_at_startup_exits_77(self, monkeypatch):
        async def expired():
            raise mori_fetch.AuthRequiredError("expired")

        monkeypatch.setattr(mori_fetch, "ensure_fresh_token", expired)

        with pytest.raises(SystemExit) as exc_info:
            mori_fetch._refresh_or_exit()

        assert exc_info.value.code == 77

    def test_transient_failure_at_startup_exits_1(self, monkeypatch):
        async def down():
            raise RuntimeError("down")

        monkeypatch.setattr(mori_fetch, "ensure_fresh_token", down)
        monkeypatch.setattr(mori_fetch, "TRANSIENT_RETRY_WAIT_SEC", 0)

        with pytest.raises(SystemExit) as exc_info:
            mori_fetch._refresh_or_exit()

        assert exc_info.value.code == 1


EMPTY_TRANSCRIPT = {"object": {"transcript": {"title": "T", "utterances": []}}}


class TestRunTally:
    """1日ごとの結果の内訳。保持（ガードが働いて既存を残した）を保存と区別する。"""

    def test_saved_day_is_tallied_as_saved(self, tmp_path, stubbed):
        stubbed(StubClient(list_response={"sessions": [SESSION]}, fetch_response=TRANSCRIPT))
        tally = mori_fetch.RunTally()

        asyncio.run(download_single_date(DAY, str(tmp_path), tally=tally))

        assert (tally.saved, tally.empty, tally.kept) == ([DAY], [], [])

    def test_day_without_recordings_is_tallied_as_empty(self, tmp_path, stubbed):
        stubbed(StubClient(list_response={"sessions": []}))
        tally = mori_fetch.RunTally()

        asyncio.run(download_single_date(DAY, str(tmp_path), tally=tally))

        assert (tally.saved, tally.empty, tally.kept) == ([], [DAY], [])

    def test_shrunken_refetch_is_tallied_as_kept_not_saved(self, tmp_path, stubbed):
        _out(tmp_path).write_text("既存の長い内容" * 100, encoding="utf-8")
        stubbed(StubClient(list_response={"sessions": [SESSION]}, fetch_response=TRANSCRIPT))
        tally = mori_fetch.RunTally()

        rc = asyncio.run(download_single_date(DAY, str(tmp_path), tally=tally))

        assert rc == 0
        assert (tally.saved, tally.empty, tally.kept) == ([], [], [DAY])

    def test_zero_sessions_over_existing_data_is_tallied_as_kept(self, tmp_path, stubbed):
        _out(tmp_path).write_text("既存", encoding="utf-8")
        stubbed(StubClient(list_response={"sessions": []}))
        tally = mori_fetch.RunTally()

        asyncio.run(download_single_date(DAY, str(tmp_path), tally=tally))

        assert (tally.saved, tally.empty, tally.kept) == ([], [], [DAY])

    def test_failed_day_is_not_tallied_as_anything(self, tmp_path, stubbed):
        stubbed(StubClient(list_response={"sessions": [SESSION]}, fetch_error=RuntimeError("boom")))
        tally = mori_fetch.RunTally()

        asyncio.run(download_single_date(DAY, str(tmp_path), tally=tally))

        assert (tally.saved, tally.empty, tally.kept) == ([], [], [])

    def test_sessions_without_text_are_tallied_as_empty(self, tmp_path, stubbed):
        stubbed(StubClient(list_response={"sessions": [SESSION]}, fetch_response=EMPTY_TRANSCRIPT))
        tally = mori_fetch.RunTally()

        asyncio.run(download_single_date(DAY, str(tmp_path), tally=tally))

        assert (tally.saved, tally.empty, tally.kept) == ([], [DAY], [])

    def test_sessions_without_text_over_existing_data_are_tallied_as_kept(self, tmp_path, stubbed):
        _out(tmp_path).write_text("既存", encoding="utf-8")
        stubbed(StubClient(list_response={"sessions": [SESSION]}, fetch_response=EMPTY_TRANSCRIPT))
        tally = mori_fetch.RunTally()

        asyncio.run(download_single_date(DAY, str(tmp_path), tally=tally))

        assert (tally.saved, tally.empty, tally.kept) == ([], [], [DAY])

    def test_day_saved_on_a_backoff_retry_is_tallied(self, tmp_path, stubbed):
        from mori_fetch import download_with_retry

        calls = {"n": 0}

        class DownOnce(StubClient):
            async def call_tool_json(self, name, args):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("down")
                return await StubClient.call_tool_json(self, name, args)

        stubbed(DownOnce(list_response={"sessions": [SESSION]}, fetch_response=TRANSCRIPT))
        tally = mori_fetch.RunTally()

        rc = asyncio.run(download_with_retry(DAY, str(tmp_path), wait_sec=0, tally=tally))

        assert rc == 0
        assert tally.saved == [DAY]

    def test_day_saved_after_auth_confirmation_is_tallied(self, tmp_path, stubbed, monkeypatch):
        from mori_fetch import download_with_retry

        calls = {"n": 0}

        class ExpiredOnce(StubClient):
            async def call_tool_json(self, name, args):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise mori_fetch.AuthRequiredError("expired")
                return await StubClient.call_tool_json(self, name, args)

        stubbed(ExpiredOnce(list_response={"sessions": [SESSION]}, fetch_response=TRANSCRIPT))

        async def refreshed():
            pass

        monkeypatch.setattr(mori_fetch, "ensure_fresh_token", refreshed)
        tally = mori_fetch.RunTally()

        rc = asyncio.run(download_with_retry(DAY, str(tmp_path), retries=0, wait_sec=0, tally=tally))

        assert rc == 0
        assert tally.saved == [DAY]

    def test_day_is_counted_once_when_cleanup_fails_after_saving(self, tmp_path, stubbed):
        # 反例: 保存まで済んだ後に接続の後始末が失敗すると終了コードは 1 になり、再試行でもう一度保存する
        from mori_fetch import download_with_retry

        exits = {"n": 0}

        class CleanupFailsOnce(StubClient):
            async def __aexit__(self, *exc):
                exits["n"] += 1
                if exits["n"] == 1:
                    raise RuntimeError("cleanup failed")

        stubbed(CleanupFailsOnce(list_response={"sessions": [SESSION]}, fetch_response=TRANSCRIPT))
        tally = mori_fetch.RunTally()

        rc = asyncio.run(download_with_retry(DAY, str(tmp_path), wait_sec=0, tally=tally))

        assert rc == 0
        assert tally.saved == [DAY]

    def test_day_that_ends_in_failure_is_not_tallied_as_saved(self, tmp_path, stubbed):
        # 後始末が毎回失敗して失敗で終わる日を、「保存」と「失敗」の両方に数えない
        from mori_fetch import download_with_retry

        class CleanupAlwaysFails(StubClient):
            async def __aexit__(self, *exc):
                raise RuntimeError("cleanup failed")

        stubbed(CleanupAlwaysFails(list_response={"sessions": [SESSION]}, fetch_response=TRANSCRIPT))
        tally = mori_fetch.RunTally()

        rc = asyncio.run(download_with_retry(DAY, str(tmp_path), retries=1, wait_sec=0, tally=tally))

        assert rc == 1
        assert (tally.saved, tally.empty, tally.kept) == ([], [], [])


class TestBackfillSummaryLine:
    def _run_main(self, monkeypatch, tmp_path, script):
        """script: 日ごとの (終了コード, 内訳の名前 or None)。"""
        import sys as _sys

        today = date(2026, 9, 1)
        seen = []

        async def fake_download(target_day, data_dir, tally=None, **kw):
            rc, outcome = script[len(seen)]
            seen.append(target_day)
            if outcome and tally is not None:
                tally.record(target_day, mori_fetch.Outcome(outcome))
            return rc

        monkeypatch.setattr(mori_fetch, "DATA_DIR", str(tmp_path))
        monkeypatch.setattr(mori_fetch, "_today_jst", lambda: today)
        monkeypatch.setattr(mori_fetch, "_refresh_or_exit", lambda: None)
        monkeypatch.setattr(mori_fetch, "download_with_retry", fake_download)
        monkeypatch.setattr(mori_fetch, "BACKFILL_DAY_INTERVAL_SEC", 0)
        monkeypatch.setattr(_sys, "argv", ["mori_fetch.py", "--days-back", str(len(script))])
        try:
            mori_fetch.main()
            code = 0
        except SystemExit as e:
            code = e.code or 0
        return code, seen

    def test_summary_counts_each_kind_of_day(self, monkeypatch, tmp_path, capsys):
        code, seen = self._run_main(monkeypatch, tmp_path, [(0, "saved"), (2, "empty"), (0, "kept"), (0, "saved")])

        out = capsys.readouterr().out
        assert code == 0
        assert "=== 完了: 保存 2 日 / 録音なし 1 日 / 保持 1 日 / 失敗 0 日 / 所要 " in out
        # 保持した日は、どの日かと、取り込み直し方が分かる
        assert f"保持した日付: {seen[2]}" in out
        assert "--date" in out

    def test_summary_is_printed_even_when_days_failed(self, monkeypatch, tmp_path, capsys):
        code, _ = self._run_main(monkeypatch, tmp_path, [(0, "saved"), (1, None)])

        assert code == 1
        assert "=== 完了: 保存 1 日 / 録音なし 0 日 / 保持 0 日 / 失敗 1 日 / 所要 " in capsys.readouterr().out

    def test_summary_reports_days_left_undone_on_auth_expiry(self, monkeypatch, tmp_path, capsys):
        code, _ = self._run_main(monkeypatch, tmp_path, [(0, "saved"), (77, None), (0, "saved")])

        assert code == 77
        assert "=== 中断: 保存 1 日 / 録音なし 0 日 / 保持 0 日 / 失敗 0 日 / 未処理 2 日 / 所要 " in capsys.readouterr().out

    def test_no_kept_line_when_nothing_was_kept(self, monkeypatch, tmp_path, capsys):
        self._run_main(monkeypatch, tmp_path, [(0, "saved")])

        assert "保持した日付" not in capsys.readouterr().out

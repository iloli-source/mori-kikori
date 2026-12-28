"""formal/RefetchSettle.tla の回帰テスト。

文字起こしは最大7日遅れて確定する。修正前は「実行日から見て直近 N 日」しか再取得しないため、
確定前に取得（空マーク／部分）したあと N 日以上実行が成功しないと、その日は二度と再取得されなかった。
"""

import asyncio
import os
import sys
import time
from datetime import date, datetime, timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mori_fetch  # noqa: E402
from mori_fetch import TIMEZONE, find_unsettled_dates  # noqa: E402

TODAY = date(2026, 9, 30)


def _write(data_dir, day: date, fetched_on: date, content: str = "") -> str:
    path = os.path.join(str(data_dir), f"mori_transcript_{day.isoformat()}.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    ts = datetime(fetched_on.year, fetched_on.month, fetched_on.day, 3, 0, tzinfo=TIMEZONE).timestamp()
    os.utime(path, (ts, ts))
    return path


class TestFindUnsettledDates:
    def test_file_fetched_before_transcripts_could_settle_is_unsettled(self, tmp_path):
        day = date(2026, 9, 14)
        _write(tmp_path, day, fetched_on=day + timedelta(days=1))
        assert find_unsettled_dates(str(tmp_path), day, day, 8) == [day]

    def test_file_fetched_after_settle_period_is_final(self, tmp_path):
        day = date(2026, 9, 14)
        _write(tmp_path, day, fetched_on=day + timedelta(days=8))
        assert find_unsettled_dates(str(tmp_path), day, day, 8) == []

    def test_missing_file_is_not_reported(self, tmp_path):
        day = date(2026, 9, 14)
        assert find_unsettled_dates(str(tmp_path), day, day, 8) == []

    def test_non_empty_file_is_also_checked(self, tmp_path):
        # 部分的に取れている日も、遅れて確定した発話が追記される
        day = date(2026, 9, 14)
        _write(tmp_path, day, fetched_on=day + timedelta(days=2), content="部分")
        assert find_unsettled_dates(str(tmp_path), day, day, 8) == [day]


class TestBackfillSelectsUnsettledDates:
    @pytest.fixture
    def run_backfill(self, tmp_path, monkeypatch):
        fetched: list[date] = []

        async def fake_download(target_day, data_dir, **kwargs):
            fetched.append(target_day)
            return 0

        monkeypatch.setattr(mori_fetch, "DATA_DIR", str(tmp_path))
        monkeypatch.setattr(mori_fetch, "_today_jst", lambda: TODAY)
        monkeypatch.setattr(mori_fetch, "_refresh_or_exit", lambda: None)
        monkeypatch.setattr(mori_fetch, "download_with_retry", fake_download)
        monkeypatch.setattr(mori_fetch, "BACKFILL_DAY_INTERVAL_SEC", 0)

        def run(argv):
            monkeypatch.setattr(sys, "argv", ["mori_fetch.py", *argv])
            try:
                mori_fetch.main()
            except SystemExit as e:
                assert e.code in (0, None)
            return fetched

        # バックフィル範囲（過去30日）を全日「確定後に取得済み」で埋めておく
        for n in range(1, 31):
            day = TODAY - timedelta(days=n)
            _write(tmp_path, day, fetched_on=TODAY, content="確定")
        return run

    def test_empty_marker_written_before_a_long_outage_is_refetched(self, tmp_path, run_backfill):
        # 反例: D の翌日に空マーク → 8日以上実行が成功しない間に文字起こしが確定 → 再開時 D は窓の外
        day = TODAY - timedelta(days=16)
        _write(tmp_path, day, fetched_on=day + timedelta(days=1))

        fetched = run_backfill(["--refetch-recent", "8"])

        assert day in fetched

    def test_settled_dates_outside_the_window_are_not_refetched(self, run_backfill):
        fetched = run_backfill(["--refetch-recent", "8"])
        assert fetched == [TODAY - timedelta(days=n) for n in range(8, 0, -1)]

    def test_plain_backfill_without_refetch_keeps_existing_files(self, tmp_path, run_backfill):
        day = TODAY - timedelta(days=16)
        _write(tmp_path, day, fetched_on=day + timedelta(days=1))
        assert run_backfill([]) == []


class TestVerifiedFetchUpdatesFetchTime:
    """内容を保持して書き換えない分岐でも「この時点で確認した」ことを更新時刻に残す。
    残さないと、確定済みの日が毎回「未確定」と判定されて再取得され続ける。"""

    def test_kept_existing_data_is_marked_as_fetched_now(self, tmp_path, monkeypatch):
        from test_download import DAY, StubClient

        path = _write(tmp_path, DAY, fetched_on=DAY + timedelta(days=1), content="既存の実データ")
        monkeypatch.setattr(mori_fetch, "MoriClient", lambda interactive=False: StubClient(list_response={"sessions": []}))

        async def no_refresh():
            pass

        monkeypatch.setattr(mori_fetch, "refresh_if_stale", no_refresh)

        assert asyncio.run(mori_fetch.download_single_date(DAY, str(tmp_path))) == 0

        assert open(path, encoding="utf-8").read() == "既存の実データ"
        assert os.path.getmtime(path) == pytest.approx(time.time(), abs=60)

    def test_shrink_guard_keeps_content_but_marks_as_fetched_now(self, tmp_path, monkeypatch):
        from test_download import DAY, SESSION, TRANSCRIPT, StubClient

        big = "# 完全データ\n" + "[10:00:00] 発話\n" * 100
        path = _write(tmp_path, DAY, fetched_on=DAY + timedelta(days=1), content=big)
        monkeypatch.setattr(
            mori_fetch, "MoriClient", lambda interactive=False: StubClient(list_response={"sessions": [SESSION]}, fetch_response=TRANSCRIPT)
        )

        async def no_refresh():
            pass

        monkeypatch.setattr(mori_fetch, "refresh_if_stale", no_refresh)
        monkeypatch.setattr(mori_fetch, "TRANSCRIPT_FETCH_INTERVAL_SEC", 0)

        assert asyncio.run(mori_fetch.download_single_date(DAY, str(tmp_path))) == 0

        assert open(path, encoding="utf-8").read() == big
        assert os.path.getmtime(path) == pytest.approx(time.time(), abs=60)


class TestLongOutageWidensDefaultRange:
    """30日を超えて止まっていた後、範囲指定なしの実行で取りこぼしを回収する。"""

    @pytest.fixture
    def run(self, tmp_path, monkeypatch, capsys):
        fetched: list[date] = []

        async def fake_download(target_day, data_dir, **kwargs):
            fetched.append(target_day)
            return 0

        monkeypatch.setattr(mori_fetch, "DATA_DIR", str(tmp_path))
        monkeypatch.setattr(mori_fetch, "_today_jst", lambda: TODAY)
        monkeypatch.setattr(mori_fetch, "_refresh_or_exit", lambda: None)
        monkeypatch.setattr(mori_fetch, "download_with_retry", fake_download)
        monkeypatch.setattr(mori_fetch, "BACKFILL_DAY_INTERVAL_SEC", 0)

        def go(argv):
            monkeypatch.setattr(sys, "argv", ["mori_fetch.py", *argv])
            try:
                mori_fetch.main()
            except SystemExit as e:
                assert e.code in (0, None)
            return fetched

        return go

    def test_gap_older_than_30_days_is_recovered(self, tmp_path, run):
        newest = TODAY - timedelta(days=50)
        _write(tmp_path, newest, fetched_on=newest + timedelta(days=1), content="止まる直前")

        fetched = run(["--refetch-recent", "8"])

        # 止まる直前の日（確定前に取ったきり）から、きのうまで。最初に保存した日より前へは遡らない
        assert fetched[0] == newest
        assert fetched[-1] == TODAY - timedelta(days=1)
        assert len(fetched) == 50

    def test_days_before_the_outage_fetched_before_settling_are_refetched(self, tmp_path, run):
        # 止まる直前の数日は確定前に取ったきり。再取得の日数ぶん遡って取り直す
        for n in range(50, 71):
            day = TODAY - timedelta(days=n)
            _write(tmp_path, day, fetched_on=day + timedelta(days=1), content="確定前")

        fetched = run(["--refetch-recent", "5"])

        # いちばん古い未取得の日（49日前）から5日遡った所から始まる（常に8ではなく、指定した日数）
        assert fetched[0] == TODAY - timedelta(days=54)

    def test_day_that_failed_during_recovery_is_retried_on_the_next_run(self, tmp_path, run):
        # 反例: 回収の途中で1日だけ失敗し、ほかは保存できた。「最新ファイルが新しい」ことを理由に
        # 30日の範囲へ戻ると、失敗した日は二度と対象にならない
        for n in range(1, 71):
            day = TODAY - timedelta(days=n)
            _write(tmp_path, day, fetched_on=TODAY, content="回収済み")
        failed_day = TODAY - timedelta(days=45)
        os.unlink(os.path.join(str(tmp_path), f"{mori_fetch.FILE_PREFIX}{failed_day.isoformat()}.txt"))

        fetched = run([])

        assert failed_day in fetched

    def test_single_day_run_after_an_outage_does_not_cancel_the_recovery(self, tmp_path, run):
        # 反例: 再ログイン後に --days-ago 1 で1日だけ試した。その1ファイルで「止まっていない」と判定しない
        newest = TODAY - timedelta(days=50)
        _write(tmp_path, newest, fetched_on=newest + timedelta(days=9), content="止まる直前")
        _write(tmp_path, TODAY - timedelta(days=1), fetched_on=TODAY, content="試しに1日")

        fetched = run([])

        assert fetched[0] == newest + timedelta(days=1)

    @pytest.mark.parametrize("days_ago,widens", [(31, False), (32, True)])
    def test_boundary_of_the_default_range(self, tmp_path, run, days_ago, widens):
        # 既定の範囲は30日前から。最初の穴がその中に収まるなら広げない
        newest = TODAY - timedelta(days=days_ago)
        _write(tmp_path, newest, fetched_on=newest + timedelta(days=9), content="確定済み")

        fetched = run([])

        expected = newest + timedelta(days=1) if widens else TODAY - timedelta(days=30)
        assert fetched[0] == expected

    def test_end_date_only_is_an_explicit_range_and_is_not_widened(self, tmp_path, run):
        _write(tmp_path, TODAY - timedelta(days=50), fetched_on=TODAY - timedelta(days=41), content="止まる直前")

        fetched = run(["--end-date", (TODAY - timedelta(days=2)).isoformat()])

        assert fetched[0] == TODAY - timedelta(days=30)

    def test_widening_is_announced(self, tmp_path, run, capsys):
        newest = TODAY - timedelta(days=50)
        _write(tmp_path, newest, fetched_on=newest + timedelta(days=1), content="止まる直前")

        run([])

        assert f"{newest + timedelta(days=1)} まで遡って回収します" in capsys.readouterr().out

    def test_no_announcement_in_normal_operation(self, tmp_path, run, capsys):
        for n in range(1, 31):
            _write(tmp_path, TODAY - timedelta(days=n), fetched_on=TODAY, content="確定")

        run([])

        assert "遡って回収" not in capsys.readouterr().out

    def test_widening_is_capped_at_180_days(self, tmp_path, run):
        _write(tmp_path, TODAY - timedelta(days=400), fetched_on=TODAY - timedelta(days=399), content="大昔")

        fetched = run([])

        assert fetched[0] == TODAY - timedelta(days=180)

    def test_empty_data_dir_keeps_the_30_day_default(self, tmp_path, run):
        fetched = run([])

        assert fetched[0] == TODAY - timedelta(days=30)
        assert len(fetched) == 30

    def test_recent_data_keeps_the_30_day_default(self, tmp_path, run):
        _write(tmp_path, TODAY - timedelta(days=10), fetched_on=TODAY, content="最近")

        fetched = run([])

        assert fetched[0] == TODAY - timedelta(days=30)

    @pytest.mark.parametrize("argv", [["--days-back", "30"], ["--start-date", (TODAY - timedelta(days=30)).isoformat()]])
    def test_explicit_range_is_not_widened(self, tmp_path, run, argv):
        _write(tmp_path, TODAY - timedelta(days=50), fetched_on=TODAY - timedelta(days=49), content="止まる直前")

        fetched = run(argv)

        assert fetched[0] == TODAY - timedelta(days=30)

    def test_files_with_unrelated_names_are_ignored(self, tmp_path, run):
        (tmp_path / "mori_transcript_not-a-date.txt").write_text("x")
        (tmp_path / "notes.txt").write_text("x")

        fetched = run([])

        assert fetched[0] == TODAY - timedelta(days=30)

    def test_future_dated_file_does_not_hide_the_outage(self, tmp_path, run):
        # 当日以降の日付のファイル（手で置いた等）を「最新」と見なすと、止まっていたことを見落とす
        _write(tmp_path, TODAY - timedelta(days=50), fetched_on=TODAY - timedelta(days=49), content="止まる直前")
        _write(tmp_path, TODAY + timedelta(days=3), fetched_on=TODAY, content="未来")

        fetched = run([])

        assert fetched[0] == TODAY - timedelta(days=49)

    def test_long_history_with_only_recent_gaps_keeps_the_30_day_default(self, tmp_path, run):
        # 古い履歴があっても、穴が直近にしか無ければ既定の範囲のまま（穴の日数から遡って範囲を狭めもしない）
        for n in range(4, 101):
            _write(tmp_path, TODAY - timedelta(days=n), fetched_on=TODAY, content="確定")

        assert mori_fetch.default_backfill_start(str(tmp_path), TODAY, 0) == TODAY - timedelta(days=30)

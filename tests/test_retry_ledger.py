"""失敗した日の記録（data/.retry-dates）と、それを使ったバックフィルの再試行。"""

import os
import sys
from datetime import date, datetime, timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mori_fetch  # noqa: E402
from retry_ledger import MAX_FAILED_DAYS, RetryLedger  # noqa: E402

TODAY = date(2026, 9, 30)
OLD_DAY = TODAY - timedelta(days=52)


def _write(data_dir, day: date, fetched_on: date, content: str = "本文") -> None:
    path = os.path.join(str(data_dir), f"{mori_fetch.FILE_PREFIX}{day.isoformat()}.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    stamp = datetime.combine(fetched_on, datetime.min.time(), mori_fetch.TIMEZONE).timestamp() + 3600
    os.utime(path, (stamp, stamp))


class TestLedger:
    def test_failures_and_successes_survive_a_reload(self, tmp_path):
        ledger = RetryLedger(str(tmp_path))
        ledger.record_failure(OLD_DAY, TODAY)
        ledger.save()

        assert RetryLedger(str(tmp_path)).pending() == [OLD_DAY]

        again = RetryLedger(str(tmp_path))
        again.record_success(OLD_DAY)
        again.save()

        assert RetryLedger(str(tmp_path)).pending() == []
        # 記録が空になったらファイルも残さない
        assert not (tmp_path / ".retry-dates").exists()

    def test_retries_within_the_same_day_count_once(self, tmp_path):
        # 毎時の再試行で、数時間の障害のうちに上限へ達してしまわない
        ledger = RetryLedger(str(tmp_path))
        for _ in range(MAX_FAILED_DAYS * 3):
            ledger.record_failure(OLD_DAY, TODAY)

        assert ledger.pending() == [OLD_DAY]
        assert ledger.given_up() == []

    def test_day_is_given_up_after_failing_on_enough_separate_days(self, tmp_path):
        ledger = RetryLedger(str(tmp_path))
        for n in range(MAX_FAILED_DAYS):
            ledger.record_failure(OLD_DAY, TODAY + timedelta(days=n))
        ledger.save()

        reloaded = RetryLedger(str(tmp_path))
        assert reloaded.pending() == []
        assert reloaded.given_up() == [OLD_DAY]

    def test_nothing_is_written_when_nothing_changed(self, tmp_path):
        ledger = RetryLedger(str(tmp_path / "data"))
        ledger.record_success(OLD_DAY)
        ledger.save()

        assert list(tmp_path.iterdir()) == []

    def test_unreadable_lines_are_ignored(self, tmp_path):
        (tmp_path / ".retry-dates").write_text(f"garbage\n{OLD_DAY.isoformat()} 2 2026-09-29\n2026-13-99 1 x\n")

        assert RetryLedger(str(tmp_path)).pending() == [OLD_DAY]

    def test_save_creates_the_data_dir_if_the_first_run_failed_before_saving_anything(self, tmp_path):
        ledger = RetryLedger(str(tmp_path / "data"))
        ledger.record_failure(OLD_DAY, TODAY)
        ledger.save()

        assert RetryLedger(str(tmp_path / "data")).pending() == [OLD_DAY]


class TestBackfillUsesLedger:
    @pytest.fixture
    def run(self, tmp_path, monkeypatch):
        state = {"today": TODAY, "fail": set()}

        def go(argv):
            fetched: list[date] = []

            async def fake_download(target_day, data_dir, **kwargs):
                fetched.append(target_day)
                if target_day in state["fail"]:
                    return 1
                _write(tmp_path, target_day, fetched_on=state["today"], content="確定")
                return 0

            monkeypatch.setattr(mori_fetch, "DATA_DIR", str(tmp_path))
            monkeypatch.setattr(mori_fetch, "_today_jst", lambda: state["today"])
            monkeypatch.setattr(mori_fetch, "_refresh_or_exit", lambda: None)
            monkeypatch.setattr(mori_fetch, "download_with_retry", fake_download)
            monkeypatch.setattr(mori_fetch, "BACKFILL_DAY_INTERVAL_SEC", 0)
            monkeypatch.setattr(sys, "argv", ["mori_fetch.py", *argv])
            try:
                mori_fetch.main()
                code = 0
            except SystemExit as e:
                code = e.code or 0
            return code, fetched

        go.state = state
        return go

    def _outage(self, tmp_path):
        """50〜70日前を、確定前に取ったきりの状態で置く（そこから昨日まで止まっていた）。"""
        for n in range(50, 71):
            day = TODAY - timedelta(days=n)
            _write(tmp_path, day, fetched_on=day + timedelta(days=1), content="")

    def test_refetch_that_failed_during_recovery_is_retried_on_the_next_run(self, tmp_path, run):
        # 反例: 回収の途中で、取得済みの古い日の取り直しだけが失敗した。ファイルはあるので
        # 「未取得」には数えられず、記録が無ければ次の実行（直近30日だけ）から黙って外れる
        self._outage(tmp_path)
        run.state["fail"] = {OLD_DAY}

        code1, fetched1 = run(["--refetch-recent", "8"])
        run.state["fail"] = set()
        code2, fetched2 = run(["--refetch-recent", "8"])
        code3, fetched3 = run(["--refetch-recent", "8"])

        assert code1 == 1 and OLD_DAY in fetched1
        assert code2 == 0 and OLD_DAY in fetched2
        # 取れた後は、もう取りに行かない
        assert OLD_DAY not in fetched3

    def test_explicit_range_does_not_pull_in_carried_over_days(self, tmp_path, run):
        self._outage(tmp_path)
        run.state["fail"] = {OLD_DAY}
        run(["--refetch-recent", "8"])
        run.state["fail"] = set()

        _, fetched = run(["--days-back", "3"])

        assert OLD_DAY not in fetched

    def test_day_that_keeps_failing_for_days_stops_widening_the_range(self, tmp_path, run):
        # 取れない日が1つあるだけで、広げた範囲の実行を毎時いつまでも繰り返さない
        for n in range(1, 61):
            _write(tmp_path, TODAY - timedelta(days=n), fetched_on=TODAY, content="確定")
        hole = TODAY - timedelta(days=45)
        os.unlink(os.path.join(str(tmp_path), f"{mori_fetch.FILE_PREFIX}{hole.isoformat()}.txt"))
        run.state["fail"] = {hole}

        for n in range(MAX_FAILED_DAYS):
            run.state["today"] = TODAY + timedelta(days=n)
            _, fetched = run([])
            assert hole in fetched
        run.state["today"] = TODAY + timedelta(days=MAX_FAILED_DAYS)
        code, fetched = run([])

        assert hole not in fetched
        assert code == 0
        assert RetryLedger(str(tmp_path)).given_up() == [hole]

    def test_days_beyond_the_catchup_limit_are_not_carried_over(self, tmp_path, run):
        _write(tmp_path, TODAY - timedelta(days=1), fetched_on=TODAY, content="確定")
        ledger = RetryLedger(str(tmp_path))
        ledger.record_failure(TODAY - timedelta(days=mori_fetch.MAX_CATCHUP_DAYS + 5), TODAY - timedelta(days=1))
        ledger.save()

        _, fetched = run([])

        assert TODAY - timedelta(days=mori_fetch.MAX_CATCHUP_DAYS + 5) not in fetched

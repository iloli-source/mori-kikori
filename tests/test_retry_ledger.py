"""失敗した日の記録（data/.retry-dates）と、それを使ったバックフィルの再試行。"""

import os
import sys
from datetime import date, datetime, timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mori_fetch  # noqa: E402
from retry_ledger import RetryLedger  # noqa: E402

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
        RetryLedger(str(tmp_path)).record_failure(OLD_DAY)

        assert RetryLedger(str(tmp_path)).days() == [OLD_DAY]

        RetryLedger(str(tmp_path)).record_success(OLD_DAY)

        assert RetryLedger(str(tmp_path)).days() == []
        # 記録が空になったらファイルも残さない
        assert list(tmp_path.iterdir()) == []

    def test_nothing_is_written_when_nothing_changed(self, tmp_path):
        RetryLedger(str(tmp_path / "data")).record_success(OLD_DAY)

        assert list(tmp_path.iterdir()) == []

    def test_unreadable_lines_are_ignored(self, tmp_path):
        (tmp_path / ".retry-dates").write_text(f"garbage\n\n{OLD_DAY.isoformat()}\n2026-13-99\n")

        assert RetryLedger(str(tmp_path)).days() == [OLD_DAY]

    def test_file_that_is_not_valid_text_does_not_crash(self, tmp_path):
        (tmp_path / ".retry-dates").write_bytes(b"\xff\xfe\x00broken\n" + OLD_DAY.isoformat().encode() + b"\n")

        assert RetryLedger(str(tmp_path)).days() == [OLD_DAY]

    def test_save_creates_the_data_dir_if_the_first_run_failed_before_saving_anything(self, tmp_path):
        RetryLedger(str(tmp_path / "data")).record_failure(OLD_DAY)

        assert RetryLedger(str(tmp_path / "data")).days() == [OLD_DAY]

    def test_record_that_could_not_be_read_is_not_overwritten(self, tmp_path, monkeypatch, capsys):
        # 一時的に読めなかっただけの記録を、その回の1日だけの内容で置き換えない
        RetryLedger(str(tmp_path)).record_failure(OLD_DAY)
        real_open = open

        def unreadable(path, *a, **kw):
            if str(path).endswith(".retry-dates"):
                raise PermissionError("denied")
            return real_open(path, *a, **kw)

        monkeypatch.setattr("builtins.open", unreadable)
        RetryLedger(str(tmp_path)).record_failure(OLD_DAY - timedelta(days=1))
        monkeypatch.undo()

        assert "読めません" in capsys.readouterr().err
        assert RetryLedger(str(tmp_path)).days() == [OLD_DAY]

    def test_save_failure_is_a_warning_not_an_exception(self, tmp_path, capsys):
        # 記録は補助。書けなくても取得そのものの結果（終了コード）を変えない
        (tmp_path / ".retry-dates.tmp").mkdir()  # 一時ファイルを作れない状態

        RetryLedger(str(tmp_path)).record_failure(OLD_DAY)

        assert "保存できません" in capsys.readouterr().err

    def test_record_is_written_atomically(self, tmp_path, monkeypatch):
        # 書いている途中で落ちても、前の記録が半端に壊れない（tmp に書いてから置き換える）
        RetryLedger(str(tmp_path)).record_failure(OLD_DAY)
        replaced = []
        real_replace = os.replace
        monkeypatch.setattr(os, "replace", lambda src, dst: (replaced.append((src, dst)), real_replace(src, dst))[1])

        RetryLedger(str(tmp_path)).record_failure(OLD_DAY - timedelta(days=1))

        assert replaced == [(str(tmp_path / ".retry-dates.tmp"), str(tmp_path / ".retry-dates"))]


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

    def test_recorded_day_inside_the_range_is_retried_even_if_its_file_looks_settled(self, tmp_path, run):
        # 保存まで済んだ後に失敗扱いになった日など。範囲の外へ出るまで待たせない
        for n in range(1, 31):
            _write(tmp_path, TODAY - timedelta(days=n), fetched_on=TODAY - timedelta(days=n) + timedelta(days=9), content="確定")
        inside = TODAY - timedelta(days=15)
        RetryLedger(str(tmp_path)).record_failure(inside)

        _, fetched = run([])

        assert inside in fetched
        assert RetryLedger(str(tmp_path)).days() == []

    def test_explicit_range_does_not_pull_in_carried_over_days(self, tmp_path, run):
        self._outage(tmp_path)
        run.state["fail"] = {OLD_DAY}
        run(["--refetch-recent", "8"])
        run.state["fail"] = set()

        _, fetched = run(["--days-back", "3"])

        assert OLD_DAY not in fetched

    def test_failure_is_remembered_even_if_the_run_dies_midway(self, tmp_path, run, monkeypatch):
        # 反例: 古い日の取り直しに失敗した後、同じ実行の途中で落ちた（Ctrl-C・kill・電源断）。
        # 最後にまとめて保存する作りだと、失敗の記録ごと消える
        self._outage(tmp_path)
        run.state["fail"] = {OLD_DAY}
        real_sleep = mori_fetch.time.sleep
        calls = {"n": 0}

        def die_after_a_while(sec):
            calls["n"] += 1
            if calls["n"] == 30:
                raise KeyboardInterrupt
            real_sleep(0)

        monkeypatch.setattr(mori_fetch, "BACKFILL_DAY_INTERVAL_SEC", 0)
        monkeypatch.setattr(mori_fetch.time, "sleep", die_after_a_while)
        with pytest.raises(KeyboardInterrupt):
            run(["--refetch-recent", "8"])

        assert RetryLedger(str(tmp_path)).days() == [OLD_DAY]

    def test_failure_is_remembered_when_the_run_stops_on_auth_expiry(self, tmp_path, run, monkeypatch):
        self._outage(tmp_path)
        run.state["fail"] = {OLD_DAY}
        real_run = run

        async def expire_later(target_day, data_dir, **kwargs):
            if target_day == OLD_DAY:
                return 1
            if target_day > OLD_DAY + timedelta(days=5):
                return mori_fetch.AUTH_EXIT
            _write(tmp_path, target_day, fetched_on=TODAY, content="確定")
            return 0

        monkeypatch.setattr(mori_fetch, "DATA_DIR", str(tmp_path))
        monkeypatch.setattr(mori_fetch, "_today_jst", lambda: TODAY)
        monkeypatch.setattr(mori_fetch, "_refresh_or_exit", lambda: None)
        monkeypatch.setattr(mori_fetch, "download_with_retry", expire_later)
        monkeypatch.setattr(mori_fetch, "BACKFILL_DAY_INTERVAL_SEC", 0)
        monkeypatch.setattr(sys, "argv", ["mori_fetch.py", "--refetch-recent", "8"])
        with pytest.raises(SystemExit) as exc_info:
            mori_fetch.main()

        assert exc_info.value.code == mori_fetch.AUTH_EXIT
        assert RetryLedger(str(tmp_path)).days() == [OLD_DAY]

    def test_unwritable_record_does_not_change_the_exit_code(self, tmp_path, run):
        self._outage(tmp_path)
        (tmp_path / ".retry-dates.tmp").mkdir()
        run.state["fail"] = {OLD_DAY}

        code, fetched = run(["--refetch-recent", "8"])

        # 失敗した日があるので 1。記録が書けないことを理由に、例外で落ちたり別のコードになったりしない
        assert code == 1
        assert fetched[-1] == TODAY - timedelta(days=1)

    def test_single_day_fetch_clears_the_record(self, tmp_path, run):
        # 失敗が残っている日を --date で個別に取れたら、もう再試行の対象にしない
        _write(tmp_path, TODAY - timedelta(days=1), fetched_on=TODAY, content="確定")
        RetryLedger(str(tmp_path)).record_failure(OLD_DAY)

        code, _ = run(["--date", OLD_DAY.isoformat()])

        assert code == 0
        assert RetryLedger(str(tmp_path)).days() == []

    def test_failed_single_day_fetch_keeps_the_record(self, tmp_path, run):
        RetryLedger(str(tmp_path)).record_failure(OLD_DAY)
        run.state["fail"] = {OLD_DAY}

        code, _ = run(["--date", OLD_DAY.isoformat()])

        assert code == 1
        assert RetryLedger(str(tmp_path)).days() == [OLD_DAY]

    def test_days_beyond_the_catchup_limit_are_not_carried_over(self, tmp_path, run):
        _write(tmp_path, TODAY - timedelta(days=1), fetched_on=TODAY, content="確定")
        too_old = TODAY - timedelta(days=mori_fetch.MAX_CATCHUP_DAYS + 5)
        RetryLedger(str(tmp_path)).record_failure(too_old)

        _, fetched = run([])

        assert too_old not in fetched

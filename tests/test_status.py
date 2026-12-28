"""--status: 通信もロックもせず、手元のファイルから状態をまとめる。"""

import json
import os
import sys
from datetime import date, datetime, timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mori_fetch  # noqa: E402
import status_report  # noqa: E402

TODAY = date(2026, 9, 30)
PREFIX = mori_fetch.FILE_PREFIX


def _write(data_dir, day: date, content: str = "本文", fetched_on: date | None = None) -> None:
    path = data_dir / f"{PREFIX}{day.isoformat()}.txt"
    path.write_text(content, encoding="utf-8")
    stamp = datetime.combine(fetched_on or TODAY, datetime.min.time(), mori_fetch.TIMEZONE).timestamp() + 3600
    os.utime(path, (stamp, stamp))


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "logs").mkdir()
    return tmp_path


def _collect(repo, **kw):
    args = dict(
        data_dir=str(repo / "data"),
        logs_dir=str(repo / "logs"),
        tokens_path=str(repo / "tokens.json"),
        today=TODAY,
        refetch_days=8,
        scheduler_probe=lambda: None,
    )
    args.update(kw)
    return status_report.collect(**args)


def _fill_settled(repo, days=30):
    for n in range(1, days + 1):
        _write(repo / "data", TODAY - timedelta(days=n), fetched_on=TODAY)


class TestCollect:
    def test_healthy_state(self, repo):
        _fill_settled(repo)
        (repo / "logs" / ".last-success-date").write_text(TODAY.isoformat() + "\n")

        st = _collect(repo)

        assert st.last_success == TODAY
        assert st.consecutive_failures == 0
        assert st.newest_data_day == TODAY - timedelta(days=1)
        assert st.missing == []
        assert st.days_with_data == 30
        assert st.days_empty == 0

    def test_missing_days_are_listed(self, repo):
        _fill_settled(repo)
        gone = TODAY - timedelta(days=5)
        (repo / "data" / f"{PREFIX}{gone.isoformat()}.txt").unlink()

        st = _collect(repo)

        assert st.missing == [gone]
        assert st.days_with_data == 29

    def test_empty_markers_are_counted_as_no_recording_not_as_missing(self, repo):
        _fill_settled(repo)
        quiet = TODAY - timedelta(days=12)
        _write(repo / "data", quiet, content="", fetched_on=TODAY)

        st = _collect(repo)

        assert st.missing == []
        assert st.days_empty == 1
        assert st.days_with_data == 29

    def test_recent_days_are_routine_refetch_and_older_unsettled_days_are_awaiting(self, repo):
        # 直近8日は取得済みでも毎日取り直す（正常）。それより前は、確定前に取ったきりの日だけが再取得待ち
        _fill_settled(repo)
        early = TODAY - timedelta(days=20)
        _write(repo / "data", early, fetched_on=early + timedelta(days=1))

        st = _collect(repo)

        assert st.routine_refetch == [TODAY - timedelta(days=n) for n in range(8, 0, -1)]
        assert st.awaiting_refetch == [early]

    def test_targets_match_what_the_next_backfill_would_fetch(self, repo):
        # 画面に出る日と、実際の次の実行が取りに行く日が同じ（別々に計算して食い違わない）
        _fill_settled(repo)
        (repo / "data" / f"{PREFIX}{(TODAY - timedelta(days=5)).isoformat()}.txt").unlink()
        early = TODAY - timedelta(days=20)
        _write(repo / "data", early, fetched_on=early + timedelta(days=1))

        st = _collect(repo, refetch_days=5)
        missing, refetch = mori_fetch.plan_backfill(str(repo / "data"), st.window_start, st.window_end, 5)

        assert st.missing == missing
        assert sorted(st.routine_refetch + st.awaiting_refetch) == refetch
        assert len(st.routine_refetch) == 4  # 直近5日のうち、未取得の1日を除く

    def test_window_follows_the_widened_backfill_range_after_a_long_outage(self, repo):
        # 50日止まっていた時、次の実行は30日より前まで遡る。画面もその範囲で数える
        newest = TODAY - timedelta(days=50)
        _write(repo / "data", newest, fetched_on=newest + timedelta(days=1))

        st = _collect(repo)

        assert st.window_start == mori_fetch.default_backfill_start(str(repo / "data"), TODAY, 8) == newest
        assert st.newest_data_day == newest
        assert len(st.missing) == 49

    def test_newest_data_day_is_reported_even_when_older_than_the_window(self, repo):
        # 上限（180日）より前のファイルしか無くても「なし」とは言わない
        _write(repo / "data", TODAY - timedelta(days=400), fetched_on=TODAY - timedelta(days=390))

        st = _collect(repo)

        assert st.newest_data_day == TODAY - timedelta(days=400)

    def test_refetch_days_default_to_what_the_last_scheduled_run_used(self, repo):
        # plist や crontab で設定した日数は、手で打つ --status の環境変数からは見えない。ログから読む
        (repo / "logs" / "mori-cron.log").write_text(
            "=== 2026-09-30 00:15:00 START (backfill --refetch-recent 14) ===\n"
            "=== 2026-09-30 00:30:00 END (exit=0) ===\n",
            encoding="utf-8",
        )

        st = _collect(repo, refetch_days=None)

        assert st.refetch_days == 14
        assert "定時実行" in st.refetch_note

    def test_refetch_days_fall_back_to_the_default_without_a_run_log(self, repo):
        st = _collect(repo, refetch_days=None)

        assert st.refetch_days == mori_fetch.DEFAULT_REFETCH_DAYS

    def test_failure_count_and_notified_causes_are_read(self, repo):
        (repo / "logs" / ".consecutive-failures").write_text("4\n")
        (repo / "logs" / ".last-notified").write_text("2026-09-29 repeated-failure\n2026-09-30 auth-expired\n")

        st = _collect(repo)

        assert st.consecutive_failures == 4
        assert st.notified == ["2026-09-29 repeated-failure", "2026-09-30 auth-expired"]

    def _log(self, repo, text):
        (repo / "logs" / "mori-cron.log").write_text(text, encoding="utf-8")

    def test_last_run_reports_when_it_ended_and_how(self, repo):
        self._log(
            repo,
            "=== 2026-09-29 00:15:00 START (backfill --refetch-recent 8) ===\n"
            "=== 完了: 保存 1 日 / 録音なし 0 日 / 保持 0 日 / 失敗 0 日 / 所要 2 分 ===\n"
            "=== 2026-09-29 00:17:00 END (exit=0) ===\n"
            "\n"
            "=== 2026-09-30 00:15:00 START (backfill --refetch-recent 8) ===\n"
            "[1/9] 2026-09-21 を処理中...\n"
            "=== 完了: 保存 8 日 / 録音なし 1 日 / 保持 0 日 / 失敗 0 日 / 所要 14 分 ===\n"
            "=== 2026-09-30 00:29:00 END (exit=0) ===\n",
        )

        run = _collect(repo).last_run

        assert (run.started_at, run.ended_at, run.exit_code) == ("2026-09-30 00:15:00", "2026-09-30 00:29:00", 0)
        assert run.summary.startswith("=== 完了: 保存 8 日")

    def test_interrupted_summary_is_also_picked_up(self, repo):
        self._log(
            repo,
            "=== 2026-09-30 00:15:00 START (backfill --refetch-recent 8) ===\n"
            "=== 中断: 保存 3 日 / 録音なし 0 日 / 保持 1 日 / 失敗 0 日 / 未処理 2 日 / 所要 9 分 ===\n"
            "=== 2026-09-30 00:24:00 END (exit=77) ===\n",
        )

        run = _collect(repo).last_run

        assert run.exit_code == 77
        assert run.summary.startswith("=== 中断: 保存 3 日")

    def test_summary_of_an_earlier_run_is_not_shown_for_a_run_that_failed_without_one(self, repo):
        # 反例: きのうは成功、今日は認証失効で要約を出さずに終了。きのうの「失敗 0 日」を今日の結果として見せない
        self._log(
            repo,
            "=== 2026-09-29 00:15:00 START (backfill --refetch-recent 8) ===\n"
            "=== 完了: 保存 1 日 / 録音なし 0 日 / 保持 0 日 / 失敗 0 日 / 所要 2 分 ===\n"
            "=== 2026-09-29 00:17:00 END (exit=0) ===\n"
            "\n"
            "=== 2026-09-30 00:15:00 START (backfill --refetch-recent 8) ===\n"
            "認証が失効しています。\n"
            "=== 2026-09-30 00:15:02 END (exit=77) ===\n",
        )

        st = _collect(repo)
        text = status_report.render(st)

        assert st.last_run.exit_code == 77
        assert st.last_run.summary is None
        assert "失敗 0 日" not in text
        assert "認証失効" in text and "--login" in text

    def test_run_without_an_end_line_is_reported_as_running_or_interrupted(self, repo):
        self._log(
            repo,
            "=== 2026-09-29 00:15:00 START (backfill --refetch-recent 8) ===\n"
            "=== 完了: 保存 1 日 / 録音なし 0 日 / 保持 0 日 / 失敗 0 日 / 所要 2 分 ===\n"
            "=== 2026-09-29 00:17:00 END (exit=0) ===\n"
            "=== 2026-09-30 00:15:00 START (backfill --refetch-recent 8) ===\n"
            "[1/9] 2026-09-21 を処理中...\n",
        )

        st = _collect(repo)

        assert st.last_run.ended_at is None
        assert st.last_run.summary is None
        assert "終了の記録がありません" in status_report.render(st)

    def test_only_the_tail_of_a_large_log_is_read(self, repo, monkeypatch):
        monkeypatch.setattr(status_report, "LOG_TAIL_BYTES", 200)
        self._log(
            repo,
            "=== 2026-09-01 00:15:00 START (backfill --refetch-recent 8) ===\n"
            + "x" * 5000
            + "\n=== 2026-09-30 00:15:00 START (backfill --refetch-recent 8) ===\n"
            "=== 2026-09-30 00:16:00 END (exit=1) ===\n",
        )

        assert _collect(repo).last_run.started_at == "2026-09-30 00:15:00"

    def test_failure_count_is_zero_when_the_hourly_script_has_succeeded(self, repo):
        # 毎時スクリプトは成功時にカウントのファイルを消す。成功スタンプがあれば 0 回
        (repo / "logs" / ".last-success-date").write_text(TODAY.isoformat())

        assert _collect(repo).consecutive_failures == 0

    def test_nothing_recorded_yet(self, repo):
        st = _collect(repo)

        assert st.last_success is None
        # cron から日次スクリプトを直接呼ぶ運用では数えていない。「0 回」と言い切らない
        assert st.consecutive_failures is None
        assert st.newest_data_day is None
        assert st.last_run is None
        assert st.notified == []
        assert st.tokens_saved_at is None
        assert len(st.missing) == 30

    def test_token_file_reports_only_when_it_was_saved(self, repo):
        (repo / "tokens.json").write_text(
            json.dumps({"tokens": {"access_token": "SECRET-A", "refresh_token": "SECRET-R"}, "obtained_at": 1_790_000_000.0})
        )

        st = _collect(repo)
        text = status_report.render(st)

        assert st.tokens_saved_at is not None
        assert "SECRET" not in text

    def test_broken_state_files_do_not_crash_the_report(self, repo):
        (repo / "logs" / ".consecutive-failures").write_text("not-a-number\n")
        (repo / "logs" / ".last-success-date").write_text("garbage\n")
        (repo / "tokens.json").write_text("{broken")

        st = _collect(repo)

        assert st.consecutive_failures in (0, None)
        assert st.last_success is None
        assert st.tokens_saved_at is None
        # 壊れたトークンファイルを勝手に動かさない（読むだけ）
        assert (repo / "tokens.json").read_text() == "{broken"

    @pytest.mark.parametrize("probe,expected", [(lambda: True, True), (lambda: False, False), (lambda: None, None)])
    def test_scheduler_state_comes_from_the_probe(self, repo, probe, expected):
        assert _collect(repo, scheduler_probe=probe).scheduler_registered is expected


class TestRender:
    def test_render_names_missing_days_and_how_to_fix_auth(self, repo):
        _fill_settled(repo)
        gone = TODAY - timedelta(days=5)
        (repo / "data" / f"{PREFIX}{gone.isoformat()}.txt").unlink()
        (repo / "logs" / ".consecutive-failures").write_text("2\n")

        text = status_report.render(_collect(repo))

        assert gone.isoformat() in text
        assert "連続失敗" in text and "2 回" in text
        # トークンが無い時は、次に打つコマンドを示す
        assert "--login" in text

    def test_render_healthy_state_says_nothing_is_missing(self, repo):
        _fill_settled(repo)
        (repo / "logs" / ".last-success-date").write_text(TODAY.isoformat())
        (repo / "tokens.json").write_text(json.dumps({"obtained_at": 1_790_000_000.0}))

        text = status_report.render(_collect(repo, scheduler_probe=lambda: True))

        assert "未取得" in text and "なし" in text
        assert "登録あり" in text


    def test_render_does_not_flag_routine_refetch_as_a_problem(self, repo):
        _fill_settled(repo)
        (repo / "logs" / ".last-success-date").write_text(TODAY.isoformat())
        (repo / "tokens.json").write_text(json.dumps({"obtained_at": datetime.combine(TODAY, datetime.min.time(), mori_fetch.TIMEZONE).timestamp()}))

        text = status_report.render(_collect(repo, scheduler_probe=lambda: True))

        # 健全な状態では、手を打つ印（←）が1つも出ない
        assert "←" not in text
        assert "直近分の定期取り直し: 8 日（正常" in text
        assert "古い再取得待ち: なし" in text

    def test_render_shows_last_run_and_older_unsettled_days(self, repo):
        _fill_settled(repo)
        early = TODAY - timedelta(days=20)
        _write(repo / "data", early, fetched_on=early + timedelta(days=1))
        (repo / "logs" / "mori-cron.log").write_text(
            "=== 2026-09-30 00:15:00 START (backfill --refetch-recent 8) ===\n"
            "=== 完了: 保存 8 日 / 録音なし 1 日 / 保持 0 日 / 失敗 0 日 / 所要 14 分 ===\n"
            "=== 2026-09-30 00:29:00 END (exit=0) ===\n",
            encoding="utf-8",
        )

        text = status_report.render(_collect(repo, refetch_days=None))

        assert "直近の定時実行: 2026-09-30 00:29:00 に終了: 成功（exit=0）" in text
        assert "保存 8 日" in text
        assert f"古い再取得待ち: {early.isoformat()}（1 日）" in text
        assert "再取得の日数: 8 日（直近の定時実行で使われた値）" in text

    def test_render_warns_when_the_token_was_not_refreshed_for_over_30_days(self, repo):
        old = datetime.combine(TODAY - timedelta(days=45), datetime.min.time(), mori_fetch.TIMEZONE).timestamp()
        (repo / "tokens.json").write_text(json.dumps({"obtained_at": old}))

        text = status_report.render(_collect(repo))

        assert "失効している見込み" in text and "--login" in text

    def test_render_says_failures_are_not_counted_without_the_hourly_script(self, repo):
        text = status_report.render(_collect(repo))

        assert "連続失敗: 記録なし" in text

    def test_render_does_not_push_launchd_on_cron_users(self, repo):
        text = status_report.render(_collect(repo, scheduler_probe=lambda: False))

        assert "cron で動かしているなら問題ありません" in text


class TestRetryLedgerInStatus:
    def test_days_waiting_for_a_retry_and_given_up_days_are_shown(self, repo):
        from retry_ledger import MAX_FAILED_DAYS, RetryLedger

        _fill_settled(repo, days=60)
        waiting, lost = TODAY - timedelta(days=52), TODAY - timedelta(days=45)
        ledger = RetryLedger(str(repo / "data"))
        ledger.record_failure(waiting, TODAY)
        for n in range(MAX_FAILED_DAYS):
            ledger.record_failure(lost, TODAY - timedelta(days=n))
        ledger.save()

        st = _collect(repo)
        text = status_report.render(st)

        assert st.awaiting_refetch == [waiting]
        assert st.given_up == [lost]
        assert f"自動取得をやめた日: {lost.isoformat()}（1 日） ←" in text
        assert "--date" in text

    def test_given_up_hole_does_not_widen_the_window(self, repo):
        from retry_ledger import MAX_FAILED_DAYS, RetryLedger

        _fill_settled(repo, days=60)
        hole = TODAY - timedelta(days=45)
        (repo / "data" / f"{PREFIX}{hole.isoformat()}.txt").unlink()
        assert _collect(repo).window_start < TODAY - timedelta(days=30)
        ledger = RetryLedger(str(repo / "data"))
        for n in range(MAX_FAILED_DAYS):
            ledger.record_failure(hole, TODAY - timedelta(days=n))
        ledger.save()

        assert _collect(repo).window_start == TODAY - timedelta(days=30)

    def test_stale_success_is_flagged(self, repo):
        (repo / "logs" / ".last-success-date").write_text((TODAY - timedelta(days=10)).isoformat())

        text = status_report.render(_collect(repo))

        assert "10 日前） ←" in text

    def test_yesterdays_success_is_not_flagged_as_a_problem(self, repo):
        (repo / "logs" / ".last-success-date").write_text((TODAY - timedelta(days=1)).isoformat())

        line = next(l for l in status_report.render(_collect(repo)).splitlines() if "最終成功日" in l)

        assert "←" not in line


class TestProbeLaunchd:
    def _run(self, monkeypatch, platform, returncode=0, error=None):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            if error:
                raise error

            class Result:
                pass

            Result.returncode = returncode
            return Result

        monkeypatch.setattr(status_report.sys, "platform", platform)
        monkeypatch.setattr(status_report.subprocess, "run", fake_run)
        return status_report.probe_launchd(), calls

    def test_registered_job_is_looked_up_by_label_in_the_gui_domain(self, monkeypatch):
        result, calls = self._run(monkeypatch, "darwin", returncode=0)

        assert result is True
        assert calls == [["launchctl", "print", f"gui/{os.getuid()}/com.iloli.mori-kikori"]]

    def test_unregistered_job(self, monkeypatch):
        assert self._run(monkeypatch, "darwin", returncode=113)[0] is False

    def test_other_platforms_are_not_probed(self, monkeypatch):
        result, calls = self._run(monkeypatch, "linux")

        assert result is None and calls == []

    def test_missing_launchctl_is_unknown_not_a_crash(self, monkeypatch):
        assert self._run(monkeypatch, "darwin", error=FileNotFoundError())[0] is None


class TestCli:
    def _main(self, monkeypatch, argv):
        monkeypatch.setattr(sys, "argv", ["mori_fetch.py", *argv])
        with pytest.raises(SystemExit) as exc_info:
            mori_fetch.main()
        return exc_info.value.code

    def test_status_prints_report_without_lock_or_network(self, monkeypatch, tmp_path, capsys):
        def forbidden(*a, **kw):
            raise AssertionError("--status は通信もロックもしない")

        monkeypatch.setattr(mori_fetch.runlock, "held", forbidden)
        monkeypatch.setattr(mori_fetch, "ensure_fresh_token", forbidden)
        monkeypatch.setattr(mori_fetch, "MoriClient", forbidden)
        monkeypatch.setattr(mori_fetch, "DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setattr(mori_fetch, "LOGS_DIR", str(tmp_path / "logs"))
        monkeypatch.setattr(status_report, "probe_launchd", lambda: None)  # 実物の launchctl を呼ばない
        monkeypatch.delenv("MORI_REFETCH_DAYS", raising=False)

        code = self._main(monkeypatch, ["--status"])

        assert code == 0
        assert "mori-kikori の状態" in capsys.readouterr().out
        # 表示のために何も作らない
        assert list(tmp_path.iterdir()) == []

    def _status_text(self, monkeypatch, tmp_path, capsys, env):
        (tmp_path / "data").mkdir()
        monkeypatch.setattr(mori_fetch, "DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setattr(mori_fetch, "LOGS_DIR", str(tmp_path / "logs"))
        monkeypatch.setattr(mori_fetch, "_today_jst", lambda: TODAY)
        monkeypatch.setattr(status_report, "probe_launchd", lambda: None)
        if env is None:
            monkeypatch.delenv("MORI_REFETCH_DAYS", raising=False)
        else:
            monkeypatch.setenv("MORI_REFETCH_DAYS", env)
        for n in range(1, 31):
            _write(tmp_path / "data", TODAY - timedelta(days=n), fetched_on=TODAY)
        self._main(monkeypatch, ["--status"])
        return capsys.readouterr().out

    def test_status_uses_refetch_days_from_the_environment(self, monkeypatch, tmp_path, capsys):
        text = self._status_text(monkeypatch, tmp_path, capsys, "14")

        assert "直近分の定期取り直し: 14 日" in text
        assert "再取得の日数: 14 日（環境変数 MORI_REFETCH_DAYS）" in text

    @pytest.mark.parametrize("bad", ["abc", "-1"])
    def test_status_warns_about_an_invalid_refetch_setting(self, monkeypatch, tmp_path, capsys, bad):
        # 定時実行はこの値で失敗する。黙って既定に置き換えて正常に見せない
        text = self._status_text(monkeypatch, tmp_path, capsys, bad)

        assert "不正な値です" in text and "定時実行が失敗します" in text
        assert "← 設定を直してください" in text

    def test_empty_refetch_setting_is_treated_as_unset(self, monkeypatch, tmp_path, capsys):
        # シェル側（${MORI_REFETCH_DAYS:-8}）は空文字を未指定として扱う。画面だけ「失敗します」と言わない
        text = self._status_text(monkeypatch, tmp_path, capsys, "")

        assert "不正な値" not in text

    @pytest.mark.parametrize("extra", [["--login"], ["--list-tools"], ["--date", "2026-09-01"], ["--refetch-recent", "8"]])
    def test_status_cannot_be_combined_with_other_options(self, monkeypatch, capsys, extra):
        code = self._main(monkeypatch, ["--status", *extra])

        assert code == 1
        assert "--status" in capsys.readouterr().err

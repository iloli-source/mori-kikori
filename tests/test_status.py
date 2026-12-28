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

    def test_days_fetched_before_they_settled_are_awaiting_refetch(self, repo):
        # 直近7日は今日取得しても確定前なので、いつも再取得待ちに入る。
        # それより前の日は、確定前（対象日+8日より前）に取ったきりの日だけが入る
        _fill_settled(repo)
        early = TODAY - timedelta(days=20)
        _write(repo / "data", early, fetched_on=early + timedelta(days=1))

        st = _collect(repo)

        recent = [TODAY - timedelta(days=n) for n in range(7, 0, -1)]
        assert st.awaiting_refetch == [early, *recent]

    def test_failure_count_and_notified_causes_are_read(self, repo):
        (repo / "logs" / ".consecutive-failures").write_text("4\n")
        (repo / "logs" / ".last-notified").write_text("2026-09-29 repeated-failure\n2026-09-30 auth-expired\n")

        st = _collect(repo)

        assert st.consecutive_failures == 4
        assert st.notified == ["2026-09-29 repeated-failure", "2026-09-30 auth-expired"]

    def test_last_summary_line_is_taken_from_the_run_log(self, repo):
        (repo / "logs" / "mori-cron.log").write_text(
            "=== 完了: 保存 1 日 / 録音なし 0 日 / 保持 0 日 / 失敗 0 日 / 所要 2 分 ===\n"
            "何かの行\n"
            "=== 中断: 保存 3 日 / 録音なし 0 日 / 保持 1 日 / 失敗 0 日 / 未処理 2 日 / 所要 9 分 ===\n"
            "=== 2026-09-30 00:30:00 END (exit=77) ===\n",
            encoding="utf-8",
        )

        st = _collect(repo)

        assert st.last_summary.startswith("=== 中断: 保存 3 日")

    def test_nothing_recorded_yet(self, repo):
        st = _collect(repo)

        assert st.last_success is None
        assert st.consecutive_failures == 0
        assert st.newest_data_day is None
        assert st.last_summary is None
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

        assert st.consecutive_failures == 0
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

        code = self._main(monkeypatch, ["--status"])

        assert code == 0
        assert "mori-kikori の状態" in capsys.readouterr().out
        # 表示のためにフォルダを作らない
        assert not (tmp_path / "data").exists()

    @pytest.mark.parametrize("extra", [["--login"], ["--list-tools"], ["--date", "2026-09-01"], ["--refetch-recent", "8"]])
    def test_status_cannot_be_combined_with_other_options(self, monkeypatch, capsys, extra):
        code = self._main(monkeypatch, ["--status", *extra])

        assert code == 1
        assert "--status" in capsys.readouterr().err

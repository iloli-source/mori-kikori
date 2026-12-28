"""シェルスクリプトのロック／スタンプ挙動（formal/LockReclaim.tla・CatchupStamp.tla の反例を実装で塞ぐ）。

スクリプトを一時ディレクトリへコピーして実行するので、リポジトリ直下の logs/ やロックには触れない。
mori_fetch.py は偽物に差し替えるため、ネットワークにも出ない。
"""

import datetime
import os
import shutil
import signal
import subprocess
import sys
import time
import zoneinfo
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SKIP_EXIT = 75

# 本物の runlock でロックを確認してから印を残す偽 mori_fetch.py
FAKE_FETCH = """
import os, sys, time
import runlock
here = os.path.dirname(os.path.abspath(__file__))
try:
    with runlock.held():
        with open(os.path.join(here, "fetch-invoked"), "a") as f:
            f.write(" ".join(sys.argv[1:]) + "\\n")
        time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))
        sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
except runlock.RunLockBusy:
    sys.exit(75)
"""

HOLDER = "import sys, runlock\nwith runlock.held(sys.argv[1], fd_env=None):\n    print('held', flush=True)\n    sys.stdin.read()\n"


@pytest.fixture
def repo(tmp_path):
    """スクリプト・runlock.py・偽 mori_fetch.py だけを置いた一時リポジトリ。"""
    for name in ("run_mori_daily.sh", "run_mori_catchup.sh", "runlock.py"):
        if (ROOT / name).exists():
            shutil.copy(ROOT / name, tmp_path / name)
    (tmp_path / "mori_fetch.py").write_text(FAKE_FETCH)
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "bin" / "python3").symlink_to(sys.executable)
    return tmp_path


def _env(repo: Path, **extra) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MORI_")}
    # テスト実行でデスクトップ通知を出さない（通知した事実は mori-catchup.log の notify 行で確認する）
    return dict(env, TZ="Asia/Tokyo", MORI_NO_DESKTOP_NOTIFY="1", **extra)


def _run(repo: Path, script: str, **extra):
    return subprocess.run(["/bin/bash", str(repo / script)], capture_output=True, text=True, env=_env(repo, **extra), timeout=60)


def _hold(repo: Path, lock_name: str) -> subprocess.Popen:
    """ロックファイルを flock で保持する別プロセス（手動実行や先行実行の代役）。"""
    proc = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(repo / lock_name)], cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    assert proc.stdout.readline().strip() == "held"
    return proc


def _release(proc: subprocess.Popen) -> None:
    proc.stdin.close()
    proc.wait(timeout=30)
    proc.stdout.close()


def _today() -> str:
    return datetime.datetime.now(zoneinfo.ZoneInfo("Asia/Tokyo")).date().isoformat()


# ---------- run_mori_daily.sh ----------


def test_daily_runs_fetch_under_the_lock_and_returns_its_exit_code(repo):
    ok = _run(repo, "run_mori_daily.sh")
    assert ok.returncode == 0, ok.stderr
    assert (repo / "fetch-invoked").read_text() == "--refetch-recent 8\n"
    failed = _run(repo, "run_mori_daily.sh", FAKE_EXIT="1")
    assert failed.returncode == 1
    assert "END (exit=1)" in (repo / "logs" / "mori-cron.log").read_text()


def test_daily_exits_75_and_does_nothing_while_another_run_holds_the_lock(repo):
    holder = _hold(repo, ".run.lock")
    try:
        r = _run(repo, "run_mori_daily.sh")
    finally:
        _release(holder)
    assert r.returncode == SKIP_EXIT, r.stderr
    assert not (repo / "fetch-invoked").exists()
    assert "skip" in (repo / "logs" / "mori-cron.log").read_text()


def test_daily_is_not_fooled_by_lock_dir_without_pid(repo):
    # 旧方式の反例（LockReclaimBugEmptyPid）: 先行プロセスが mkdir した直後・pid 未記入の状態を
    # 残骸と誤認して回収し、2つ目も本処理に入る。新方式では保持者がいる限り必ず弾かれる
    (repo / ".run-lock").mkdir()
    holder = _hold(repo, ".run.lock")
    try:
        r = _run(repo, "run_mori_daily.sh")
    finally:
        _release(holder)
    assert r.returncode == SKIP_EXIT, r.stderr
    assert not (repo / "fetch-invoked").exists()


def test_simultaneous_daily_runs_admit_exactly_one(repo):
    procs = [
        subprocess.Popen(["/bin/bash", str(repo / "run_mori_daily.sh")], env=_env(repo, FAKE_SLEEP="2"), stderr=subprocess.DEVNULL)
        for _ in range(6)
    ]
    codes = sorted(p.wait(timeout=60) for p in procs)
    assert codes == [0] + [SKIP_EXIT] * 5
    assert len((repo / "fetch-invoked").read_text().splitlines()) == 1


def test_lock_is_released_when_holder_is_killed(repo):
    running = subprocess.Popen(
        ["/bin/bash", str(repo / "run_mori_daily.sh")], env=_env(repo, FAKE_SLEEP="30"), start_new_session=True
    )
    try:
        deadline = time.monotonic() + 30
        while not (repo / "fetch-invoked").exists():
            assert time.monotonic() < deadline, "偽 mori_fetch.py が起動しなかった"
            time.sleep(0.05)
        assert _run(repo, "run_mori_daily.sh").returncode == SKIP_EXIT
    finally:
        os.killpg(running.pid, signal.SIGKILL)
        running.wait(timeout=30)
    r = _run(repo, "run_mori_daily.sh")
    assert r.returncode == 0, r.stderr  # 残骸回収なしで即取得できる


def test_daily_never_deletes_the_lock_file(repo):
    assert _run(repo, "run_mori_daily.sh").returncode == 0
    assert (repo / ".run.lock").is_file()


# ---------- run_mori_catchup.sh ----------


def _fake_daily(repo: Path, exit_code: int) -> Path:
    f = repo / f"fake_daily_{exit_code}.sh"
    f.write_text(f'#!/bin/bash\necho fake >> "$(dirname "$0")/daily-invoked"\nexit {exit_code}\n')
    f.chmod(0o755)
    return f


@pytest.mark.parametrize("code,expect_stamp,expect_fail", [(0, True, False), (1, False, True), (SKIP_EXIT, False, False)])
def test_catchup_stamp_and_failcount_by_exit_code(repo, code, expect_stamp, expect_fail):
    r = _run(repo, "run_mori_catchup.sh", MORI_DAILY_SCRIPT=str(_fake_daily(repo, code)))
    assert r.returncode == (0 if code in (0, SKIP_EXIT) else code), r.stderr
    assert (repo / "daily-invoked").exists()
    assert (repo / "logs" / ".last-success-date").exists() is expect_stamp
    assert (repo / "logs" / ".consecutive-failures").exists() is expect_fail
    if code == SKIP_EXIT:
        assert "skipped" in (repo / "logs" / "mori-catchup.log").read_text()


def test_skip_does_not_reset_an_existing_failure_count(repo):
    (repo / "logs").mkdir()
    (repo / "logs" / ".consecutive-failures").write_text("2\n")
    _run(repo, "run_mori_catchup.sh", MORI_DAILY_SCRIPT=str(_fake_daily(repo, SKIP_EXIT)))
    assert (repo / "logs" / ".consecutive-failures").read_text().strip() == "2"


def test_catchup_does_not_stamp_while_manual_run_holds_the_run_lock(repo):
    # CatchupStampBug の反例: 手動実行がロック保持中に catchup が daily を起動 → daily は何もせず終了
    # → 旧実装は exit 0 を成功とみなしてスタンプし、手動実行が失敗してもその日は再試行されない
    manual = _hold(repo, ".run.lock")
    try:
        r = _run(repo, "run_mori_catchup.sh")
    finally:
        _release(manual)
    assert r.returncode == 0, r.stderr
    assert not (repo / "fetch-invoked").exists()
    assert not (repo / "logs" / ".last-success-date").exists()
    assert not (repo / "logs" / ".consecutive-failures").exists()
    # ロックが空けば次の発火で実行され、スタンプされる
    r = _run(repo, "run_mori_catchup.sh")
    assert r.returncode == 0, r.stderr
    assert (repo / "logs" / ".last-success-date").read_text().strip() == _today()


def test_second_catchup_exits_without_invoking_daily(repo):
    first = _hold(repo, ".catchup.lock")
    try:
        r = _run(repo, "run_mori_catchup.sh", MORI_DAILY_SCRIPT=str(_fake_daily(repo, 0)))
    finally:
        _release(first)
    assert r.returncode == 0, r.stderr
    assert not (repo / "daily-invoked").exists()
    assert not (repo / "logs" / ".last-success-date").exists()


def test_catchup_skips_when_already_stamped_today(repo):
    (repo / "logs").mkdir()
    (repo / "logs" / ".last-success-date").write_text(_today())
    r = _run(repo, "run_mori_catchup.sh", MORI_DAILY_SCRIPT=str(_fake_daily(repo, 0)))
    assert r.returncode == 0
    assert not (repo / "daily-invoked").exists()


def test_catchup_counts_failure_when_lock_helper_is_broken(repo):
    # ロック確認自体が失敗（runlock.py が壊れている等）した場合は「未実施」ではなく失敗として通知対象にする
    (repo / "runlock.py").write_text("raise SystemExit(1)\n")
    r = _run(repo, "run_mori_catchup.sh")
    assert r.returncode == 1
    assert "cannot take catchup lock (rc=1" in (repo / "logs" / "mori-catchup.log").read_text()
    assert not (repo / "logs" / ".last-success-date").exists()
    assert (repo / "logs" / ".consecutive-failures").read_text().strip() == "1"


# ---------- Python を起動できない（.venv が壊れている） ----------


def _break_python(repo: Path) -> None:
    """Homebrew が旧版を消した時と同じ状態: python3 が存在しないパスへのリンクになる。"""
    link = repo / ".venv" / "bin" / "python3"
    link.unlink()
    link.symlink_to(repo / "no-such-python")


def test_catchup_reports_broken_python_and_notifies_on_first_failure(repo):
    _break_python(repo)
    r = _run(repo, "run_mori_catchup.sh")
    assert r.returncode != 0
    log = (repo / "logs" / "mori-catchup.log").read_text()
    # ロックの問題に見える記録を出さない
    assert "Python を起動できません" in log
    assert "cannot take catchup lock" not in log
    # 自然には直らないので、3回待たずに1回目から通知する
    assert log.count("notify:") == 1
    assert (repo / "logs" / ".consecutive-failures").read_text().strip() == "1"
    assert not (repo / "logs" / ".last-success-date").exists()
    assert not (repo / "fetch-invoked").exists()


def test_catchup_reports_broken_python_when_interpreter_is_not_executable(repo):
    link = repo / ".venv" / "bin" / "python3"
    link.unlink()
    link.write_text("not a binary")  # 実行ビットなし
    r = _run(repo, "run_mori_catchup.sh")
    assert r.returncode != 0
    assert "Python を起動できません" in (repo / "logs" / "mori-catchup.log").read_text()


def test_daily_reports_broken_python_in_its_own_log(repo):
    # cron から daily.sh を直接呼ぶ運用でも、原因が読める記録を残す
    _break_python(repo)
    r = _run(repo, "run_mori_daily.sh")
    assert r.returncode == 1
    log = (repo / "logs" / "mori-cron.log").read_text()
    assert "Python を起動できません" in log
    assert "cannot take run lock" not in log


def _python_that_cannot_start(repo: Path) -> None:
    """実行ビットはあるが起動できない python3（リンク先の本体や共有ライブラリが消えた状態の代役）。"""
    link = repo / ".venv" / "bin" / "python3"
    link.unlink()
    link.write_text("#!/nonexistent/python\n")
    link.chmod(0o755)


def test_catchup_reports_broken_python_when_interpreter_cannot_start(repo):
    _python_that_cannot_start(repo)
    r = _run(repo, "run_mori_catchup.sh")
    assert r.returncode != 0
    log = (repo / "logs" / "mori-catchup.log").read_text()
    assert "Python を起動できません" in log
    assert "cannot take catchup lock" not in log
    assert log.count("notify:") == 1


def test_daily_reports_broken_python_when_interpreter_cannot_start(repo):
    _python_that_cannot_start(repo)
    r = _run(repo, "run_mori_daily.sh")
    assert r.returncode == 1
    assert "Python を起動できません" in (repo / "logs" / "mori-cron.log").read_text()
    # 手動実行でも無言で終わらない
    assert "Python を起動できません" in r.stderr


# ---------- 認証失効は終了コード 77 で伝わる（ログの文言に頼らない） ----------

AUTH_EXIT = 77


def test_catchup_notifies_auth_expiry_by_exit_code(repo):
    r = _run(repo, "run_mori_catchup.sh", MORI_DAILY_SCRIPT=str(_fake_daily(repo, AUTH_EXIT)))
    assert r.returncode == AUTH_EXIT
    log = (repo / "logs" / "mori-catchup.log").read_text()
    # 1回目から通知する（ユーザーが --login するまで直らない）
    assert log.count("notify:") == 1
    assert "--login" in log
    assert (repo / "logs" / ".consecutive-failures").read_text().strip() == "1"
    assert not (repo / "logs" / ".last-success-date").exists()


def test_catchup_does_not_infer_auth_expiry_from_log_text(repo):
    # 本体ログに「認証が失効」と書かれていても、終了コードが 1 なら認証の通知にしない
    daily = repo / "fake_daily_text.sh"
    daily.write_text('#!/bin/bash\nmkdir -p "$(dirname "$0")/logs"\necho "認証が失効しています" >> "$(dirname "$0")/logs/mori-cron.log"\nexit 1\n')
    daily.chmod(0o755)
    r = _run(repo, "run_mori_catchup.sh", MORI_DAILY_SCRIPT=str(daily))
    assert r.returncode == 1
    assert "notify:" not in (repo / "logs" / "mori-catchup.log").read_text()


def test_daily_passes_auth_exit_code_through(repo):
    r = _run(repo, "run_mori_daily.sh", FAKE_EXIT=str(AUTH_EXIT))
    assert r.returncode == AUTH_EXIT


# ---------- 通知は原因ごとに1日1回、直ったら1回 ----------


def _notifications(repo: Path) -> list[str]:
    log = repo / "logs" / "mori-catchup.log"
    return [line for line in log.read_text().splitlines() if "notify:" in line] if log.exists() else []


def _catchup(repo: Path, exit_code: int):
    return _run(repo, "run_mori_catchup.sh", MORI_DAILY_SCRIPT=str(_fake_daily(repo, exit_code)))


def test_same_cause_is_notified_once_per_day(repo):
    for _ in range(3):
        _catchup(repo, AUTH_EXIT)
    assert len(_notifications(repo)) == 1
    # 失敗の数え方は変えない
    assert (repo / "logs" / ".consecutive-failures").read_text().strip() == "3"


def test_repeated_generic_failures_notify_once_not_every_hour(repo):
    for _ in range(5):
        _catchup(repo, 1)
    notes = _notifications(repo)
    assert len(notes) == 1
    assert "3 回連続" in notes[0]


def test_a_different_cause_is_notified_even_on_the_same_day(repo):
    for _ in range(3):
        _catchup(repo, 1)
    _catchup(repo, AUTH_EXIT)
    notes = _notifications(repo)
    assert len(notes) == 2
    assert "--login" in notes[1]


def test_alternating_causes_do_not_renotify_the_same_cause(repo):
    # 本当に失効している状態で通信も不安定だと、認証失効と一時障害が交互に返る
    for _ in range(3):
        _catchup(repo, 1)  # 3回目で「連続失敗」を通知
    for code in (AUTH_EXIT, 1, AUTH_EXIT, 1, AUTH_EXIT):
        _catchup(repo, code)
    assert len(_notifications(repo)) == 2


def test_still_broken_on_the_next_day_is_notified_again(repo):
    _catchup(repo, AUTH_EXIT)
    marker = repo / "logs" / ".last-notified"
    reason = marker.read_text().split(maxsplit=1)[1]
    marker.write_text(f"2000-01-01 {reason}")  # きのう以前に通知済みの状態
    _catchup(repo, AUTH_EXIT)
    assert len(_notifications(repo)) == 2


def test_broken_lock_helper_is_notified_once_per_day(repo):
    (repo / "runlock.py").write_text("raise SystemExit(1)\n")
    for _ in range(5):
        _run(repo, "run_mori_catchup.sh")
    assert len(_notifications(repo)) == 1


def test_skipped_run_is_not_a_recovery(repo):
    # 他が実行中で何もしなかった（75）だけでは、直ったことにならない
    _catchup(repo, AUTH_EXIT)
    _catchup(repo, SKIP_EXIT)
    assert len(_notifications(repo)) == 1
    assert (repo / "logs" / ".last-notified").exists()


def test_broken_python_is_notified_once_per_day(repo):
    _break_python(repo)
    for _ in range(3):
        _run(repo, "run_mori_catchup.sh")
    assert len(_notifications(repo)) == 1


def test_recovery_is_notified_once_after_a_notified_failure(repo):
    _catchup(repo, AUTH_EXIT)
    _catchup(repo, 0)
    notes = _notifications(repo)
    assert len(notes) == 2
    assert "復旧" in notes[1]
    assert not (repo / "logs" / ".last-notified").exists()
    # 次の成功では出さない
    (repo / "logs" / ".last-success-date").unlink()
    _catchup(repo, 0)
    assert len(_notifications(repo)) == 2


def test_no_recovery_notice_when_nothing_was_notified(repo):
    # 通知に至らなかった失敗（連続2回まで）からの成功は静かに戻る
    _catchup(repo, 1)
    _catchup(repo, 0)
    assert _notifications(repo) == []

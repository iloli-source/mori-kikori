"""mori-kikori が動いているかを、手元のファイルだけから1画面にまとめる（--status）。

通信もしないし、実行ロックも取らない。長いバックフィルの最中でも見られ、
トークンを回すこともない。読むのは data/・logs/・tokens.json だけで、何も書かない。

表示する範囲と「次に取りに行く日」は、実際のバックフィルと同じ関数
（mori_fetch.default_backfill_start / plan_backfill）で決める。別々に計算すると、
画面と実際の動きが食い違う。
"""

import dataclasses
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import date, datetime, timedelta

import mori_fetch
from retry_ledger import MAX_FAILED_DAYS, RetryLedger

LAUNCHD_LABEL = "com.iloli.mori-kikori"
# 日付を並べる時、これを超えたら件数に丸める（1画面に収めるため）
MAX_DATES_SHOWN = 10
# 本体ログは末尾だけ読む（直近の実行が分かれば足りる。大きなログを丸ごと読まない）
LOG_TAIL_BYTES = 512 * 1024
# リフレッシュトークンの有効期間（README の実測メモ）。これを超えて更新が無ければ失効している見込み
REFRESH_TOKEN_DAYS = 30

_START_RE = re.compile(r"^=== (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) START \(backfill --refetch-recent (\S+)\) ===$")
_END_RE = re.compile(r"^=== (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) END \(exit=(\d+)\) ===$")
_SUMMARY_PREFIXES = ("=== 完了:", "=== 中断:")


@dataclasses.dataclass(frozen=True)
class LastRun:
    """本体ログに残っている、直近の定時実行。"""

    started_at: str
    ended_at: str | None  # None = 終了の記録が無い（実行中、または途中で落ちた）
    exit_code: int | None
    summary: str | None  # その実行の中で出た要約行（それより前の実行のものは使わない）
    refetch_days: int | None  # その実行が使った再取得の日数


@dataclasses.dataclass(frozen=True)
class Status:
    today: date
    window_start: date
    window_end: date
    last_success: date | None
    consecutive_failures: int | None  # None = 記録なし（毎時スクリプトを使っていない）
    last_run: LastRun | None
    notified: list[str]
    newest_data_day: date | None
    days_with_data: int
    days_empty: int
    missing: list[date]
    routine_refetch: list[date]  # 直近分の定期的な取り直し（正常）
    awaiting_refetch: list[date]  # それより古い、確定前に取ったきりの日（失敗して再試行待ちの日を含む）
    given_up: list[date]  # 何日も失敗し続け、自動では取りに行かなくなった日
    refetch_warning: bool  # 再取得の日数の設定が不正
    refetch_days: int
    refetch_note: str
    tokens_saved_at: datetime | None
    scheduler_registered: bool | None  # None = 確認対象外（macOS 以外など）


def _read_text(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def _read_tail(path: str, limit: int = LOG_TAIL_BYTES) -> str | None:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - limit))
            return f.read().decode("utf-8", errors="replace")
    except OSError:
        return None


def _read_date(path: str) -> date | None:
    text = _read_text(path)
    try:
        return date.fromisoformat(text.strip()) if text else None
    except ValueError:
        return None


def _read_int(path: str) -> int | None:
    text = _read_text(path)
    try:
        return max(0, int(text.strip())) if text else None
    except ValueError:
        return None


def _last_run(run_log: str) -> LastRun | None:
    """本体ログの最後の START から後ろだけを見て、直近の実行の結末を読む。

    要約行はその実行の中のものだけを使う。認証失効などで要約を出さずに終わった実行の後に、
    それより前の成功の要約を「直近の実行」として見せると、止まっているのに正常に見える。
    """
    text = _read_tail(run_log)
    if not text:
        return None
    lines = text.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        started = _START_RE.match(lines[i])
        if not started:
            continue
        ended_at = exit_code = summary = None
        for line in lines[i + 1 :]:
            if line.startswith(_SUMMARY_PREFIXES):
                summary = line.strip()
            ended = _END_RE.match(line)
            if ended:
                ended_at, exit_code = ended.group(1), int(ended.group(2))
                break
        refetch = started.group(2)
        return LastRun(
            started_at=started.group(1),
            ended_at=ended_at,
            exit_code=exit_code,
            summary=summary,
            refetch_days=int(refetch) if refetch.isdigit() else None,
        )
    return None


def _tokens_saved_at(tokens_path: str) -> datetime | None:
    """トークンを最後に保存した時刻。中身（トークンそのもの）は読み出さない・表示しない。

    壊れたファイルでも動かさない（退避は auth_store の役目。ここは読むだけ）。
    """
    text = _read_text(tokens_path)
    if not text:
        return None
    try:
        obtained_at = json.loads(text).get("obtained_at")
        return datetime.fromtimestamp(float(obtained_at), mori_fetch.TIMEZONE)
    except (ValueError, TypeError, AttributeError, OverflowError, OSError):
        return None


def probe_launchd() -> bool | None:
    """launchd に登録されているか。macOS 以外は None（確認対象外）。"""
    if sys.platform != "darwin":
        return None
    try:
        result = subprocess.run(
            ["launchctl", "print", f"gui/{os.getuid()}/{LAUNCHD_LABEL}"], capture_output=True, timeout=10, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.returncode == 0


def collect(
    data_dir: str,
    logs_dir: str,
    tokens_path: str,
    today: date,
    refetch_days: int | None = None,
    refetch_note: str | None = None,
    refetch_warning: bool = False,
    scheduler_probe: Callable[[], bool | None] | None = None,
) -> Status:
    """手元のファイルから状態を集める（書き込みはしない）。

    refetch_days を渡さない時は、直近の定時実行が実際に使った値（本体ログの START 行）を使う。
    plist や crontab で設定した値は手で打つ --status からは見えないので、ログから読むのが確実。
    """
    last_run = _last_run(os.path.join(logs_dir, "mori-cron.log"))
    if refetch_days is None:
        if last_run is not None and last_run.refetch_days is not None:
            refetch_days, refetch_note = last_run.refetch_days, "直近の定時実行で使われた値"
        else:
            refetch_days, refetch_note = mori_fetch.DEFAULT_REFETCH_DAYS, "既定"

    # 範囲と対象日は、次の定時実行（範囲指定なしのバックフィル）と同じ決め方にする
    window_end = today - timedelta(days=1)  # 当日は記録が未確定なので対象外
    ledger = RetryLedger(data_dir)
    window_start = mori_fetch.default_backfill_start(data_dir, today, refetch_days, ledger.given_up())
    missing, refetch = mori_fetch.plan_backfill(data_dir, window_start, window_end, refetch_days)
    refetch = sorted(set(refetch) | set(mori_fetch.carried_over_retries(ledger, today, window_start)))
    recent = {window_end - timedelta(days=n) for n in range(refetch_days)}

    saved = mori_fetch.saved_days(data_dir, before=today)
    with_data = empty = 0
    for day in saved:
        if day < window_start:
            continue
        try:
            size = os.path.getsize(os.path.join(data_dir, f"{mori_fetch.FILE_PREFIX}{day.isoformat()}.txt"))
        except OSError:
            continue
        if size > 0:
            with_data += 1
        else:
            empty += 1

    stamp_path = os.path.join(logs_dir, ".last-success-date")
    failures = _read_int(os.path.join(logs_dir, ".consecutive-failures"))
    if failures is None and os.path.exists(stamp_path):
        failures = 0  # 毎時スクリプトは成功時にカウントのファイルを消す
    notified_text = _read_text(os.path.join(logs_dir, ".last-notified")) or ""
    probe = scheduler_probe if scheduler_probe is not None else probe_launchd
    return Status(
        today=today,
        window_start=window_start,
        window_end=window_end,
        last_success=_read_date(stamp_path),
        consecutive_failures=failures,
        last_run=last_run,
        notified=[line.strip() for line in notified_text.splitlines() if line.strip()],
        newest_data_day=saved[-1] if saved else None,
        days_with_data=with_data,
        days_empty=empty,
        missing=missing,
        routine_refetch=[d for d in refetch if d in recent],
        awaiting_refetch=[d for d in refetch if d not in recent],
        given_up=ledger.given_up(),
        refetch_warning=refetch_warning,
        refetch_days=refetch_days,
        refetch_note=refetch_note or "",
        tokens_saved_at=_tokens_saved_at(tokens_path),
        scheduler_registered=probe(),
    )


LOGIN_COMMAND = ".venv/bin/python mori_fetch.py --login"


def _dates(days: list[date]) -> str:
    if not days:
        return "なし"
    shown = ", ".join(d.isoformat() for d in days[:MAX_DATES_SHOWN])
    rest = len(days) - MAX_DATES_SHOWN
    return f"{shown} ほか {rest} 日（計 {len(days)} 日）" if rest > 0 else f"{shown}（{len(days)} 日）"


def _render_last_run(run: LastRun | None) -> list[str]:
    if run is None:
        return ["記録なし（定時実行がまだ動いていないか、logs/mori-cron.log がありません）"]
    if run.ended_at is None:
        return [f"{run.started_at} に開始。終了の記録がありません（実行中、または途中で止まりました）"]
    if run.exit_code == 0:
        result = "成功"
    elif run.exit_code == mori_fetch.AUTH_EXIT:
        result = f"認証失効 ← {LOGIN_COMMAND}"
    elif run.exit_code == 75:
        result = "他の実行が動いていたため何もしませんでした"
    else:
        result = "失敗 ← logs/mori-cron.log を確認"
    lines = [f"{run.ended_at} に終了: {result}（exit={run.exit_code}）"]
    if run.summary:
        lines.append(run.summary)
    return lines


def render(st: Status) -> str:
    """状態を人が読む形にする。← は手を打つ必要がある所にだけ付け、次に打つコマンドを添える。"""
    if st.last_success is None:
        success = "記録なし（run_mori_catchup.sh を使っていない運用では作られません）"
    elif st.last_success == st.today:
        success = f"{st.last_success}（今日）"
    elif (st.today - st.last_success).days == 1:
        success = f"{st.last_success}（きのう。今日の実行はまだ成功していません）"
    else:
        success = f"{st.last_success}（{(st.today - st.last_success).days} 日前） ← 下の「直近の定時実行」と logs/mori-cron.log を確認"

    if st.consecutive_failures is None:
        failures = "記録なし（run_mori_catchup.sh を使っていない運用では数えません）"
    elif st.consecutive_failures == 0:
        failures = "0 回"
    else:
        failures = f"{st.consecutive_failures} 回 ← logs/mori-cron.log を確認"

    if st.tokens_saved_at is None:
        tokens = f"なし、または読めません ← {LOGIN_COMMAND}"
    elif (st.today - st.tokens_saved_at.date()).days > REFRESH_TOKEN_DAYS:
        tokens = (
            f"あり（最後に更新: {st.tokens_saved_at:%Y-%m-%d %H:%M}。{REFRESH_TOKEN_DAYS} 日を超えて更新が無く、"
            f"失効している見込み） ← {LOGIN_COMMAND}"
        )
    else:
        tokens = f"あり（最後に更新: {st.tokens_saved_at:%Y-%m-%d %H:%M}）"

    scheduler = {
        True: "launchd に登録あり",
        False: "launchd に登録なし（cron で動かしているなら問題ありません。launchd を使うなら ./install_launchd.sh）",
        None: "確認対象外（確認できるのは macOS の launchd だけです）",
    }[st.scheduler_registered]

    last_run = _render_last_run(st.last_run)
    awaiting = _dates(st.awaiting_refetch)
    if st.awaiting_refetch:
        awaiting += "（確定前に取ったきり、または取り直しに失敗した日。次のバックフィルで取り直します）"
    given_up = "なし"
    if st.given_up:
        given_up = (
            f"{_dates(st.given_up)} ← {MAX_FAILED_DAYS} 日続けて失敗したので自動では取りに行きません。"
            "原因を logs/mori-cron.log で確かめ、.venv/bin/python mori_fetch.py --date YYYY-MM-DD で個別に取得してください"
        )
    refetch_days = f"{st.refetch_days} 日（{st.refetch_note}）" + (" ← 設定を直してください" if st.refetch_warning else "")

    rows: list[tuple[str, str | None]] = [
        ("実行", None),
        ("最終成功日", success),
        ("連続失敗", failures),
        ("直近の定時実行", last_run[0]),
        *[("　　要約", extra) for extra in last_run[1:]],
        ("通知済みの原因", ", ".join(st.notified) if st.notified else "なし"),
        (f"データ（次のバックフィルが見る範囲: {st.window_start} 〜 {st.window_end}）", None),
        ("最新の取得日", str(st.newest_data_day) if st.newest_data_day else "なし"),
        ("取得済み", f"実データ {st.days_with_data} 日 / 録音なし {st.days_empty} 日"),
        ("未取得", _dates(st.missing)),
        ("古い再取得待ち", awaiting),
        ("自動取得をやめた日", given_up),
        ("直近分の定期取り直し", f"{len(st.routine_refetch)} 日（正常。文字起こしが遅れて確定するため、直近 {st.refetch_days} 日は毎日取り直します）"),
        ("再取得の日数", refetch_days),
        ("環境", None),
        ("トークン", tokens),
        ("スケジューラ", scheduler),
    ]
    lines = [f"mori-kikori の状態（{st.today}）"]
    for label, value in rows:
        lines.append(f"\n[{label}]" if value is None else f"  {label}: {value}")
    return "\n".join(lines)

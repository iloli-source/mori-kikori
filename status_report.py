"""mori-kikori が動いているかを、手元のファイルだけから1画面にまとめる（--status）。

通信もしないし、実行ロックも取らない。長いバックフィルの最中でも見られ、
トークンを回すこともない。読むのは data/・logs/・tokens.json の更新時刻だけ。
"""

import dataclasses
import json
import os
import subprocess
import sys
from collections.abc import Callable
from datetime import date, datetime, timedelta

import mori_fetch

# 状態を見る範囲（バックフィルの既定範囲と同じ日数）
WINDOW_DAYS = 30
LAUNCHD_LABEL = "com.iloli.mori-kikori"
# 日付を並べる時、これを超えたら件数に丸める（1画面に収めるため）
MAX_DATES_SHOWN = 10


@dataclasses.dataclass(frozen=True)
class Status:
    today: date
    window_start: date
    window_end: date
    last_success: date | None
    consecutive_failures: int
    last_summary: str | None
    notified: list[str]
    newest_data_day: date | None
    days_with_data: int
    days_empty: int
    missing: list[date]
    awaiting_refetch: list[date]
    tokens_saved_at: datetime | None
    scheduler_registered: bool | None  # None = 確認対象外（macOS 以外など）


def _read_text(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def _read_date(path: str) -> date | None:
    text = _read_text(path)
    try:
        return date.fromisoformat(text.strip()) if text else None
    except ValueError:
        return None


def _read_int(path: str) -> int:
    text = _read_text(path)
    try:
        return max(0, int(text.strip())) if text else 0
    except ValueError:
        return 0


def _last_summary(run_log: str) -> str | None:
    """本体ログの最後の要約行（=== 完了: … / === 中断: …）。"""
    text = _read_text(run_log)
    if not text:
        return None
    for line in reversed(text.splitlines()):
        if line.startswith(("=== 完了:", "=== 中断:")):
            return line.strip()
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
    refetch_days: int,
    scheduler_probe: Callable[[], bool | None] = probe_launchd,
) -> Status:
    """手元のファイルから状態を集める（書き込みはしない）。"""
    window_end = today - timedelta(days=1)  # 当日は記録が未確定なので対象外（バックフィルと同じ）
    window_start = today - timedelta(days=WINDOW_DAYS)

    missing = mori_fetch.find_missing_dates(data_dir, window_start, window_end)
    awaiting = mori_fetch.find_unsettled_dates(data_dir, window_start, window_end, refetch_days)

    with_data = empty = 0
    newest: date | None = None
    day = window_start
    while day <= window_end:
        path = os.path.join(data_dir, f"{mori_fetch.FILE_PREFIX}{day.isoformat()}.txt")
        try:
            size = os.path.getsize(path)
        except OSError:
            size = None
        if size is not None:
            newest = day
            if size > 0:
                with_data += 1
            else:
                empty += 1
        day += timedelta(days=1)

    notified_text = _read_text(os.path.join(logs_dir, ".last-notified")) or ""
    return Status(
        today=today,
        window_start=window_start,
        window_end=window_end,
        last_success=_read_date(os.path.join(logs_dir, ".last-success-date")),
        consecutive_failures=_read_int(os.path.join(logs_dir, ".consecutive-failures")),
        last_summary=_last_summary(os.path.join(logs_dir, "mori-cron.log")),
        notified=[line.strip() for line in notified_text.splitlines() if line.strip()],
        newest_data_day=newest,
        days_with_data=with_data,
        days_empty=empty,
        missing=missing,
        awaiting_refetch=awaiting,
        tokens_saved_at=_tokens_saved_at(tokens_path),
        scheduler_registered=scheduler_probe(),
    )


def _dates(days: list[date]) -> str:
    if not days:
        return "なし"
    shown = ", ".join(d.isoformat() for d in days[:MAX_DATES_SHOWN])
    rest = len(days) - MAX_DATES_SHOWN
    return f"{shown} ほか {rest} 日（計 {len(days)} 日）" if rest > 0 else f"{shown}（{len(days)} 日）"


def render(st: Status) -> str:
    """状態を人が読む形にする。次に打つべきコマンドが分かる所ではそれも添える。"""
    if st.last_success is None:
        success = "記録なし（cron から run_mori_daily.sh を直接呼ぶ運用では作られません）"
    elif st.last_success == st.today:
        success = f"{st.last_success}（今日）"
    else:
        success = f"{st.last_success}（{(st.today - st.last_success).days} 日前）"

    failures = "0 回" if st.consecutive_failures == 0 else f"{st.consecutive_failures} 回 ← logs/mori-cron.log を確認"

    if st.tokens_saved_at is None:
        tokens = "なし、または読めません ← .venv/bin/python mori_fetch.py --login"
    else:
        tokens = f"あり（最後に更新: {st.tokens_saved_at:%Y-%m-%d %H:%M}）"

    scheduler = {True: "launchd に登録あり", False: "launchd に登録なし ← ./install_launchd.sh", None: "確認対象外（macOS の launchd のみ確認します）"}[
        st.scheduler_registered
    ]

    rows = [
        ("実行", None),
        ("最終成功日", success),
        ("連続失敗", failures),
        ("直近の実行", st.last_summary or "記録なし"),
        ("通知済みの原因", ", ".join(st.notified) if st.notified else "なし"),
        (f"データ（{st.window_start} 〜 {st.window_end}）", None),
        ("最新の取得日", str(st.newest_data_day) if st.newest_data_day else "なし"),
        ("取得済み", f"実データ {st.days_with_data} 日 / 録音なし {st.days_empty} 日"),
        ("未取得", _dates(st.missing)),
        ("再取得待ち", _dates(st.awaiting_refetch) + ("" if not st.awaiting_refetch else " ← 文字起こしの確定待ち。次の実行で取り直します")),
        ("環境", None),
        ("トークン", tokens),
        ("スケジューラ", scheduler),
    ]
    lines = [f"mori-kikori の状態（{st.today}）"]
    for label, value in rows:
        lines.append(f"\n[{label}]" if value is None else f"  {label}: {value}")
    return "\n".join(lines)

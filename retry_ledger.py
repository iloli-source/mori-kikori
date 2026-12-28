"""取得に失敗した日の記録（data/.retry-dates）。

バックフィルは「ファイルが無い日」と「確定前に取った直近の日」を毎回数え直すので、ふだんは
記録が無くても失敗した日は次の実行で拾われる。拾われなくなるのは、既定の範囲（直近30日）より
前の日で、ファイルはあるのに取り直しに失敗した時（長く止まっていた後の回収の途中など）。
その日を次の実行でまた対象にするために、失敗した日をここに残す。

何日も失敗し続ける日（サーバー側のデータが壊れている等）を毎時いつまでも叩かないよう、
失敗した「日数」を数え、上限を超えた日は自動の対象から外す（--status に出す）。
回数ではなく日数で数えるのは、毎時の再試行で数時間の障害中に上限へ達してしまわないため。
"""

import os
from datetime import date

FILE_NAME = ".retry-dates"
# この日数だけ別々の日に失敗したら、自動で取りに行くのをやめる
MAX_FAILED_DAYS = 7


class RetryLedger:
    def __init__(self, data_dir: str) -> None:
        self.path = os.path.join(data_dir, FILE_NAME)
        self._entries: dict[date, tuple[int, date]] = {}  # 対象日 → (失敗した日数, 最後に失敗した日)
        self._dirty = False
        try:
            with open(self.path, encoding="utf-8") as f:
                lines = f.read().splitlines()
        except OSError:
            return
        for line in lines:
            try:
                day, count, last = line.split()
                self._entries[date.fromisoformat(day)] = (int(count), date.fromisoformat(last))
            except ValueError:
                continue  # 読めない行は捨てる（手で壊しても、失敗の記録が消えるだけ）

    def record_failure(self, target_day: date, today: date) -> None:
        count, last = self._entries.get(target_day, (0, None))
        if last == today:
            return  # 同じ日の再試行は数えない
        self._entries[target_day] = (count + 1, today)
        self._dirty = True

    def record_success(self, target_day: date) -> None:
        if self._entries.pop(target_day, None) is not None:
            self._dirty = True

    def pending(self) -> list[date]:
        """失敗したまま、まだ自動で再試行する日。"""
        return sorted(d for d, (count, _) in self._entries.items() if count < MAX_FAILED_DAYS)

    def given_up(self) -> list[date]:
        """上限まで失敗し、自動では取りに行かなくなった日。"""
        return sorted(d for d, (count, _) in self._entries.items() if count >= MAX_FAILED_DAYS)

    def save(self) -> None:
        """変更があった時だけ書く（tmp → rename）。記録が空になったらファイルを消す。"""
        if not self._dirty:
            return
        self._dirty = False
        if not self._entries:
            try:
                os.unlink(self.path)
            except FileNotFoundError:
                pass
            return
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = f"{self.path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for day in sorted(self._entries):
                count, last = self._entries[day]
                f.write(f"{day.isoformat()} {count} {last.isoformat()}\n")
        os.replace(tmp, self.path)

"""取得に失敗した日の記録（data/.retry-dates、1行に1日）。

バックフィルは「ファイルが無い日」と「確定前に取った直近の日」を毎回数え直すので、ふだんは
記録が無くても失敗した日は次の実行で拾われる。拾われなくなるのは、既定の範囲（直近30日）より
前の日で、ファイルはあるのに取り直しに失敗した時（長く止まっていた後の回収の途中など）。
その日を次の実行でまた対象にするために、失敗した日をここに残し、取れたら消す。

記録は補助で、読めない・書けない時も取得そのものは止めない（警告を出して続ける）。
"""

import os
import sys
from datetime import date

FILE_NAME = ".retry-dates"


class RetryLedger:
    def __init__(self, data_dir: str) -> None:
        self.path = os.path.join(data_dir, FILE_NAME)
        self._days: set[date] = set()
        self._unreadable = False
        try:
            with open(self.path, encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except FileNotFoundError:
            return
        except OSError as e:
            print(f"警告: 失敗した日の記録を読めません（{self.path}: {e}）。記録なしとして続けます。", file=sys.stderr)
            self._unreadable = True  # 読めなかった記録を、空の内容で上書きしない
            return
        for line in lines:
            try:
                self._days.add(date.fromisoformat(line.split()[0]))
            except (ValueError, IndexError):
                continue  # 読めない行は捨てる（手で壊しても、その行の記録が消えるだけ）

    def days(self) -> list[date]:
        """失敗したまま、まだ取れていない日。"""
        return sorted(self._days)

    def record_failure(self, target_day: date) -> None:
        """失敗した日を足して、すぐ保存する（実行が途中で落ちても記録が残るように）。"""
        if target_day not in self._days:
            self._days.add(target_day)
            self._save()

    def record_success(self, target_day: date) -> None:
        if target_day in self._days:
            self._days.discard(target_day)
            self._save()

    def _save(self) -> None:
        """tmp → rename で書く。記録が空になったらファイルを消す。失敗しても例外にしない。"""
        if self._unreadable:
            return
        try:
            if not self._days:
                try:
                    os.unlink(self.path)
                except FileNotFoundError:
                    pass
                return
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = f"{self.path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("".join(f"{day.isoformat()}\n" for day in sorted(self._days)))
            os.replace(tmp, self.path)
        except OSError as e:
            print(f"警告: 失敗した日の記録を保存できません（{self.path}: {e}）。取得は続けます。", file=sys.stderr)

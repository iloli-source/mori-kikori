"""全テスト共通の隔離。

- 実行ロックをテスト用の一時ファイルへ向け、リポジトリ直下の .run.lock に触れない。
- mori_fetch が既定の保存先で開くトークン置き場を一時ファイルへ向ける。実運用のフォルダで
  テストを走らせても、本物の tokens.json を読んだり、本物のトークンで更新要求を送ったりしない。
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import auth_store  # noqa: E402
import mori_fetch  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_run_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("MORI_RUN_LOCK_FILE", str(tmp_path / "test-run.lock"))
    monkeypatch.delenv("MORI_RUN_LOCK_FD", raising=False)


@pytest.fixture(autouse=True)
def isolated_token_store(tmp_path, monkeypatch):
    path = str(tmp_path / "isolated-tokens.json")
    monkeypatch.setattr(mori_fetch, "FileTokenStorage", lambda p=None: auth_store.FileTokenStorage(p or path))
    # 「最後に更新した時刻」をテスト間で持ち越さない（実行順で結果が変わらないように）
    monkeypatch.setattr(mori_fetch, "_last_refresh_at", None)

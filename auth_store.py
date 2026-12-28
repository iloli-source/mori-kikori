"""OAuth トークンの永続化層。

mcp SDK の TokenStorage プロトコル実装。tokens.json に
アクセストークン・リフレッシュトークン・動的クライアント登録情報を保存する。
ファイルは chmod 600 で保護し、Git 管理外とする。
"""

import json
import os
import time

from pydantic import ValidationError

from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

TOKENS_FILE = os.path.join(os.path.dirname(__file__), "tokens.json")


class FileTokenStorage:
    """tokens.json に OAuth トークンとクライアント情報を保存する TokenStorage 実装。"""

    def __init__(self, path: str = TOKENS_FILE) -> None:
        self.path = path

    def _load(self) -> dict:
        if not os.path.exists(self.path):
            return {}
        try:
            with open(self.path, encoding="utf-8") as f:
                return json.load(f)
        except json.JSONDecodeError:
            # 中身が壊れている場合のみ診断用に退避して空扱いにする。
            # 一時的な I/O 障害(OSError)は上に伝播させ、有効なトークンを動かさない
            try:
                os.replace(self.path, f"{self.path}.corrupt")
            except OSError:
                pass
            return {}

    def _quarantine(self) -> None:
        """スキーマ不正なファイルを診断用に退避する。"""
        try:
            os.replace(self.path, f"{self.path}.corrupt")
        except OSError:
            pass

    def _save(self, data: dict) -> None:
        tmp_path = f"{self.path}.tmp{os.getpid()}"
        try:
            # 作成時点から 0600（chmod 前の一瞬でも他ユーザーに読ませない）
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                # 回転後のリフレッシュトークンは失うと再ログインが必要になる。置換の前に
                # ディスクへ同期し、電源断で空ファイルや旧内容に戻る窓を最小にする
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.path)
            self._sync_dir()
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    def _sync_dir(self) -> None:
        """rename をディスクへ確定させる（対応していないファイルシステムでは何もしない）。"""
        try:
            fd = os.open(os.path.dirname(os.path.abspath(self.path)), os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    def set_aside(self) -> str | None:
        """保存済みの内容を退避ファイルへ移し、空の状態にする（--login の登録やり直し用）。

        戻り値は退避ファイルのパス（保存済みの内容が無ければ None）。
        退避は同じディレクトリ内の rename なので、途中で落ちても「元の場所にある」か
        「退避先にある」のどちらかで、内容が半端に失われることはない。権限（0600）も引き継ぐ。
        """
        if not os.path.exists(self.path):
            return None
        backup = f"{self.path}.bak-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
        os.replace(self.path, backup)
        os.chmod(backup, 0o600)
        self._sync_dir()
        return backup

    def restore(self, backup: str | None) -> None:
        """set_aside の前の状態に戻す。退避が無かった場合は、その間に作られたファイルを消す。"""
        if backup is None:
            if os.path.exists(self.path):
                os.unlink(self.path)
        else:
            os.replace(backup, self.path)
        self._sync_dir()

    def discard_backup(self, backup: str | None) -> None:
        """不要になった退避ファイルを消す（古いトークンを置きっぱなしにしない）。"""
        if backup is not None and os.path.exists(backup):
            os.unlink(backup)

    async def get_tokens(self) -> OAuthToken | None:
        """保存済みトークンを返す。expires_in は取得時刻からの残り秒数に補正する。

        mcp SDK はトークンの有効期限をプロセス内にしか持たないため、保存時の
        obtained_at を使って残存有効期間を計算し直す。期限切れなら 0 になる。
        """
        data = self._load()
        if "tokens" not in data:
            return None
        try:
            tokens = OAuthToken.model_validate(data["tokens"])
        except ValidationError:
            self._quarantine()
            return None
        obtained_at = data.get("obtained_at")
        if obtained_at is not None and tokens.expires_in is not None:
            remaining = int(obtained_at + tokens.expires_in - time.time())
            tokens = tokens.model_copy(update={"expires_in": max(0, remaining)})
        return tokens

    async def set_tokens(self, tokens: OAuthToken) -> None:
        data = self._load()
        data["tokens"] = tokens.model_dump(mode="json", exclude_none=True)
        data["obtained_at"] = time.time()
        self._save(data)

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        data = self._load()
        if "client_info" not in data:
            return None
        try:
            return OAuthClientInformationFull.model_validate(data["client_info"])
        except ValidationError:
            self._quarantine()
            return None

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        data = self._load()
        data["client_info"] = client_info.model_dump(mode="json", exclude_none=True)
        self._save(data)

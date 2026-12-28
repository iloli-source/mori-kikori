"""mori (https://mori.to/) の会話 Transcript を Mori MCP 経由で日次保存するツール。

mori には公開 REST API がないため、公式 MCP サーバー https://mcp.mori.to を
MCP クライアントとして直接呼び出す。認証は OAuth 2.1（初回のみ --login で
ブラウザサインイン。以後は毎回起動時にリフレッシュトークンで自前更新する。
mcp SDK はトークン有効期限をプロセス内にしか保持せず、再起動後に期限切れ
アクセストークンを送って 401 → フル再認可に落ちるため、SDK 任せにしない）。

使い方（リポジトリ直下で実行）:
    .venv/bin/python mori_fetch.py --login          # 初回認証（ブラウザが開く）
    .venv/bin/python mori_fetch.py --list-tools     # MCP ツール一覧とスキーマを表示
    .venv/bin/python mori_fetch.py --status         # 動いているかを1画面で表示（通信なし）
    .venv/bin/python mori_fetch.py --date 2026-08-21
    .venv/bin/python mori_fetch.py --days-ago 1     # 前日分のみ
    .venv/bin/python mori_fetch.py                  # 未取得日を自動バックフィル

終了コード:
    単日実行:     0 = データあり保存成功 / 1 = エラー / 2 = データなし（空ファイルでスキップマーク）
    バックフィル: 0 = 全日付処理完了（データなし日は成功扱い）/ 1 = 1日以上失敗
    引数エラーは常に 1（2 は「データなし」の契約値のため使わない）
    75 = 別のプロセス（日次実行や手動実行）が実行中のため何もしなかった（成功でも失敗でもない）
    77 = 認証が失効しており、利用者が --login をやり直すまで直らない（単日・バックフィル共通）

※ 空ファイルのスキップマークは「全取得が成功してデータが無かった」場合のみ作る
   （セッション0件、または全セッションの本文が正当に空）。通信エラー等の異常は
   ファイルを作らず 1 で終了し、次回バックフィルで再試行される。
"""

import argparse
import asyncio
import dataclasses
import enum
import glob
import http.server
import json
import os
import sys
import time
import urllib.parse
import webbrowser
from collections.abc import Iterable
from contextlib import AsyncExitStack
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx2
from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientMetadata, OAuthToken

import runlock
from auth_store import FileTokenStorage
from retry_ledger import RetryLedger

MCP_URL = "https://mcp.mori.to"
TOKEN_ENDPOINT = "https://mcp.mori.to/oauth/token"
TIMEZONE = ZoneInfo("Asia/Tokyo")
CALLBACK_PORT = 8976
CALLBACK_PATH = "/callback"
LOGIN_TIMEOUT_SEC = 300
# 実際に使う読み取りスコープのみ要求する（最小権限）
SCOPES = "mori.sessions:read mori.transcripts:read"

# レート制限: transcript fetch 10回/分, list 60回/分
TRANSCRIPT_FETCH_INTERVAL_SEC = 7
LIST_PAGE_INTERVAL_SEC = 1
BACKFILL_DAY_INTERVAL_SEC = 7
LIST_PAGE_SIZE = 50

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
LOGS_DIR = os.path.join(os.path.dirname(__file__), "logs")
# 直近何日を取得済みでも再取得するかの既定（run_mori_daily.sh の REFETCH_DAYS と同じ値・同じ環境変数）
DEFAULT_REFETCH_DAYS = 8
# 範囲指定なしのバックフィルが見る日数と、長く止まっていた後に自動で遡る上限
DEFAULT_DAYS_BACK = 30
MAX_CATCHUP_DAYS = 180
FILE_PREFIX = "mori_transcript_"

LOGIN_HINT = "認証が失効しています。リポジトリ直下で `.venv/bin/python mori_fetch.py --login` を実行してください。"


# ---------------------------------------------------------------------------
# OAuth
# ---------------------------------------------------------------------------


# 認証にユーザー操作（--login）が要る失敗の終了コード（sysexits.h の EX_NOPERM）。
# 一時障害(1)と区別する。ラッパー（run_mori_catchup.sh の AUTH_EXIT）はこの値で通知を出し分ける
# ので、ログの文言を変えても通知は壊れない。
AUTH_EXIT = 77


class AuthRequiredError(Exception):
    """保存済みトークンが無効で、ブラウザ再認証が必要な状態。

    reason はトークンエンドポイントが返した OAuth のエラーコード
    （invalid_client / invalid_grant 等）。応答から読めなかった時や、
    そもそも保存済みトークンが無い時は None。
    """

    def __init__(self, message: str, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


def _rejection_reason(resp: "httpx2.Response") -> str | None:
    """トークンエンドポイントの拒否応答から OAuth のエラーコードを取り出す（読めなければ None）。"""
    try:
        body = resp.json()
    except ValueError:
        return None
    error = body.get("error") if isinstance(body, dict) else None
    return error if isinstance(error, str) else None


# 400/401 でも、サーバー都合の一時的な拒否を示すエラーコード。認証失効（要 --login）にしない
_TRANSIENT_OAUTH_ERRORS = frozenset({"temporarily_unavailable", "server_error", "slow_down"})

# 拒否の種類ごとの説明。どちらも直し方は --login だが、原因の見立てが違う
_REJECTION_LABELS = {
    "invalid_client": "クライアント登録が拒否されました",
    "invalid_grant": "リフレッシュトークンが無効です",
}


# 最後にトークンを更新した時刻（time.time() の実時間）。経過時間の判定に monotonic を使うと、
# スリープ中は時計が進まないため「まだ新しい」と誤判定し、切れたトークンを使い続ける
_last_refresh_at: float | None = None

# アクセストークンは1時間有効。長時間実行ではこの間隔で再リフレッシュする
REFRESH_MARGIN_SEC = 40 * 60


async def _discover_token_endpoint(client: httpx2.AsyncClient) -> str:
    """OAuth サーバーメタデータからトークンエンドポイントを検出する。

    取得できない場合は既知の URL にフォールバックする。
    """
    try:
        resp = await client.get(f"{MCP_URL}/.well-known/oauth-authorization-server")
        if resp.status_code == 200:
            endpoint = resp.json().get("token_endpoint")
            if isinstance(endpoint, str) and endpoint.startswith("https://"):
                # リフレッシュトークンを送る先は MCP サーバーと同一ホストに限定する
                if urllib.parse.urlparse(endpoint).netloc == urllib.parse.urlparse(MCP_URL).netloc:
                    return endpoint
    except (httpx2.HTTPError, ValueError):
        pass
    return TOKEN_ENDPOINT


async def ensure_fresh_token(
    storage: FileTokenStorage | None = None,
    transport: "httpx2.AsyncBaseTransport | None" = None,
) -> None:
    """保存済みリフレッシュトークンでアクセストークンを更新して保存する。

    毎回の実行冒頭で呼ぶ。mcp SDK は保存トークンの有効期限を復元しないため、
    ここで必ず新しいアクセストークン（1時間有効）に差し替えてから接続する。
    リフレッシュトークンも更新されるたびに30日延命される。

    storage / transport はテスト用の注入ポイント（本番は既定値でよい）。
    """
    global _last_refresh_at
    storage = storage or FileTokenStorage()
    tokens = await storage.get_tokens()
    client_info = await storage.get_client_info()
    if not tokens or not tokens.refresh_token or not client_info:
        raise AuthRequiredError(LOGIN_HINT)

    data = {
        "grant_type": "refresh_token",
        "refresh_token": tokens.refresh_token,
        "client_id": client_info.client_id,
        "resource": MCP_URL,
    }
    try:
        async with httpx2.AsyncClient(timeout=30, transport=transport) as client:
            endpoint = await _discover_token_endpoint(client)
            resp = await client.post(endpoint, data=data)
    except httpx2.HTTPError as e:
        raise RuntimeError(f"トークンエンドポイントに接続できません: {e}") from e

    if resp.status_code in (400, 401):
        # invalid_grant（リフレッシュトークンが無効）/ invalid_client（クライアント登録が拒否）等
        reason = _rejection_reason(resp)
        if reason in _TRANSIENT_OAUTH_ERRORS:
            raise RuntimeError(f"トークンエンドポイント一時障害 (HTTP {resp.status_code}, {reason}): {resp.text[:200]}")
        label = _REJECTION_LABELS.get(reason or "", "トークン更新が拒否されました")
        raise AuthRequiredError(
            f"{label} (HTTP {resp.status_code}, {reason or 'error 不明'}): {resp.text[:200]} — {LOGIN_HINT}",
            reason=reason,
        )
    if resp.status_code != 200:
        # 5xx 等の一時障害は認証失効ではない
        raise RuntimeError(f"トークンエンドポイント一時障害 (HTTP {resp.status_code}): {resp.text[:200]}")

    new_tokens = OAuthToken.model_validate(resp.json())
    if not new_tokens.refresh_token:
        # ローテーションされない実装への保険: 既存のリフレッシュトークンを維持
        new_tokens = new_tokens.model_copy(update={"refresh_token": tokens.refresh_token})
    await storage.set_tokens(new_tokens)
    _last_refresh_at = time.time()


async def refresh_if_stale() -> None:
    """アクセストークンの残り寿命が心許なければ再リフレッシュする（長時間実行用）。"""
    # 実時間で測る。時計が巻き戻って経過が負になった時も、安全側に倒して更新する
    elapsed = None if _last_refresh_at is None else time.time() - _last_refresh_at
    if elapsed is None or elapsed < 0 or elapsed > REFRESH_MARGIN_SEC:
        await ensure_fresh_token()


def _run_callback_server() -> AuthorizationCodeResult:
    """localhost でリダイレクトを1回だけ受けて認可コードを返す。"""
    result: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != CALLBACK_PATH:
                self.send_response(404)
                self.end_headers()
                return
            params = urllib.parse.parse_qs(parsed.query)
            code = (params.get("code") or [None])[0]
            error = (params.get("error") or [None])[0]
            if code is None and error is None:
                # 認可レスポンス以外のアクセス（favicon 等）は無視して待ち続ける
                self.send_response(400)
                self.end_headers()
                return
            result["code"] = code
            result["error"] = error
            result["state"] = (params.get("state") or [None])[0]
            result["iss"] = (params.get("iss") or [None])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(
                "<html><body><h2>mori 認証が完了しました。このタブは閉じて構いません。</h2></body></html>".encode()
            )

        def log_message(self, *args) -> None:
            pass

    server = http.server.HTTPServer(("localhost", CALLBACK_PORT), Handler)
    server.timeout = 1
    deadline = time.monotonic() + LOGIN_TIMEOUT_SEC
    try:
        while not result:
            if time.monotonic() > deadline:
                raise RuntimeError(f"認証待ちが {LOGIN_TIMEOUT_SEC} 秒でタイムアウトしました。")
            server.handle_request()
    finally:
        server.server_close()

    if result.get("error"):
        raise RuntimeError(f"認可エラー: {result['error']}")
    if not result.get("code"):
        raise RuntimeError("認可コードを受け取れませんでした。")
    return AuthorizationCodeResult(code=result["code"], state=result.get("state"), iss=result.get("iss"))


def build_oauth_provider(interactive: bool, storage: FileTokenStorage | None = None) -> OAuthClientProvider:
    """OAuth プロバイダを構築する。

    interactive=True: ブラウザを開いてサインイン（--login 用）
    interactive=False: 保存済みトークンのみ使用。切れていたら AuthRequiredError
    storage: トークンの置き場（省略時は tokens.json。--login は別の置き場でやり直す）
    """
    metadata = OAuthClientMetadata(
        redirect_uris=[f"http://localhost:{CALLBACK_PORT}{CALLBACK_PATH}"],
        token_endpoint_auth_method="none",
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        client_name="mori-kikori",
        scope=SCOPES,
    )

    if interactive:

        async def redirect_handler(url: str) -> None:
            print(f"ブラウザで mori にサインインしてください:\n{url}", flush=True)
            webbrowser.open(url)

        async def callback_handler() -> AuthorizationCodeResult:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, _run_callback_server)

    else:

        async def redirect_handler(url: str) -> None:
            raise AuthRequiredError(LOGIN_HINT)

        async def callback_handler() -> AuthorizationCodeResult:
            raise AuthRequiredError(LOGIN_HINT)

    return OAuthClientProvider(
        server_url=MCP_URL,
        client_metadata=metadata,
        storage=storage or FileTokenStorage(),
        redirect_handler=redirect_handler,
        callback_handler=callback_handler,
    )


def _find_auth_error(exc: BaseException) -> AuthRequiredError | None:
    """ExceptionGroup の入れ子から AuthRequiredError を掘り出す。"""
    if isinstance(exc, AuthRequiredError):
        return exc
    if isinstance(exc, BaseExceptionGroup):
        for sub in exc.exceptions:
            found = _find_auth_error(sub)
            if found:
                return found
    return None


# ---------------------------------------------------------------------------
# MCP セッション
# ---------------------------------------------------------------------------


class MoriClient:
    """Mori MCP への接続と、ツール呼び出しの薄いラッパー。"""

    def __init__(self, interactive: bool = False, storage: FileTokenStorage | None = None) -> None:
        self._interactive = interactive
        self._storage = storage
        self._stack: AsyncExitStack | None = None
        self.session: ClientSession | None = None

    async def __aenter__(self) -> "MoriClient":
        self._stack = AsyncExitStack()
        try:
            auth = build_oauth_provider(self._interactive, self._storage)
            http_client = httpx2.AsyncClient(
                auth=auth,
                follow_redirects=True,
                timeout=httpx2.Timeout(30, read=300),
            )
            await self._stack.enter_async_context(http_client)
            read, write = await self._stack.enter_async_context(
                streamable_http_client(MCP_URL, http_client=http_client)
            )
            self.session = await self._stack.enter_async_context(ClientSession(read, write))
            await self.session.initialize()
        except BaseException:
            await self._stack.aclose()
            raise
        return self

    async def __aexit__(self, *exc) -> None:
        await self._stack.aclose()

    async def call_tool_json(self, name: str, args: dict):
        """ツールを呼び、構造化データ（dict/list）を返す。JSON でない応答はエラー。"""
        result = await self.session.call_tool(name, args)
        if result.is_error:
            texts = [c.text for c in result.content if getattr(c, "text", None)]
            raise RuntimeError(f"MCP tool '{name}' error: {' / '.join(texts) or 'unknown'}")
        if result.structured_content is not None:
            return result.structured_content
        for c in result.content:
            text = getattr(c, "text", None)
            if text:
                try:
                    return json.loads(text)
                except json.JSONDecodeError as e:
                    raise RuntimeError(f"MCP tool '{name}' returned non-JSON text: {text[:200]}") from e
        raise RuntimeError(f"MCP tool '{name}' returned empty content")


# ---------------------------------------------------------------------------
# データ取得・整形
# ---------------------------------------------------------------------------


def _today_jst() -> date:
    """Asia/Tokyo の今日。ホスト OS のタイムゾーンに依存しない。"""
    return datetime.now(TIMEZONE).date()


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        # naive はホスト TZ 解釈にせず UTC とみなす
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _fmt_time(ts: str | None) -> str:
    dt = _parse_iso(ts)
    if not dt:
        return "--:--:--"
    return dt.astimezone(TIMEZONE).strftime("%H:%M:%S")


def _session_date(session: dict) -> date | None:
    """セッションの開始時刻を Asia/Tokyo の日付に変換する。"""
    dt = _parse_iso(session.get("started_at") or session.get("start_time"))
    if not dt:
        return None
    return dt.astimezone(TIMEZONE).date()


def transcript_to_text(transcript: dict | list, title: str = "") -> str:
    """Transcript を「[HH:MM:SS] 話者: テキスト」形式に整形する。

    発話が1件もなければタイトルがあっても空文字を返す。タイトル行だけで
    「本文あり」と判定されると、発話ゼロの日が保存確定してしまうため。
    """
    if isinstance(transcript, dict):
        if "utterances" not in transcript or transcript["utterances"] is None:
            # キー欠落や null を「発話ゼロ」に型強制すると、空マーク確定で
            # 再取得窓外のデータを永久に取り逃す。正当な空は [] のみ
            raise RuntimeError("transcript has no utterances list")
        utterances = transcript["utterances"]
    else:
        utterances = transcript
    if not isinstance(utterances, list):
        raise RuntimeError(f"transcript.utterances is not a list: {type(utterances).__name__}")

    lines: list[str] = []
    for u in utterances:
        if not isinstance(u, dict):
            # 非 dict を黙って捨てると発話欠落が「本文なし成功」に化ける
            raise RuntimeError(f"transcript contains non-dict utterance: {u!r}")
        text = (u.get("text") or "").strip()
        if not text:
            continue
        ts = _fmt_time(u.get("started_at") or u.get("start_time"))
        speaker = u.get("speaker_name") or u.get("speaker") or ""
        prefix = f"{speaker}: " if speaker else ""
        lines.append(f"[{ts}] {prefix}{text}")

    if not lines:
        return ""
    if title:
        lines.insert(0, f"# {title}")
    return "\n".join(lines)


async def list_sessions_for_date(client: MoriClient, target_day: date) -> list[dict]:
    """指定日のセッション一覧を取得する（offset ページング対応）。

    サーバー側の from/to がどのタイムゾーンの暦日で切られていても取りこぼさない
    よう前後1日を含めて取得し、クライアント側で Asia/Tokyo の開始日で絞る。
    開始時刻を解釈できないセッションは除外せず対象日に含める（無音の欠落より
    重複のほうが害が小さい）。
    """
    from_str = (target_day - timedelta(days=1)).isoformat()
    to_str = (target_day + timedelta(days=1)).isoformat()
    sessions: list[dict] = []
    offset = 0
    max_offset = LIST_PAGE_SIZE * 100  # サーバーが offset を無視した場合の無限ループ防止
    while True:
        if offset >= max_offset:
            raise RuntimeError(f"list_sessions pagination exceeded {max_offset} items — server ignoring offset?")
        data = await client.call_tool_json(
            "list_sessions",
            {"from": from_str, "to": to_str, "limit": LIST_PAGE_SIZE, "offset": offset},
        )
        if not isinstance(data, dict) or "sessions" not in data:
            # "sessions" キー欠落を0件成功と誤認すると空マークでデータを永久喪失する
            raise RuntimeError(f"list_sessions returned unexpected shape: {str(data)[:200]}")
        page = data["sessions"]
        if not isinstance(page, list):
            # {} や null を「0件」に型強制しない — 空マーク確定はリスト型の [] のみ
            raise RuntimeError(f"list_sessions.sessions is not a list: {type(page).__name__}")
        for s in page:
            if not isinstance(s, dict):
                # 非 dict 要素を黙って捨てると [None] 等が「0件成功」に化ける
                raise RuntimeError(f"list_sessions returned non-dict session: {s!r}")
        sessions.extend(page)
        if len(page) < LIST_PAGE_SIZE:
            break
        offset += LIST_PAGE_SIZE
        await asyncio.sleep(LIST_PAGE_INTERVAL_SEC)

    selected = [s for s in sessions if _session_date(s) in (target_day, None)]
    # ISO文字列の辞書順はオフセット混在(+09:00とZ等)で狂うため、パース済み時刻で並べる。
    # 日付判定(_session_date)と同じく start_time 別名にもフォールバックする
    epoch = datetime.fromtimestamp(0, tz=timezone.utc)
    selected.sort(key=lambda s: _parse_iso(s.get("started_at") or s.get("start_time")) or epoch)
    return selected


def _transcript_uri(session: dict) -> str:
    """セッション ID から Transcript URI を導出する。生 UUID にも対応。"""
    session_id = str(session.get("id") or "")
    if session_id.startswith("mori://session/"):
        return session_id.replace("mori://session/", "mori://transcript/session/", 1)
    if session_id.startswith("mori://transcript/"):
        return session_id
    return f"mori://transcript/session/{session_id}"


async def fetch_transcript(client: MoriClient, session: dict) -> dict:
    """1セッションの Transcript を取得する。想定外のレスポンス形状はエラー。"""
    uri = _transcript_uri(session)
    data = await client.call_tool_json("fetch", {"uri": uri})
    if isinstance(data, dict):
        transcript = (data.get("object") or {}).get("transcript")
        if isinstance(transcript, dict):
            return transcript
    raise RuntimeError(f"fetch({uri}) returned unexpected shape (no object.transcript)")


def _atomic_write(path: str, content: str) -> None:
    """一時ファイル経由で書き込み、途中クラッシュでも壊れたファイルを残さない。

    tmp 名に PID を含め、手動実行と cron の同時書き込みでも衝突しない。
    """
    tmp_path = f"{path}.tmp{os.getpid()}"
    try:
        # 作成時点から 0600（chmod 前の一瞬でも他ユーザーに読ませない）
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


def _mark_verified(path: str) -> None:
    """内容を書き換えずに保持した場合も「いま取得して確認した」ことを更新時刻に残す。

    更新時刻は find_unsettled_dates が「最後に取得した日」として使う。
    """
    os.utime(path, None)


class Outcome(enum.Enum):
    """取得に成功した日の結果。"""

    SAVED = "saved"  # 新しい内容を保存した
    EMPTY = "empty"  # 録音なし（空マークを書いた）
    KEPT = "kept"  # 取得はできたが、手元より小さい（または空）だったので既存を残した


@dataclasses.dataclass
class RunTally:
    """1回の実行で、日ごとの結果がどうだったかの内訳（実行の最後に要約として出す）。

    KEPT の終了コードは保存成功と同じ 0 なので、ここで分けて数えないと保存と見分けがつかない。
    1日につき結果は1つ（日付で持ち、後勝ち）。再試行や取り直しで同じ日を二度数えない。
    失敗で終わった日は入らない（download_with_retry が取り除く）。
    """

    outcomes: dict[date, Outcome] = dataclasses.field(default_factory=dict)

    def record(self, target_day: date, outcome: Outcome) -> None:
        self.outcomes[target_day] = outcome

    def discard(self, target_day: date) -> None:
        self.outcomes.pop(target_day, None)

    def days(self, outcome: Outcome) -> list[date]:
        return sorted(d for d, o in self.outcomes.items() if o is outcome)

    @property
    def saved(self) -> list[date]:
        return self.days(Outcome.SAVED)

    @property
    def empty(self) -> list[date]:
        return self.days(Outcome.EMPTY)

    @property
    def kept(self) -> list[date]:
        return self.days(Outcome.KEPT)


async def download_single_date(target_day: date, data_dir: str, tally: RunTally | None = None) -> int:
    """指定日の全セッションの Transcript を取得して1ファイルに保存する。

    tally を渡すと、成功した日の内訳（保存・録音なし・保持）を記録する。

    Returns:
        0 = データあり保存成功
        1 = API エラー（ファイル変更なし・次回再試行）
        2 = 全取得が成功しデータなし — セッション0件または全セッション本文空（空ファイルでスキップマーク）
        77 = 認証が失効（ファイル変更なし・利用者が --login するまで直らない）
    """
    out_path = os.path.join(data_dir, f"{FILE_PREFIX}{target_day.isoformat()}.txt")
    print(f"Fetching mori sessions for {target_day} (Asia/Tokyo) ...")

    try:
        # 長時間バックフィルでもアクセストークン(1時間有効)が切れないよう随時更新
        await refresh_if_stale()
        async with MoriClient(interactive=False) as client:
            sessions = await list_sessions_for_date(client, target_day)
            if not sessions:
                if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                    # 再取得で0件になっても、既存の実データを空マークで潰さない
                    print(f"  → {target_day}: サーバーは0件だが既存データがあるため保持します。", file=sys.stderr)
                    _mark_verified(out_path)
                    _tally(tally, Outcome.KEPT, target_day)
                    return 0
                print(f"  → {target_day}: セッションはありませんでした。")
                _atomic_write(out_path, "")
                _tally(tally, Outcome.EMPTY, target_day)
                return 2
            texts: list[str] = []
            for i, session in enumerate(sessions):
                if not session.get("id"):
                    # id が無ければ取得不能。スキップして成功扱いにすると
                    # 取れなかったデータを「処理済み」として隠蔽するため失敗にする
                    raise RuntimeError(f"session without id: {session.get('title')!r}")
                title = session.get("title") or ""
                # レート制限の7秒待機で数分かかる日もあるため、無出力に見えないよう進捗を出す
                print(f"  セッション {i + 1}/{len(sessions)} を取得中...")
                transcript = await fetch_transcript(client, session)
                text = transcript_to_text(transcript, title=title)
                if text.strip():
                    texts.append(text)
                if i < len(sessions) - 1:
                    await asyncio.sleep(TRANSCRIPT_FETCH_INTERVAL_SEC)

            # 書き込みはコンテキスト内で行う。__aexit__ の失敗(cancel scope 等)で
            # 取得済みの本文を捨てないため
            result = "\n\n---\n\n".join(texts)
            if not result.strip():
                # ここに到達した時点で全 fetch は成功している。
                # 全セッションが正当に本文空だった日として、スキップマークを作る。
                if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                    print(f"  → {target_day}: サーバーは本文なしだが既存データがあるため保持します。", file=sys.stderr)
                    _mark_verified(out_path)
                    _tally(tally, Outcome.KEPT, target_day)
                    return 0
                print(f"  → {target_day}: セッション {len(sessions)} 件、いずれも本文なし。空マークを作成します。")
                _atomic_write(out_path, "")
                _tally(tally, Outcome.EMPTY, target_day)
                return 2

            # 再取得で内容が既存より縮む場合は上書きしない（文字起こしは追記される
            # 一方で、部分的な取得成功が既存の完全なデータを縮小させる事故を防ぐ）
            new_size = len(result.encode("utf-8"))
            if os.path.exists(out_path) and os.path.getsize(out_path) > new_size:
                print(
                    f"  → {target_day}: 新規取得 {new_size}B が既存 {os.path.getsize(out_path)}B より小さいため保持します。",
                    file=sys.stderr,
                )
                _mark_verified(out_path)
                _tally(tally, Outcome.KEPT, target_day)
                return 0

            _atomic_write(out_path, result)
            print(f"  → 保存しました: {out_path}")
            _tally(tally, Outcome.SAVED, target_day)
            return 0
    except AuthRequiredError as e:
        print(f"  → 認証エラー: {e}", file=sys.stderr)
        return AUTH_EXIT
    except BaseExceptionGroup as eg:
        auth_err = _find_auth_error(eg)
        if auth_err:
            print(f"  → 認証エラー: {auth_err}", file=sys.stderr)
            return AUTH_EXIT
        print(f"  → API error for {target_day}: {eg!r}", file=sys.stderr)
        return 1
    except OSError as e:
        # ディスクフル・権限等の書き込み障害
        print(f"  → 書き込みエラー for {target_day}: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"  → API error for {target_day}: {type(e).__name__}: {e}", file=sys.stderr)
        return 1


def _tally(tally: RunTally | None, outcome: Outcome, target_day: date) -> None:
    if tally is not None:
        tally.record(target_day, outcome)


TRANSIENT_RETRY_WAIT_SEC = 15


async def download_with_retry(
    target_day: date, data_dir: str, retries: int = 2, wait_sec: float | None = None, tally: RunTally | None = None
) -> int:
    """download_single_date を一時障害時にバックオフ付きで再試行するラッパー。

    実運用でサーバー切断(ReadError/ConnectError 等)が散発することが確認されて
    おり、多くは時間を置いたリトライで成功する。失敗が残っても翌日の
    バックフィルで自動再試行されるため、 here での再試行は控えめでよい。
    認証失効（AUTH_EXIT）は待っても直らないので再試行しない。
    """
    wait = TRANSIENT_RETRY_WAIT_SEC if wait_sec is None else wait_sec
    rc = await _download_confirming_auth(target_day, data_dir, tally)
    attempts = 0
    while rc == 1 and attempts < retries:
        attempts += 1
        print(f"  → {target_day}: {wait}秒後に再試行します ({attempts}/{retries})")
        await asyncio.sleep(wait)
        rc = await _download_confirming_auth(target_day, data_dir, tally)
        wait *= 3  # バックオフ: 15秒 → 45秒
    if tally is not None and rc not in (0, 2):
        # 保存まで済んだ後に接続の後始末で失敗した等。失敗として数える日を、成功側にも残さない
        tally.discard(target_day)
    return rc


async def _download_confirming_auth(target_day: date, data_dir: str, tally: RunTally | None = None) -> int:
    """1回分の取得。認証エラーになった時は、本当に失効したかをトークンエンドポイントで確かめる。

    MCP セッション側の認証エラーは、リフレッシュトークンが生きていても起きる（SDK は 401 を受けると
    更新を試さず対話認証へ進むため。スリープ明けにアクセストークンだけが切れていた、等）。
    これを認証失効（AUTH_EXIT）として返すと、直る障害で利用者に再ログインを求めてしまう。

    - 更新が拒否された → 本当の失効。AUTH_EXIT
    - 更新できた → 取り直す（1回だけ）。それでも認証エラーなら AUTH_EXIT
      （取り直しの最中に長く止まっていた時は、一時障害として 1）
    - 確かめられなかった（通信断など）→ 一時障害として 1
    """
    rc = await download_single_date(target_day, data_dir, tally)
    if rc != AUTH_EXIT:
        return rc
    try:
        await ensure_fresh_token()
    except AuthRequiredError:
        return AUTH_EXIT
    except Exception as e:
        print(f"  → {target_day}: 認証状態を確かめられませんでした ({type(e).__name__}: {e})", file=sys.stderr)
        return 1
    print(f"  → {target_day}: トークンを更新できたので取り直します。")
    started = time.time()
    rc = await download_single_date(target_day, data_dir, tally)
    if rc == AUTH_EXIT and time.time() - started > REFRESH_MARGIN_SEC:
        # 取り直しの最中に長く止まっていた（再びスリープした等）。更新したトークンがその間に
        # 切れただけかもしれないので失効と決めつけず、次の再試行で確かめ直す
        return 1
    return rc


def saved_days(data_dir: str, before: date) -> list[date]:
    """data/ に保存済み（空マークを含む）の日付のうち、before より前のものを古い順に返す。"""
    try:
        names = os.listdir(data_dir)
    except OSError:
        return []
    days = []
    for name in names:
        if not (name.startswith(FILE_PREFIX) and name.endswith(".txt")):
            continue
        try:
            day = date.fromisoformat(name[len(FILE_PREFIX) : -len(".txt")])
        except ValueError:
            continue  # 日付として読めない名前は対象外
        if day < before:
            days.append(day)
    return sorted(days)


def default_backfill_start(data_dir: str, today: date, refetch_days: int, given_up: Iterable[date] = ()) -> date:
    """範囲指定なしのバックフィルの開始日。

    ふだんは直近 DEFAULT_DAYS_BACK 日。それより前に未取得の日が残っている時（長く止まっていた、
    回収の途中で失敗した日がある等）は、いちばん古い未取得の日から、確定前に取った分を取り直す
    日数ぶん遡った所まで広げる。

    - 見るのは「最新ファイルの日付」ではなく「残っている穴」。最新の日が1つ保存されただけで
      回収をやめてしまうと、回収中に失敗した日や、先に単日実行した時の古い穴が黙って捨てられる
    - 最初に保存した日より前へは遡らない（使い始める前の日を取りに行かない）
    - 遡るのは MAX_CATCHUP_DAYS 日まで。data/ が空の時は広げない（初回に大量取得しない）
    - given_up（何日も失敗し続けて自動の対象から外した日）は穴として数えない。数えると、
      取れない日が1つあるだけで、広げた範囲の実行を毎時いつまでも繰り返す
    """
    default_start = today - timedelta(days=DEFAULT_DAYS_BACK)
    saved = saved_days(data_dir, before=today)
    if not saved:
        return default_start
    oldest_allowed = max(saved[0], today - timedelta(days=MAX_CATCHUP_DAYS))
    if oldest_allowed >= default_start:
        return default_start
    skip = set(given_up)
    missing = [d for d in find_missing_dates(data_dir, oldest_allowed, today - timedelta(days=1)) if d not in skip]
    if not missing:
        return default_start
    return min(default_start, max(missing[0] - timedelta(days=refetch_days), oldest_allowed))


def carried_over_retries(ledger: RetryLedger, today: date, start: date) -> list[date]:
    """前の実行で失敗し、今回の範囲（start 以降）からは外れている日のうち、まだ自動で再試行する日。

    範囲内の日は plan_backfill が拾う。ここで拾うのは、長く止まっていた後の回収の途中で
    取り直しに失敗した古い日（ファイルはあるので「未取得」としては数えられない）。
    """
    oldest = today - timedelta(days=MAX_CATCHUP_DAYS)
    return [d for d in ledger.pending() if oldest <= d < start]


def plan_backfill(data_dir: str, start: date, end: date, refetch_days: int) -> tuple[list[date], list[date]]:
    """バックフィルの対象日を (未取得の日, 取得済みだが取り直す日) で返す。

    mori は文字起こし完了まで最大7日かかることがあるため、直近 refetch_days 日は取得済みでも
    再取得して、遅れて確定した発話を取り込む。加えて、確定前に取得したまま直近の窓から外れた日
    （長い電源断・認証失効の後など）も拾う。refetch_days が 0 なら取り直しはしない。
    """
    missing = find_missing_dates(data_dir, start, end)
    refetch: list[date] = []
    if refetch_days > 0:
        recent = [end - timedelta(days=n) for n in range(refetch_days) if end - timedelta(days=n) >= start]
        unsettled = find_unsettled_dates(data_dir, start, end, refetch_days)
        refetch = sorted(d for d in set(recent) | set(unsettled) if d not in missing)
    return missing, refetch


def find_missing_dates(data_dir: str, start_date: date, end_date: date) -> list[date]:
    """指定範囲内で、まだダウンロードされていない日付を返す。"""
    missing = []
    current = start_date
    while current <= end_date:
        path = os.path.join(data_dir, f"{FILE_PREFIX}{current.isoformat()}.txt")
        if not os.path.exists(path):
            missing.append(current)
        current += timedelta(days=1)
    return missing


def find_unsettled_dates(data_dir: str, start_date: date, end_date: date, settle_days: int) -> list[date]:
    """取得済みだが、最後の取得が「対象日 + settle_days 日」より前だった日付を返す。

    文字起こしは遅れて確定するため、それより前に取得したファイル（空マークを含む）は
    まだ確定内容とは限らない。「実行日から見て直近N日」だけを再取得する方式では、
    確定前に取得したあと N 日以上実行が成功しなかった日が二度と再取得されない
    （formal/RefetchSettle.tla の反例）。最後に取得した日はファイルの更新時刻で判定する。
    """
    unsettled = []
    current = start_date
    while current <= end_date:
        path = os.path.join(data_dir, f"{FILE_PREFIX}{current.isoformat()}.txt")
        try:
            fetched_on = datetime.fromtimestamp(os.path.getmtime(path), TIMEZONE).date()
        except OSError:
            fetched_on = None  # 未取得は find_missing_dates が拾う
        if fetched_on is not None and fetched_on < current + timedelta(days=settle_days):
            unsettled.append(current)
        current += timedelta(days=1)
    return unsettled


# ---------------------------------------------------------------------------
# 認証・デバッグ用サブコマンド
# ---------------------------------------------------------------------------


async def do_login() -> int:
    """ブラウザで OAuth 認証を行い、接続確認まで実施する。

    保存済みのクライアント登録とトークンは使わず、空の置き場（tokens.json.login-<pid>）で
    登録からやり直す。サーバー側で無効になった登録を使い回すと、--login をやり直しても同じ登録で
    認可に進んで失敗し続けるため（SDK は保存済みの登録があれば登録し直さない）。

    動いている tokens.json には、新しいトークンを受け取るまで触らない。途中で失敗・中断しても、
    プロセスごと落ちても（ターミナルを閉じた・電源断）、元の認証はそのまま残る。
    新しいトークンを受け取った後なら、その後の接続確認で失敗しても（例外・Ctrl-C）置き換える
    （認可をやり直させない。古い認証へ巻き戻さない）。受け取った直後にプロセスごと落ちた時は
    置き換えまで届かないが、その場合も元の認証は残り、--login をもう一度実行すれば済む。
    やり直すのは利用者が --login を実行した時だけで、定時実行は拒否されても登録を捨てない。
    """
    storage = FileTokenStorage()
    for leftover in glob.glob(glob.escape(storage.path) + ".login-*"):
        os.unlink(leftover)  # 前回の --login が途中で落ちた時の残り（実行ロック中なので他の実行のものではない）
    staging = FileTokenStorage(f"{storage.path}.login-{os.getpid()}")
    try:
        async with MoriClient(interactive=True, storage=staging) as client:
            tools = await client.session.list_tools()
            names = [t.name for t in tools.tools]
            print(f"認証成功。利用可能ツール: {', '.join(names)}")
    finally:
        # 例外や Ctrl-C で抜ける時もここを通る
        if staging.has_tokens():
            os.chmod(staging.path, 0o600)
            os.replace(staging.path, storage.path)
            storage._sync_dir()  # 置き換え直後に電源が落ちても、古い認証へ戻らないように
            print(f"トークン保存先: {storage.path}")
        elif os.path.exists(staging.path):
            os.unlink(staging.path)
    return 0


async def do_list_tools() -> int:
    """ツール一覧と入力スキーマを表示する（デバッグ用）。"""
    await ensure_fresh_token()
    async with MoriClient(interactive=False) as client:
        tools = await client.session.list_tools()
        for t in tools.tools:
            print(f"== {t.name} ==")
            print(f"  {t.description}")
            print(json.dumps(t.input_schema, ensure_ascii=False, indent=2))
    return 0


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def _refresh_or_exit() -> None:
    """実行冒頭のトークン更新。認証失効は即終了、一時障害は1回だけ再試行する。"""
    for attempt in (1, 2):
        try:
            asyncio.run(ensure_fresh_token())
            return
        except AuthRequiredError as e:
            print(f"認証エラー: {e}", file=sys.stderr)
            sys.exit(AUTH_EXIT)
        except Exception as e:
            if attempt == 2:
                print(f"トークン更新エラー: {type(e).__name__}: {e}", file=sys.stderr)
                sys.exit(1)
            print(
                f"トークン更新に失敗 ({type(e).__name__})。{TRANSIENT_RETRY_WAIT_SEC}秒後に再試行します...",
                file=sys.stderr,
            )
            time.sleep(TRANSIENT_RETRY_WAIT_SEC)


class _Parser(argparse.ArgumentParser):
    """引数エラーを exit 1 にする（argparse 既定の 2 は「データなし」契約値と衝突するため）。"""

    def error(self, message: str) -> None:  # type: ignore[override]
        self.print_usage(sys.stderr)
        print(f"エラー: {message}", file=sys.stderr)
        sys.exit(1)


def main() -> None:
    parser = _Parser(
        description="Mori MCP から会話トランスクリプトを取得（引数なしで過去30日の未取得日を自動バックフィル）",
        epilog=(
            "単日系(--date/--days-ago)とバックフィル系(--start-date/--end-date/--days-back/"
            "--refetch-recent)は排他。終了コード: 単日=0成功/1エラー/2データなし、"
            "バックフィル=0完了/1失敗、引数エラー=1、認証失効=77、他が実行中=75"
        ),
    )
    parser.add_argument("--login", action="store_true", help="初回 OAuth 認証（ブラウザが開く）")
    parser.add_argument("--list-tools", action="store_true", help="MCP ツール一覧とスキーマを表示")
    parser.add_argument("--status", action="store_true", help="動いているかを1画面で表示（通信なし・他の実行中でも見られる）")
    parser.add_argument("--date", type=str, help="取得する日付 (YYYY-MM-DD)")
    parser.add_argument("--days-ago", type=int, help="何日前のデータを取得するか (0=今日, 1=昨日)")
    parser.add_argument("--start-date", type=str, help="バックフィル開始日 (YYYY-MM-DD)")
    parser.add_argument("--end-date", type=str, help="バックフィル終了日 (YYYY-MM-DD、デフォルト: 昨日)")
    parser.add_argument("--days-back", type=int, default=None, help="バックフィル対象の過去日数 (デフォルト: 30)")
    parser.add_argument(
        "--refetch-recent",
        type=int,
        default=0,
        help="バックフィル後、直近N日を取得済みでも再取得して上書きする（文字起こし遅延の取り込み用）",
    )
    args = parser.parse_args()

    # 矛盾した引数・不正値は黙って無視せず exit 1 で拒否する。
    # exit 2 は「全取得成功でデータなし」の契約値なのでバリデーションには使わない。
    single_day_opts = args.date is not None or args.days_ago is not None
    backfill_opts = (
        args.start_date is not None
        or args.end_date is not None
        or args.days_back is not None
        or args.refetch_recent != 0
    )
    if args.status:
        if args.login or args.list_tools or single_day_opts or backfill_opts:
            print("エラー: --status は他のオプションと併用できません。", file=sys.stderr)
            sys.exit(1)
        # 表示だけなので、実行ロックの外で行う（長いバックフィルの最中でも見られる。トークンにも触れない）
        _print_status()
        sys.exit(0)
    if args.login and args.list_tools:
        print("エラー: --login と --list-tools は併用できません。", file=sys.stderr)
        sys.exit(1)
    if (args.login or args.list_tools) and (single_day_opts or backfill_opts):
        print("エラー: --login / --list-tools は取得オプションと併用できません。", file=sys.stderr)
        sys.exit(1)
    if args.date is not None and args.days_ago is not None:
        print("エラー: --date と --days-ago は併用できません。", file=sys.stderr)
        sys.exit(1)
    if single_day_opts and backfill_opts:
        print(
            "エラー: --date / --days-ago はバックフィル用オプション"
            "（--start-date / --end-date / --days-back / --refetch-recent）と併用できません。",
            file=sys.stderr,
        )
        sys.exit(1)
    if args.start_date is not None and args.days_back is not None:
        print("エラー: --start-date と --days-back は併用できません（--days-back が無視されるため）。", file=sys.stderr)
        sys.exit(1)
    if args.days_back is not None and args.days_back < 1:
        print("エラー: --days-back は 1 以上を指定してください。", file=sys.stderr)
        sys.exit(1)
    if args.refetch_recent < 0:
        print("エラー: --refetch-recent は 0 以上を指定してください。", file=sys.stderr)
        sys.exit(1)

    # ここから先はトークンと data/ を読み書きする。日次実行・他の手動実行と同じロックで直列化する
    # （同じリフレッシュトークンを2プロセスが送ると片方が invalid_grant になる: formal/TokenRefresh.tla）
    try:
        with runlock.held():
            _run(args)
    except runlock.RunLockBusy:
        print(
            "別の mori_fetch / run_mori_daily.sh が実行中のため、何もせず終了します。終わってから再実行してください。",
            file=sys.stderr,
        )
        sys.exit(runlock.SKIP_EXIT)


def _refetch_days_from_env() -> tuple[int | None, str | None, bool]:
    """環境変数で指定された再取得の日数・その説明・不正な値か（--status の表示用）。未指定なら (None, None, False)。"""
    raw = os.environ.get("MORI_REFETCH_DAYS")
    if not raw:  # 空文字はシェル側（${MORI_REFETCH_DAYS:-8}）でも未指定として扱われる
        return None, None, False
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        return DEFAULT_REFETCH_DAYS, (
            f"MORI_REFETCH_DAYS={raw!r} は不正な値です。このままでは定時実行が失敗します。"
            f"ここでは既定の {DEFAULT_REFETCH_DAYS} 日で表示しています"
        ), True
    return value, "環境変数 MORI_REFETCH_DAYS", False


def _print_status() -> None:
    # status_report は mori_fetch を読み込むので、循環を避けて使う時に読み込む
    import status_report

    refetch_days, refetch_note, refetch_warning = _refetch_days_from_env()
    status = status_report.collect(
        data_dir=DATA_DIR,
        logs_dir=LOGS_DIR,
        tokens_path=FileTokenStorage().path,
        today=_today_jst(),
        refetch_days=refetch_days,
        refetch_note=refetch_note,
        refetch_warning=refetch_warning,
    )
    print(status_report.render(status))


def _run(args: argparse.Namespace) -> None:
    """引数検証済みの本処理（実行ロック保持中に呼ばれる）。"""
    if args.login:
        try:
            sys.exit(asyncio.run(do_login()))
        except AuthRequiredError as e:
            print(f"認証エラー: {e}", file=sys.stderr)
            sys.exit(1)
        except OSError as e:
            print(
                f"エラー: 認証コールバックサーバーを起動できません ({e})。\n"
                f"ポート {CALLBACK_PORT} を使用中のプロセスがないか `lsof -i :{CALLBACK_PORT}` で確認し、"
                "再度 --login を実行してください。",
                file=sys.stderr,
            )
            sys.exit(1)
    if args.list_tools:
        try:
            sys.exit(asyncio.run(do_list_tools()))
        except (AuthRequiredError, BaseExceptionGroup) as e:
            # MCP セッション内の認証エラーは ExceptionGroup に包まれて出てくる
            auth_err = _find_auth_error(e)
            if auth_err is None:
                raise
            print(f"認証エラー: {auth_err}", file=sys.stderr)
            sys.exit(AUTH_EXIT)

    os.makedirs(DATA_DIR, exist_ok=True)
    today = _today_jst()

    if args.date is not None:
        try:
            target = date.fromisoformat(args.date)
        except ValueError:
            print("エラー: 日付は YYYY-MM-DD 形式で指定してください。", file=sys.stderr)
            sys.exit(1)
        _refresh_or_exit()
        sys.exit(asyncio.run(download_with_retry(target, DATA_DIR)))

    if args.days_ago is not None:
        if args.days_ago < 0:
            print("エラー: --days-ago は 0 以上を指定してください。", file=sys.stderr)
            sys.exit(1)
        target = today - timedelta(days=args.days_ago)
        _refresh_or_exit()
        sys.exit(asyncio.run(download_with_retry(target, DATA_DIR)))

    # デフォルト: 未取得日の自動バックフィル（当日は対象外 — 記録が確定していないため）
    days_back = args.days_back if args.days_back is not None else DEFAULT_DAYS_BACK
    try:
        start = date.fromisoformat(args.start_date) if args.start_date is not None else today - timedelta(days=days_back)
        end = date.fromisoformat(args.end_date) if args.end_date is not None else today - timedelta(days=1)
    except ValueError:
        print("エラー: 日付は YYYY-MM-DD 形式で指定してください。", file=sys.stderr)
        sys.exit(1)
    ledger = RetryLedger(DATA_DIR)
    is_default_range = args.start_date is None and args.days_back is None and args.end_date is None
    if is_default_range:
        # 範囲を何も指定していない時だけ、古い穴の回収に広げる（指定した時は指定どおりの範囲だけを見る）
        widened = default_backfill_start(DATA_DIR, today, args.refetch_recent, ledger.given_up())
        if widened < start:
            print(f"{DEFAULT_DAYS_BACK} 日より前に未取得の日があるため、{widened} まで遡って回収します。")
            start = widened
    if end >= today:
        print(
            f"エラー: --end-date に当日以降 ({end}) は指定できません。"
            "当日の記録は未確定のため、バックフィルは昨日までを対象とします。",
            file=sys.stderr,
        )
        sys.exit(1)
    if start > end:
        print(f"エラー: 開始日 {start} が終了日 {end} より後です。範囲を確認してください。", file=sys.stderr)
        sys.exit(1)

    missing, refetch = plan_backfill(DATA_DIR, start, end, args.refetch_recent)
    # 前の実行で取り直しに失敗した古い日（範囲の外）も、範囲指定なしの実行では取りに行く
    carried = carried_over_retries(ledger, today, start) if is_default_range else []
    refetch = sorted(set(refetch) | set(carried))
    targets = sorted(set(missing) | set(refetch))
    if not targets:
        print(f"{start} から {end} までの全日付が処理済みです（空マーク含む）。")
        return

    _refresh_or_exit()
    print(f"=== mori 自動ダウンロード開始: 未取得 {len(missing)} 件 / 再取得 {len(refetch)} 件 ===")
    failed: list[date] = []
    tally = RunTally()
    started = time.time()
    for i, target in enumerate(targets, 1):
        print(f"\n[{i}/{len(targets)}] {target} を処理中...")
        rc = asyncio.run(download_with_retry(target, DATA_DIR, tally=tally))
        if rc == AUTH_EXIT:
            # 残りの日も同じ理由で失敗するだけなので回さない（レート制限の待ち時間も無駄になる）
            undone = len(targets) - i + 1
            print(f"認証が失効しているため、{target} 以降の {undone} 日分を中断します。", file=sys.stderr)
            if failed:
                print(f"それまでに失敗した日付: {', '.join(str(d) for d in failed)}", file=sys.stderr)
            _print_summary(tally, failed, started, undone=undone)
            ledger.save()
            sys.exit(AUTH_EXIT)
        if rc == 1:
            failed.append(target)
            ledger.record_failure(target, today)
        else:
            ledger.record_success(target)
        if i < len(targets):
            time.sleep(BACKFILL_DAY_INTERVAL_SEC)

    ledger.save()
    _print_summary(tally, failed, started)
    if failed:
        print(f"失敗した日付: {', '.join(str(d) for d in failed)}", file=sys.stderr)
        sys.exit(1)


def _print_summary(tally: RunTally, failed: list[date], started: float, undone: int = 0) -> None:
    """実行の要約を1行で出す。ログの行を数えなくても、何日分どうなったかが分かるようにする。"""
    minutes = max(0, round((time.time() - started) / 60))
    head = "中断" if undone else "完了"
    undone_part = f" / 未処理 {undone} 日" if undone else ""
    print(
        f"\n=== {head}: 保存 {len(tally.saved)} 日 / 録音なし {len(tally.empty)} 日 / 保持 {len(tally.kept)} 日"
        f" / 失敗 {len(failed)} 日{undone_part} / 所要 {minutes} 分 ==="
    )
    if tally.kept:
        print(
            f"保持した日付: {', '.join(str(d) for d in tally.kept)}"
            "（サーバーの内容が手元より小さかったため、既存のファイルを残しました。"
            "サーバー側を正として取り込み直す時は、そのファイルを別の場所へ退避してから --date で取得してください）"
        )


if __name__ == "__main__":
    main()

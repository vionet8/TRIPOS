# -*- coding: utf-8 -*-
"""
storage.py
Redis（Upstash）/ ファイル のどちらでも動くストレージ抽象レイヤー

- ローカル開発: Upstash の環境変数がなければローカルのJSONファイルを使う。
- 本番（Render / Fly.io）: 必ず Redis を使う。Redis に繋がらない時は例外
  （StorageUnavailableError）を投げ、ファイルには絶対にフォールバックしない。

  理由: Render の無料プランのディスクは再起動・スリープのたびに消える。
  以前は Redis 失敗時に黙ってファイルへ書いていたため、Upstash の無料DBが
  無操作でアーカイブされると、登録データが次の再起動で消えていた。
  さらに読み込み失敗時に空辞書を返すと、呼び出し側が「空 + 1件」で
  キー全体を上書きし、既存の登録をすべて消してしまう危険があった。
  （同じ問題を recipick で修正した版をそのまま移植）
"""
import os
import json
import time
import logging
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger(__name__)

_redis = None
_redis_fail_until = 0.0     # この時刻（epoch秒）までは再接続を試みない
_RETRY_INTERVAL_SEC = 30    # 接続失敗後、次に再接続を試すまでの秒数
_DATA_DIR = Path(__file__).parent / "data"

# Fly.io 上では FLY_APP_NAME、Render 上では RENDER が自動で設定される。
# どちらもディスクは再起動のたびに消えるので、本番扱いにする。
# STORAGE_REQUIRE_REDIS=1 で他の環境でも本番扱いにできる。
_REQUIRE_REDIS = (
    bool(os.environ.get("FLY_APP_NAME"))
    or bool(os.environ.get("RENDER"))
    or os.environ.get("STORAGE_REQUIRE_REDIS") == "1"
)

# 障害通知（main.py から管理者LINE通知関数を登録する）
_failure_notifier: Optional[Callable[[str], None]] = None
_last_notified_at = 0.0
_NOTIFY_INTERVAL_SEC = 60 * 60  # 同じプロセスからの通知は1時間に1回まで


class StorageUnavailableError(RuntimeError):
    """本番環境で Redis に読み書きできない（データを守るため処理を止める）"""


def set_failure_notifier(fn: Callable[[str], None]):
    """Redis障害時に呼ぶ通知関数を登録する（管理者LINE通知など）"""
    global _failure_notifier
    _failure_notifier = fn


def _report_failure(message: str):
    global _last_notified_at
    logger.error(message)
    if _failure_notifier is None:
        return
    now = time.time()
    if now - _last_notified_at < _NOTIFY_INTERVAL_SEC:
        return
    _last_notified_at = now
    try:
        _failure_notifier(message)
    except Exception as e:
        logger.error(f"障害通知の送信に失敗: {e}")


def _get_redis():
    """Redisクライアントを返す。ローカル開発でRedisを使わない場合は None。
    本番で使えない場合は StorageUnavailableError を投げる。"""
    global _redis, _redis_fail_until
    if _redis is not None:
        return _redis

    url = os.environ.get("UPSTASH_REDIS_REST_URL")
    token = os.environ.get("UPSTASH_REDIS_REST_TOKEN")
    if not url or not token:
        if _REQUIRE_REDIS:
            msg = "⚠️ UPSTASH_REDIS_REST_URL / TOKEN が未設定です（本番ではデータを保存できません）"
            _report_failure(msg)
            raise StorageUnavailableError(msg)
        return None  # ローカル開発: ファイルストレージ

    if time.time() < _redis_fail_until:
        # 直前に接続失敗したばかり → 毎リクエストで待たされないよう少し間を空ける
        if _REQUIRE_REDIS:
            raise StorageUnavailableError("Redis に接続できません（再試行待ち）")
        return None

    try:
        from upstash_redis import Redis
        r = Redis(url=url, token=token)
        r.ping()  # 接続テスト
        _redis = r
        logger.info("✅ Upstash Redis に接続しました")
        return _redis
    except Exception as e:
        # 一度の失敗で永久にファイルへ切り替えない。少し待って再試行する。
        _redis_fail_until = time.time() + _RETRY_INTERVAL_SEC
        if _REQUIRE_REDIS:
            msg = (
                f"⚠️ Upstash Redis に接続できません: {type(e).__name__}: {e}\n"
                "無料DBが無操作でアーカイブされた可能性があります。"
                "Upstashのコンソールでデータベースの状態を確認してください。"
            )
            _report_failure(msg)
            raise StorageUnavailableError(msg) from e
        logger.warning(f"Redis 接続失敗（ローカルなのでファイルにフォールバック）: {e}")
        return None


def _redis_failed(op: str, key: str, e: Exception):
    """Redis の読み書き失敗時の処理。本番では例外を投げる。"""
    global _redis
    _redis = None  # 次回は接続からやり直す
    msg = f"⚠️ Redis {op}失敗 key={key}: {type(e).__name__}: {e}"
    if _REQUIRE_REDIS:
        _report_failure(msg)
        raise StorageUnavailableError(msg) from e
    logger.error(msg + "（ローカルなのでファイルにフォールバック）")


def load(key: str) -> dict:
    """キーに対応する辞書を返す。存在しなければ空辞書。
    本番で Redis が読めない時は空辞書を返さず例外を投げる（上書き事故防止）。"""
    r = _get_redis()
    if r is not None:
        try:
            val = r.get(key)
        except Exception as e:
            _redis_failed("load", key, e)
        else:
            if val is None:
                return {}
            if isinstance(val, str):
                return json.loads(val)
            if isinstance(val, dict):
                return val
            return {}

    # ---- ファイル（ローカル開発のみ）----
    _DATA_DIR.mkdir(exist_ok=True)
    path = _DATA_DIR / f"{key}.json"
    if not path.exists():
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def save(key: str, data: dict):
    """辞書をキーに保存する。"""
    r = _get_redis()
    if r is not None:
        try:
            r.set(key, json.dumps(data, ensure_ascii=False))
            return
        except Exception as e:
            _redis_failed("save", key, e)

    # ---- ファイル（ローカル開発のみ）----
    _DATA_DIR.mkdir(exist_ok=True)
    path = _DATA_DIR / f"{key}.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def user_key(user_id: str, key: str) -> str:
    """ユーザーごとの名前空間キーを生成"""
    return f"{key}_{user_id}"


def load_for_user(user_id: str, key: str) -> dict:
    return load(user_key(user_id, key))


def save_for_user(user_id: str, key: str, data: dict):
    save(user_key(user_id, key), data)


def ping() -> str:
    """Redis/ファイル接続状況を返す（デバッグ用）"""
    try:
        r = _get_redis()
    except StorageUnavailableError as e:
        return f"Redis NG: {e}"
    if r is not None:
        # 公開エンドポイントから返るので、接続先URLは出さない
        return "Redis OK"
    return f"File storage: {_DATA_DIR}"

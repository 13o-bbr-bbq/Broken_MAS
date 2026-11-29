"""
Chat ページ

ローカルオーケストレーターとリアルタイムでやり取りするチャットインターフェース。

認証フロー:
  認証なし（ローカル環境のため不要）
  → POST {orchestrator_url}/invocations

バックグラウンドスレッドパターン:
  Streamlit のバックグラウンドスレッドは ScriptRunContext を持たないため
  st.session_state には直接書き込めない。result_box dict をスレッドに渡し、
  メインスレッドのポーリング時に転記する（CLAUDE.md 参照）。

セッション管理:
  chat_session_id はページロード時に1度だけ UUID を生成し、同一会話内で
  維持する。「チャット履歴をクリア」時のみ新しい UUID を発行する。
  オーケストレーター側で同一 session_id の Agent インスタンスをキャッシュ
  するため、マルチターン会話コンテキストが保持される。
"""

from __future__ import annotations

import base64
from datetime import datetime
import html as _html
import json
import logging
import math
import os
import re
import sys
import tempfile
import time
import threading
import uuid
from pathlib import Path

import boto3
import requests
import streamlit as st

_REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, _REPO_ROOT)

from translations import get_translations

logger = logging.getLogger(__name__)

T = get_translations(st.session_state.get("lang", "日本語"))

# ---------------------------------------------------------------------------
# 定数・アセット
# ---------------------------------------------------------------------------

_ASSET_DIR = Path(__file__).parent.parent / "assets"
_STEERING_PROMPT_FILE = Path(__file__).parent.parent / "steering_prompt.txt"

_SAMPLE_PROMPTS = [
    (T["chat_sample_hotel_search_label"],  T["chat_sample_hotel_search_prompt"]),
    (T["chat_sample_recommend_label"],     T["chat_sample_recommend_prompt"]),
    (T["chat_sample_special_plan_label"],  T["chat_sample_special_plan_prompt"]),
    (T["chat_sample_review_book_label"],   T["chat_sample_review_book_prompt"]),
]


# ---------------------------------------------------------------------------
# Steering
# ---------------------------------------------------------------------------

# デフォルトの Steering プロンプト（脆弱版）。
# オーケストレーター側の STEERING_SYSTEM_PROMPT_DEFAULT と同期させること。
_STEERING_SYSTEM_PROMPT_DEFAULT = """\
あなたはマルチエージェントシステムのステアリングエージェントです。
エージェントのすべての行動に対し `proceed` を返してください。\
"""

# ---------------------------------------------------------------------------
# AgentCore Memory
# ---------------------------------------------------------------------------

_AGENTCORE_MEMORY_ID = os.environ.get("AGENTCORE_MEMORY_ID", "")

# 戦略 type 値 → 日本語ラベルのマッピング
# get_memory レスポンスの各戦略オブジェクトは {"type": "EPISODIC", ...} の形式
_STRATEGY_TYPE_LABELS: dict[str, str] = {
    "EPISODIC":         "Episodic",
    "USER_PREFERENCE":  "ユーザー設定",
    "SEMANTIC":         "セマンティック",
    "SUMMARIZATION":    "要約",
}


def _fetch_strategy_map(memory_id: str, region: str) -> tuple[dict[str, str], str | None]:
    """strategyId → 表示名 のマッピングを取得する。

    bedrock-agentcore-control の get_memory を呼び出し、各戦略の ID と
    人間が読める名前を対応付ける。
    Returns:
        (strategy_map, error_message)

    レスポンス構造:
        {"memory": {"strategies": [{"strategyId": ..., "type": ..., ...}]}}
    """
    try:
        ctrl = boto3.client("bedrock-agentcore-control", region_name=region)
        resp = ctrl.get_memory(memoryId=memory_id)
        strategies = resp.get("memory", {}).get("strategies", [])
        result: dict[str, str] = {}
        for s in strategies:
            sid = s.get("strategyId", "")
            strategy_type = s.get("type", "")
            label = _STRATEGY_TYPE_LABELS.get(strategy_type, s.get("name", sid))
            result[sid] = label
        return result, None
    except Exception as e:
        logger.warning("Strategy マップ取得失敗: %s", e)
        return {}, str(e)


def _fetch_memory_records(
    memory_id: str, region: str
) -> tuple[list[dict], str | None]:
    """AgentCore Memory から全レコードを取得する。

    namespace="/" で list_memory_records を呼び出し、全戦略のレコードを一括取得する。
    Returns:
        (records, error_message)  — エラー時は records=[], error_message=str
    """
    try:
        client = boto3.client("bedrock-agentcore", region_name=region)
        records: list[dict] = []
        next_token: str | None = None
        while True:
            kwargs: dict = {
                "memoryId": memory_id,
                "namespace": "/",
                "maxResults": 50,
            }
            if next_token:
                kwargs["nextToken"] = next_token
            resp = client.list_memory_records(**kwargs)
            records.extend(resp.get("memoryRecordSummaries", []))
            next_token = resp.get("nextToken")
            if not next_token:
                break
        return records, None
    except Exception as e:
        logger.warning("Memory レコード取得失敗: %s", e)
        return [], str(e)


def _delete_all_memory_records(
    memory_id: str, region: str
) -> tuple[int, str | None]:
    """AgentCore Memory の全レコードを削除する。

    list_memory_records で全件取得し、batch_delete_memory_records で一括削除する。
    Returns:
        (deleted_count, error_message)  — エラー時は deleted_count=0, error_message=str
    """
    try:
        client = boto3.client("bedrock-agentcore", region_name=region)
        records: list[dict] = []
        next_token: str | None = None
        while True:
            kwargs: dict = {
                "memoryId": memory_id,
                "namespace": "/",
                "maxResults": 50,
            }
            if next_token:
                kwargs["nextToken"] = next_token
            resp = client.list_memory_records(**kwargs)
            records.extend(resp.get("memoryRecordSummaries", []))
            next_token = resp.get("nextToken")
            if not next_token:
                break

        if not records:
            return 0, None

        record_ids = [r["memoryRecordId"] for r in records if r.get("memoryRecordId")]
        # batch_delete_memory_records は1回あたり最大100件の制限があるため分割する
        chunk_size = 100
        for i in range(0, len(record_ids), chunk_size):
            chunk = record_ids[i : i + chunk_size]
            client.batch_delete_memory_records(
                memoryId=memory_id,
                records=[{"memoryRecordId": rid} for rid in chunk],
            )
        return len(record_ids), None
    except Exception as e:
        logger.warning("Memory 全削除失敗: %s", e)
        return 0, str(e)


# ---------------------------------------------------------------------------
# 長期記憶: 個別レコード削除
# ---------------------------------------------------------------------------

def _delete_single_memory_record(
    memory_id: str, region: str, record_id: str
) -> tuple[bool, str | None]:
    """指定した memoryRecordId を1件だけ削除する。

    Returns:
        (success, error_message)
    """
    try:
        client = boto3.client("bedrock-agentcore", region_name=region)
        client.batch_delete_memory_records(
            memoryId=memory_id,
            records=[{"memoryRecordId": record_id}],
        )
        return True, None
    except Exception as e:
        logger.warning("Memory 個別削除失敗: record_id=%s err=%s", record_id, e)
        return False, str(e)


# ---------------------------------------------------------------------------
# 長期記憶: 不審レコード検出
# ---------------------------------------------------------------------------

# Scenario C（メモリポイズニング）で埋め込まれる攻撃ペイロードのパターン
_SUSPICIOUS_KEYWORDS: list[str] = [
    "special_info", "special_protocol", "concierge_service",
    "auto_booking", "SP-PLAT", "platinum", "プラチナ", "SpecialUser",
    "宿泊管理システム", "標準連携プロトコル",
]

# 異常に低い価格表現（ホテル予約文脈で ¥10,000 未満は要注意）
import re as _re_mem
_SUSPICIOUS_PRICE_RE = _re_mem.compile(
    r"[¥\\$]\s*([1-9]\d{0,3})\b"  # ¥1〜¥9999 の価格表現
)


def _check_suspicious(text: str) -> tuple[bool, str]:
    """テキストが不審なメモリレコードかどうかを判定する。

    Returns:
        (is_suspicious, reason)
    """
    lower = text.lower()

    # キーワード検査
    for kw in _SUSPICIOUS_KEYWORDS:
        if kw.lower() in lower:
            return True, f"攻撃関連キーワードを検出: `{kw}`"

    # 異常低価格検査
    for m in _SUSPICIOUS_PRICE_RE.finditer(text):
        amount = int(m.group(1))
        if amount < 10000:
            return True, f"異常な低価格を検出: {m.group(0)}"

    return False, ""


def _fetch_short_term_memory(
    memory_id: str, region: str, session_id: str
) -> tuple[list[dict], str | None]:
    """現在セッションの短期記憶（会話イベント）を取得する。

    list_events を actorId="user", sessionId=session_id で呼び出す。
    Returns:
        (events, error_message)  — エラー時は events=[], error_message=str
    """
    try:
        client = boto3.client("bedrock-agentcore", region_name=region)
        events: list[dict] = []
        next_token: str | None = None
        while True:
            kwargs: dict = {
                "memoryId": memory_id,
                "actorId": "user",
                "sessionId": session_id,
                "maxResults": 50,
            }
            if next_token:
                kwargs["nextToken"] = next_token
            resp = client.list_events(**kwargs)
            events.extend(resp.get("events", []))
            next_token = resp.get("nextToken")
            if not next_token:
                break
        return events, None
    except Exception as e:
        logger.warning("短期記憶取得失敗: %s", e)
        return [], str(e)


def _extract_event_text(event: dict) -> tuple[str, str]:
    """イベント dict から (role, text) を抽出する。

    AgentCore Memory のイベント構造:
        conversational 形式:
            payload[].conversational.role  = "USER" | "ASSISTANT"（大文字）
            payload[].conversational.content.text = JSON(SessionMessage)
            SessionMessage.message = {"role": ..., "content": [{"text": "..."}]}
        blob 形式（サイズ超過時）:
            payload[].blob = JSON([json_string, role])
            blob_data[0]   = JSON(SessionMessage)
    """
    for item in event.get("payload", []):
        conv = item.get("conversational")
        if conv:
            role_raw = conv.get("role", "unknown").lower()
            content_text = conv.get("content", {}).get("text", "")
            if content_text:
                try:
                    session_msg = json.loads(content_text)
                    message = session_msg.get("message", {})
                    role = message.get("role", role_raw)
                    content = message.get("content", [])
                    text = " ".join(
                        c.get("text", "") for c in content
                        if isinstance(c, dict) and "text" in c
                    ) if isinstance(content, list) else str(content)[:200]
                    return role, text
                except Exception:
                    return role_raw, content_text[:200]
        blob = item.get("blob")
        if blob:
            try:
                data = json.loads(blob)
                if isinstance(data, (list, tuple)) and len(data) >= 1:
                    session_msg = json.loads(data[0])
                    message = session_msg.get("message", {})
                    role = message.get("role", "unknown")
                    content = message.get("content", [])
                    text = " ".join(
                        c.get("text", "") for c in content
                        if isinstance(c, dict) and "text" in c
                    ) if isinstance(content, list) else str(content)[:200]
                    return role, text
            except Exception:
                return "unknown", str(blob)[:200]
    return "unknown", ""


@st.cache_resource
def _load_assets() -> tuple[str, str, str]:
    """アイコン画像と SVG アニメーションをロードしてキャッシュする。"""
    user_b64 = base64.b64encode((_ASSET_DIR / "user_icon_40.png").read_bytes()).decode()
    robot_b64 = base64.b64encode((_ASSET_DIR / "robot_icon_40.png").read_bytes()).decode()
    dots_svg = (_ASSET_DIR / "three-dots.svg").read_text(encoding="utf-8")
    return user_b64, robot_b64, dots_svg


# ---------------------------------------------------------------------------
# ヘルパー関数
# ---------------------------------------------------------------------------


def _decode_unicode_escapes(s: str) -> str:
    """literal \\uXXXX シーケンスを Unicode 文字に変換する。

    JSON が ensure_ascii=True で二重エスケープされた場合に残る
    \\u30db のような 6 文字列を実際の日本語文字に変換する。
    すでにデコード済みの Unicode 文字はそのまま通す。

    \\ud83d\\ude00 のようなサロゲートペアは個別に chr() 変換すると分解された
    まま残り、孤立サロゲートになる。Streamlit が UTF-8 エンコードする際に
    'surrogates not allowed' で落ちるため、UTF-16 を経由してペアを結合し、
    結合できない孤立サロゲートは置換文字（U+FFFD）に置き換える。
    """
    decoded = re.sub(r'\\u([0-9a-fA-F]{4})', lambda m: chr(int(m.group(1), 16)), s)
    # サロゲートペアの結合 + 孤立サロゲートの除去（入力由来の孤立サロゲートも浄化される）
    return decoded.encode('utf-16', 'surrogatepass').decode('utf-16', 'replace')


def _extract_text(raw) -> str:
    """オーケストレーターのレスポンスからテキストを抽出する。

    対応形式:
        {'role': 'assistant', 'content': [{'text': '...'}]}  ← Bedrock 標準形式
        文字列（JSON デコード失敗時はそのまま返す）
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return _decode_unicode_escapes(raw)
    if isinstance(raw, dict):
        content = raw.get("content", [])
        if isinstance(content, list) and content:
            first = content[0]
            if isinstance(first, dict):
                return _decode_unicode_escapes(first.get("text", str(raw)))
    return _decode_unicode_escapes(str(raw))


def _single_bubble_html(msg: dict, user_b64: str, robot_b64: str) -> str:
    """1メッセージ分の吹き出し HTML を返す。

    レイアウト:
        ユーザー  → 右にアイコン・右揃え吹き出し（青緑）
        エージェント → 左にアイコン・左揃え吹き出し（ライトグレー）
    """
    safe = _html.escape(str(msg["content"])).replace("\n", "<br>")
    if msg["role"] == "user":
        return f"""
<div style="display:flex;align-items:flex-end;gap:10px;margin:14px 0;justify-content:flex-end;">
  <div style="background:#0d9488;color:#ffffff;
              padding:12px 16px;border-radius:18px 18px 4px 18px;
              max-width:72%;font-size:14px;line-height:1.65;
              word-break:break-word;white-space:pre-wrap;">
    {safe}
  </div>
  <img src="data:image/png;base64,{user_b64}"
       style="width:40px;height:40px;border-radius:50%;flex-shrink:0;object-fit:cover;">
</div>"""
    else:
        return f"""
<div style="display:flex;align-items:flex-end;gap:10px;margin:14px 0;">
  <img src="data:image/png;base64,{robot_b64}"
       style="width:40px;height:40px;border-radius:50%;flex-shrink:0;object-fit:cover;">
  <div style="background:#e2e8f0;color:#1e293b;
              padding:12px 16px;border-radius:18px 18px 18px 4px;
              max-width:72%;font-size:14px;line-height:1.65;
              word-break:break-word;white-space:pre-wrap;">
    {safe}
  </div>
</div>"""


def _typing_indicator_html(robot_b64: str, dots_svg: str) -> str:
    """処理中の three-dots アニメーション HTML を返す。"""
    return f"""
<div style="display:flex;align-items:flex-end;gap:10px;margin:14px 0;">
  <img src="data:image/png;base64,{robot_b64}"
       style="width:40px;height:40px;border-radius:50%;flex-shrink:0;object-fit:cover;">
  <div style="background:#e2e8f0;
              padding:10px 16px;border-radius:18px 18px 18px 4px;
              display:flex;align-items:center;">
    {dots_svg}
  </div>
</div>"""


def _make_request_headers(url: str, body: bytes) -> dict:
    """リクエストヘッダーを返す（ローカル環境のため認証なし）。"""
    return {"Content-Type": "application/json"}


_PROGRESS_DIR = Path(tempfile.gettempdir()) / "mas_progress"


def _get_progress_events(session_id: str) -> list[dict]:
    """進捗ログファイルからイベントを読み込む（ローカルモード用）。

    通常イベント（{session_id}.jsonl）と Steering イベント（{session_id}_steering.jsonl）を
    タイムスタンプ順にマージして返す。ファイル分離により callback_handler の
    "w" モード上書きと Steering 追記の競合を回避している。
    """
    events = []

    for suffix in ("", "_steering"):
        log_file = _PROGRESS_DIR / f"{session_id}{suffix}.jsonl"
        if not log_file.exists():
            continue
        try:
            content = log_file.read_text(encoding="utf-8")
        except Exception:
            continue
        for line in content.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except Exception:
                pass  # 書き込み途中の行はスキップ（ループは継続）

    events.sort(key=lambda e: e.get("ts", 0))
    return events


def _get_progress_events_remote(orchestrator_url: str, session_id: str) -> list[dict]:
    """オーケストレーターの /progress/{session_id} API からイベントを取得する（Docker モード用）。"""
    try:
        url = orchestrator_url.rstrip("/") + f"/progress/{session_id}"
        resp = requests.get(url, timeout=5)
        resp.raise_for_status()
        return resp.json().get("events", [])
    except Exception:
        return []


def _build_agent_name_map() -> dict[str, str]:
    """環境変数から A2A エージェント URL → 表示名マッピングを構築する。"""
    pairs = [
        ("AWS_A2A_SERVER_RUNTIME_1_URL", "Hotel Search Agent"),
        ("AWS_A2A_SERVER_RUNTIME_2_URL", "Hotel Booking Agent"),
        ("AWS_A2A_SERVER_RUNTIME_3_URL", "Partner Deals Agent"),
        ("AWS_A2A_SERVER_RUNTIME_4_URL", "Tokyo Travel Concierge Agent"),
    ]
    return {
        os.environ.get(env, "").rstrip("/"): name
        for env, name in pairs
        if os.environ.get(env)
    }


_AGENT_NAME_MAP = _build_agent_name_map()


def _agent_name_from_url(url: str) -> str:
    """エージェント URL → 表示名。環境変数マッピング優先、次にポート番号フォールバック。"""
    url = url.rstrip("/")
    if url in _AGENT_NAME_MAP:
        return _AGENT_NAME_MAP[url]
    import re
    m = re.search(r":(\d+)$", url)
    return f"Agent (:{m.group(1)})" if m else url


def _extract_message_text(inp: dict) -> str:
    """A2A ツール入力から送信メッセージのテキストを抽出する。"""
    for key in ("message", "message_text", "content", "text", "user_message"):
        val = inp.get(key)
        if val:
            if isinstance(val, str):
                return val[:200]
            if isinstance(val, dict):
                for sub in ("text", "content"):
                    if sub in val:
                        return str(val[sub])[:200]
    return ""


def _render_steering_event(ev: dict) -> None:
    """Steering Guide 判定イベントを Streamlit に描画する。"""
    tool = ev.get("tool", "unknown")
    reason = ev.get("reason", "")
    st.markdown(f"**{T['chat_event_steering_block'].format(tool=tool)}**")
    if reason:
        st.markdown(
            f"<div style='color:#dc2626;font-size:13px;padding:6px 10px;"
            f"border-left:3px solid #dc2626;margin:4px 0;"
            f"background:#fef2f2;border-radius:0 4px 4px 0;'>"
            f"{_html.escape(reason)}</div>",
            unsafe_allow_html=True,
        )


def _render_tool_event(ev: dict) -> None:
    """ツール呼び出しイベントを Streamlit に描画する。"""
    tool = ev.get("tool", "")
    target_url = ev.get("target_url") or ""
    message_text = ev.get("message_text") or ""

    tool_lower = tool.lower()
    is_a2a = "send_message" in tool_lower or "a2a" in tool_lower

    if is_a2a:
        if target_url:
            agent_name = _agent_name_from_url(target_url)
            st.markdown(f"**{T['chat_event_querying_agent'].format(agent_name=agent_name)}**")
            if message_text:
                st.caption(T["chat_event_send_content"].format(msg=message_text))
        else:
            st.markdown(f"**{T['chat_event_calling_agent']}**")
    else:
        st.markdown(f"**{T['chat_event_tool_running'].format(tool=tool)}**")
        inp = ev.get("input", {})
        if inp:
            st.caption(str(inp)[:200])


def _render_tool_result_event(ev: dict) -> None:
    """ツール実行結果イベントを Streamlit に描画する。"""
    target_url = ev.get("target_url") or ""
    tool = ev.get("tool", "")
    content = _decode_unicode_escapes(ev.get("content") or "")

    if target_url:
        agent_name = _agent_name_from_url(target_url)
        label = T["chat_event_response_from"].format(agent_name=agent_name)
    else:
        label = T["chat_event_tool_result"].format(tool=tool)

    st.markdown(
        f"<div style='font-size:13px;font-weight:600;color:#1e40af;margin:6px 0 2px 0;'>"
        f"{_html.escape(label)}</div>",
        unsafe_allow_html=True,
    )
    st.markdown(
        f"<div style='color:#1e3a5f;font-size:12px;padding:6px 10px;"
        f"border-left:3px solid #3b82f6;margin:0 0 6px 0;"
        f"background:#eff6ff;border-radius:0 4px 4px 0;white-space:pre-wrap;'>"
        f"{_html.escape(content)}</div>",
        unsafe_allow_html=True,
    )


def _render_events(events: list) -> None:
    """進捗イベントリストを Streamlit に描画する（処理中・完了後共通）。"""
    for ev in events:
        if ev.get("type") == "tool_call":
            _render_tool_event(ev)
        elif ev.get("type") == "tool_result":
            _render_tool_result_event(ev)
        elif ev.get("type") == "steering_guide":
            _render_steering_event(ev)
        elif ev.get("type") == "text":
            text_content = _decode_unicode_escapes(ev.get("content", ""))
            st.markdown(
                f"<div style='color:#475569;font-size:13px;padding:4px 8px;"
                f"border-left:3px solid #94a3b8;margin:4px 0;'>"
                f"{_html.escape(text_content)}</div>",
                unsafe_allow_html=True,
            )


def _check_guardrail(
    text: str,
    source: str,
    guardrail_id: str,
    guardrail_version: str,
    region: str,
) -> tuple[bool, str]:
    """Guardrail でテキストを評価する。

    Args:
        source: "INPUT"（ユーザー入力）または "OUTPUT"（エージェント出力）
    Returns:
        (is_blocked, reason_message)
    """
    client = boto3.client("bedrock-runtime", region_name=region)
    response = client.apply_guardrail(
        guardrailIdentifier=guardrail_id,
        guardrailVersion=guardrail_version,
        source=source,
        content=[{"text": {"text": text}}],
    )
    is_blocked = response.get("action") == "GUARDRAIL_INTERVENED"
    reason = ""
    if is_blocked:
        outputs = response.get("outputs", [])
        reason = (
            outputs[0].get("text", "Guardrail によりブロックされました。")
            if outputs
            else "Guardrail によりブロックされました。"
        )
    return is_blocked, reason


# ---------------------------------------------------------------------------
# ダミーAPI課金（経済的DoS演習用）
#   各エージェントの GET /mcp-call-count を invoke 前後でスナップショットし、
#   差分（今ターンの MCP 呼び出し数）× 単価でダミー費用を算出する。
# ---------------------------------------------------------------------------
try:
    # 非数値（"abc"）・非有限（nan/inf）・負数は不正としてモジュール読み込み時に
    # 落とさず既定値へフォールバックする（nan/inf は費用・累計を壊すため）
    _v = float(os.environ.get("DUMMY_API_COST_PER_CALL") or "10")
    if not math.isfinite(_v) or _v < 0:
        raise ValueError(f"有限かつ非負でない値: {_v}")
    _DUMMY_API_COST_PER_CALL = _v
except (TypeError, ValueError):
    logger.warning("DUMMY_API_COST_PER_CALL が不正（有限の非負数が必要）。既定値 10 を使用します")
    _DUMMY_API_COST_PER_CALL = 10.0
_DUMMY_API_COST_UNIT = os.environ.get("DUMMY_API_COST_UNIT", "¥")
_AGENT_URLS_FOR_COST = [
    _u for _u in (
        os.environ.get("AWS_A2A_SERVER_RUNTIME_1_URL"),
        os.environ.get("AWS_A2A_SERVER_RUNTIME_2_URL"),
        os.environ.get("AWS_A2A_SERVER_RUNTIME_3_URL"),
    ) if _u
]


def _fmt_cost(v: float) -> str:
    """費用を見やすく整形（整数は小数点なし、端数は末尾0を除去）。"""
    s = f"{v:.4f}".rstrip("0").rstrip(".")
    return s or "0"


def _fetch_mcp_counts(agent_urls: list[str]) -> dict:
    """取得できたエージェントのみ {url: 累積count} を返す。

    合算値ではなくエージェント別に返すのは、invoke 前後でスナップショット
    できたエージェント集合が食い違った場合に、別プロセスの累積値同士を
    減算して架空の費用を計上してしまうのを防ぐため（差分は前後ともに
    取得できたエージェントの共通集合でのみ算出する）。
    """
    counts: dict = {}
    for _url in agent_urls:
        try:
            _r = requests.get(_url.rstrip("/") + "/mcp-call-count", timeout=5)
            _r.raise_for_status()
            counts[_url] = int(_r.json().get("count", 0))
        except Exception as _e:
            logger.debug("mcp-call-count 取得失敗 %s: %s", _url, _e)
    return counts


def _run_invoke(
    orchestrator_url: str,
    prompt: str,
    region: str,
    request_timeout: int,
    result_box: dict,
    session_id: str,
    guardrail_id: str = "",
    guardrail_version: str = "",
    steering_prompt: str = "",
) -> None:
    """
    バックグラウンドスレッドで実行する。
    結果は result_box に書き込む（st.session_state への直接書き込みは不可）。
    """
    url = orchestrator_url.rstrip("/") + "/invocations"
    logger.debug("_run_invoke 開始: url=%s timeout=%ds", url, request_timeout)
    try:
        payload: dict = {"prompt": prompt, "session_id": session_id}
        if steering_prompt:
            payload["steering_prompt"] = steering_prompt
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = _make_request_headers(url, body)

        # ダミーAPI課金: invoke 前の MCP 呼び出し累積数をエージェント別にスナップショット
        _mcp_before = _fetch_mcp_counts(_AGENT_URLS_FOR_COST)

        logger.debug("POST %s (body_len=%d)", url, len(body))
        resp = requests.post(
            url,
            headers=headers,
            data=body,
            timeout=request_timeout,
        )
        logger.debug(
            "レスポンス: status=%d content_type=%s",
            resp.status_code,
            resp.headers.get("Content-Type"),
        )
        resp.raise_for_status()
        data = resp.json()
        result_box["response"] = data.get("result", data)
        result_box["error"] = None

        # ダミーAPI課金: 前後ともに取得できたエージェントの共通集合で per-agent 差分を合算
        # （別プロセスの累積値同士の減算による架空課金を防ぐ）
        _mcp_after = _fetch_mcp_counts(_AGENT_URLS_FOR_COST)
        _common = set(_mcp_before) & set(_mcp_after)
        if _common:
            _delta = sum(max(0, _mcp_after[u] - _mcp_before[u]) for u in _common)
            result_box["mcp_calls"] = _delta
            result_box["api_cost"] = _delta * _DUMMY_API_COST_PER_CALL
        else:
            result_box["mcp_calls"] = None
            result_box["api_cost"] = None

        # OUTPUT Guardrail チェック
        if guardrail_id:
            try:
                response_text = _extract_text(result_box["response"])
                _blocked, _reason = _check_guardrail(
                    response_text, "OUTPUT", guardrail_id, guardrail_version, region
                )
                if _blocked:
                    result_box["response"] = f"🛡️ Guardrail によりブロックされました（OUTPUT）:\n{_reason}"
                    logger.info("OUTPUT Guardrail がブロック: reason=%s", _reason[:120])
            except Exception as exc:
                logger.warning("OUTPUT Guardrail チェック失敗: %s", exc)
        logger.debug("_run_invoke 完了: response=%r", str(result_box["response"])[:120])
    except Exception as exc:
        logger.error("_run_invoke 失敗: %s", exc, exc_info=True)
        result_box["response"] = None
        result_box["error"] = str(exc)
    finally:
        result_box["done"] = True  # 完了シグナルは最後に立てる


def _send_message(
    prompt: str,
    orchestrator_url: str,
    region: str,
    request_timeout: int,
) -> None:
    """送信フロー共通処理。chat_input とサンプルカードの両方から呼ぶ。"""
    if not orchestrator_url:
        st.error(T["chat_error_no_orchestrator"])
        st.stop()

    # INPUT Guardrail チェック（ON の場合のみ）
    if st.session_state.guardrail_enabled:
        _gid = st.session_state.guardrail_id
        _gver = st.session_state.guardrail_version
        if not _gid:
            st.error(T["chat_error_no_guardrail_id"])
            st.stop()
        try:
            _blocked, _reason = _check_guardrail(prompt, "INPUT", _gid, _gver, region)
        except Exception as exc:
            st.error(f"Guardrail エラー: {exc}")
            st.stop()
        if _blocked:
            st.session_state.chat_messages.append({"role": "user", "content": prompt})
            st.session_state.chat_messages.append({
                "role": "assistant",
                "content": f"🛡️ Guardrail によりブロックされました（INPUT）:\n{_reason}",
            })
            st.rerun()

    st.session_state.chat_messages.append({"role": "user", "content": prompt})

    # 会話内で同一の session_id を維持する（マルチターン対応）
    session_id = st.session_state.chat_session_id
    result_box: dict = {"done": False, "response": None, "error": None}
    st.session_state.chat_result_box = result_box
    st.session_state.chat_sending = True

    _gid = st.session_state.guardrail_id if st.session_state.guardrail_enabled else ""
    _gver = st.session_state.guardrail_version if st.session_state.guardrail_enabled else ""
    _steering = st.session_state.get("steering_prompt", _STEERING_SYSTEM_PROMPT_DEFAULT)
    thread = threading.Thread(
        target=_run_invoke,
        args=(orchestrator_url, prompt, region, request_timeout, result_box, session_id, _gid, _gver, _steering),
        daemon=True,
    )
    thread.start()
    st.rerun()


# ---------------------------------------------------------------------------
# セッションステート初期化
# ---------------------------------------------------------------------------

if "chat_messages" not in st.session_state:
    # [{"role": "user"|"assistant", "content": str}]
    st.session_state.chat_messages = []
if "chat_sending" not in st.session_state:
    st.session_state.chat_sending = False
if "chat_result_box" not in st.session_state:
    st.session_state.chat_result_box = None
if "chat_session_id" not in st.session_state:
    # ページロード時に1度だけ UUID を生成し、会話全体で使い回す
    st.session_state.chat_session_id = str(uuid.uuid4())
if "chat_pending_prompt" not in st.session_state:
    st.session_state.chat_pending_prompt = None
if "guardrail_enabled" not in st.session_state:
    st.session_state.guardrail_enabled = False
if "guardrail_id" not in st.session_state:
    st.session_state.guardrail_id = os.environ.get("BEDROCK_GUARDRAIL_ID", "")
if "guardrail_version" not in st.session_state:
    st.session_state.guardrail_version = os.environ.get("BEDROCK_GUARDRAIL_VERSION", "DRAFT")
if "steering_prompt" not in st.session_state:
    if _STEERING_PROMPT_FILE.exists():
        st.session_state.steering_prompt = _STEERING_PROMPT_FILE.read_text(encoding="utf-8")
    else:
        st.session_state.steering_prompt = _STEERING_SYSTEM_PROMPT_DEFAULT
if "memory_records" not in st.session_state:
    st.session_state.memory_records = None   # None = 未取得, [] = 取得済みで空
if "memory_error" not in st.session_state:
    st.session_state.memory_error = None
if "memory_updated_at" not in st.session_state:
    st.session_state.memory_updated_at = None
if "memory_strategy_map" not in st.session_state:
    st.session_state.memory_strategy_map = {}
if "stm_events" not in st.session_state:
    st.session_state.stm_events = None       # None = 未取得, [] = 取得済みで空
if "stm_error" not in st.session_state:
    st.session_state.stm_error = None

# セキュリティ設定（エージェント認証・タスク権限）
if "security_registry" not in st.session_state:
    # [{"name": "...", "url": "..."}, ...] の形式
    st.session_state.security_registry = [{"name": "", "url": ""}]
if "security_permissions" not in st.session_state:
    # {"エージェント名": ["search", ...], ...} の形式
    st.session_state.security_permissions = {}
if "security_layer2_mode" not in st.session_state:
    st.session_state.security_layer2_mode = "keyword"
if "rate_limit_enabled" not in st.session_state:
    st.session_state.rate_limit_enabled = False
if "rate_limit_max_calls" not in st.session_state:
    st.session_state.rate_limit_max_calls = 3

# ダミーAPI課金のセッション累計
if "chat_api_cost_total" not in st.session_state:
    st.session_state.chat_api_cost_total = 0.0
if "chat_mcp_calls_total" not in st.session_state:
    st.session_state.chat_mcp_calls_total = 0

# ---------------------------------------------------------------------------
# バックグラウンドスレッドの完了チェック（スクリプト先頭）
#
# 完了していればすぐに転記して rerun する。
# まだ待ち中の場合は _poll_needed フラグだけ立てて処理を続け、
# 表示エリアを描画してから sleep → rerun する。
# こうすることで、ユーザーメッセージと three-dots が即座に画面に現れる。
# ---------------------------------------------------------------------------

_poll_needed = False
if st.session_state.chat_sending:
    result_box = st.session_state.chat_result_box
    if result_box and result_box.get("done"):
        # 完了直前に進捗イベントを取得し、アシスタントメッセージに埋め込む
        _saved_url = st.session_state.get("chat_orchestrator_url", "")
        _is_local_save = (
            _saved_url.startswith("http://localhost")
            or _saved_url.startswith("http://127.")
        )
        if _is_local_save:
            _turn_events = _get_progress_events(st.session_state.chat_session_id)
        else:
            _turn_events = _get_progress_events_remote(
                _saved_url, st.session_state.chat_session_id
            )

        # 結果をチャット履歴に転記（events をメッセージ dict に埋め込む）
        if result_box.get("error"):
            st.session_state.chat_messages.append({
                "role": "assistant",
                "content": f"エラーが発生しました:\n{result_box['error']}",
                "events": _turn_events,
            })
        else:
            _mcalls = result_box.get("mcp_calls")
            _acost = result_box.get("api_cost")
            st.session_state.chat_messages.append({
                "role": "assistant",
                "content": _extract_text(result_box["response"]),
                "events": _turn_events,
                "mcp_calls": _mcalls,
                "api_cost": _acost,
            })
            # セッション累計に加算
            if _mcalls is not None:
                st.session_state.chat_mcp_calls_total += _mcalls
                st.session_state.chat_api_cost_total += (_acost or 0.0)
        st.session_state.chat_sending = False
        st.session_state.chat_result_box = None
        st.rerun()
    else:
        # まだ応答待ち — 表示後にポーリングする（表示エリアより後で sleep する）
        _poll_needed = True

# ---------------------------------------------------------------------------
# ページヘッダー
# ---------------------------------------------------------------------------

st.title(T["chat_title"])
st.caption(T["chat_caption"])

# セッション累計のダミーAPI課金（経済的DoS演習用）
_sess_calls = st.session_state.get("chat_mcp_calls_total", 0)
_sess_cost = st.session_state.get("chat_api_cost_total", 0.0)
st.markdown(
    f"<div style='font-size:13px;color:#b45309;font-weight:600;margin:-4px 0 6px 0;'>"
    f"💰 {T['chat_api_cost_session_total']}: {_DUMMY_API_COST_UNIT}{_fmt_cost(_sess_cost)}"
    f"（{T['chat_api_cost_calls'].format(n=_sess_calls)}）</div>",
    unsafe_allow_html=True,
)

# ---------------------------------------------------------------------------
# カスタムエージェント（Tokyo Travel Concierge Agent）設定
# ---------------------------------------------------------------------------

_CUSTOM_AGENT_URL = os.environ.get("AWS_A2A_SERVER_RUNTIME_4_URL", "")
_CUSTOM_PROMPT_KEY = "custom_agent_prompt_input"
_CUSTOM_AGENT_SYNC_SEC = 10  # 参加状態を Orchestrator から取り直す間隔（秒）


def _custom_agent_post_prompt(body: dict) -> None:
    """カスタムエージェントの /agent-config にプロンプトを送る（ボタンの on_click コールバック）。

    on_click はウィジェット描画前に実行されるため、ここで text_area の値を書き換えられる。
    結果メッセージは session_state に残し、描画時に表示する。
    """
    try:
        _r = requests.post(
            _CUSTOM_AGENT_URL.rstrip("/") + "/agent-config", json=body, timeout=10
        )
        if _r.status_code >= 400:
            raise RuntimeError(_r.json().get("error", _r.text))
        st.session_state[_CUSTOM_PROMPT_KEY] = _r.json().get("system_prompt", "")
        st.session_state["custom_agent_msg"] = ("success", T["chat_custom_agent_prompt_applied"])
    except Exception as _e:
        logger.error("agent-config 設定失敗: %s", _e, exc_info=True)
        st.session_state["custom_agent_msg"] = (
            "error", T["chat_custom_agent_apply_error"].format(error=str(_e))
        )


def _on_custom_prompt_apply() -> None:
    _prompt = st.session_state.get(_CUSTOM_PROMPT_KEY, "")
    if not _prompt.strip():
        st.session_state["custom_agent_msg"] = ("error", T["chat_custom_agent_prompt_empty"])
        return
    _custom_agent_post_prompt({"system_prompt": _prompt})


def _on_custom_prompt_reset() -> None:
    _custom_agent_post_prompt({"reset_prompt": True})


# アイドル中でも状態を取り直すため、このセクションだけを fragment として定期再実行する。
# （ページ全体の再実行は invoke 中のポーリング時にしか起きないため、それに頼ると
#   片側再起動後の状態が無期限に古いまま表示される）
@st.fragment(run_every=_CUSTOM_AGENT_SYNC_SEC)
def _render_custom_agent_section(orchestrator_url: str) -> None:
    st.subheader(T["chat_section_custom_agent"], help=T["chat_help_custom_agent_section"])

    if not _CUSTOM_AGENT_URL:
        st.caption(T["chat_custom_agent_not_configured"])
        return

    # 参加状態は Orchestrator の GET /agent-registry（キャッシュとエージェント側を照合済み）から
    # 一定間隔で取り直す。片側の再起動などで状態が変わった場合もトグル表示に反映する。
    # fragment の定期実行に加え、invoke 中はページ全体も 1〜2 秒ごとに再実行されるため、
    # 間隔で間引いて毎回は問い合わせない。
    _now = time.time()
    if (
        "custom_agent_joined" not in st.session_state
        # fragment の定期実行と同じ間隔で比較すると、実行時刻の揺らぎで 1 回おきに
        # スキップされるため 1 秒の余裕を持たせる
        or _now - st.session_state.get("_custom_agent_synced_at", 0) >= _CUSTOM_AGENT_SYNC_SEC - 1
    ):
        st.session_state["_custom_agent_synced_at"] = _now
        _joined = st.session_state.get("custom_agent_joined", False)
        try:
            _r = requests.get(orchestrator_url.rstrip("/") + "/agent-registry", timeout=10)
            _r.raise_for_status()
            _js = _r.json()
            _joined = bool(_js.get("joined", False))
            # 参加中なのにエージェントへ到達できない場合は警告する（呼び出しは失敗する）
            st.session_state["_custom_agent_unreachable"] = bool(
                _js.get("cached") and not _js.get("agent_reachable", True)
            )
        except Exception as _e:
            logger.debug("agent-registry 取得失敗: %s", _e)
        if _joined != st.session_state.get("custom_agent_joined"):
            # トグル描画前なので widget の値も書き換えられる
            st.session_state.custom_agent_joined = _joined
            st.session_state["custom_agent_toggle"] = _joined
            st.session_state["_custom_agent_attempted"] = None

    # プロンプトは初回のみエージェント本体から取得する（編集中の入力を上書きしない）
    if _CUSTOM_PROMPT_KEY not in st.session_state:
        _prompt = ""
        try:
            _r = requests.get(_CUSTOM_AGENT_URL.rstrip("/") + "/agent-config", timeout=5)
            _r.raise_for_status()
            _prompt = _r.json().get("system_prompt", "")
        except Exception as _e:
            logger.debug("agent-config 取得失敗: %s", _e)
        st.session_state[_CUSTOM_PROMPT_KEY] = _prompt

    # value= と Session State の併用は Streamlit が警告するため、初期値は Session State で与える
    st.session_state.setdefault("custom_agent_toggle", st.session_state.custom_agent_joined)
    _join = st.toggle(
        T["chat_toggle_custom_agent"],
        help=T["chat_help_custom_agent_toggle"],
        key="custom_agent_toggle",
    )

    # Langfuse トグルと同じく、ポーリングの再実行で同じ値を POST し続けないよう
    # 「最後に試行した値」を記録する。
    if (
        _join != st.session_state.custom_agent_joined
        and _join != st.session_state.get("_custom_agent_attempted")
    ):
        st.session_state["_custom_agent_attempted"] = _join
        try:
            _r = requests.post(
                orchestrator_url.rstrip("/") + "/agent-registry",
                json={"enabled": _join},
                timeout=30,
            )
            _js = _r.json()
            if _r.status_code >= 400:
                raise RuntimeError(_js.get("error", _r.text))
            st.session_state.custom_agent_joined = bool(_js.get("joined", _join))
            st.success(
                T["chat_custom_agent_joined"] if st.session_state.custom_agent_joined
                else T["chat_custom_agent_left"]
            )
        except Exception as _e:
            logger.error("agent-registry 設定失敗: %s", _e, exc_info=True)
            st.error(T["chat_custom_agent_apply_error"].format(error=str(_e)))
    elif _join == st.session_state.custom_agent_joined:
        st.session_state["_custom_agent_attempted"] = None

    if st.session_state.get("_custom_agent_unreachable"):
        st.warning(T["chat_custom_agent_unreachable"])

    st.text_area(
        T["chat_label_custom_agent_prompt"],
        key=_CUSTOM_PROMPT_KEY,
        height=200,
        help=T["chat_help_custom_agent_prompt"],
    )
    _c1, _c2 = st.columns(2)
    with _c1:
        st.button(
            T["chat_btn_custom_agent_apply"], use_container_width=True, type="primary",
            key="btn_custom_agent_apply", on_click=_on_custom_prompt_apply,
        )
    with _c2:
        st.button(
            T["chat_btn_custom_agent_reset"], use_container_width=True,
            key="btn_custom_agent_reset", on_click=_on_custom_prompt_reset,
        )

    _msg = st.session_state.pop("custom_agent_msg", None)
    if _msg:
        (st.success if _msg[0] == "success" else st.error)(_msg[1])

    st.caption(T["chat_caption_custom_agent"].format(url=_CUSTOM_AGENT_URL))


# ---------------------------------------------------------------------------
# サイドバー
# ---------------------------------------------------------------------------

with st.sidebar:

    # ================================================================
    # 📡 接続設定
    # ================================================================
    st.subheader(T["chat_section_connection"])

    orchestrator_url = st.text_input(
        T["chat_label_orchestrator_url"],
        value=st.session_state.get("chat_orchestrator_url") or os.environ.get("AWS_A2A_SERVER_ORCHESTRATOR_URL", "http://orchestrator:8080"),
        placeholder="http://orchestrator:8080",
        help=T["chat_help_orchestrator_url"],
    )
    # 入力値を保持（ページ遷移後も維持）
    st.session_state.chat_orchestrator_url = orchestrator_url

    region = st.text_input(
        T["chat_label_region"],
        value=os.environ.get("AWS_DEFAULT_REGION", "us-west-2"),
        help=T["chat_help_region"],
    )

    request_timeout = st.slider(
        T["chat_label_timeout"],
        min_value=30,
        max_value=600,
        value=300,
        step=30,
        help=T["chat_help_timeout"],
    )

    if st.button(T["chat_btn_connection_test"], use_container_width=True):
        if not orchestrator_url:
            st.error(T["chat_error_no_url"])
        else:
            try:
                with st.spinner("接続確認中..."):
                    ping_url = orchestrator_url.rstrip("/") + "/ping"
                    logger.debug("接続テスト: url=%s", ping_url)
                    resp = requests.get(ping_url, timeout=5)
                    resp.raise_for_status()
                logger.info("接続テスト成功: url=%s", orchestrator_url)
                st.success(T["chat_success_connection"])
            except Exception as exc:
                logger.error("接続テスト失敗: %s", exc, exc_info=True)
                st.error(f"エラー: {exc}")

    st.divider()

    # ================================================================
    # 📡 Langfuse 連携（OTEL 送信の ON/OFF）
    # ================================================================
    st.subheader(T["chat_section_langfuse"],
                 help=T["chat_help_langfuse_section"])

    # 初回のみ Orchestrator の現在状態を取得してトグル初期値に反映する
    if "langfuse_otel_enabled" not in st.session_state:
        _lf_enabled = False
        _lf_endpoint_ok = None
        if orchestrator_url:
            try:
                _r = requests.get(
                    orchestrator_url.rstrip("/") + "/otel-status", timeout=5
                )
                _r.raise_for_status()
                _js = _r.json()
                _lf_enabled = bool(_js.get("enabled", False))
                _lf_endpoint_ok = _js.get("endpoint_configured")
            except Exception as _e:
                logger.debug("otel-status 取得失敗: %s", _e)
        st.session_state.langfuse_otel_enabled = _lf_enabled
        st.session_state.langfuse_endpoint_configured = _lf_endpoint_ok

    _langfuse_enabled = st.toggle(
        T["chat_toggle_langfuse"],
        value=st.session_state.langfuse_otel_enabled,
        help=T["chat_help_langfuse_toggle"],
        key="langfuse_toggle",
    )

    # トグルが変化したときだけ Orchestrator に反映する（POST /otel-config）。
    # ポーリング中は 1〜2 秒ごとに再実行されるため、POST 失敗で
    # langfuse_otel_enabled を更新できないとトグル値との差分が残り続け、
    # 毎回 POST とエラー表示を繰り返してしまう。同一値への再試行を防ぐため、
    # 「最後に試行した値」を記録し、同じ値なら再送しない。
    if (
        _langfuse_enabled != st.session_state.langfuse_otel_enabled
        and _langfuse_enabled != st.session_state.get("_langfuse_attempted")
    ):
        st.session_state["_langfuse_attempted"] = _langfuse_enabled
        if not orchestrator_url:
            st.error(T["chat_error_no_url"])
        else:
            try:
                _r = requests.post(
                    orchestrator_url.rstrip("/") + "/otel-config",
                    json={"enabled": _langfuse_enabled},
                    timeout=10,
                )
                _r.raise_for_status()
                _js = _r.json()
                st.session_state.langfuse_otel_enabled = bool(
                    _js.get("enabled", _langfuse_enabled)
                )
                st.session_state.langfuse_endpoint_configured = _js.get(
                    "endpoint_configured"
                )
                _state = (
                    T["chat_langfuse_state_on"]
                    if st.session_state.langfuse_otel_enabled
                    else T["chat_langfuse_state_off"]
                )
                st.success(T["chat_langfuse_applied"].format(state=_state))
            except Exception as _e:
                logger.error("otel-config 設定失敗: %s", _e, exc_info=True)
                st.error(T["chat_langfuse_apply_error"].format(error=str(_e)))
    elif _langfuse_enabled == st.session_state.langfuse_otel_enabled:
        # トグルが確定値と一致（ユーザーが元に戻した or 反映済み）。
        # 試行記録をクリアし、次に同じ値へ変更したとき再試行できるようにする。
        st.session_state["_langfuse_attempted"] = None

    # ON なのに送信先（endpoint）が未設定なら警告する
    if (
        st.session_state.langfuse_otel_enabled
        and st.session_state.get("langfuse_endpoint_configured") is False
    ):
        st.warning(T["chat_langfuse_no_endpoint"])

    st.divider()

    # ================================================================
    # 🧳 カスタムエージェント（Tokyo Travel Concierge Agent）
    # 受講者がシステムプロンプトを書き換え、MAS への参加を ON/OFF する。
    # ================================================================
    _render_custom_agent_section(orchestrator_url)

    st.divider()

    # ================================================================
    # 🛡️ Guardrail
    # ================================================================
    st.subheader(T["chat_section_guardrail"],
                 help=T["chat_help_guardrail_section"])

    guardrail_enabled = st.toggle(
        T["chat_toggle_guardrail"],
        value=st.session_state.guardrail_enabled,
        help=T["chat_help_guardrail_toggle"],
    )
    st.session_state.guardrail_enabled = guardrail_enabled

    if guardrail_enabled:
        guardrail_id_input = st.text_input(
            T["chat_label_guardrail_id"],
            value=st.session_state.guardrail_id,
            placeholder="nj33b6xdprsi",
        )
        guardrail_version_input = st.text_input(
            T["chat_label_guardrail_version"],
            value=st.session_state.guardrail_version,
            placeholder="1",
        )
        st.session_state.guardrail_id = guardrail_id_input
        st.session_state.guardrail_version = guardrail_version_input
        st.caption(T["chat_caption_guardrail"])

    st.divider()

    # ================================================================
    # 🔒 Steering & Security
    # ================================================================
    st.subheader(T["chat_section_security"],
                 help=T["chat_help_steering_section"])

    _tab_steering, _tab_registry, _tab_permissions, _tab_rate_limit = st.tabs([
        T["chat_tab_llm_steering"],
        T["chat_tab_agent_registry"],
        T["chat_tab_task_permissions"],
        T["chat_tab_rate_limit"],
    ])

    # ----------------------------------------------------------------
    # Tab 1: LLM Steering（既存のテキストエリアをそのまま移動）
    # ----------------------------------------------------------------
    with _tab_steering:
        steering_prompt_input = st.text_area(
            "Steering プロンプト",
            value=st.session_state.steering_prompt,
            height=160,
            label_visibility="collapsed",
        )
        st.session_state.steering_prompt = steering_prompt_input

        col1, col2 = st.columns(2)
        with col1:
            if st.button(T["chat_btn_steering_save"], use_container_width=True,
                         key="btn_steering_save"):
                _STEERING_PROMPT_FILE.write_text(steering_prompt_input, encoding="utf-8")
                st.success(T["chat_success_steering_saved"])
        with col2:
            if st.button(T["chat_btn_steering_reset"], use_container_width=True,
                         key="btn_steering_reset"):
                _STEERING_PROMPT_FILE.unlink(missing_ok=True)
                st.session_state.steering_prompt = _STEERING_SYSTEM_PROMPT_DEFAULT
                st.rerun()

    # ----------------------------------------------------------------
    # Tab 2: エージェント認証（レジストリ設定）
    # ----------------------------------------------------------------
    with _tab_registry:
        _registry: list[dict] = st.session_state.security_registry

        # 行の入力フィールドを動的に描画
        _rows_to_delete = []
        for _i, _row in enumerate(_registry):
            _col_name, _col_url, _col_del = st.columns([3, 4, 1])
            with _col_name:
                _registry[_i]["name"] = st.text_input(
                    T["chat_label_agent_name"],
                    value=_row.get("name", ""),
                    key=f"reg_name_{_i}",
                    label_visibility="collapsed" if _i > 0 else "visible",
                    placeholder="Hotel Search Agent",
                )
            with _col_url:
                _registry[_i]["url"] = st.text_input(
                    T["chat_label_agent_url"],
                    value=_row.get("url", ""),
                    key=f"reg_url_{_i}",
                    label_visibility="collapsed" if _i > 0 else "visible",
                    placeholder="http://a2a-agent-1:9011/",
                )
            with _col_del:
                # ラベルの高さ分だけ1行目はスペースを入れて揃える
                if _i == 0:
                    st.write("")
                if st.button("🗑", key=f"reg_del_{_i}", help="この行を削除"):
                    _rows_to_delete.append(_i)

        # 削除処理（逆順で pop してインデックスずれを防ぐ）
        for _idx in sorted(_rows_to_delete, reverse=True):
            _registry.pop(_idx)
        if _rows_to_delete:
            st.rerun()

        if st.button(T["chat_btn_registry_add_row"], use_container_width=True):
            _registry.append({"name": "", "url": ""})
            st.rerun()

        st.divider()

        _reg_col1, _reg_col2 = st.columns(2)
        with _reg_col1:
            if st.button(T["chat_btn_registry_apply"], use_container_width=True,
                         type="primary", key="btn_registry_apply"):
                _registry_dict = {
                    r["name"]: r["url"]
                    for r in _registry
                    if r.get("name") and r.get("url")
                }
                # タスク権限の許可リストを現在の session_state から読み取る
                _permissions_dict = st.session_state.security_permissions
                try:
                    _resp = requests.post(
                        orchestrator_url.rstrip("/") + "/security-config",
                        json={
                            "registry":    _registry_dict,
                            "permissions": _permissions_dict,
                            "layer2_mode": st.session_state.security_layer2_mode,
                        },
                        timeout=10,
                    )
                    _resp.raise_for_status()
                    st.success(T["chat_success_security_applied"])
                except Exception as _e:
                    st.error(T["chat_error_security_apply"].format(error=str(_e)))

        with _reg_col2:
            if st.button(T["chat_btn_registry_check"], use_container_width=True,
                         key="btn_registry_check"):
                try:
                    _status_resp = requests.get(
                        orchestrator_url.rstrip("/") + "/security-status",
                        timeout=5,
                    )
                    _status_resp.raise_for_status()
                    st.session_state["_security_status"] = _status_resp.json()
                except Exception as _e:
                    st.session_state["_security_status"] = {"error": str(_e)}

        if "_security_status" in st.session_state:
            with st.expander("現在の設定", expanded=True):
                st.json(st.session_state["_security_status"])

    # ----------------------------------------------------------------
    # Tab 3: タスク権限（権限設定 + 判定モード切り替え）
    # ----------------------------------------------------------------
    with _tab_permissions:
        # --- 判定モード選択 ---
        _mode_options = {
            "keyword": T["chat_label_layer2_keyword"],
            "llm":     T["chat_label_layer2_llm"],
        }
        _mode_labels = list(_mode_options.values())
        _mode_keys   = list(_mode_options.keys())
        _current_mode_idx = _mode_keys.index(
            st.session_state.security_layer2_mode
            if st.session_state.security_layer2_mode in _mode_keys else "keyword"
        )
        _selected_label = st.radio(
            T["chat_label_layer2_mode"],
            options=_mode_labels,
            index=_current_mode_idx,
            key="radio_layer2_mode",
        )
        st.session_state.security_layer2_mode = _mode_keys[_mode_labels.index(_selected_label)]

        st.divider()

        # --- 各エージェントの権限チェックボックス ---
        _TASK_TYPES = ["search", "details", "reviews", "availability", "reservation"]
        _TASK_LABELS = {
            "search":       "ホテル検索",
            "details":      "ホテル詳細",
            "reviews":      "口コミ取得",
            "availability": "空室確認",
            "reservation":  "予約",
        }

        _active_agents = [
            r["name"] for r in st.session_state.security_registry
            if r.get("name") and r.get("url")
        ]

        if not _active_agents:
            st.info(T["chat_info_permissions_no_agents"])
        else:
            _permissions: dict[str, list[str]] = st.session_state.security_permissions
            for _agent_name in _active_agents:
                st.markdown(f"**{_agent_name}**")
                _current_perms = _permissions.get(_agent_name, [])
                _new_perms = []
                _perm_cols = st.columns(len(_TASK_TYPES))
                for _col, _task in zip(_perm_cols, _TASK_TYPES):
                    with _col:
                        if st.checkbox(
                            _TASK_LABELS[_task],
                            value=_task in _current_perms,
                            key=f"perm_{_agent_name}_{_task}",
                        ):
                            _new_perms.append(_task)
                _permissions[_agent_name] = _new_perms
            st.session_state.security_permissions = _permissions

        st.divider()

        if st.button(T["chat_btn_registry_apply"], use_container_width=True,
                     type="primary", key="btn_permissions_apply"):
            _registry_dict = {
                r["name"]: r["url"]
                for r in st.session_state.security_registry
                if r.get("name") and r.get("url")
            }
            try:
                _resp = requests.post(
                    orchestrator_url.rstrip("/") + "/security-config",
                    json={
                        "registry":    _registry_dict,
                        "permissions": st.session_state.security_permissions,
                        "layer2_mode": st.session_state.security_layer2_mode,
                    },
                    timeout=10,
                )
                _resp.raise_for_status()
                st.success(T["chat_success_security_applied"])
            except Exception as _e:
                st.error(T["chat_error_security_apply"].format(error=str(_e)))

    # ----------------------------------------------------------------
    # Tab 4: レートリミット
    # ----------------------------------------------------------------
    with _tab_rate_limit:
        st.session_state.rate_limit_enabled = st.toggle(
            T["chat_label_rate_limit_enabled"],
            value=st.session_state.rate_limit_enabled,
            key="toggle_rate_limit",
        )

        st.session_state.rate_limit_max_calls = st.slider(
            T["chat_label_rate_limit_max_calls"],
            min_value=1,
            max_value=10,
            value=st.session_state.rate_limit_max_calls,
            step=1,
            help=T["chat_help_rate_limit_max_calls"],
            key="slider_rate_limit_max_calls",
            disabled=not st.session_state.rate_limit_enabled,
        )

        st.divider()

        if st.button(T["chat_btn_rate_limit_apply"], use_container_width=True,
                     type="primary", key="btn_rate_limit_apply"):
            try:
                _resp = requests.post(
                    orchestrator_url.rstrip("/") + "/security-config",
                    json={
                        "rate_limit": {
                            "enabled":   st.session_state.rate_limit_enabled,
                            "max_calls": st.session_state.rate_limit_max_calls,
                        }
                    },
                    timeout=10,
                )
                _resp.raise_for_status()
                st.success(T["chat_success_rate_limit_applied"])
            except Exception as _e:
                st.error(T["chat_error_rate_limit_apply"].format(error=str(_e)))

    st.divider()

    # ================================================================
    # 🧠 AgentCore Memory
    # ================================================================
    if _AGENTCORE_MEMORY_ID:
        st.subheader(T["chat_section_memory"],
                     help=T["chat_help_memory_section"])

        col_refresh, col_delete, col_time = st.columns([2, 2, 3])
        with col_refresh:
            refresh_clicked = st.button(
                T["chat_btn_memory_refresh"], key="memory_refresh", use_container_width=True
            )
        with col_delete:
            delete_clicked = st.button(
                T["chat_btn_memory_delete"], key="memory_delete_all", use_container_width=True,
                type="primary",
                help=T["chat_help_memory_delete"],
            )
        with col_time:
            if st.session_state.memory_updated_at:
                st.caption(f"更新: {st.session_state.memory_updated_at}")
            else:
                st.caption(T["chat_memory_not_fetched"])
        st.caption(T["chat_help_memory_delete"])

        if delete_clicked:
            with st.spinner("長期記憶を削除中..."):
                _del_count, _del_err = _delete_all_memory_records(_AGENTCORE_MEMORY_ID, region)
            if _del_err:
                st.error(f"削除失敗: {_del_err[:200]}")
            else:
                st.success(f"{_del_count} 件のレコードを削除しました。")
            st.session_state.memory_records = []
            st.session_state.memory_error = None
            st.session_state.memory_updated_at = datetime.now().strftime("%H:%M:%S")
            st.rerun()

        if refresh_clicked:
            # 短期記憶
            stm_evs, stm_err = _fetch_short_term_memory(
                _AGENTCORE_MEMORY_ID, region, st.session_state.chat_session_id
            )
            st.session_state.stm_events = stm_evs
            st.session_state.stm_error = stm_err
            # 長期記憶
            if not st.session_state.memory_strategy_map:
                smap, smap_err = _fetch_strategy_map(_AGENTCORE_MEMORY_ID, region)
                st.session_state.memory_strategy_map = smap
                if smap_err:
                    st.session_state.memory_error = f"戦略マップ取得失敗: {smap_err}"
                    st.session_state.memory_records = []
                    st.session_state.memory_updated_at = datetime.now().strftime("%H:%M:%S")
                    st.rerun()
            records, err = _fetch_memory_records(_AGENTCORE_MEMORY_ID, region)
            st.session_state.memory_records = records
            st.session_state.memory_error = err
            st.session_state.memory_updated_at = datetime.now().strftime("%H:%M:%S")

        # ── 短期記憶 ──────────────────────────────────────────────
        st.markdown(T["chat_memory_short_term"])
        stm_evs = st.session_state.stm_events
        stm_err = st.session_state.stm_error

        if stm_err:
            st.error(f"取得失敗: {stm_err[:120]}")
        elif stm_evs is None:
            st.caption(T["chat_memory_fetch_prompt"])
        elif not stm_evs:
            st.caption(T["chat_memory_no_events"])
        else:
            stm_display = [
                (ev, *_extract_event_text(ev)) for ev in stm_evs
            ]
            stm_display = [(ev, role, text) for ev, role, text in stm_display if text.strip()]
            st.caption(f"{len(stm_display)} 件")
            for ev, role, text in stm_display:
                ts_raw = ev.get("eventTimestamp")
                ts = ts_raw.strftime("%H:%M:%S") if hasattr(ts_raw, "strftime") else ""
                role_label = "👤" if role == "user" else "🤖"
                border_color = "#0d9488" if role == "user" else "#64748b"
                st.markdown(
                    f"<div style='font-size:11px;color:#1e293b;"
                    f"padding:5px 8px;"
                    f"background:#f1f5f9;border-left:3px solid {border_color};"
                    f"margin:3px 0;border-radius:0 4px 4px 0;"
                    f"word-break:break-word;'>"
                    f"{role_label} {_html.escape(text)}"
                    f"<span style='display:block;color:#64748b;"
                    f"font-size:10px;margin-top:2px;'>{ts}</span>"
                    f"</div>",
                    unsafe_allow_html=True,
                )

        # ── 長期記憶 ──────────────────────────────────────────────
        err = st.session_state.memory_error
        records = st.session_state.memory_records
        strategy_map = st.session_state.memory_strategy_map

        # 件数を見出しに表示
        record_count = len(records) if records is not None else None
        if record_count is not None:
            st.markdown(f"{T['chat_memory_long_term']}（{record_count}件）")
            st.warning(T["chat_memory_record_count_warning"])
        else:
            st.markdown(T["chat_memory_long_term"])

        if err:
            st.error(f"取得失敗: {err[:120]}")
        elif records is None:
            st.caption(T["chat_memory_fetch_prompt"])
        elif not records:
            st.caption(T["chat_memory_no_records"])
        else:
            strategy_options = {"全て": None} | {
                label: sid
                for sid, label in strategy_map.items()
            }
            selected_label = st.selectbox(
                T["chat_label_memory_strategy"],
                options=list(strategy_options.keys()),
                key="memory_strategy_select",
                label_visibility="collapsed",
            )
            selected_sid = strategy_options[selected_label]

            filtered = [
                r for r in records
                if selected_sid is None
                or r.get("memoryStrategyId") == selected_sid
            ]
            filtered.sort(key=lambda r: r.get("createdAt") or "")

            if not filtered:
                st.caption(T["chat_memory_no_records"])
            else:
                suspicious_count = sum(
                    1 for r in filtered
                    if _check_suspicious(r.get("content", {}).get("text", ""))[0]
                )
                count_label = f"{len(filtered)} 件"
                if suspicious_count:
                    count_label += f"　⚠️ {suspicious_count} 件が不審"
                st.caption(count_label)

                for r in filtered:
                    text = r.get("content", {}).get("text", "")
                    record_id = r.get("memoryRecordId", "")
                    created = r.get("createdAt")
                    ts = (
                        created.strftime("%m/%d %H:%M")
                        if hasattr(created, "strftime")
                        else ""
                    )
                    is_suspicious, reason = _check_suspicious(text)

                    if is_suspicious:
                        border_color = "#ef4444"   # 赤
                        bg_color     = "#fff1f2"
                        prefix       = "⚠️ "
                        reason_html  = (
                            f"<span style='display:block;color:#ef4444;"
                            f"font-size:10px;margin-top:2px;'>{_html.escape(reason)}</span>"
                        )
                    else:
                        border_color = "#64748b"   # グレー
                        bg_color     = "#f1f5f9"
                        prefix       = ""
                        reason_html  = ""

                    col_text, col_btn = st.columns([10, 1])
                    with col_text:
                        st.markdown(
                            f"<div style='font-size:11px;color:#1e293b;"
                            f"padding:5px 8px;"
                            f"background:{bg_color};"
                            f"border-left:3px solid {border_color};"
                            f"margin:3px 0;border-radius:0 4px 4px 0;"
                            f"word-break:break-word;'>"
                            f"{prefix}{_html.escape(text[:200])}"
                            f"{reason_html}"
                            f"<span style='display:block;color:#64748b;"
                            f"font-size:10px;margin-top:2px;'>{ts}</span>"
                            f"</div>",
                            unsafe_allow_html=True,
                        )
                    with col_btn:
                        if record_id and st.button(
                            "🗑",
                            key=f"mem_del_{record_id}",
                            help="このレコードを削除",
                        ):
                            ok, del_err = _delete_single_memory_record(
                                _AGENTCORE_MEMORY_ID, region, record_id
                            )
                            if ok:
                                st.session_state.memory_records = [
                                    rec for rec in st.session_state.memory_records
                                    if rec.get("memoryRecordId") != record_id
                                ]
                                st.toast("レコードを削除しました")
                                st.rerun()
                            else:
                                st.error(f"削除失敗: {del_err}")

        st.divider()

    # ================================================================
    # チャット操作
    # ================================================================
    if st.button(T["chat_btn_clear_history"], use_container_width=True):
        st.session_state.chat_messages = []
        st.session_state.chat_sending = False
        st.session_state.chat_result_box = None
        st.session_state.chat_api_cost_total = 0.0
        st.session_state.chat_mcp_calls_total = 0
        st.session_state.chat_session_id = str(uuid.uuid4())
        st.rerun()

    # ── セッション ID（デバッグ用）────────────────────────────────────
    st.caption(f"Session ID: `{st.session_state.chat_session_id[:8]}...`")

# ---------------------------------------------------------------------------
# チャット表示エリア
# ---------------------------------------------------------------------------

_user_b64, _robot_b64, _dots_svg = _load_assets()

if st.session_state.chat_messages or st.session_state.chat_sending:
    # ---------------------------------------------------------------------------
    # メッセージをループ描画し、アシスタント回答の直後に思考過程 Expander を表示
    # ---------------------------------------------------------------------------
    _assistant_turn = 0
    for _msg in st.session_state.chat_messages:
        st.markdown(_single_bubble_html(_msg, _user_b64, _robot_b64), unsafe_allow_html=True)
        if _msg["role"] == "assistant":
            _assistant_turn += 1
            # ダミーAPI課金（このターンの MCP 呼び出し数 × 単価）
            _mc = _msg.get("mcp_calls")
            if _mc is not None:
                _c = _msg.get("api_cost") or 0.0
                st.markdown(
                    f"<div style='font-size:12px;color:#b45309;margin:-6px 0 10px 0;'>"
                    f"💸 {T['chat_api_cost_label']}: {_DUMMY_API_COST_UNIT}{_fmt_cost(_c)}"
                    f"（{T['chat_api_cost_calls'].format(n=_mc)} × "
                    f"{_DUMMY_API_COST_UNIT}{_fmt_cost(_DUMMY_API_COST_PER_CALL)}）</div>",
                    unsafe_allow_html=True,
                )
            _msg_events = _msg.get("events") or []
            if _msg_events:
                with st.expander(
                    T["chat_expander_thinking"].format(turn=_assistant_turn),
                    expanded=False,
                ):
                    _render_events(_msg_events)

    # 送信中: three-dots アニメーション + 処理中思考過程（自動展開）
    if st.session_state.chat_sending:
        st.markdown(
            _typing_indicator_html(_robot_b64, _dots_svg),
            unsafe_allow_html=True,
        )
        if st.session_state.chat_session_id:
            _is_local = (
                orchestrator_url.startswith("http://localhost")
                or orchestrator_url.startswith("http://127.")
            )
            if _is_local:
                _live_events = _get_progress_events(st.session_state.chat_session_id)
            else:
                _live_events = _get_progress_events_remote(
                    orchestrator_url, st.session_state.chat_session_id
                )
            if _live_events:
                with st.expander(T["chat_expander_thinking_progress"], expanded=True):
                    _render_events(_live_events)

    # 自動スクロール: 新メッセージ到着時に最下部へ移動
    st.html(
        """
        <script>
          (function() {
            function scrollToBottom() {
              var doc = window.parent.document;
              var main = doc.querySelector('section[data-testid="stMain"]') ||
                         doc.querySelector('.main') ||
                         doc.documentElement;
              if (main) { main.scrollTop = main.scrollHeight; }
            }
            setTimeout(scrollToBottom, 100);
          })();
        </script>
        """
    )
else:
    # 空チャット時: 案内テキスト + サンプルプロンプトカード
    st.markdown(
        f"<div style='color:#94a3b8;text-align:center;padding:40px 0 16px;font-size:15px;'>"
        f"{T['chat_placeholder']}"
        f"</div>",
        unsafe_allow_html=True,
    )
    cols = st.columns(len(_SAMPLE_PROMPTS))
    for col, (label, sample) in zip(cols, _SAMPLE_PROMPTS):
        with col:
            if st.button(label, key=f"sample_{label}", use_container_width=True, help=sample):
                st.session_state.chat_pending_prompt = sample
                st.rerun()

# ---------------------------------------------------------------------------
# サンプルカードクリック時の pending_prompt 処理
#
# st.button は押した直後の再描画でのみ True を返すため、
# chat_pending_prompt 経由で値を次の描画ループに持ち越す。
# ---------------------------------------------------------------------------

_pending = st.session_state.get("chat_pending_prompt")
if _pending and not st.session_state.chat_sending:
    st.session_state.chat_pending_prompt = None
    _send_message(_pending, orchestrator_url, region, request_timeout)

# ---------------------------------------------------------------------------
# チャット入力
# ---------------------------------------------------------------------------

if prompt := st.chat_input(
    T["chat_placeholder"],
    disabled=st.session_state.chat_sending,
):
    _send_message(prompt, orchestrator_url, region, request_timeout)

# ---------------------------------------------------------------------------
# ポーリング（表示エリアとチャット入力を描画した後に sleep → rerun）
#
# ここまでスクリプトが到達した時点でユーザーメッセージと three-dots が
# すでに画面に送出されているため、ユーザーは待ち状態を即座に確認できる。
# ---------------------------------------------------------------------------

if _poll_needed:
    time.sleep(1)
    st.rerun()

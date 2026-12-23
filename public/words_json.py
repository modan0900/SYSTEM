#!/usr/bin/env python3
"""
words.json 大量自動生成・追記スクリプト（最大10,000語対応）

特徴:
  - Python標準ライブラリのみで動作（pip install 不要）
  - 既存の words.json を読み込み、重複を自動で除外しながら追記
  - 1バッチごとに安全に保存するため、途中で中断(Ctrl+C)しても続きから再開可能
  - 2つの生成モードに対応:
      1) --input-list wordlist.txt : 1行1語の英単語リストから意味・品詞・オリジナルミニフレーズを付与（10,000語作成に推奨）
      2) 自動生成モード            : 大学入試・共通テスト・難関大・多義語などのトピック別に自動で語彙を拡張

使い方:
  # 1. APIキーを環境変数に設定
  #    macOS/Linux: export GEMINI_API_KEY="AIza..."
  #    Windows(PS): $env:GEMINI_API_KEY="AIza..."
  #
  # 2. 単語リストファイル(1行1語)から生成する場合（推奨・重複なく10,000語作りやすい）
  #    python generate_words_json.py --input-list wordlist.txt --output words.json --batch-size 40
  #
  # 3. 単語リストなしで指定語数まで自動拡張する場合
  #    python generate_words_json.py --output words.json --target-count 2000 --batch-size 40
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

# デフォルト設定
DEFAULT_MODEL = "gemini-2.5-flash"
DEFAULT_OUTPUT = "words.json"
VALID_POS = {"動詞", "名詞", "形容詞", "副詞", "その他"}

# 自動生成モードで偏りを防ぐための大学入試〜上級レベル・テーマ別プロンプト指針
AUTO_TOPICS = [
    (1, "高校基礎・大学入試共通テスト最頻出の動詞・形容詞（日常生活・学校・感情）"),
    (1, "高校基礎・大学入試共通テスト最頻出の名詞・副詞（時間・場所・人間関係）"),
    (2, "大学入試標準・共通テスト〜MARCHレベル（社会・政治・経済・メディア）"),
    (2, "大学入試標準・共通テスト〜MARCHレベル（科学・環境・自然・エネルギー）"),
    (2, "大学入試標準・共通テスト〜MARCHレベル（教育・心理・健康・医療）"),
    (3, "難関大・国公立二次レベル（論理・議論・因果関係・抽象概念を表す動詞）"),
    (3, "難関大・国公立二次レベル（歴史・文化・芸術・言語・哲学）"),
    (3, "難関大・国公立二次レベル（技術・情報・統計・研究・分析）"),
    (4, "最難関大・東大京大早慶・英検準1級レベル（硬い書き言葉・学術評論文）"),
    (4, "最難関大・英検準1級〜1級レベル（法律・国際関係・倫理・経済政策）"),
    (5, "大学入試で狙われる重要多義語（文脈によって意味が大きく変わる基本語）"),
]


def normalize_key(word: str) -> str:
    """英単語の重複チェック用キーを正規化する。"""
    return re.sub(r"\s+", " ", str(word or "").strip().lower())


def load_existing_words(path: Path) -> list[dict[str, Any]]:
    """既存の words.json を安全に読み込む。存在しない場合は空リストを返す。"""
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("words"), list):
            data = data["words"]
        if not isinstance(data, list):
            raise ValueError("JSONのルートが配列ではありません。")
        cleaned: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in data:
            rec = sanitize_record(item)
            if rec:
                key = normalize_key(rec["en"])
                if key not in seen:
                    seen.add(key)
                    cleaned.append(rec)
        return cleaned
    except Exception as exc:
        print(f"[エラー] 既存ファイル {path} の読み込みに失敗しました: {exc}", file=sys.stderr)
        sys.exit(1)


def sanitize_record(raw: Any, fallback_stage: int = 2) -> dict[str, Any] | None:
    """1単語分のJSONレコードを検証・整形する。"""
    if not isinstance(raw, dict):
        return None
    en = re.sub(r"\s+", " ", str(raw.get("en", "")).strip())
    ja = str(raw.get("ja", "")).strip()
    if not en or not ja:
        return None
    # 英単語として不自然な文字列を除外
    if not re.fullmatch(r"[A-Za-z][A-Za-z'\-\s]{0,40}", en):
        return None

    try:
        stage = int(raw.get("stage", fallback_stage))
    except (TypeError, ValueError):
        stage = fallback_stage
    if stage < 1 or stage > 5:
        stage = fallback_stage

    pos = str(raw.get("pos", "その他")).strip()
    if pos not in VALID_POS:
        if "動" in pos:
            pos = "動詞"
        elif "名" in pos:
            pos = "名詞"
        elif "形" in pos:
            pos = "形容詞"
        elif "副" in pos:
            pos = "副詞"
        else:
            pos = "その他"

    phrase = str(raw.get("phrase", "")).strip()
    phrase_ja = str(raw.get("phraseJa", "")).strip()

    no_raw = raw.get("no")
    no_val: int | None = None
    if no_raw is not None:
        try:
            n = int(no_raw)
            if n >= 1:
                no_val = n
        except (TypeError, ValueError):
            no_val = None

    return {
        "no": no_val,
        "en": en,
        "ja": ja,
        "stage": stage,
        "pos": pos,
        "phrase": phrase,
        "phraseJa": phrase_ja,
    }


def save_words_atomic(path: Path, words: list[dict[str, Any]]) -> None:
    """連番を振り直したうえで一時ファイル経由でアトミック保存する（破損防止）。"""
    for idx, w in enumerate(words, start=1):
        w["no"] = idx

    tmp_path = path.with_suffix(path.suffix + ".tmp")
    content = json.dumps(words, ensure_ascii=False, indent=2) + "\n"
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, path)


def call_gemini_json(
    api_key: str,
    model: str,
    prompt: str,
    max_retries: int = 5,
    timeout: int = 90,
) -> list[dict[str, Any]]:
    """Gemini REST API を呼び出し、JSON配列をパースして返す（指数バックオフ付き）。"""
    endpoint = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{urllib.parse.quote(model, safe='')}:generateContent"
        f"?key={urllib.parse.quote(api_key, safe='')}"
    )

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.4,
            "responseMimeType": "application/json",
        },
    }
    body = json.dumps(payload).encode("utf-8")

    for attempt in range(1, max_retries + 1):
        req = urllib.request.Request(
            endpoint,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp_data = json.loads(resp.read().decode("utf-8"))

            parts = resp_data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
            text_part = next(
                (p.get("text", "") for p in parts if not p.get("thought") and isinstance(p.get("text"), str)),
                "",
            )
            if not text_part:
                raise ValueError("APIレスポンスにテキストが含まれていません。")

            cleaned = re.sub(r"^```(?:json)?\s*", "", text_part.strip(), flags=re.IGNORECASE)
            cleaned = re.sub(r"\s*```$", "", cleaned).strip()
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict) and isinstance(parsed.get("words"), list):
                parsed = parsed["words"]
            if not isinstance(parsed, list):
                raise ValueError("JSON配列が返されませんでした。")
            return parsed

        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="ignore")[:240]
            retryable = exc.code in (429, 500, 502, 503, 504)
            print(f"  [HTTP {exc.code}] 試行 {attempt}/{max_retries}: {err_body}", file=sys.stderr)
            if not retryable or attempt == max_retries:
                raise
        except Exception as exc:
            print(f"  [警告] 試行 {attempt}/{max_retries} 失敗: {exc}", file=sys.stderr)
            if attempt == max_retries:
                raise

        wait_sec = min(60, 2 ** attempt)
        print(f"  {wait_sec}秒後にリトライします...", file=sys.stderr)
        time.sleep(wait_sec)

    return []


def build_prompt_from_wordlist(batch_words: list[str]) -> str:
    """与えられた英単語リストに対して意味・品詞・オリジナルミニフレーズを生成するプロンプト。"""
    words_csv = ", ".join(batch_words)
    return (
        "あなたは大学受験向け英語教材の編集者です。\n"
        "以下の英単語それぞれについて、一般的な辞書的意味・品詞・難易度ステージ・"
        "完全オリジナルの短いミニフレーズ（2〜5語程度）およびその自然な日本語訳を作成してください。\n"
        "【著作権配慮】市販の特定単語帳のフレーズや訳は一切流用せず、一般的で自然な英語コロケーションを新規作成してください。\n"
        "【ステージ基準】\n"
        "  1: 基礎・頻出コア（中学上位〜高1・共通テスト基礎）\n"
        "  2: 標準・共通テスト〜中堅大レベル\n"
        "  3: 応用・難関国公立／難関私大レベル\n"
        "  4: 難関・上級（最難関大・英検準1級〜1級レベル）\n"
        "  5: 重要多義語（入試で複数義が問われる単語）\n"
        "【出力形式】以下のJSON配列のみを出力してください（余計な説明文は不要）:\n"
        '[{"en":"word","ja":"意味（複数は、区切り）","stage":2,"pos":"動詞|名詞|形容詞|副詞|その他","phrase":"short original phrase","phraseJa":"フレーズ訳"}]\n'
        f"【対象英単語（全{len(batch_words)}語）】\n{words_csv}"
    )


def build_prompt_auto_expand(
    stage: int,
    topic: str,
    count: int,
    exclude_sample: list[str],
) -> str:
    """単語リストなしで大学入試頻出語を自動拡張するためのプロンプト。"""
    exclude_str = ", ".join(exclude_sample[-250:]) if exclude_sample else "なし"
    return (
        "あなたは大学受験向け英語教材の編集者です。\n"
        f"次のレベル・テーマに該当する大学入試頻出英単語を、重複なく【{count}語】選定し、"
        "一般的な辞書的意味・品詞・完全オリジナルの短いミニフレーズ（2〜5語程度）・フレーズ和訳を作成してください。\n"
        f"【指定ステージ】Stage {stage}\n"
        f"【テーマ】{topic}\n"
        "【著作権配慮】市販の特定単語帳の配列・フレーズ・訳は一切使わず、完全にオリジナルの自然なコロケーションを作成してください。\n"
        f"【除外する既出単語の一部（これらと重複しない語を選ぶこと）】\n{exclude_str}\n"
        "【出力形式】JSON配列のみを出力してください:\n"
        f'[{{"en":"word","ja":"意味","stage":{stage},"pos":"動詞|名詞|形容詞|副詞|その他","phrase":"short original phrase","phraseJa":"フレーズ訳"}}]'
    )


def load_input_wordlist(path: Path) -> list[str]:
    """1行1語（またはCSV/TSVの先頭列）の英単語リストを読み込む。"""
    if not path.exists():
        print(f"[エラー] 入力ファイルが見つかりません: {path}", file=sys.stderr)
        sys.exit(1)

    result: list[str] = []
    seen: set[str] = set()
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        # CSV / TSV の場合は1列目を採用
        token = re.split(r"[\t,]", raw)[0].strip().strip('"').strip("'")
        key = normalize_key(token)
        if key and key not in seen and re.fullmatch(r"[A-Za-z][A-Za-z'\-\s]{0,40}", token):
            seen.add(key)
            result.append(token)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(
        description="大学入試頻出英単語の words.json を Gemini API で安全にバッチ生成します。"
    )
    parser.add_argument(
        "--output",
        default=DEFAULT_OUTPUT,
        help=f"出力先JSONファイルパス（デフォルト: {DEFAULT_OUTPUT}）",
    )
    parser.add_argument(
        "--input-list",
        default=None,
        help="1行1語の英単語リストファイル（10,000語作成時に推奨。NGSL/CEFR-J等）",
    )
    parser.add_argument(
        "--target-count",
        type=int,
        default=10000,
        help="目標の総収録語数（デフォルト: 10000）",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=40,
        help="1回のAPI呼び出しで処理する語数（推奨: 30〜50、デフォルト: 40）",
    )
    parser.add_argument(
        "--sleep",
        type=float,
        default=1.5,
        help="各バッチ間の待機秒数（レート制限回避用、デフォルト: 1.5）",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"使用するGeminiモデルID（デフォルト: {DEFAULT_MODEL}）",
    )
    args = parser.parse_args()

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print(
            "[エラー] 環境変数 GEMINI_API_KEY が設定されていません。\n"
            "  macOS/Linux: export GEMINI_API_KEY='AIza...'\n"
            "  Windows(PS): $env:GEMINI_API_KEY='AIza...'",
            file=sys.stderr,
        )
        sys.exit(1)

    out_path = Path(args.output)
    words = load_existing_words(out_path)
    existing_keys = {normalize_key(w["en"]) for w in words}
    print(f"[開始] 既存収録数: {len(words)}語 / 目標: {args.target_count}語 / モデル: {args.model}")

    try:
        if args.input_list:
            # ===== モードA: 単語リストファイルからバッチ生成（10,000語に最適） =====
            source_words = load_input_wordlist(Path(args.input_list))
            pending = [w for w in source_words if normalize_key(w) not in existing_keys]
            max_add = max(0, args.target_count - len(words))
            pending = pending[:max_add]
            print(f"[リストモード] 読込 {len(source_words)}語中、未登録 {len(pending)}語を処理します。")

            for i in range(0, len(pending), args.batch_size):
                batch = pending[i : i + args.batch_size]
                batch_no = i // args.batch_size + 1
                total_batches = (len(pending) + args.batch_size - 1) // args.batch_size
                print(f"[バッチ {batch_no}/{total_batches}] {len(batch)}語を生成中...（現在合計 {len(words)}語）")

                prompt = build_prompt_from_wordlist(batch)
                raw_items = call_gemini_json(api_key, args.model, prompt)

                added = 0
                for item in raw_items:
                    rec = sanitize_record(item)
                    if not rec:
                        continue
                    key = normalize_key(rec["en"])
                    if key not in existing_keys:
                        existing_keys.add(key)
                        words.append(rec)
                        added += 1

                save_words_atomic(out_path, words)
                print(f"  -> +{added}語 追加（累計 {len(words)}語を {out_path} に保存済み）")
                if i + args.batch_size < len(pending):
                    time.sleep(args.sleep)
        else:
            # ===== モードB: テーマ別に自動拡張 =====
            print("[自動拡張モード] テーマ・レベル別に未登録の入試頻出語を自動生成します。")
            round_idx = 0
            stagnant_rounds = 0

            while len(words) < args.target_count:
                stage, topic = AUTO_TOPICS[round_idx % len(AUTO_TOPICS)]
                remain = args.target_count - len(words)
                req_count = min(args.batch_size, remain)
                print(
                    f"[ラウンド {round_idx + 1}] Stage {stage} / {req_count}語を生成中... "
                    f"（累計 {len(words)}/{args.target_count}語）"
                )

                exclude_sample = [w["en"] for w in words]
                prompt = build_prompt_auto_expand(stage, topic, req_count, exclude_sample)
                raw_items = call_gemini_json(api_key, args.model, prompt)

                added = 0
                for item in raw_items:
                    rec = sanitize_record(item, fallback_stage=stage)
                    if not rec:
                        continue
                    key = normalize_key(rec["en"])
                    if key not in existing_keys:
                        existing_keys.add(key)
                        words.append(rec)
                        added += 1
                        if len(words) >= args.target_count:
                            break

                save_words_atomic(out_path, words)
                print(f"  -> +{added}語 追加（累計 {len(words)}語を {out_path} に保存済み）")

                if added == 0:
                    stagnant_rounds += 1
                    if stagnant_rounds >= 5:
                        print(
                            "[終了] 重複が増えたため自動拡張を停止しました。"
                            "5,000〜10,000語を目指す場合は --input-list で英単語リストを渡すモードをご利用ください。"
                        )
                        break
                else:
                    stagnant_rounds = 0

                round_idx += 1
                if len(words) < args.target_count:
                    time.sleep(args.sleep)

    except KeyboardInterrupt:
        print(f"\n[中断] Ctrl+C を検出しました。ここまでの {len(words)}語は {out_path} に保存済みです。")
        print("同じコマンドを再実行すると、続きから再開できます。")
        sys.exit(0)

    print(f"[完了] 最終収録数: {len(words)}語 -> {out_path}")


if __name__ == "__main__":
    main()
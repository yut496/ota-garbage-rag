"""index_raw.npz を bge-m3 で再埋め込みし、Vectorize / D1 投入用データを生成する。

同梱の索引 `pipeline/data/index_raw.npz`（176ページ全量・
category="未分類" のフラット索引、1331チャンク）から meta を読み、各チャンク本文を
Cloudflare Workers AI の `@cf/baai/bge-m3`（1024次元）で **再埋め込み** して、次の
2ファイルを書き出す:

  - vectors.ndjson : `wrangler vectorize insert` 用。1行 = 1ベクトル
                     `{"id","values":[...1024...],"metadata":{"source_url":...}}`
  - chunks.sql     : `wrangler d1 execute` 用。chunks への INSERT 文（本文/メタ）

再埋め込みが必須な理由: Vectorize でのクエリ側埋め込みも edge で bge-m3 を使うため、
索引側（passage）とクエリ側のエンコーダを一致させる必要がある。既存 npz は
e5-base（768次元・別エンコーダ）なので流用不可。再スクレイプはしない（npz の meta を読むだけ）。

id は内容ハッシュ `sha256(source_url\nsection\ntext)[:32]` で決定的に採番し、
Vectorize の id と D1 の PRIMARY KEY を 1:1 対応させる（冪等な再投入が可能）。

必要な環境変数:
  CLOUDFLARE_ACCOUNT_ID : Cloudflare アカウント ID
  CLOUDFLARE_API_TOKEN  : Workers AI 実行権限を持つ API トークン

前提: `pipeline/data/index_raw.npz` が存在すること（同梱、または `pipeline` で
`python rag.py update-index-raw` を実行して生成）。

実行例（リポジトリ直下で venv を用意）:
  python3 -m venv .venv && .venv/bin/pip install -r ingest/requirements.txt
  CLOUDFLARE_ACCOUNT_ID=xxx CLOUDFLARE_API_TOKEN=yyy \
    .venv/bin/python ingest/build_payload.py --limit 5   # まず形状確認
  CLOUDFLARE_ACCOUNT_ID=xxx CLOUDFLARE_API_TOKEN=yyy \
    .venv/bin/python ingest/build_payload.py             # 本番（全件）
"""

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

import numpy as np
import requests

EMB_MODEL = "@cf/baai/bge-m3"
EXPECTED_DIM = 1024
DEFAULT_NPZ = Path(__file__).resolve().parents[1] / "pipeline" / "data" / "index_raw.npz"


def load_meta(npz_path: Path) -> list[dict]:
    """索引 .npz から meta（チャンクのメタ情報のリスト）だけを読み出す。

    Args:
        npz_path: 読み込む索引ファイル（index_raw.npz など）。

    Returns:
        各チャンクの dict（text/category/source_url/section/last_verified）のリスト。
    """
    d = np.load(npz_path, allow_pickle=True)
    return json.loads(str(d["meta"]))


def chunk_id(m: dict) -> str:
    """チャンクの内容から決定的な id（sha256 先頭32hex）を作る。

    Args:
        m: チャンクの meta dict。

    Returns:
        Vectorize / D1 で共有する id 文字列。
    """
    key = f"{m['source_url']}\n{m['section']}\n{m['text']}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


def embed_batch(texts: list[str], account_id: str, token: str) -> list[list[float]]:
    """テキスト列を Workers AI REST（bge-m3）で 1024次元ベクトルに変換する。

    Args:
        texts: 埋め込む本文のリスト（1バッチ分）。
        account_id: Cloudflare アカウント ID。
        token: Workers AI 実行権限を持つ API トークン。

    Returns:
        各テキストに対応する 1024次元ベクトルのリスト。

    Raises:
        RuntimeError: API がエラーを返した、または応答形状が想定外のとき。
    """
    url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{EMB_MODEL}"
    r = requests.post(
        url,
        headers={"Authorization": f"Bearer {token}"},
        json={"text": texts},
        timeout=120,
    )
    r.raise_for_status()
    payload = r.json()
    if not payload.get("success", False):
        raise RuntimeError(f"Workers AI エラー: {payload.get('errors')}")
    result = payload["result"]
    # bge-m3 の埋め込み応答は data(=ベクトル配列)を返す。将来の形状差に備えて response も試す。
    vectors = result.get("data") or result.get("response")
    if not vectors or len(vectors[0]) != EXPECTED_DIM:
        raise RuntimeError(
            f"想定外の応答形状: keys={list(result.keys())}, "
            f"dim={len(vectors[0]) if vectors else 'N/A'}（期待 {EXPECTED_DIM}）"
        )
    return vectors


def sql_escape(s: str) -> str:
    """SQLite の文字列リテラル用に単一引用符をエスケープする。

    Args:
        s: エスケープ対象の文字列。

    Returns:
        `'` を `''` に置換した文字列。
    """
    return s.replace("'", "''")


def to_insert(cid: str, m: dict) -> str:
    """1チャンクぶんの D1 INSERT 文を組み立てる。

    Args:
        cid: チャンク id。
        m: チャンクの meta dict。

    Returns:
        chunks への INSERT SQL（末尾セミコロン付き）。
    """
    cols = "id,text,category,source_url,section,last_verified"
    vals = ",".join(
        f"'{sql_escape(str(v))}'"
        for v in (cid, m["text"], m["category"], m["source_url"], m["section"], m["last_verified"])
    )
    return f"INSERT INTO chunks ({cols}) VALUES ({vals});"


def main() -> int:
    """meta 読み込み→再埋め込み→NDJSON+SQL 書き出しを実行する。

    Returns:
        プロセス終了コード（0=成功, 2=前提エラー）。
    """
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--npz", type=Path, default=DEFAULT_NPZ, help="入力索引（既定 index_raw.npz）")
    ap.add_argument("--out-dir", type=Path, default=Path(__file__).resolve().parent, help="出力先")
    ap.add_argument("--limit", type=int, default=0, help="先頭 N 件のみ処理（0=全件）")
    ap.add_argument("--batch-size", type=int, default=50, help="bge-m3 の1回あたり埋め込み件数")
    ap.add_argument("--dry-run", action="store_true", help="API を叩かず chunks.sql と id だけ生成")
    args = ap.parse_args()

    if not args.npz.exists():
        print(f"[error] 索引が見つからない: {args.npz}", file=sys.stderr)
        return 2

    meta = load_meta(args.npz)
    if args.limit:
        meta = meta[: args.limit]
    print(f"[load] {len(meta)} chunks from {args.npz}")

    account_id = os.environ.get("CLOUDFLARE_ACCOUNT_ID")
    token = os.environ.get("CLOUDFLARE_API_TOKEN")
    if not args.dry_run and not (account_id and token):
        print("[error] CLOUDFLARE_ACCOUNT_ID / CLOUDFLARE_API_TOKEN が未設定", file=sys.stderr)
        return 2

    ids = [chunk_id(m) for m in meta]

    # ---- D1 SQL（埋め込み不要。dry-run でも書ける）----
    sql_path = args.out_dir / "chunks.sql"
    with sql_path.open("w", encoding="utf-8") as f:
        for cid, m in zip(ids, meta):
            f.write(to_insert(cid, m) + "\n")
    print(f"[write] {sql_path}（{len(meta)} INSERT）")

    if args.dry_run:
        print("[dry-run] 埋め込みはスキップ。id サンプル:")
        for cid, m in list(zip(ids, meta))[:3]:
            print(f"  {cid}  {m['source_url']}  「{m['text'][:24]}…」")
        return 0

    # ---- Vectorize NDJSON（bge-m3 で再埋め込み）----
    ndjson_path = args.out_dir / "vectors.ndjson"
    written = 0
    with ndjson_path.open("w", encoding="utf-8") as f:
        for start in range(0, len(meta), args.batch_size):
            batch = meta[start : start + args.batch_size]
            vectors = embed_batch([m["text"] for m in batch], account_id, token)
            for cid, m, vec in zip(ids[start : start + args.batch_size], batch, vectors):
                rec = {"id": cid, "values": vec, "metadata": {"source_url": m["source_url"]}}
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            written += len(batch)
            print(f"[embed] {written}/{len(meta)}")
            time.sleep(0.2)  # レート配慮
    print(f"[write] {ndjson_path}（{written} vectors, dim={EXPECTED_DIM}）")
    print("[done] 次: wrangler vectorize insert / wrangler d1 execute（README 参照）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

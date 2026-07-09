"""
大田区 ゴミ出しルール解説RAG
================================================

スコープ:
  - ○ ルール解説 (粗大ごみの申込方法/可燃ごみは何時まで/リチウムイオン電池の出し方 など)
  - × 分別判定 「これは何ゴミ?」 -> 品目→区分のルックアップ問題。別系統。入口で弾く。
  - × 収集日 「うちの収集日は?」 -> カレンダー+集積所看板依存。入口で弾く。

設計判断 (大田区コーパス固有):
  1. HTML優先。メインPDFは縦書き多段組で抽出が崩れるため補助に回す。
  2. セクション単位チャンク + 見出しをチャンク先頭に残す (区分の意味喪失を防ぐ)。
  3. 棄却 (abstention) を一級市民として実装。確信度が低ければ答えない。
  4. 出典URL + last_verified を必ず回答に添える (改定が頻繁なドメイン)。

索引は2系統 (パイプラインは共通。違いはコーパスだけ):
  - 既定 (index.npz): 7カテゴリ対応の7ページをライブ fetch。update-index / ask
  - raw (index_raw.npz): corpus/raw の全ページをカテゴリ分けせずフラットに索引化
    (offline)。update-index-raw / ask-raw

生成バックエンドは2系統 (OTA_LLM_BACKEND で切替。既定 anthropic):
  - anthropic: Claude (LLM_MODEL。有料・APIキー必要)
  - ollama: ローカル Ollama (OLLAMA_MODEL。無料・APIキー不要・オフライン)
"""

import sys
import json
import re
import time
from dataclasses import dataclass, asdict
from pathlib import Path

import anthropic
import numpy as np
import requests
from bs4 import BeautifulSoup
from sentence_transformers import SentenceTransformer
from dotenv import load_dotenv

from helper import (
    dump_for_inspection,
    iter_raw,
    write_observation_log,
    write_observation_summary,
    split_keep_header,
    table_to_rows,
    split_table_keep_header,
)

from constant import (
    UA,
    DATA_DIR,
    REPORTS_DIR,
    CATEGORIES,
    URL_CATEGORY,
    SOURCES,
    EMB_MODEL,
    GEN_MAX_TOKENS,
    INDEX_PATH,
    INDEX_RAW_PATH,
    MANIFEST_PATH,
    RAW_CATEGORY,
    SCORE_FLOOR,
    TOP_K,
    LLM_BACKEND,
    LLM_MODEL,
    OLLAMA_MODEL,
    OLLAMA_URL,
    ITEM_CLASSIFY_PAT,
    COLLECTION_DAY_PAT,
    OUT_OF_SCOPE_MSG,
    TEXT_HEAD,
)


# ---- 境界ルーター: スコープ外クエリを入口で弾く ----------------------------
def route(query: str) -> str:
    """クエリを rule_explanation / collection_day / item_classify の3系統に振り分ける境界ルーター。

    スコープ外クエリ(収集日=カレンダー依存、分別判定=品目ルックアップ)を
    入口で弾き、RAG が答えるべきルール解説だけを通す。

    Args:
        query: 利用者の入力クエリ。

    Returns:
        振り分け先を表す文字列。"collection_day"(収集日)・"item_classify"
        (分別判定)・"rule_explanation"(ルール解説=RAG対象)のいずれか。
    """
    if COLLECTION_DAY_PAT.search(query):
        return "collection_day"  # カレンダー依存。RAG非対象。
    if ITEM_CLASSIFY_PAT.search(query):
        return "item_classify"  # ルックアップ問題。RAG非対象。
    return "rule_explanation"


# ---- 取り込み --------------------------------------------------------------
@dataclass
class Chunk:
    """索引の最小単位。1チャンク分の本文とメタ情報を保持する。

    Attributes:
        text: チャンク本文(見出しをチャンク先頭に残した状態)。
        category: 7カテゴリのいずれか(区分の意味を保持するためのタグ)。
            フラット索引(raw)では全チャンク共通の RAW_CATEGORY が入る。
        source_url: 出典ページのURL。回答に添える。
        section: チャンクが属する見出し(セクション)名。
        last_verified: 取り込み日(YYYY-MM-DD)。改定追跡のため回答に添える。
    """

    text: str
    category: str
    source_url: str
    section: str
    last_verified: str


def ingest():
    """各ソースURLをHTTP取得し (category, url, html) のリストを返す。

    ネットワークを使う取り込み(ingestion)工程。7カテゴリに未割当のURL、
    および取得に失敗したURLはスキップする。HTMLは生のまま渡し、パースは
    chunk 側に委ねる。

    Returns:
        (category, url, raw_html) タプルのリスト。取得できたページのぶんだけ。
    """
    pages = []
    for url in SOURCES:
        category = URL_CATEGORY.get(url)
        if category is None:
            print(f"[warn] {url}: 7カテゴリに未割当 -> スキップ（混入）")
            continue
        try:
            r = requests.get(url, timeout=20, headers={"User-Agent": UA})
            r.encoding = r.apparent_encoding or r.encoding
        except Exception as e:
            print(f"[skip] {url}: {e}")
            continue
        pages.append((category, url, r.text))  # 生HTMLのまま渡す（パースは chunk 側）
    print(f"[ingest] {len(pages)} pages fetched")
    return pages


def ingest_raw():
    """corpus/raw/ のローカルHTML全ページを読み (category, url, html) のリストを返す。

    ネットワーク不要の取り込み(ingestion)工程。カテゴリ分けはせず、全チャンク
    共通の RAW_CATEGORY を入れる。ページの列挙は manifest 経由(iter_raw)で、
    ファイルが無い行はスキップする。chunk() がそのまま受け取れる形で返す。

    Returns:
        (RAW_CATEGORY, url, raw_html) タプルのリスト。読めたページのぶんだけ。
    """
    pages = []
    for url, raw_path, _rel in iter_raw(MANIFEST_PATH):
        p = Path(raw_path)
        if not p.exists():
            print(f"[skip] {raw_path}: ファイルが無い")
            continue
        pages.append((RAW_CATEGORY, url, p.read_bytes()))  # 生HTMLのまま渡す（パースは chunk 側）
    print(f"[ingest_raw] {len(pages)} pages loaded from corpus/raw")
    return pages


def extract_main(html):
    """raw HTML からノイズ(<main> 外のヘッダ/ナビ/フッタ/サイドバー等)を除去し本文領域 <main> を返す。

    大田区は本文を <main> 配下に置く。ノイズ除去をチャンク化から切り離した
    専用関数で、chunk からも extract_corpus からも使える。

    Args:
        html: 取得したページの生HTML文字列。

    Returns:
        本文領域の <main> 要素(BeautifulSoup の Tag)。本文が無い/空のページは
        None(呼び出し側でスキップする)。
    """
    soup = BeautifulSoup(html, "html.parser")
    main = soup.find("main")
    if main is None or not main.get_text(strip=True):
        return None
    return main


def chunk_main(main, category, url, today):
    """ノイズ除去済みの <main> 要素1ページぶんを見出し分割でチャンク化する。

    ネットワーク不要。見出し(h2/h3)でセクション分割し、見出しを各チャンク
    先頭に残す(区分の意味喪失を防ぐ)。<table> は別扱いで「行を分断しない」
    チャンクにする(td のフラット走査では行が崩れるため)。

    Args:
        main: extract_main が返したノイズ除去済みの <main> 要素。
        category: このページが属する7カテゴリのいずれか。
        url: このページの出典URL。
        today: 取り込み日(YYYY-MM-DD)。各チャンクの last_verified に入れる。

    Returns:
        生成した Chunk のリスト。
    """
    chunks = []
    section = category
    buf = []

    def flush():
        # bufに溜め込んだ本文をchunkに吐き出す。
        body = "\n".join(b for b in buf if b).strip()
        if len(body) < 30:
            buf.clear()
            return
        for piece in split_keep_header(section, body):
            chunks.append(Chunk(piece, category, url, section, today))
        buf.clear()

    # どれかに一致する要素を、文書(出現)順に一列のリストで返す。
    for el in main.find_all(["h2", "h3", "p", "li", "table"]):
        if el.name != "table" and el.find_parent("table"):
            continue  # 表の中身は table 側でまとめるのでスキップ
        if el.name == "table":
            flush()
            rows = table_to_rows(el)
            for piece in split_table_keep_header(section, rows):
                chunks.append(Chunk(piece, category, url, section, today))
            continue
        t = el.get_text(" ", strip=True)
        if not t:
            continue
        if el.name in ("h2", "h3"):
            flush()
            section = t
        else:
            buf.append(t)
    flush()
    return chunks


def chunk(pages):
    """各ページを本文抽出(extract_main)→見出し分割(chunk_main)してチャンク列にする。

    ネットワーク不要の chunking 工程。<main> が無い/空のページはスキップする。

    Args:
        pages: ingest が返した (category, url, html) タプルのリスト。

    Returns:
        全ページ分をまとめた Chunk のリスト。
    """
    today = time.strftime("%Y-%m-%d")
    chunks = []
    for category, url, html in pages:
        main = extract_main(html)  # 構造ノイズ除去（<main>外を落とす）
        if main is None:
            print(f"[skip] {url}: <main> が無い/空")
            continue
        chunks.extend(chunk_main(main, category, url, today))
    print(f"[chunk] {len(chunks)} chunks from {len(pages)} pages")
    return chunks


_model = None  # 埋め込みモデルの遅延ロード＆キャッシュ（呼び出しごとに再ロードしない）


def embed(texts, kind):
    """テキスト列を正規化済みの埋め込みベクトルに変換する。

    埋め込みモデルは初回のみロードしてモジュール変数にキャッシュする
    (呼び出しごとに再ロードしない)。e5 系モデルは "query: " / "passage: " の
    prefix 付与が必須なので kind で切り替える。

    Args:
        texts: 埋め込む文字列のリスト。
        kind: "query" ならクエリ用 prefix、それ以外は passage 用 prefix を付ける。

    Returns:
        L2正規化済みの埋め込みベクトル(numpy 配列、shape=(len(texts), 次元数))。
    """
    global _model
    if _model is None:
        _model = SentenceTransformer(EMB_MODEL)
    prefix = "query: " if kind == "query" else "passage: "
    return _model.encode([prefix + t for t in texts], normalize_embeddings=True)


def index(vecs, chunks, path=INDEX_PATH):
    """埋め込みベクトルとチャンクのメタ情報を索引ファイル(.npz)に保存する。

    メタは JSON 文字列にシリアライズし、vecs と同じ .npz に同梱する。保存先
    ディレクトリが無ければ作成する。

    Args:
        vecs: chunks と同順の埋め込みベクトル(float32 に変換して保存)。
        chunks: 各ベクトルに対応する Chunk のリスト。
        path: 保存先の索引パス。省略時は INDEX_PATH(カテゴリ有りの既定索引)。
    """
    meta = [asdict(c) for c in chunks]
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    np.savez(
        path,
        vecs=np.asarray(vecs, dtype="float32"),
        meta=np.array(json.dumps(meta, ensure_ascii=False)),
    )
    print(f"[ingest] saved -> {path}")


# ---- 検索 + 棄却 + 回答 ----------------------------------------------------


def retrieve(query, index_path=INDEX_PATH):
    """クエリで索引を検索し、スコア上位 TOP_K 件をメタ情報付きで返す。

    索引(.npz)を読み込み、クエリ埋め込みとの内積(ベクトルは正規化済みなので
    コサイン類似度に一致)でスコアリングし、降順に上位を取る。

    Args:
        query: 検索クエリ文字列。
        index_path: 読み込む索引のパス。省略時は INDEX_PATH(カテゴリ有りの既定索引)。

    Returns:
        (score, meta) タプルのリスト。score は float、meta はチャンクのメタ情報
        dict。スコア降順で最大 TOP_K 件。
    """
    d = np.load(index_path, allow_pickle=True)  # 索引(.npz)を読み込む
    vecs, meta = d["vecs"], json.loads(str(d["meta"]))
    q = embed([query], "query")[0]
    scores = vecs @ q
    idx = np.argsort(-scores)[:TOP_K]
    return [(float(scores[i]), meta[i]) for i in idx]


def contextualize(query, hits):
    """検索結果を【参照情報】に整形し、LLM へ渡す回答生成プロンプトを組み立てる。

    参照情報だけを根拠に答え、書かれていないことは推測せず棄却し、出典URLを
    末尾に添えるよう指示するプロンプトを作る。

    Args:
        query: 利用者の質問。
        hits: retrieve が返した (score, meta) タプルのリスト。

    Returns:
        LLM にそのまま渡せるプロンプト文字列。
    """
    ctx = "\n\n".join(
        f"[出典: {h['category']} / {h['source_url']} / 確認日{h['last_verified']}]\n{h['text']}"
        for _, h in hits
    )
    return (
        "あなたは大田区の資源とごみの出し方ルールの案内係です。"
        "以下の【参照情報】だけを根拠に答えてください。参照情報に書かれていないことは"
        "推測せず「区の案内では確認できませんでした」と述べ、ごみ減量推進課(03-5744-1628)を案内してください。"
        "回答末尾に必ず出典URLを示してください。\n\n"
        f"【参照情報】\n{ctx}\n\n【質問】{query}\n【回答】"
    )


def generate(prompt: str) -> str:
    """LLM_BACKEND に応じて Anthropic / ローカル Ollama を呼び分けるディスパッチャ。

    既定は "anthropic"。OTA_LLM_BACKEND=ollama でローカル生成(無料・APIキー
    不要)に切り替わる。実験単位ではバックエンドを固定すること(1変数実験)。

    Args:
        prompt: LLM に渡す入力プロンプト。

    Returns:
        応答テキスト。
    """
    if LLM_BACKEND == "ollama":
        return generate_ollama(prompt)
    return generate_anthropic(prompt)


def generate_anthropic(prompt: str) -> str:
    """Anthropic Messages API を呼び、プロンプトに対するテキスト応答を返す。

    APIキーはコードに書かず os.environ["ANTHROPIC_API_KEY"] から読む(SDK が
    自動取得)。モデルは LLM_MODEL(環境変数 OTA_LLM_MODEL で上書き可)。

    Args:
        prompt: LLM に渡す入力プロンプト。

    Returns:
        応答のテキストブロックを連結した文字列。
    """
    client = anthropic.Anthropic()  # ANTHROPIC_API_KEY を環境変数から取得
    resp = client.messages.create(
        model=LLM_MODEL,
        max_tokens=GEN_MAX_TOKENS,
        messages=[{"role": "user", "content": prompt}],
    )
    return "".join(b.text for b in resp.content if b.type == "text")


def generate_ollama(prompt: str) -> str:
    """ローカル Ollama の chat API を呼び、プロンプトに対するテキスト応答を返す。

    無料・APIキー不要・オフライン。モデルは OLLAMA_MODEL(既定 qwen3:8b、
    環境変数 OTA_OLLAMA_MODEL で上書き可)。qwen3 系の思考出力は think=False で
    無効化し、古い Ollama がこのフラグを無視した場合に備えて <think> タグも除去する。

    Args:
        prompt: LLM に渡す入力プロンプト。

    Returns:
        応答テキスト(思考タグ除去・前後空白トリム済み)。
    """
    r = requests.post(
        OLLAMA_URL,
        json={
            "model": OLLAMA_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "think": False,
            "options": {"num_predict": GEN_MAX_TOKENS},
        },
        timeout=300,  # ローカル8Bモデルは数十秒かかることがある
    )
    r.raise_for_status()
    text = r.json()["message"]["content"]
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()


def ask(query, verbose=True, index_path=INDEX_PATH):
    """1クエリを route→retrieve→棄却→生成のパイプラインに通して回答 dict を返す。

    スコープ外(route が rule_explanation 以外)なら棄却する。検索の最高スコアが
    SCORE_FLOOR 未満でも棄却する(確信度が低ければ答えない)。棄却しない場合のみ
    LLM で回答を生成する。

    Args:
        query: 利用者の質問。
        verbose: 予約フラグ(現状 body 未使用)。
        index_path: retrieve が読む索引のパス。省略時は INDEX_PATH
            (カテゴリ有りの既定索引)。INDEX_RAW_PATH を渡すとフラット索引で答える。

    Returns:
        回答を表す dict。共通キーは "abstain"(棄却したか)・"answer"(回答文)・
        "hits"(検索結果)。棄却理由に応じて "reason" / "top_score" を含む。
    """
    r = route(query)
    if r != "rule_explanation":
        return {"abstain": True, "reason": r, "answer": OUT_OF_SCOPE_MSG[r], "hits": []}
    hits = retrieve(query, index_path)
    top = hits[0][0] if hits else 0.0
    if top < SCORE_FLOOR:
        return {
            "abstain": True,
            "reason": "low_score",
            "top_score": top,
            "answer": "区の案内では確認できませんでした。ごみ減量推進課(03-5744-1628)へご確認ください。",
            "hits": hits,
        }
    answer = generate(
        contextualize(query, hits)
    )  # スタブ。未実装なら eval は retrieval のみ評価
    return {"abstain": False, "top_score": top, "answer": answer, "hits": hits}


# ---- 観測: ask パイプラインを goldenset 全問で一周し記録 (Phase 4) ------------


def observe_one(item):
    """goldenset の1問を ask() に通し、観測レコード(dict)を返す。

    実パイプライン(route→retrieve→棄却→生成)を1問走らせ、route 判定・top_k・
    top_score・生成回答・棄却有無を観測用に1レコードへまとめる。

    Args:
        item: goldenset の1問。"id" / "query" / "should_abstain" /
            "expected_category" を含む dict。

    Returns:
        観測レコード dict(id・query・routed・top_score・top_k・
        generated_answer・abstained 等)。
    """
    q = item["query"]
    res = ask(q)  # 実パイプライン（route→retrieve→棄却→生成）
    routed = route(q)  # 観測用に route 判定を別取得（ask 内部と同じ判定）
    hits = res.get("hits", [])
    top_k = [
        {
            "score": round(float(score), 4),
            "category": m.get("category"),
            "section": m.get("section"),
            "text_head": (m.get("text") or "")[:TEXT_HEAD],
        }
        for score, m in hits
    ]
    top_score = res.get("top_score")
    if top_score is None and top_k:
        top_score = top_k[0]["score"]
    return {
        "id": item["id"],
        "query": q,
        "should_abstain": item["should_abstain"],
        "expected_category": item["expected_category"],
        "routed": routed,
        "top_score": round(float(top_score), 4) if top_score is not None else None,
        "top_k": top_k,
        "generated_answer": res.get("answer"),
        "abstained": res.get("abstain"),
    }


def observe(goldenset_path=Path(DATA_DIR) / "goldenset.json"):
    """goldenset 全問を ask に通し、観測ログと集計サマリを生成する。

    各問を observe_one で観測し、data/observation_log.jsonl(生ログ)と
    reports/observation_summary.md(集計)を書き出す副作用がある。

    Args:
        goldenset_path: 観測対象の goldenset JSON のパス。省略時は
            DATA_DIR/goldenset.json。
    """
    goldenset = json.loads(Path(goldenset_path).read_text(encoding="utf-8"))
    records = []
    for item in goldenset:
        print(f"[observe] id={item['id']}: {item['query'][:28]} ...")
        records.append(observe_one(item))
    write_observation_log(records)
    write_observation_summary(records, SCORE_FLOOR, TOP_K)
    print(
        f"[observe] {len(records)} 問を観測 -> {DATA_DIR}/observation_log.jsonl / {REPORTS_DIR}/observation_summary.md"
    )


def update_index():
    """取得→chunking→観察用ダンプ→埋め込み→索引保存を一括実行し index.npz を更新する。

    ingest / chunk / dump_for_inspection / embed / index を順に呼ぶ
    オーケストレーション関数。CLI の update-index サブコマンドから呼ばれる。
    """
    pages = ingest()  # 取得（ingestion）
    chunks = chunk(pages)  # chunking
    dump_for_inspection(chunks, CATEGORIES, len(SOURCES))  # 観察用ダンプ＋category集計
    vecs = embed([c.text for c in chunks], "passage")
    index(vecs, chunks)


def update_index_raw():
    """corpus/raw 全ページの取り込み→chunking→埋め込みを実行し index_raw.npz を作る。

    ingest_raw / chunk / embed / index を順に呼ぶオーケストレーション関数。
    カテゴリ分けをしないフラット索引の版で、既定索引(index.npz)には触れない。
    dump_for_inspection は7カテゴリ前提の集計なので呼ばない。
    CLI の update-index-raw サブコマンドから呼ばれる。
    """
    pages = ingest_raw()  # 取り込み（offline。corpus/raw を読むだけ）
    chunks = chunk(pages)  # chunking（カテゴリ有り版と同一ロジック）
    vecs = embed([c.text for c in chunks], "passage")
    index(vecs, chunks, path=INDEX_RAW_PATH)


# ---- CLI -------------------------------------------------------------------
if __name__ == "__main__":
    load_dotenv()  # .env から ANTHROPIC_API_KEY を読む（ask/observe の generate 用。export 不要）
    cmd = sys.argv[1] if len(sys.argv) > 1 else "help"
    if cmd == "update-index":
        update_index()
    elif cmd == "update-index-raw":
        update_index_raw()
    elif cmd == "ask":
        res = ask(sys.argv[2])
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif cmd == "ask-raw":
        res = ask(sys.argv[2], index_path=INDEX_RAW_PATH)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif cmd == "observe":
        observe(sys.argv[2] if len(sys.argv) > 2 else Path(DATA_DIR) / "goldenset.json")
    else:
        print(__doc__)

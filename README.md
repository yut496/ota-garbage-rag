# 大田区ごみRAG — Cloudflare 公開レイヤ

大田区のごみ出しルールを、公式サイトの記載だけを根拠に案内する **Cloudflare の
Workers AI + Vectorize + D1** 製 RAG。索引生成パイプライン（`pipeline/`）込みで**自己完結**する。

- **埋め込み / 生成**: Workers AI（埋め込み `@cf/baai/bge-m3` 1024次元 / 生成 `GEN_MODEL`）
- **ベクトル検索**: Vectorize（全件内積の置換）
- **本文・メタ**: D1（`chunks` テーブル＝単一の真実の源）
- **フロント**: 同一 Worker の Assets で静的チャットUI（CORS 不要）
- **外部APIキー不要**: 生成も完全 Workers AI（`ANTHROPIC_API_KEY` 等は使わない）

`/api/ask` の処理（route → retrieve → 棄却 → generate）は `src/index.ts` に実装。索引は
`pipeline/`（e5 でチャンク化・索引化）→ `ingest/`（bge-m3 で再埋め込み）の2段で用意する。

## Architecture

```
ブラウザ（chat UI）
  └─ POST /api/ask ─▶ Worker ─┬─ Workers AI … 埋め込み＋回答生成
                               ├─ Vectorize  … ベクトル検索
                               └─ D1         … 本文・メタ
```

質問を Worker が受け、**Workers AI で埋め込み → Vectorize で近傍検索 → D1 から本文を取得
→ Workers AI で回答生成**、という流れ。スコープ外（収集日・分別判定）や確信度の低い質問は
答えずに棄却する。チャットUIは同じ Worker が静的配信する。

## Composition

```
ota-garbage-rag/
  wrangler.toml           # bindings（AI / VECTORIZE / DB / ASSETS）と vars
  src/index.ts            # Worker 本体（/api/ask と静的配信）
  public/                 # チャットUI（index.html / app.js / style.css）
  test/                   # Vitest（棄却 / レート制限 / Turnstile）
  ingest/                 # ②Cloudflare 投入（bge-m3 再埋め込み）
    schema.sql            #   D1 スキーマ（コミット可）
    requirements.txt      #   numpy / requests
    build_payload.py      #   pipeline/data/index_raw.npz → bge-m3 → NDJSON + SQL
    vectors.ndjson        #   生成物（gitignore）
    chunks.sql            #   生成物・大田区本文を含む（gitignore）
  pipeline/               # ①索引生成（e5 / torch）
    rag.py helper.py constant.py   # チャンク化 + e5 索引（update-index-raw）
    requirements.txt      #   sentence-transformers ほか
    corpus/               #   スクレイプHTML（gitignore）
    data/index_raw.npz    #   索引出力（gitignore）
```

## チャンク生成（データ準備）

公開前に一度だけ実行する、索引データを用意する流れ。ステップ1〜3は `pipeline/`
（`python rag.py update-index-raw` で `data/index_raw.npz` を生成）、4〜5 は `ingest/` が担う:

1. **元データ** — 大田区公式サイト `/seikatsu/gomi/` 配下の取得HTML（`pipeline/corpus/raw`、176ページ）。
2. **本文抽出** — `<main>` を取り出し、ヘッダ・ナビ・フッタなどの構造ノイズを除去。
3. **チャンク分割 + e5 索引** — 見出し（h2/h3）でセクション分割（見出しを各チャンク先頭に残す。表は
   行を分断せず、長文は約700字で分割）→ e5 で埋め込み `pipeline/data/index_raw.npz` を出力。全1331チャンク。
   1チャンク＝ `text / category / source_url / section / last_verified`。
4. **再埋め込み** — `ingest/build_payload.py` が各チャンク本文を Workers AI
   （`@cf/baai/bge-m3`）で 1024次元ベクトルに変換（e5 ベクトルは使わずテキストのみ利用）。id は内容ハッシュ。
5. **投入** — ベクトルを Vectorize（`vectors.ndjson`）、本文・メタを D1（`chunks.sql`）へロード。

## リクエストの流れ（質問 → 回答）

`POST /api/ask` が質問を受けてから回答を返すまで（`src/index.ts`）:

1. **入口ルーティング** — 質問を正規表現で判定。「収集日」「これは何ごみ？（分別判定）」は
   スコープ外として即棄却し、案内文を返す。
2. **クエリ埋め込み** — 質問を Workers AI（`@cf/baai/bge-m3`）で 1024次元ベクトルに変換。
3. **ベクトル検索** — Vectorize で近い順に上位4件（cosine）を取得。
4. **本文取得** — 得た id で D1 を引き、本文・出典URL・確認日を取り出す
   （Vectorize のスコア順に並べ直す）。
5. **確信度による棄却** — 最高スコアが `SCORE_FLOOR` 未満なら答えず、問い合わせ先を案内。
6. **回答生成** — 取得した参照情報だけを根拠に Workers AI（`GEN_MODEL`）が回答を生成し、
   末尾に出典URLを添える。
7. **応答** — `{ abstain, answer, hits, top_score }` を JSON で返し、UI が回答と出典を表示。

## 前提（ユーザー側）

- Cloudflare アカウント（Workers 有料/無料いずれも可。Workers AI は無料枠 10,000 Neurons/日）。
- `CLOUDFLARE_ACCOUNT_ID` と Workers AI 実行権限を持つ **API トークン**（ingest 用）。
- Node.js（wrangler / npm）と Python3（`ingest/`・`pipeline/` 実行用。各 `requirements.txt` で venv 構築）。

## デプロイ手順（Phase A: 最短公開）

```bash
npm install
npx wrangler login                       # ブラウザ認証（ユーザー操作）

# 1) Vectorize インデックス作成（bge-m3 = 1024次元 / cosine）
npx wrangler vectorize create ota-gomi-raw --dimensions=1024 --metric=cosine

# 2) D1 作成 → 出力された database_id を wrangler.toml の PLACEHOLDER に貼る
npx wrangler d1 create ota-gomi-db
npx wrangler d1 execute ota-gomi-db --file=./ingest/schema.sql --remote

# 3) 再埋め込み（同梱 pipeline/data/index_raw.npz を bge-m3 で。まず形状確認 → 本番）
python3 -m venv .venv && .venv/bin/pip install -r ingest/requirements.txt
export CLOUDFLARE_ACCOUNT_ID=xxxxxxxx
export CLOUDFLARE_API_TOKEN=yyyyyyyy
.venv/bin/python ingest/build_payload.py --limit 5   # 5件で疎通確認
.venv/bin/python ingest/build_payload.py             # 全1331件
#    ※ index_raw.npz を作り直す場合は先に pipeline で:
#      cd pipeline && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt \
#        && .venv/bin/python rag.py update-index-raw && cd ..

# 4) データロード（upsert=冪等。再投入しても同一 id は上書き）
npx wrangler vectorize upsert ota-gomi-raw --file=./ingest/vectors.ndjson
npx wrangler d1 execute ota-gomi-db --file=./ingest/chunks.sql --remote

# 5) デプロイ
npx wrangler deploy
```

デプロイ後、表示された `*.workers.dev` の URL をブラウザで開くとチャットUIが出ます。

### 動作確認（代表クエリ）

- 回答系: 「粗大ごみの申込方法を教えて」→ 出典付きで回答
- 分別判定の棄却: 「ボールペンは何ごみ？」→ route で即棄却（案内文）
- 収集日の棄却: 「私の家の収集日は何曜日？」→ route で即棄却（案内文）

> **棄却時は参照ページ（`hits`）を返しません。** route 由来・低スコアいずれの棄却でも
> `hits: []` とし、「確認できませんでした」と言いつつ出典リンクを出す矛盾を避けています。
> 出典は `abstain: false`（回答した）ときだけ付きます。

API を直接叩く場合:

```bash
curl -s https://<your-worker>.workers.dev/api/ask \
  -H 'content-type: application/json' \
  -d '{"query":"プラスチックの出し方は？"}' | jq
```

### テスト

棄却時に参照ページを返さないこと・レート制限(429)・Turnstile(403/通過)を Vitest で
固定しています（bindings をモックするため実 API・ネット不要）:

```bash
npm test
```

## セキュリティ（レート制限・Turnstile）

`/api/ask` は LLM 生成を伴うため濫用対策を組み込んでいる。**フェイルクローズ**設計:
保護が適用できない状態ではリクエストを拒否する。未設定（構成不備）は **503**
`{"error":"misconfigured"}`、検証失敗は 403/429。つまり**レート制限バインディングと
Turnstile シークレットの両方を設定しないと `/api/ask` は使えない**。

### レート制限（IP 単位）
`wrangler.toml` の `[[ratelimits]]`（複数形）で有効。既定 20 req/min/IP、超過すると **429** を返す。
バインディング欠如・`limit()` の障害時は **503**（制限が効かない状態で通さない）。

```toml
[[ratelimits]]
name = "RATE_LIMITER"
namespace_id = "1001"

  [ratelimits.simple]   # ← インライン { limit=.., period=.. } は効かない。サブテーブルで書く
  limit = 20
  period = 60           # period は 10 または 60 のみ
```

注意: `simple` を**インラインテーブル**（`simple = { limit = 20, period = 60 }`）で書くと
wrangler が API に渡せず、`limit()` が常に成功して**制限が効かない**。上記の
`[ratelimits.simple]` サブテーブル形式で書くこと。緩さは `limit` / `period` で調整。

### Turnstile（ボット検証）
1. ダッシュボードの **Turnstile** でウィジェットを追加し、**サイトキー**（公開）と
   **シークレットキー**（秘匿）を発行。ドメインに `*.workers.dev`（または独自ドメイン）を登録。
2. サイトキーを `wrangler.toml` の `[vars] TURNSTILE_SITE_KEY` に、シークレットを
   `npx wrangler secret put TURNSTILE_SECRET_KEY` に設定。
3. **両方必須**（フェイルクローズ）。シークレット未設定だと `/api/ask` は常に **503**、
   サイトキー未設定だとフロントがウィジェットを初期化できず送信をブロックする。
   トークン欠落・不正・siteverify 到達不能時は **403** を返す。

ローカル開発・動作確認には Cloudflare の**テストキー**（常に成功・公開情報）が使える:
- サイトキー: `1x00000000000000000000AA`
- シークレット: `1x0000000000000000000000000000000AA`

ローカルは `cp .dev.vars.example .dev.vars` で両方をテストキーに上書きする（`wrangler dev` は
レート制限バインディングを in-memory でエミュレートするが、Turnstile にローカルエミュレータは
無く、ウィジェット配信と siteverify のみ外向き通信が発生する）。本番相当の確認は
`wrangler secret put TURNSTILE_SECRET_KEY` にテストシークレットを入れる。

> フロントは `/api/config` でサイトキーを取得してウィジェットを描画し、トークンは1問ごとに
> `turnstile.reset()` で更新する。初期化に失敗した場合は送信自体をブロックする（フェイルクローズ）。

## チューニング（再デプロイ不要な範囲）

`wrangler.toml` の `[vars]` を編集して `npx wrangler deploy`（または `wrangler.toml` を
変えずダッシュボードの環境変数で上書き）:

- `SCORE_FLOOR`: 棄却閾値。**bge-m3 の暫定値は 0.5**。Phase B で goldenset により再校正。
- `GEN_MODEL`: 生成モデル。70B が Neuron 無料枠を圧迫する場合は中型に切替。

## Phase B（公開後の品質改善。別途）

- `SCORE_FLOOR` 再校正（goldenset 15問で分布を採り、回答すべき問／棄却すべき問を分離する閾値へ。
  goldenset は元 PoC `garbage-disposal-rag/data/goldenset.json` 側にあり本リポには未同梱）。
- ナビ混入対策（raw の text 先頭に混じる「ページ番号／更新日」等を ingest 時に除外、
  または `NAV_SECTIONS` 相当の section を落とす）。
- カテゴリ付与（`URL_CATEGORY` を `source_url` に部分適用し D1/Vectorize metadata へ）。
- 生成モデルの A/B、評価ログの D1 保存、FTS ハイブリッド検索など。

## 注意

- `wrangler dev` は Vectorize / Workers AI をローカルエミュレートせず本番アカウントを叩く
  （Neuron を消費する）。D1 はローカル可。
- `ingest/{vectors.ndjson,chunks.sql}`・`pipeline/{corpus,data}` は大田区サイトのスクレイプ派生物の
  ため **コミットしない**（`.gitignore` 済み）。コミットするのはコードと `schema.sql` のみ。

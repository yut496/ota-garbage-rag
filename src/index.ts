/// <reference types="@cloudflare/workers-types" />
/**
 * 大田区ごみ出しルール RAG — Cloudflare Worker
 *
 * 既存 Python 版 `rag.py` の ask() パイプライン（route → retrieve → 棄却 → generate）を
 * edge に逐語移植したもの。差分は実行基盤のみ:
 *   - numpy 全件内積      → Vectorize.query
 *   - SentenceTransformer → Workers AI（@cf/baai/bge-m3）
 *   - meta 同梱 .npz      → D1（chunks テーブル）を id で join
 *
 * route / 棄却メッセージ / contextualize の文言は constant.py・rag.py と一致させている。
 */

export interface Env {
  AI: Ai;
  VECTORIZE: Vectorize;
  DB: D1Database;
  ASSETS: Fetcher;
  GEN_MODEL: string;   // wrangler.toml [vars]
  SCORE_FLOOR: string; // wrangler.toml [vars]（bge-m3 で再校正する暫定値）
  // ---- 濫用対策（未設定・障害時は拒否＝フェイルクローズ）----
  RATE_LIMITER?: RateLimit;      // バインディング欠如・limit() 障害時は /api/ask が 503
  TURNSTILE_SECRET_KEY?: string; // secret。未設定なら /api/ask は 503
  TURNSTILE_SITE_KEY?: string;   // 公開サイトキー。/api/config でフロントへ配信
}

const TOP_K = 1;
const EMB_MODEL = "@cf/baai/bge-m3";
const GEN_MAX_TOKENS = 600;

// ---- 境界ルーター（constant.py:69-76 の正規表現を逐語移植）----
const ITEM_CLASSIFY_PAT = /(は何ごみ|は何ゴミ|何ごみ\?|何ゴミ\?|どのごみ|どう捨て|捨て方は\s*$)/;
const COLLECTION_DAY_PAT = /(収集日|何曜日|いつ出せ|いつ収集|回収日)/;

const OUT_OF_SCOPE_MSG: Record<string, string> = {
  collection_day:
    "収集日は集積所の看板または大田区ごみ分別アプリでご確認ください（住所により異なります）。",
  item_classify:
    "品目ごとの分別区分は大田区ごみ分別アプリの分別辞典でご確認ください。本回答は出し方ルールの解説に限定しています。",
};

const LOW_SCORE_MSG =
  "区の案内では確認できませんでした。ごみ減量推進課(03-5744-1628)へご確認ください。";
const RATE_LIMITED_MSG = "アクセスが集中しています。少し時間をおいて再度お試しください。";
const TURNSTILE_FAILED_MSG = "認証に失敗しました。ページを再読み込みしてお試しください。";
const MISCONFIGURED_MSG =
  "サーバの設定が完了していないため受け付けられません。管理者にお問い合わせください。";

type Row = {
  id: string;
  text: string;
  category: string;
  source_url: string;
  section: string;
  last_verified: string;
};
type Hit = Row & { score: number };

/** クエリを 3系統（collection_day / item_classify / rule_explanation）に振り分ける（rag.py:77-94）。 */
function route(query: string): "collection_day" | "item_classify" | "rule_explanation" {
  if (COLLECTION_DAY_PAT.test(query)) return "collection_day";
  if (ITEM_CLASSIFY_PAT.test(query)) return "item_classify";
  return "rule_explanation";
}

/** 検索ヒットを【参照情報】に整形し生成プロンプトを組み立てる（rag.py:331-354 の逐語移植）。 */
function contextualize(query: string, hits: Hit[]): string {
  const ctx = hits
    .map(
      (h) =>
        `[出典: ${h.category} / ${h.source_url} / 確認日${h.last_verified}]\n${h.text}`,
    )
    .join("\n\n");
  return (
    "あなたは大田区の資源とごみの出し方ルールの案内係です。" +
    "以下の【参照情報】だけを根拠に答えてください。参照情報に書かれていないことは" +
    "推測せず「区の案内では確認できませんでした」と述べ、ごみ減量推進課(03-5744-1628)を案内してください。" +
    "回答末尾に必ず出典URLを示してください。\n\n" +
    `【参照情報】\n${ctx}\n\n【質問】${query}\n【回答】`
  );
}

// Workers AI のモデル入出力型は workers-types のバージョン差が大きく、動的モデル名
// (env.GEN_MODEL) も扱うため、run 呼び出しの型を1箇所だけ緩くラップする。
async function aiRun(env: Env, model: string, input: Record<string, unknown>): Promise<any> {
  return (env.AI as unknown as { run: (m: string, i: unknown) => Promise<any> }).run(model, input);
}

/** クエリを bge-m3 で 1024次元ベクトルに変換する（passage 側 ingest と同一モデル）。 */
async function embedQuery(env: Env, query: string): Promise<number[]> {
  const res = await aiRun(env, EMB_MODEL, { text: [query] });
  const data: number[][] | undefined = res.data ?? res.response;
  if (!data || !data[0]) throw new Error("embedding failed");
  return data[0];
}

/** 完全 Workers AI で回答生成する（GEN_MODEL は wrangler.toml で切替可能）。 */
async function generate(env: Env, prompt: string): Promise<string> {
  const res = await aiRun(env, env.GEN_MODEL, {
    messages: [{ role: "user", content: prompt }],
    max_tokens: GEN_MAX_TOKENS,
  });
  return String(res.response ?? "").trim();
}

function jsonResponse(obj: unknown, status = 200): Response {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { "content-type": "application/json; charset=utf-8" },
  });
}

/** Turnstile トークンを Cloudflare の siteverify で検証する（成功なら true）。
 *  siteverify への通信失敗・応答不正も false＝不合格扱い（フェイルクローズ）。 */
async function verifyTurnstile(secret: string, token: string, ip: string): Promise<boolean> {
  try {
    const form = new URLSearchParams({ secret, response: token, remoteip: ip });
    const res = await fetch("https://challenges.cloudflare.com/turnstile/v0/siteverify", {
      method: "POST",
      body: form,
    });
    const data = (await res.json()) as { success?: boolean };
    return data.success === true;
  } catch {
    return false;
  }
}

/** POST /api/ask 本体（rag.py:424-457 の ask() を移植）。 */
async function handleAsk(req: Request, env: Env): Promise<Response> {
  let body: { query?: unknown; turnstileToken?: unknown };
  try {
    body = await req.json();
  } catch {
    return jsonResponse({ error: "invalid json" }, 400);
  }
  const query = String(body?.query ?? "").trim();
  if (!query) return jsonResponse({ error: "query required" }, 400);
  if (query.length > 500) return jsonResponse({ error: "query too long" }, 400);

  const ip = req.headers.get("CF-Connecting-IP") ?? "unknown";

  // 0a. レート制限（IP 単位。バインディング欠如・障害時は 503＝フェイルクローズ）
  if (!env.RATE_LIMITER) {
    return jsonResponse({ error: "misconfigured", answer: MISCONFIGURED_MSG }, 503);
  }
  try {
    const { success } = await env.RATE_LIMITER.limit({ key: ip });
    if (!success) return jsonResponse({ error: "rate_limited", answer: RATE_LIMITED_MSG }, 429);
  } catch {
    return jsonResponse({ error: "misconfigured", answer: MISCONFIGURED_MSG }, 503);
  }

  // 0b. Turnstile 検証（secret 未設定は 503＝フェイルクローズ。トークン欠落・検証失敗は 403）
  if (!env.TURNSTILE_SECRET_KEY) {
    return jsonResponse({ error: "misconfigured", answer: MISCONFIGURED_MSG }, 503);
  }
  const token = String(body?.turnstileToken ?? "");
  if (!token || !(await verifyTurnstile(env.TURNSTILE_SECRET_KEY, token, ip))) {
    return jsonResponse({ error: "turnstile_failed", answer: TURNSTILE_FAILED_MSG }, 403);
  }

  // 1. route: スコープ外は入口で即棄却
  const r = route(query);
  if (r !== "rule_explanation") {
    return jsonResponse({ abstain: true, reason: r, answer: OUT_OF_SCOPE_MSG[r], hits: [] });
  }

  // 2. retrieve: bge-m3 埋め込み → Vectorize 検索 → D1 で本文/メタ取得
  const qvec = await embedQuery(env, query);
  const vres = await env.VECTORIZE.query(qvec, { topK: TOP_K, returnMetadata: "none" });
  let hits: Hit[] = [];
  const ids = vres.matches.map((m) => m.id);
  if (ids.length) {
    const placeholders = ids.map(() => "?").join(",");
    const rows = await env.DB.prepare(
      `SELECT id, text, category, source_url, section, last_verified FROM chunks WHERE id IN (${placeholders})`,
    )
      .bind(...ids)
      .all<Row>();
    // D1 の IN は順序非保証 → Vectorize のスコア順に並べ直す
    const byId = new Map((rows.results ?? []).map((row) => [row.id, row]));
    hits = vres.matches
      .map((m) => {
        const row = byId.get(m.id);
        return row ? { score: m.score, ...row } : null;
      })
      .filter((x): x is Hit => x !== null);
  }

  // 3. 棄却: 最高スコアが SCORE_FLOOR 未満なら答えない
  //    hits はレスポンスに含める（評価時に retrieval を観測するため）。
  //    「確認できませんでした」と言いつつ出典を出す矛盾の回避は UI 層が担う
  //    （public/app.js が abstain 時は出典を表示しない）。
  const top = hits.length ? hits[0].score : 0;
  const floor = parseFloat(env.SCORE_FLOOR);
  if (top < floor) {
    return jsonResponse({
      abstain: true,
      reason: "low_score",
      top_score: top,
      answer: LOW_SCORE_MSG,
      hits,
    });
  }

  // 4. generate: 参照情報だけを根拠に回答
  const answer = await generate(env, contextualize(query, hits));
  return jsonResponse({ abstain: false, top_score: top, answer, hits });
}

export default {
  async fetch(req: Request, env: Env): Promise<Response> {
    const url = new URL(req.url);
    if (url.pathname === "/api/config") {
      // フロントへ Turnstile の公開サイトキーを渡す（フェイルクローズのため /api/ask は
      // 常にトークン必須。siteKey が null ならフロントはウィジェットを初期化できず送信をブロックする）。
      // eval は評価ランナー（pipeline/observe_prod.py）が実行時設定を観測ログの
      // _meta に記録するためのスナップショット（公開して無害な値のみ）。
      return jsonResponse({
        siteKey: env.TURNSTILE_SITE_KEY ?? null,
        eval: {
          topK: TOP_K,
          scoreFloor: env.SCORE_FLOOR,
          genModel: env.GEN_MODEL,
          embModel: EMB_MODEL,
        },
      });
    }
    if (url.pathname === "/api/ask") {
      if (req.method !== "POST") return jsonResponse({ error: "method not allowed" }, 405);
      try {
        return await handleAsk(req, env);
      } catch (e) {
        return jsonResponse({ error: "internal error", detail: String(e) }, 500);
      }
    }
    // それ以外は静的チャットUI（public/）を配信
    return env.ASSETS.fetch(req);
  },
};

import { describe, it, expect } from "vitest";
import worker from "../src/index";

// bindings をモックした env を作る。score で「低スコア棄却 / 正常系」を作り分ける。
// route 由来の棄却は retrieve 前に返るため、これらのモックは呼ばれない。
function mockEnv(score: number) {
  const row = {
    id: "c1",
    text: "【プラスチック】容器包装プラスチックは中身をすすいでから出してください。",
    category: "未分類",
    source_url: "https://www.city.ota.tokyo.jp/seikatsu/gomi/example.html",
    section: "プラスチックの出し方",
    last_verified: "2026-07-05",
  };
  return {
    SCORE_FLOOR: "0.5",
    GEN_MODEL: "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
    AI: {
      run: async (model: string) =>
        model === "@cf/baai/bge-m3"
          ? { data: [[0.1, 0.2, 0.3]] } // クエリ埋め込み（次元は VECTORIZE がモックなので不問）
          : { response: "テスト用の生成回答。" }, // 生成
    },
    VECTORIZE: {
      query: async () => ({ matches: [{ id: "c1", score }] }),
    },
    DB: {
      prepare: () => ({
        bind: () => ({ all: async () => ({ results: [row] }) }),
      }),
    },
    ASSETS: { fetch: async () => new Response("assets") },
    RATE_LIMITER: { limit: async () => ({ success: true }) },
  } as unknown as Parameters<typeof worker.fetch>[1];
}

function ask(query: string, env: ReturnType<typeof mockEnv>) {
  const req = new Request("https://example.test/api/ask", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ query }),
  });
  return worker.fetch(req, env);
}

describe("abstain 時は参照ページ(hits)を返さない", () => {
  it("route 棄却(collection_day): 収集日の質問は棄却し hits は空", async () => {
    const res = await ask("収集日は何曜日ですか？", mockEnv(0.9));
    const body = await res.json();
    expect(body.abstain).toBe(true);
    expect(body.reason).toBe("collection_day");
    expect(body.hits).toEqual([]);
  });

  it("route 棄却(item_classify): 分別判定の質問は棄却し hits は空", async () => {
    const res = await ask("ボールペンは何ごみ？", mockEnv(0.9));
    const body = await res.json();
    expect(body.abstain).toBe(true);
    expect(body.reason).toBe("item_classify");
    expect(body.hits).toEqual([]);
  });

  it("低スコア棄却: top_score < SCORE_FLOOR なら棄却し hits は空(参照ページを含まない)", async () => {
    const res = await ask("プラスチックの出し方を教えて", mockEnv(0.3));
    const body = await res.json();
    expect(body.abstain).toBe(true);
    expect(body.reason).toBe("low_score");
    expect(body.hits).toEqual([]);
    // 出典URLがどこにも漏れていないこと
    expect(JSON.stringify(body)).not.toContain("source_url");
    expect(JSON.stringify(body)).not.toContain("city.ota.tokyo.jp");
  });

  it("対照(正常系): 棄却しない場合は hits に出典が含まれる", async () => {
    const res = await ask("プラスチックの出し方を教えて", mockEnv(0.9));
    const body = await res.json();
    expect(body.abstain).toBe(false);
    expect(body.hits.length).toBeGreaterThan(0);
    expect(body.hits[0].source_url).toContain("city.ota.tokyo.jp");
  });
});

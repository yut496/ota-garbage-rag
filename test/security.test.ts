import { describe, it, expect, vi, afterEach } from "vitest";
import worker from "../src/index";

// bindings をモックした env。既定はレート制限 OK・Turnstile 無効（secret 未設定）。
// overrides で RATE_LIMITER / TURNSTILE_SECRET_KEY を差し替えて各ケースを作る。
function baseEnv(overrides: Record<string, unknown> = {}) {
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
        model === "@cf/baai/bge-m3" ? { data: [[0.1, 0.2, 0.3]] } : { response: "テスト回答。" },
    },
    VECTORIZE: { query: async () => ({ matches: [{ id: "c1", score: 0.9 }] }) }, // 高スコア=通れば回答
    DB: { prepare: () => ({ bind: () => ({ all: async () => ({ results: [row] }) }) }) },
    ASSETS: { fetch: async () => new Response("assets") },
    RATE_LIMITER: { limit: async () => ({ success: true }) },
    ...overrides,
  } as unknown as Parameters<typeof worker.fetch>[1];
}

function ask(env: ReturnType<typeof baseEnv>, body: Record<string, unknown>) {
  const req = new Request("https://example.test/api/ask", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  return worker.fetch(req, env);
}

afterEach(() => vi.unstubAllGlobals());

describe("レート制限", () => {
  it("RATE_LIMITER が success:false を返すと 429", async () => {
    const env = baseEnv({ RATE_LIMITER: { limit: async () => ({ success: false }) } });
    const res = await ask(env, { query: "プラスチックの出し方" });
    expect(res.status).toBe(429);
    expect((await res.json()).error).toBe("rate_limited");
  });
});

describe("Turnstile", () => {
  it("secret 設定時、トークン欠落は 403", async () => {
    const env = baseEnv({ TURNSTILE_SECRET_KEY: "secret" });
    const res = await ask(env, { query: "プラスチックの出し方" }); // token 無し
    expect(res.status).toBe(403);
    expect((await res.json()).error).toBe("turnstile_failed");
  });

  it("不正トークンは 403（siteverify=false）", async () => {
    vi.stubGlobal("fetch", async () => new Response(JSON.stringify({ success: false })));
    const env = baseEnv({ TURNSTILE_SECRET_KEY: "secret" });
    const res = await ask(env, { query: "プラスチックの出し方", turnstileToken: "bad" });
    expect(res.status).toBe(403);
  });

  it("正トークンは通過して回答（siteverify=true）", async () => {
    vi.stubGlobal("fetch", async () => new Response(JSON.stringify({ success: true })));
    const env = baseEnv({ TURNSTILE_SECRET_KEY: "secret" });
    const res = await ask(env, { query: "プラスチックの出し方", turnstileToken: "good" });
    expect(res.status).toBe(200);
    const body = await res.json();
    expect(body.abstain).toBe(false);
    expect(body.hits.length).toBeGreaterThan(0);
  });
});

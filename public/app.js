// 大田区ごみRAG チャットUI。/api/ask を叩き、回答・棄却理由・出典(hits)を表示する。
// Turnstile のトークンを毎回付与し、1問ごとに更新する。
// フェイルクローズ: ウィジェットを初期化できない場合はトークン無しで送らず、送信をブロックする。
const form = document.getElementById("form");
const input = document.getElementById("query");
const log = document.getElementById("log");
const sendBtn = document.getElementById("send");

// ---- Turnstile 状態 ----
let turnstileReady = false; // ウィジェット初期化済み。false の間は送信をブロック
let turnstileToken = null;
let turnstileWidgetId = null;

/** ログに1件のバブルを追加して返す（本文は後から差し替え可能）。 */
function addBubble(role, text) {
  const el = document.createElement("div");
  el.className = `bubble bubble--${role}`;
  el.textContent = text;
  log.appendChild(el);
  log.scrollTop = log.scrollHeight;
  return el;
}

/** 検索ヒットの出典リストを組み立てて回答バブルに添える。 */
function renderSources(bubble, hits) {
  if (!hits || !hits.length) return;
  const urls = [...new Set(hits.map((h) => h.source_url).filter(Boolean))];
  if (!urls.length) return;
  const box = document.createElement("div");
  box.className = "sources";
  box.innerHTML =
    "<span class='sources__label'>参照ページ</span>" +
    urls
      .map((u) => `<a href="${u}" target="_blank" rel="noopener">${u}</a>`)
      .join("");
  bubble.appendChild(box);
}

async function ask(query) {
  addBubble("user", query);
  const answer = addBubble("bot", "調べています…");
  answer.classList.add("bubble--loading");
  sendBtn.disabled = true;

  try {
    const res = await fetch("/api/ask", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ query, turnstileToken }),
    });
    const data = await res.json();
    answer.classList.remove("bubble--loading");

    // 429（レート制限）/ 403（Turnstile）/ 400 などは answer（案内文）を優先表示
    if (!res.ok || data.error) {
      answer.textContent = data.answer || `エラー: ${data.error || res.status}`;
      answer.classList.add("bubble--error");
      return;
    }

    answer.textContent = data.answer || "(回答が空でした)";
    if (data.abstain) {
      const tag = document.createElement("span");
      tag.className = "tag";
      tag.textContent = data.reason === "low_score" ? "確信度が低いため棄却" : "対象外のため棄却";
      answer.prepend(tag);
    } else {
      // 出典は回答時のみ表示（棄却時も API は hits を返すが、
      // 「確認できませんでした」と言いつつ出典を出す矛盾を避けるため UI では出さない）
      renderSources(answer, data.hits);
    }
  } catch (e) {
    answer.classList.remove("bubble--loading");
    answer.textContent = `通信エラー: ${e}`;
    answer.classList.add("bubble--error");
  } finally {
    sendBtn.disabled = false;
    // 次の質問用にトークンを更新（Turnstile トークンは1回使い切り）
    if (turnstileWidgetId !== null && window.turnstile) {
      turnstileToken = null;
      window.turnstile.reset(turnstileWidgetId);
    }
  }
}

form.addEventListener("submit", (e) => {
  e.preventDefault();
  const q = input.value.trim();
  if (!q) return;
  // フェイルクローズ: 初期化未完了・トークン未取得のうちは送らない
  if (!turnstileReady || !turnstileToken) {
    addBubble("bot", "認証（Turnstile）を完了してからもう一度お試しください。").classList.add(
      "bubble--error",
    );
    return;
  }
  input.value = "";
  ask(q);
});

// Enter で送信 / Shift+Enter で改行
input.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    form.requestSubmit();
  }
});

// ---- Turnstile 初期化（/api/config でサイトキーを取得）----
function whenTurnstileReady(cb) {
  if (window.turnstile && typeof window.turnstile.render === "function") return cb();
  const timer = setInterval(() => {
    if (window.turnstile && typeof window.turnstile.render === "function") {
      clearInterval(timer);
      cb();
    }
  }, 100);
}

async function initTurnstile() {
  try {
    const cfg = await (await fetch("/api/config")).json();
    if (!cfg.siteKey) throw new Error("siteKey 未設定");
    whenTurnstileReady(() => {
      turnstileWidgetId = window.turnstile.render("#ts-widget", {
        sitekey: cfg.siteKey,
        callback: (token) => {
          turnstileToken = token;
        },
        "error-callback": () => {
          turnstileToken = null;
        },
        "expired-callback": () => {
          turnstileToken = null;
        },
      });
      turnstileReady = true;
    });
  } catch {
    // フェイルクローズ: 初期化に失敗したら送信を止める（トークン無しで送らない）
    sendBtn.disabled = true;
    addBubble("bot", "認証を初期化できませんでした。ページを再読み込みしてお試しください。").classList.add(
      "bubble--error",
    );
  }
}

initTurnstile();

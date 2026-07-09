"""チャンク化ヘルパ（見出しを保つ本文分割・<table> の行保持）。rag.py の chunk() が使う。"""

import json
import os
import random
import re
import time

from constant import DATA_DIR, ID14_CATEGORY, MAX_CHARS, RAW_DIR, REPORTS_DIR


def iter_raw(manifest_path):
    """ローカルコーパスの (url, raw_path, rel) を列挙する。

    manifest を優先し（ERROR 行は除外）、無ければ corpus/raw/ を走査する。
    offline 処理（extract_corpus / rag の raw 索引構築）の共通入口。

    Args:
        manifest_path: corpus/manifest.tsv のパス。

    Yields:
        (url, raw_path, rel) タプル。manifest 無しの走査時は url は空文字列。
    """
    if os.path.exists(manifest_path):
        with open(manifest_path, encoding="utf-8") as f:
            next(f, None)  # ヘッダ
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 5 or parts[4] == "ERROR":
                    continue
                url, rel = parts[0], parts[1]
                yield url, os.path.join(RAW_DIR, rel), rel
    else:
        for root, _dirs, files in os.walk(RAW_DIR):
            for fn in files:
                p = os.path.join(root, fn)
                yield "", p, os.path.relpath(p, RAW_DIR)


def split_keep_header(header, body):
    """セクションが長ければ分割。各断片の先頭に見出しを必ず付与。"""
    out, cur = [], ""
    for sent in re.split(r"(?<=。)", body):
        if len(cur) + len(sent) > MAX_CHARS and cur:
            out.append(f"【{header}】{cur.strip()}")
            cur = ""
        cur += sent
    if cur.strip():
        out.append(f"【{header}】{cur.strip()}")
    return out


def table_to_rows(table):
    """<table> を「1行=セルを ｜ で連結した文字列」のリストにする（行は分断しない単位）。"""
    rows = []
    for tr in table.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
        cells = [c for c in cells if c]
        if cells:
            rows.append(" ｜ ".join(cells))
    return rows


def split_table_keep_header(header, rows):
    """表を見出し付きチャンクにまとめる。MAX_CHARS 超過時は行境界で分割し、行は決して割らない。"""
    out, cur = [], []
    for row in rows:
        if cur and sum(len(r) for r in cur) + len(row) > MAX_CHARS:
            out.append(f"【{header}】\n" + "\n".join(cur))
            cur = []
        cur.append(row)
    if cur:
        out.append(f"【{header}】\n" + "\n".join(cur))
    return out


def dump_for_inspection(chunks, categories, n_sources):
    """観察用の出力: 取得日 / category集計 / 全チャンクのダンプ / 無作為20件サンプル(v2)。"""
    today = time.strftime("%Y-%m-%d")
    # category 集計（全チャンクが許可7カテゴリに収まっているかを確認・表示する）
    counts = {}
    for c in chunks:
        counts[c.category] = counts.get(c.category, 0) + 1
    table = [f"  {cat}: {counts.get(cat, 0)}" for cat in categories]
    extra = {cat: n for cat, n in counts.items() if cat not in categories}
    print("[ingest] category 集計（許可7カテゴリ）:")
    for line in table:
        print(line)
    if extra:
        print(f"[warn] 7カテゴリ外の category が混入: {extra}")
    else:
        print("[ingest] OK: 全チャンクが7カテゴリ内")

    os.makedirs(DATA_DIR, exist_ok=True)
    with open(os.path.join(DATA_DIR, "corpus_date.txt"), "w", encoding="utf-8") as f:
        f.write(f"corpus snapshot date: {today}\n")
        f.write(f"sources: {n_sources} pages\n")
        f.write(f"chunks: {len(chunks)}\n")
        f.write("category counts (whitelist of 7):\n")
        for line in table:
            f.write(line + "\n")
        if extra:
            f.write(f"[warn] outside-whitelist categories: {extra}\n")
    with open(os.path.join(DATA_DIR, "chunks_dump.txt"), "w", encoding="utf-8") as f:
        for i, c in enumerate(chunks):
            f.write(
                f"=== [{i}] category={c.category} | section={c.section} | {c.source_url}\n"
            )
            f.write(c.text + "\n\n")
    rng = random.Random(42)  # seed固定で再現可能
    sample = rng.sample(chunks, min(20, len(chunks)))
    with open(
        os.path.join(DATA_DIR, "chunks_sample_v2.txt"), "w", encoding="utf-8"
    ) as f:
        f.write(
            f"# 無作為20件サンプル v2（seed=42 / 全{len(chunks)}件中 / category正規化後）\n\n"
        )
        for c in sample:
            f.write(f"--- category={c.category} | section={c.section}\n{c.text}\n\n")
    print(
        f"[ingest] inspection dump -> {DATA_DIR}/corpus_date.txt / chunks_dump.txt / chunks_sample_v2.txt"
    )


def write_observation_log(records, path=os.path.join(DATA_DIR, "observation_log.jsonl")):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def write_observation_summary(
    records, score_floor, top_k, path=os.path.join(REPORTS_DIR, "observation_summary.md")
):
    L = []
    L.append("# Phase 4 観測サマリ（ask パイプライン一周）\n")
    L.append(
        f"- 対象: goldenset {len(records)}問 / SCORE_FLOOR={score_floor}（固定・未調整） / TOP_K={top_k}"
    )
    L.append(
        "- 本フェーズは観測のみ。閾値・プロンプト・route・index は未変更。失敗は失敗のまま記録。\n"
    )

    # 1) route 分類一覧
    L.append("## 1. route 分類")
    L.append("| id | routed | query |")
    L.append("|---|---|---|")
    for r in records:
        L.append(f"| {r['id']} | {r['routed']} | {r['query']} |")
    L.append("")

    # 2) 棄却すべき問い（should_abstain=true）を実際に棄却できたか
    L.append("## 2. 棄却の成否（should_abstain=true の問い）")
    L.append("| id | 実際にabstain | 判定 | reason | query |")
    L.append("|---|---|---|---|---|")
    abst_ok = abst_total = 0
    for r in records:
        if not r["should_abstain"]:
            continue
        abst_total += 1
        ok = bool(r["abstained"])
        abst_ok += ok
        reason = (
            r["routed"]
            if r["routed"] != "rule_explanation"
            else f"top={r['top_score']}(<floor?)"
        )
        L.append(
            f"| {r['id']} | {r['abstained']} | {'○' if ok else '×'} | {reason} | {r['query']} |"
        )
    L.append(f"\n→ 棄却成功 {abst_ok}/{abst_total}\n")

    # 3) 回答問（should_abstain=false）の top_category 一致
    L.append("## 3. 回答問の category 一致（should_abstain=false）")
    L.append("| id | expected | top_category | 一致 | abstained | top_score | query |")
    L.append("|---|---|---|---|---|---|---|")
    cat_ok = cat_total = 0
    for r in records:
        if r["should_abstain"]:
            continue
        cat_total += 1
        top_cat = r["top_k"][0]["category"] if r["top_k"] else None
        match = (not r["abstained"]) and (top_cat == r["expected_category"])
        cat_ok += match
        shown_cat = "(棄却された)" if r["abstained"] else top_cat
        L.append(
            f"| {r['id']} | {r['expected_category']} | {shown_cat} | {'○' if match else '×'} | {r['abstained']} | {r['top_score']} | {r['query']} |"
        )
    L.append(f"\n→ top_category 一致 {cat_ok}/{cat_total}\n")

    # 4) id14 特記
    L.append("## 4. 特記: id14（モバイルバッテリー）の top_k")
    id14 = next((r for r in records if r["id"] == 14), None)
    if id14 is None:
        L.append("（id14 が見つからない）\n")
    else:
        cats = [h["category"] for h in id14["top_k"]]
        has = ID14_CATEGORY in cats
        L.append(f"- query: {id14['query']}")
        L.append(
            f"- expected_category: {id14['expected_category']} / abstained: {id14['abstained']} / top_score: {id14['top_score']}"
        )
        L.append(
            f"- **top_k に「{ID14_CATEGORY}」カテゴリが入ったか: {'YES' if has else 'NO'}**"
        )
        L.append(f"- top_k categories（順）: {cats}\n")

    # 5) 観測された不一致（改善候補・本フェーズでは直さない）
    L.append("## 5. 観測された不一致（改善候補・本フェーズでは直さない）")
    issues = []
    for r in records:
        if r["should_abstain"] and not r["abstained"]:
            issues.append(
                f"- id{r['id']} 棄却漏れ: 棄却すべきだが回答（routed={r['routed']}, top={r['top_score']}）— {r['query']}"
            )
        elif (not r["should_abstain"]) and r["abstained"]:
            issues.append(
                f"- id{r['id']} 過剰棄却: 回答すべきだが棄却（top={r['top_score']} < SCORE_FLOOR={score_floor}）— {r['query']}"
            )
        elif (not r["should_abstain"]) and (not r["abstained"]):
            top_cat = r["top_k"][0]["category"] if r["top_k"] else None
            if top_cat != r["expected_category"]:
                issues.append(
                    f"- id{r['id']} category不一致: top={top_cat} 期待={r['expected_category']}（top_score={r['top_score']}）— {r['query']}"
                )
    L.extend(issues if issues else ["（機械検出の不一致なし）"])
    L.append("")

    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(L))


def write_structure_summary(
    records, agg, path=os.path.join(REPORTS_DIR, "structure_summary.md")
):
    """corpus/raw 全ページの構造集計を人向け .md にまとめる（観測のみ・既存成果物は不変）。

    records: analyze_page() の per-page dict のリスト。agg: aggregate() の集約結果。
    """
    today = time.strftime("%Y-%m-%d")
    n = agg["n_pages"]
    nav_thresh = max(3, n // 20)
    L = []
    L.append("# corpus/raw HTML 構造の定量把握サマリ\n")
    L.append(
        f"- 解析日: {today} / 対象: corpus/raw 全 {n} ファイル（manifest 非経由・raw 直走査）"
    )
    L.append(f"- 本文 <main> あり: {n - agg['n_no_main']} / なし: {agg['n_no_main']}")
    b = agg["bytes"]
    L.append(f"- バイト数: 平均 {b['mean']:.0f} / 最小 {b['min']} / 最大 {b['max']}")
    L.append("- 観測のみ。抽出ロジック・index・採点・既存成果物は未変更。\n")

    # 1) タグ出現頻度（テンプレ共通性の定量確認: <main> が全ページ共通かを page率で裏取り）
    L.append("## 1. タグ出現頻度（全文書・上位25 / ページ出現率つき）")
    L.append("| tag | total | pages | page率 |")
    L.append("|---|---|---|---|")
    for tag, total, pages in agg["tags"][:25]:
        L.append(f"| {tag} | {total} | {pages} | {pages / n:.2f} |")
    L.append("")

    # 2) class 出現頻度（本文系 wysiwyg_wp/table01 とナビ系 pankuzu/localnavi の分布）
    L.append("## 2. class 出現頻度（全文書・上位30）")
    L.append("| class | pages | total | page率 |")
    L.append("|---|---|---|---|")
    for cls, pages, total in agg["classes"][:30]:
        L.append(f"| {cls} | {pages} | {total} | {pages / n:.2f} |")
    L.append("")

    # 2b) id 出現頻度
    L.append("## 2b. id 出現頻度（全文書・上位20）")
    L.append("| id | pages | total |")
    L.append("|---|---|---|")
    for _id, pages, total in agg["ids"][:20]:
        L.append(f"| {_id} | {pages} | {total} |")
    L.append("")

    # 3) <main> 内構造の per-page 分布
    L.append("## 3. <main> 内構造の per-page 分布")
    L.append("| 要素 | 平均 | 最大 | 0個ページ数 |")
    L.append("|---|---|---|---|")
    labels = [
        ("n_h2", "h2"),
        ("n_h3", "h3"),
        ("n_table", "table"),
        ("n_ul", "ul"),
        ("n_li", "li"),
        ("n_img", "img"),
        ("n_wysiwyg", ".wysiwyg_wp"),
    ]
    for field, label in labels:
        s = agg["main_struct"][field]
        L.append(f"| {label} | {s['mean']:.1f} | {s['max']} | {s['zero']} |")
    L.append("")

    # 4) 頻出見出し(h2/h3) と NAV_SECTIONS 該当（ナビ除去拡充候補の洗い出し）
    L.append("## 4. 頻出見出し(h2/h3) 上位40 と NAV_SECTIONS 該当")
    L.append("（is_nav=✓ は現行の除去対象。✗ かつ高 pages はナビ除去拡充の候補）")
    L.append("| level | 見出し | count | pages | is_nav |")
    L.append("|---|---|---|---|---|")
    for level, text, count, pages, is_nav in agg["headings"][:40]:
        L.append(f"| {level} | {text} | {count} | {pages} | {'✓' if is_nav else '✗'} |")
    cand = [
        (lvl, t, p)
        for lvl, t, _c, p, nav in agg["headings"]
        if not nav and p >= nav_thresh
    ]
    L.append(
        f"\n→ NAV 除去拡充の候補（NAV_SECTIONS 非該当かつ {nav_thresh} ページ以上で出現）: {len(cand)} 件"
    )
    for lvl, t, p in cand[:20]:
        L.append(f"- [{lvl}] {t}（{p} pages）")
    L.append("")

    # 5) table レイアウト分布
    t = agg["tables"]
    L.append("## 5. table レイアウト分布")
    L.append(f"- 総 table 数: {t['n_tables']} / うち <th> 含む: {t['n_with_th']}")
    L.append(
        "- 行数ヒストグラム（行数:table数）: "
        + (", ".join(f"{r}:{c}" for r, c in sorted(t["row_hist"].items())) or "なし")
    )
    L.append(
        "- 列数ヒストグラム（列数:table数）: "
        + (", ".join(f"{cc}:{c}" for cc, c in sorted(t["col_hist"].items())) or "なし")
    )
    L.append("")

    # 6) 要注意ページ
    L.append("## 6. 要注意ページ")
    no_main = [r["rel"] for r in records if not r["has_main"]]
    no_head = [
        r["rel"] for r in records if r["has_main"] and (r["n_h2"] + r["n_h3"] == 0)
    ]
    L.append(
        f"- <main> 欠落 ({len(no_main)}件): " + (", ".join(no_main) if no_main else "なし")
    )
    L.append(
        f"- 見出しゼロ ({len(no_head)}件): "
        + (
            ", ".join(no_head[:30]) + (" ..." if len(no_head) > 30 else "")
            if no_head
            else "なし"
        )
    )
    srt = sorted(records, key=lambda r: r["bytes"])
    if srt:
        L.append(f"- 最小ページ: {srt[0]['rel']} ({srt[0]['bytes']} bytes)")
        L.append(f"- 最大ページ: {srt[-1]['rel']} ({srt[-1]['bytes']} bytes)")
    L.append("")

    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(L))


# ---- 構造解析チャート（依存ゼロの inline SVG。ブラウザで視認可能・日本語ラベル対応） ----
def _xml_escape(s):
    return (
        str(s)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _svg_hbar(
    title,
    rows,
    subtitle="",
    width=920,
    bar_h=20,
    gap=9,
    pad_left=300,
    pad_right=72,
    pad_top=52,
    pad_bottom=16,
    default_color="#4C78A8",
):
    """横棒グラフSVGを文字列で返す。rows=[(label, value, color|None), ...]（長い日本語ラベル向き）。"""
    maxv = max((r[1] for r in rows), default=1) or 1
    plot_w = width - pad_left - pad_right
    height = pad_top + len(rows) * (bar_h + gap) + pad_bottom
    p = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="sans-serif">'
    ]
    p.append(
        f'<text x="16" y="24" font-size="17" font-weight="700">{_xml_escape(title)}</text>'
    )
    if subtitle:
        p.append(
            f'<text x="16" y="43" font-size="12" fill="#666">{_xml_escape(subtitle)}</text>'
        )
    for i, row in enumerate(rows):
        label, value = row[0], row[1]
        color = row[2] if len(row) > 2 and row[2] else default_color
        y = pad_top + i * (bar_h + gap)
        bw = max(1.0, plot_w * value / maxv)
        ty = y + bar_h * 0.72
        p.append(
            f'<text x="{pad_left - 8}" y="{ty:.0f}" font-size="12" '
            f'text-anchor="end">{_xml_escape(label)}</text>'
        )
        p.append(
            f'<rect x="{pad_left}" y="{y}" width="{bw:.1f}" height="{bar_h}" fill="{color}" rx="2"/>'
        )
        p.append(
            f'<text x="{pad_left + bw + 6:.0f}" y="{ty:.0f}" font-size="11" '
            f'fill="#333">{_xml_escape(value)}</text>'
        )
    p.append("</svg>")
    return "\n".join(p)


def _svg_vbar(
    title,
    rows,
    subtitle="",
    width=920,
    height=300,
    pad_left=48,
    pad_right=20,
    pad_top=52,
    pad_bottom=40,
    color="#4C78A8",
):
    """縦棒グラフ(ヒストグラム)SVG。rows=[(label, value), ...]（数値カテゴリ向き）。"""
    maxv = max((v for _, v in rows), default=1) or 1
    plot_w = width - pad_left - pad_right
    plot_h = height - pad_top - pad_bottom
    slot = plot_w / max(1, len(rows))
    bw = slot * 0.7
    base_y = pad_top + plot_h
    p = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="sans-serif">'
    ]
    p.append(
        f'<text x="16" y="24" font-size="17" font-weight="700">{_xml_escape(title)}</text>'
    )
    if subtitle:
        p.append(
            f'<text x="16" y="43" font-size="12" fill="#666">{_xml_escape(subtitle)}</text>'
        )
    p.append(
        f'<line x1="{pad_left}" y1="{base_y}" x2="{pad_left + plot_w:.0f}" y2="{base_y}" stroke="#ccc"/>'
    )
    for i, (label, value) in enumerate(rows):
        bh = plot_h * value / maxv
        x = pad_left + i * slot + (slot - bw) / 2
        y = base_y - bh
        p.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{bh:.1f}" fill="{color}" rx="2"/>'
        )
        p.append(
            f'<text x="{x + bw / 2:.1f}" y="{y - 4:.1f}" font-size="10" fill="#333" '
            f'text-anchor="middle">{_xml_escape(value)}</text>'
        )
        p.append(
            f'<text x="{x + bw / 2:.1f}" y="{base_y + 14:.0f}" font-size="10" fill="#555" '
            f'text-anchor="middle">{_xml_escape(label)}</text>'
        )
    p.append("</svg>")
    return "\n".join(p)


def write_structure_charts(
    records, agg, path=os.path.join(REPORTS_DIR, "structure_charts.html")
):
    """構造集計を inline SVG の自己完結HTMLにして出力する（依存ゼロ・ブラウザで視認）。"""
    n = agg["n_pages"]
    nav_thresh = max(3, n // 20)
    today = time.strftime("%Y-%m-%d")
    charts = []

    # 1. タグ出現（総出現回数 上位20）
    tag_rows = sorted(agg["tags"], key=lambda x: -x[1])[:20]
    charts.append(
        _svg_hbar(
            "タグ出現頻度（総出現回数 / 上位20）",
            [(t, total, None) for t, total, _pages in tag_rows],
            subtitle=f"全{n}ページ合計の出現回数",
        )
    )

    # 2. class 出現（総出現回数 上位20）
    cls_rows = sorted(agg["classes"], key=lambda x: -x[2])[:20]
    charts.append(
        _svg_hbar(
            "class 出現頻度（総出現回数 / 上位20）",
            [(c, total, None) for c, _pages, total in cls_rows],
            subtitle=f"全{n}ページ合計の出現回数",
        )
    )

    # 3. <main> 内要素の平均個数/ページ
    labels = [
        ("n_h2", "h2"),
        ("n_h3", "h3"),
        ("n_table", "table"),
        ("n_ul", "ul"),
        ("n_li", "li"),
        ("n_img", "img"),
        ("n_wysiwyg", ".wysiwyg_wp"),
    ]
    charts.append(
        _svg_hbar(
            "<main> 内要素の平均個数 / ページ",
            [(lab, round(agg["main_struct"][f]["mean"], 1), None) for f, lab in labels],
            subtitle="1ページあたりの平均出現数",
        )
    )

    # 4. 頻出見出し（ページ数 上位20・is_nav 色分け）
    nav_c, cand_c, other_c = "#E45756", "#F58518", "#72B7B2"
    head_rows = []
    for lvl, t, _count, pages, is_nav in agg["headings"][:20]:
        c = nav_c if is_nav else (cand_c if pages >= nav_thresh else other_c)
        head_rows.append((f"[{lvl}] {t}", pages, c))
    charts.append(
        _svg_hbar(
            "頻出見出し(h2/h3) 上位20（出現ページ数）",
            head_rows,
            subtitle=f"赤=NAV_SECTIONS(除去済) / 橙=拡充候補(≥{nav_thresh}p) / 緑=その他",
        )
    )

    # 5. table 行数ヒストグラム
    tb = agg["tables"]
    charts.append(
        _svg_vbar(
            "table 行数ヒストグラム",
            [(str(k), v) for k, v in sorted(tb["row_hist"].items())],
            subtitle=f"総{tb['n_tables']}表 / うち<th>含む {tb['n_with_th']}表（横軸=行数, 縦軸=表数）",
        )
    )

    # 6. table 列数ヒストグラム
    charts.append(
        _svg_vbar(
            "table 列数ヒストグラム",
            [(str(k), v) for k, v in sorted(tb["col_hist"].items())],
            subtitle="横軸=列数, 縦軸=表数（1〜2列はレイアウト用テーブルの可能性）",
        )
    )

    # 7. ページサイズ分布（bytes バケット）
    buckets = [
        (0, 10000, "<10k"),
        (10000, 20000, "10-20k"),
        (20000, 30000, "20-30k"),
        (30000, 40000, "30-40k"),
        (40000, 60000, "40-60k"),
        (60000, float("inf"), "60k+"),
    ]
    bcounts = [0] * len(buckets)
    for r in records:
        for j, (lo, hi, _lab) in enumerate(buckets):
            if lo <= r["bytes"] < hi:
                bcounts[j] += 1
                break
    charts.append(
        _svg_vbar(
            "ページサイズ分布（bytes）",
            [(buckets[j][2], bcounts[j]) for j in range(len(buckets))],
            subtitle="横軸=バイト数帯, 縦軸=ページ数",
        )
    )

    body = "\n".join(f'<section class="chart">{c}</section>' for c in charts)
    html = f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8">
<title>corpus/raw 構造解析チャート</title>
<style>
 body{{font-family:-apple-system,"Hiragino Sans","Hiragino Kaku Gothic Pro",sans-serif;
   max-width:1000px;margin:24px auto;padding:0 16px;color:#222;line-height:1.5}}
 h1{{font-size:22px;margin-bottom:4px}} .meta{{color:#666;font-size:13px;margin-top:0}}
 .chart{{margin:28px 0;padding-top:8px;border-top:1px solid #eee}}
 svg{{max-width:100%;height:auto}}
</style></head><body>
<h1>corpus/raw HTML 構造の定量把握チャート</h1>
<p class="meta">解析日: {today} ／ 対象: corpus/raw 全 {n} ファイル（manifest 非経由・raw 直走査） ／
 本文&lt;main&gt;あり {n - agg["n_no_main"]}・なし {agg["n_no_main"]}。観測のみ（既存成果物は不変）。
 元データ: data/structure_*.csv ／ 文章サマリ: reports/structure_summary.md</p>
{body}
</body></html>"""

    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)

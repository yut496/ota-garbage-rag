"""カテゴリ割当規則・category_map.tsv・コーパスの不整合を検知する（安定性の担保）。

カテゴリは評価の正解ラベルであり、割当は本ファイルの宣言的規則（Category / PREFIX_RULES /
OVERRIDES）だけで決まる。本スクリプトは、コーパス（manifest.tsv）や規則が更新されたときに
評価が静かに壊れないための検知器で、次の不整合を検出する:
  1. 規則で割当できないページ（未割当）
  2. 規則の計算結果と確定版 category_map.tsv の乖離（規則だけ変えて --finalize 忘れ等）
  3. コーパスに無いページが対応表に残っている（ページ削除の取り残し）

カテゴリ割当の仕組み:
  1. OVERRIDES にあるページはそれを最優先（境界ケースの個別判断。理由をコメントで残す）
  2. それ以外はパス接頭辞 PREFIX_RULES で決める（ディレクトリ = 主題のまとまり）
  3. どちらにも該当しないページがあれば FAIL（未分類を許さない）

境界ケースの判定規則:
  - 「特定品目の処分方法」vs「リサイクル・回収サービス」:
      ページ主題が品目の出し方/処分方法（〜の出し方・処分方法）→ 特定品目の処分方法
      ページ主題が回収の仕組み・事業そのもの（〜リサイクル・〜回収）→ リサイクル・回収サービス
  - 「基本区分の出し方」= 収集区分（可燃/不燃/プラ/資源/粗大/収集不可）そのものと、その出し方の啓発
  - お知らせ系（topics/）は「お知らせ」という形式でなく、告知内容の主題で割当てる

実行（pipeline/ から）:
  python3 categories/analyze_categories.py            # 不整合検知（終了コード 0=一致 / 1=不整合）
  python3 categories/analyze_categories.py --finalize # 規則の計算結果で category_map.tsv を更新（手編集しない）
"""

import collections
import csv
import enum
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # 共有モジュールは pipeline/ 直下

from constant import BASE, CATEGORY_MAP_PATH, CORPUS_PATH_PREFIX, MANIFEST_PATH
from helper import iter_raw, load_category_map

URL_PREFIX = BASE + CORPUS_PATH_PREFIX


class Category(enum.StrEnum):
    BASIC_DISPOSAL = "基本区分の出し方"
    ITEM_DISPOSAL = "特定品目の処分方法"
    RECYCLING = "リサイクル・回収サービス"
    TEMP_COLLECTION = "収集サービス・臨時対応"
    STATION = "集積所・保管場所"
    BUSINESS = "事業系ごみ"
    FOOD_LOSS = "食品ロス削減"
    CITY_PROGRAM = "計画・実績・区の取り組み"
    PUBLICITY = "広報・啓発"


# ---- 1) パス接頭辞ルール（ディレクトリ単位の既定） ----
PREFIX_RULES = {
    "foodloss/": Category.FOOD_LOSS,
    "gomi/": Category.BUSINESS,
    "hokanbasyo/": Category.STATION,
    "keikaku_jisseki/": Category.CITY_PROGRAM,
    "kaisyu/": Category.RECYCLING,  # 集団回収（リサイクル活動グループ）
}

# ---- 2) 個別割当（shigentogomi/・topics/・直下 + 接頭辞既定から外す境界ケース） ----
OVERRIDES = {
    # --- shigentogomi/: 基本区分（収集区分そのもの） ---
    "shigentogomi/index.html": Category.BASIC_DISPOSAL,
    "shigentogomi/kanen.html": Category.BASIC_DISPOSAL,
    "shigentogomi/funen.html": Category.BASIC_DISPOSAL,
    "shigentogomi/purasuhcikunodashikata.html": Category.BASIC_DISPOSAL,
    "shigentogomi/shigen.html": Category.BASIC_DISPOSAL,
    "shigentogomi/sodai.html": Category.BASIC_DISPOSAL,
    "shigentogomi/syuusyuu.html": Category.BASIC_DISPOSAL,
    "shigentogomi/gomishigen.html": Category.BASIC_DISPOSAL,  # 収集日の案内 = 基本ルール
    "shigentogomi/zatsugamikaisyubukuronotsukurika.html": Category.BASIC_DISPOSAL,  # 雑がみ = 資源の出し方の工夫
    # --- shigentogomi/: 特定品目（主題が「〜の出し方/処分方法」の個別品目） ---
    "shigentogomi/kogata.html": Category.ITEM_DISPOSAL,  # 小型充電式電池（リチウムイオン等）
    "shigentogomi/supureikan_kasai.html": Category.ITEM_DISPOSAL,
    "shigentogomi/suigin.html": Category.ITEM_DISPOSAL,
    "shigentogomi/haishoku.html": Category.ITEM_DISPOSAL,  # 廃食用油「の出し方」→ 品目規則
    "shigentogomi/disposable-cigarette-lighter.html": Category.ITEM_DISPOSAL,
    "shigentogomi/codeles-cleaner_battery-pack.html": Category.ITEM_DISPOSAL,
    "shigentogomi/keisoudo.html": Category.ITEM_DISPOSAL,  # 珪藻土製品（メーカー回収だが主題は品目の処分）
    "shigentogomi/zaitaku-iryou-haikibutsu.html": Category.ITEM_DISPOSAL,
    "shigentogomi/doubutsushitai.html": Category.ITEM_DISPOSAL,  # ペット・動物死体の引き取り
    # --- shigentogomi/: リサイクル・回収（主題が回収制度・事業） ---
    "shigentogomi/kaden.html": Category.RECYCLING,
    "shigentogomi/katei.html": Category.RECYCLING,  # 家庭用PCリサイクル
    "shigentogomi/kogatakadenn.html": Category.RECYCLING,
    "shigentogomi/konuno.html": Category.RECYCLING,  # 古着の拠点回収
    "shigentogomi/furugikaisyuubox.html": Category.RECYCLING,
    "shigentogomi/ink.html": Category.RECYCLING,  # インクカートリッジ「の回収」→ 回収規則
    "shigentogomi/jidousha.html": Category.RECYCLING,
    "shigentogomi/shoukaki_recycle.html": Category.RECYCLING,
    "shigentogomi/oikura.html": Category.RECYCLING,  # 不要品のリユース
    "shigentogomi/kaisyuu-gyousya.html": Category.RECYCLING,  # 不用品回収業者への注意（処分手段の選択）
    # --- shigentogomi/: 収集サービス・臨時対応 ---
    "shigentogomi/houmonshushu.html": Category.TEMP_COLLECTION,
    "shigentogomi/rinji.html": Category.TEMP_COLLECTION,
    "shigentogomi/hikkoshi-no-gomi.html": Category.TEMP_COLLECTION,
    "shigentogomi/kyoufuji.html": Category.TEMP_COLLECTION,
    "shigentogomi/gouuhasseijinogomisyuusyuunitsui.html": Category.TEMP_COLLECTION,
    "shigentogomi/gouusaigaijinotaiou.html": Category.TEMP_COLLECTION,
    # --- shigentogomi/: 集積所 / 事業系 / 広報 / 取り組み ---
    "shigentogomi/manners.html": Category.STATION,
    "shigentogomi/karasunetto.html": Category.STATION,  # 散乱防止（カラスネット）
    "shigentogomi/gomi-syori-ken_shop-list.html": Category.BUSINESS,  # 有料ごみ処理券の取扱店
    "shigentogomi/katei-shigen-gomi_pamphlet.html": Category.PUBLICITY,
    "shigentogomi/panfu.html": Category.PUBLICITY,
    "shigentogomi/seisoudayori.html": Category.PUBLICITY,
    "shigentogomi/sisoussyaposuta_.html": Category.CITY_PROGRAM,  # 清掃車ポスター走行 = 啓発活動
    # --- topics/: 告知内容の主題で割当 ---
    "topics/index.html": Category.PUBLICITY,
    "topics/gomi-bunbetsu-apli.html": Category.PUBLICITY,
    "topics/gomisaku.html": Category.PUBLICITY,  # ごみ分別辞典Web
    "topics/seiso_link.html": Category.PUBLICITY,
    "topics/gomi-box.html": Category.STATION,  # ごみボックス設置のお願い
    "topics/rules_plastic.html": Category.BASIC_DISPOSAL,  # プラ分別ルールの徹底（取り残し告知）
    "topics/jigyoukeiyuuryougomishoriken.html": Category.BUSINESS,  # 事業系有料ごみ処理券の料金改定
    "topics/syuusyuuru_tohennkou.html": Category.TEMP_COLLECTION,  # 収集ルート見直し
    "topics/typhoon-2024-07_gomi.html": Category.TEMP_COLLECTION,
    "topics/hunenngomikasai.html": Category.CITY_PROGRAM,  # 処理センター火災の報告（施設情報）
    "topics/jyoukasou_teiki-kensa.html": Category.CITY_PROGRAM,  # 浄化槽の管理（行政手続き情報）
    "topics/kyougikai.html": Category.CITY_PROGRAM,
    "topics/nettyushoyobo.html": Category.CITY_PROGRAM,
    "topics/ootaseisou.html": Category.CITY_PROGRAM,
    "topics/ouen_message.html": Category.CITY_PROGRAM,
    "topics/seisou.html": Category.CITY_PROGRAM,
    # --- 直下 ---
    "index.html": Category.PUBLICITY,  # ごみ・リサイクル総合トップ
    "gaikokujinnmukepannfure.html": Category.PUBLICITY,
    "kankyogakusyuu_demae.html": Category.CITY_PROGRAM,  # 環境学習（出前授業）
    "sodaigomi_ichiran.html": Category.BASIC_DISPOSAL,  # 粗大ごみ品目一覧 = 粗大ごみ区分の詳細
}


def assign(path: str) -> Category | None:
    """URL パス（URL_PREFIX 以降）にカテゴリを割当てる。該当なしは None。"""
    if path in OVERRIDES:
        return OVERRIDES[path]
    for prefix, cat in PREFIX_RULES.items():
        if path.startswith(prefix):
            return cat
    return None


def build() -> dict[str, Category]:
    """規則からコーパス全ページの url -> Category を計算する。未割当があれば異常終了。"""
    computed = {}
    problems = []
    for url, _raw_path, _rel in iter_raw(MANIFEST_PATH):
        path = url.removeprefix(URL_PREFIX)
        cat = assign(path)
        if cat is None:
            problems.append(f"未割当: {path}")
        else:
            computed[url] = cat
    if problems:
        print("✗ 割当規則で処理できないページがあります（規則を更新してください）:")
        for p in problems:
            print(f"  - {p}")
        sys.exit(1)
    return computed


def check(computed: dict[str, Category]) -> list[str]:
    """規則の計算結果と確定版 category_map.tsv の不整合を列挙する（空 = 一致）。"""
    try:
        committed = load_category_map()
    except FileNotFoundError:
        return [f"{CATEGORY_MAP_PATH} が存在しません（--finalize で生成してください）"]
    problems = []
    for url, cat in computed.items():
        if url not in committed:
            problems.append(f"対応表に無いページ（コーパスに追加された?）: {url} -> {cat}")
        elif committed[url] != cat:
            problems.append(f"カテゴリ不一致（規則={cat} / 対応表={committed[url]}）: {url}")
    for url in committed:
        if url not in computed:
            problems.append(f"コーパスに無い対応表エントリ（ページ削除の取り残し?）: {url}")
    return problems


def finalize(computed: dict[str, Category]) -> None:
    """規則の計算結果で対応表を確定出力する。url / category の2列（手編集しない）。"""
    with open(CATEGORY_MAP_PATH, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(["url", "category"])
        for url, cat in sorted(computed.items()):
            w.writerow([url, cat.value])
    print(f"[categories] 確定 -> {CATEGORY_MAP_PATH}（{len(computed)} 件・コミット対象）")


if __name__ == "__main__":
    all_computed = build()  # 検知1: 規則で割当できないページがあればここで FAIL
    if "--finalize" in sys.argv[1:]:
        finalize(all_computed)
        sys.exit(0)
    issues = check(all_computed)  # 検知2: 対応表への更新もれチェック
    if issues:
        print("✗ カテゴリ割当規則と category_map.tsv の不整合:")
        for p in issues:
            print(f"  - {p}")
        print("  → 割当規則を更新のうえ --finalize で対応表を再生成してください")
        sys.exit(1)
    print(f"[categories] OK: 割当規則・category_map.tsv・コーパス（{len(all_computed)} ページ）は一致しています")
    counts = collections.Counter(all_computed.values())
    for cat in Category:
        print(f"  {counts[cat]:>4}  {cat}")

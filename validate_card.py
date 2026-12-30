# -*- coding: utf-8 -*-
"""
ポケットカードの「正本を作る → SECTIONS に登録 → build.py → push」の取りこぼしを検出する。

カードの仕様は build.py の SECTIONS が唯一の正であり、このスクリプトはそれを import して
参照するだけ。カード一覧をここに書き写さないこと（二重管理になり必ず腐る）。

    python validate_card.py               # 保管庫直下のカードを全部検査
    python validate_card.py <path> ...    # 指定ファイルだけ検査
    python validate_card.py --hook        # Claude Code の PostToolUse フックから呼ばれる

終了コード: 0 = 問題なし / 2 = 配信が壊れる欠陥あり
"""
import io
import json
import math
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build  # noqa: E402  （SECTIONS / VAULT / CARDS_DIR を借りる）

ROOT = build.ROOT
VAULT = build.VAULT
CARDS_DIR = build.CARDS_DIR

# 正本ファイル名 -> (出力名, 表示名)
REGISTERED = {src: (out, title) for out, src, title, _d, _t in build.CARDS}

# 意図的に GitHub Pages へ出していないもの。増やすときはここに理由付きで足す。
UNPUBLISHED = {
    "meal-training-tracker.html":        "食事・トレーニング記録（個人データ前提のため非配信）",
    "キャッシュフローシミュレーター.html": "家計シミュレータ（個人資産情報のため非配信）",
    "respiratory-mechanics.html":        "PC版。配信しているのは respiratory-mechanics-app.html",
    "respiratory-mechanics-mobile.html": "スマホ版の旧系統。配信は -app 版",
}

NEWLINE = chr(10)

EXTERNAL_REF = re.compile(r'(src|href)\s*=\s*["\']https?://', re.I)
CHARSET = re.compile(r'<meta[^>]+charset', re.I)
VIEWPORT = re.compile(r'<meta[^>]+name\s*=\s*["\']viewport["\']', re.I)

# --- 内容の原則（CLAUDE.md「カードの内容の原則」）の検査 --------------------
# ベッドサイドで立って読むので、本文は 18pt = 24px 以上。注釈・バッジ・出典などの
# 補助テキストは階層を残すため小さくしてよいが 16px は下回らない。
#
# 既存カードは本文サイズを一切宣言せず、ブラウザ既定の 16px に対して rem で
# 「それより小さく」指定している。だから違反を探しても出てこない。html / body に
# 基準サイズが宣言されているかを見るのが本体で、rem の換算もその実測値で行う。
BODY_MIN_PX = 24.0
ANNOT_MIN_PX = 16.0

# 分量と表の数（CLAUDE.md 原則1・2）。どちらも目安なので notice 止まり。
CHARS_MIN, CHARS_MAX = 5000, 6000
TABLE_MAX = 3
DEFAULT_ROOT_PX = 16.0  # 宣言が無いときのブラウザ既定

# 「ポケットカード」節のカードだけが対象。「アプリ」節（計算機・トレーナー）は
# 操作UIで本文という概念が無いため、この原則の外に置く。
POCKET_SRCS = {src for _t, _s, items in build.SECTIONS if _t == "ポケットカード"
               for (_o, src, *_r) in items}

FONT_SIZE = re.compile(r"font-size\s*:\s*([0-9.]+)\s*(px|pt|rem|em)", re.I)
TABLE_TAG = re.compile(r"<table\b", re.I)

# 375px 端末でカード内コンテンツが使える実幅（.wrap と .card の余白を引いた実測値）。
# SVG は viewBox 幅をこの実幅へ縮めて描くので、図中の font-size は
# この比率ぶん小さく表示される。実測で viewBox 360 → 310px（scale 0.861）だった。
CARD_PX_AT_375 = 310.0
SVG_TAG = re.compile(r"(?is)<svg\b[^>]*>.*?</svg>")
VIEWBOX_ATTR = re.compile(r'viewBox\s*=\s*"([^"]+)"', re.I)
SVG_FONT_ATTR = re.compile(r'font-size\s*=\s*"(\d+(?:\.\d+)?)"', re.I)


def svg_font_notices(text):
    """図中の文字が 375px の実機で16pxを下回らないか。

    以前は「viewBox のスケール次第で実寸が変わるので検査できない」としていたが、
    スケールを決めているのはカードの実幅（固定）と viewBox 幅（HTMLに書いてある）の
    2つだけなので計算できる。実際に高血糖・術前確認の両カードで
    font-size="17" が 14.6px になっていた。
    """
    out = []
    for m in SVG_TAG.finditer(text):
        svg = m.group(0)
        vb = VIEWBOX_ATTR.search(svg)
        if not vb:
            continue
        parts = vb.group(1).replace(",", " ").split()
        if len(parts) != 4:
            continue
        try:
            vw = float(parts[2])
        except ValueError:
            continue
        if vw <= 0:
            continue
        scale = CARD_PX_AT_375 / vw
        need = math.ceil(ANNOT_MIN_PX / scale)
        small = sorted({float(f) for f in SVG_FONT_ATTR.findall(svg)
                        if float(f) * scale < ANNOT_MIN_PX})
        if small:
            out.append(
                "図（viewBox幅 %g）の文字が375pxで16px未満: %s。この図は font-size %d 以上に"
                % (vw, " / ".join("%g→%.1fpx" % (f, f * scale) for f in small), need))
    return out
STYLE_BLOCK = re.compile(r"(?is)<style[^>]*>(.*?)</style>")

ROOT_SEL = re.compile(r"^(?:html|:root)(?:\s*,\s*(?:html|:root|body))*$", re.I)
BODY_BASE_SEL = re.compile(r"^(?:body|html\s*,\s*body|body\s*,\s*html)$", re.I)

# 階層のために小さくてよい補助テキスト（ただし 16px 下限は効く）。
ANNOT_SEL = re.compile(
    r"(?:small|sup|sub|figcaption|caption|footer|\.tag|\.badge|\.chip|\.pill|\.note|\.src"
    r"|\.ref|\.foot|\.cap|\.unit|\.sub|\.muted|\.meta|\.label|\.hint|\.pc-backbar)", re.I)


def visible_chars(text):
    """画面に出る文字数。script/style/コメント/タグ/実体参照を除いて数える。
    SVG 内の <text> は画面に出るので含める（図に逃がした分も分量のうち）。"""
    t = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
    t = re.sub(r"(?is)<!--.*?-->", " ", t)
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    t = re.sub(r"&[a-z]+;|&#\d+;", "x", t)
    return len(re.sub(r"\s+", " ", t).strip())


def _raw_font_rules(text):
    """(セレクタ, 数値, 単位) を返す。@media の入れ子でも直前の { から遡れば拾える。"""
    rules = []
    for block in STYLE_BLOCK.findall(text):
        for m in FONT_SIZE.finditer(block):
            brace = block.rfind("{", 0, m.start())
            if brace < 0:
                continue
            head = max(block.rfind("}", 0, brace), block.rfind("{", 0, brace)) + 1
            sel = " ".join(block[head:brace].split())
            rules.append((sel, float(m.group(1)), m.group(2).lower()))
    return rules


def _root_px(rules):
    """html / :root に宣言された基準サイズ。px・pt のみ信用する。"""
    for sel, value, unit in rules:
        if ROOT_SEL.match(sel) and unit in ("px", "pt"):
            return value if unit == "px" else value * 4.0 / 3.0
    return None


def _to_px(value, unit, root_px):
    """em は親基準なので本来解決できない。root 基準で近似する（過小評価側に出る）。"""
    if unit == "px":
        return value
    if unit == "pt":
        return value * 4.0 / 3.0
    return value * root_px  # rem / em


def content_notices(src_name, text):
    """本文24px・補助16pxのフォント下限と、表の個数を見る。すべてリマインド（notice）。

    error にしないのは、この原則を足した時点で既存カードが全枚数ぶん違反しており、
    Stop フックが毎ターン差し戻して作業にならなくなるため。
    """
    if src_name not in POCKET_SRCS:
        return []

    notices = []
    rules = _raw_font_rules(text)
    root = _root_px(rules)
    base = root if root is not None else DEFAULT_ROOT_PX

    # body に直接宣言があればそちらが本文の基準
    body = None
    for sel, value, unit in rules:
        if BODY_BASE_SEL.match(sel):
            body = _to_px(value, unit, base)
            break
    body_px = body if body is not None else root

    if body_px is None:
        notices.append(
            "本文の基準サイズが未宣言 → ブラウザ既定の%.0fpxになります。"
            "html か body に font-size: %.0fpx（18pt）以上を指定してください"
            % (DEFAULT_ROOT_PX, BODY_MIN_PX))
    elif body_px < BODY_MIN_PX:
        notices.append(
            "本文の基準が%.1fpx → 18pt(%.0fpx)未満です" % (body_px, BODY_MIN_PX))

    too_small = set()
    for sel, value, unit in rules:
        if ROOT_SEL.match(sel) or BODY_BASE_SEL.match(sel):
            continue
        px = _to_px(value, unit, base)
        if px < ANNOT_MIN_PX:
            too_small.add("%s → %g%s (%.1fpx)" % (sel or "?", value, unit, px))
        elif px < BODY_MIN_PX and not ANNOT_SEL.search(sel):
            too_small.add("%s → %g%s (%.1fpx) ※補助テキストなら可"
                          % (sel or "?", value, unit, px))

    if too_small:
        shown = sorted(too_small)
        notices.append(
            "16pxを下回る、または本文として小さすぎる指定が%d件: %s"
            % (len(shown), " / ".join(shown[:4]) + (" …" if len(shown) > 4 else "")))

    n_table = len(TABLE_TAG.findall(text))
    if n_table > TABLE_MAX:
        notices.append(
            "表が%d個（目安は%d個まで）→ 分岐はフロー、順序は矢印、閾値は数直線。"
            "表に残すのは「同じ属性の多数項目を引く」ものだけにしてください" % (n_table, TABLE_MAX))

    notices += svg_font_notices(text)

    n_char = visible_chars(text)
    if n_char < CHARS_MIN:
        notices.append("可視テキスト %d字 → 目安 %d〜%d字に届いていません（削りすぎ）"
                       % (n_char, CHARS_MIN, CHARS_MAX))
    elif n_char > CHARS_MAX:
        notices.append("可視テキスト %d字 → 目安 %d〜%d字を超えています"
                       % (n_char, CHARS_MIN, CHARS_MAX))
    return notices


def _utf8_stdio():
    """Windows の cp932 コンソールへ日本語を出すと落ちるので UTF-8 に固定する。"""
    for stream in ("stdout", "stderr"):
        s = getattr(sys, stream)
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")


def is_card_source(path):
    """保管庫直下の、バックアップでない .html だけを対象にする。"""
    path = os.path.abspath(path)
    if not path.lower().endswith(".html"):
        return False
    if os.path.dirname(path) != os.path.abspath(VAULT):
        return False
    if ".backup-" in os.path.basename(path):
        return False
    return True


def check_file(src_name, verbose_unpublished=True):
    """1ファイルを検査して (errors, notices) を返す。"""
    errors, notices = [], []
    path = os.path.join(VAULT, src_name)
    if not os.path.exists(path):
        return ["ファイルが存在しません: " + src_name], []

    s = io.open(path, encoding="utf-8", errors="replace").read()

    # --- 構造チェック（無いとスマホで壊れる。PCでは気づけない） ---
    if "<!doctype" not in s.lower():
        errors.append("<!doctype html> がありません → スマホで互換モードになり表示が崩れます")
    if not CHARSET.search(s):
        errors.append('<meta charset="utf-8"> がありません → スマホで文字化けします')
    if not VIEWPORT.search(s):
        errors.append('<meta name="viewport"> がありません → スマホでデスクトップ幅になります')
    m = EXTERNAL_REF.search(s)
    if m:
        line = s[:m.start()].count("\n") + 1
        errors.append("外部参照があります（%d行目付近）→ オフラインの病院端末で壊れます" % line)

    # --- 内容の原則のチェック（リマインドのみ） ---
    notices += content_notices(src_name, s)

    # --- 配信チェーンのチェック ---
    if src_name in UNPUBLISHED:
        if verbose_unpublished:
            notices.append("配信対象外として登録済み（%s）" % UNPUBLISHED[src_name])
        return errors, notices

    if src_name not in REGISTERED:
        errors.append(
            "build.py の SECTIONS に未登録 → ビルドされず、ハブにも並ばず、スマホから開けません。\n"
            "      pocket-cards-site/build.py の SECTIONS に1行足してください"
            "（臨床カード＝「ポケットカード」節／計算・練習ツール＝「アプリ」節）")
        return errors, notices

    out_name, _title = REGISTERED[src_name]
    out_path = os.path.join(CARDS_DIR, out_name)
    if not os.path.exists(out_path):
        notices.append("cards/%s が未生成 → build.py を実行してください" % out_name)
    elif os.path.getmtime(path) > os.path.getmtime(out_path):
        notices.append("正本が cards/%s より新しい → build.py の再実行が必要です" % out_name)

    return errors, notices


def git_state():
    """生成物が commit / push 済みかを見る。正本は git 管理外なので対象外。"""
    def run(args):
        return subprocess.run(["git"] + args, cwd=ROOT, capture_output=True,
                              text=True, encoding="utf-8", errors="replace")
    notices = []
    st = run(["status", "--porcelain"])
    if st.returncode != 0:
        return []
    if st.stdout.strip():
        n = len(st.stdout.strip().splitlines())
        notices.append("pocket-cards-site に未コミットの変更が %d件 → commit && push で配信されます" % n)
    else:
        ahead = run(["rev-list", "--count", "@{u}..HEAD"])
        if ahead.returncode == 0 and ahead.stdout.strip() not in ("", "0"):
            notices.append("未 push のコミットが %s件 → push で配信されます"
                           % ahead.stdout.strip())
    return notices


def report(targets, include_git, verbose_unpublished=True):
    all_errors, all_notices = [], []
    for src_name in targets:
        errors, notices = check_file(src_name, verbose_unpublished)
        for e in errors:
            all_errors.append("%s\n      %s" % (src_name, e))
        for n in notices:
            all_notices.append("%s: %s" % (src_name, n))
    if include_git:
        all_notices += git_state()
    return all_errors, all_notices


def main_cli(argv):
    if argv:
        targets = [os.path.basename(os.path.abspath(a)) for a in argv]
        include_git = False
    else:
        targets = sorted(f for f in os.listdir(VAULT)
                         if is_card_source(os.path.join(VAULT, f)))
        include_git = True

    errors, notices = report(targets, include_git,
                             verbose_unpublished=bool(argv))

    print("検査対象: %d ファイル" % len(targets))
    if errors:
        print("\n■ 欠陥（配信が壊れます）")
        for e in errors:
            print("  ✗ " + e)
    if notices:
        print("\n■ 残り作業")
        for n in notices:
            print("  ・" + n)
    if not errors and not notices:
        print("\n問題なし。全カードが登録・ビルド・push 済みです。")
    return 2 if errors else 0


def read_hook_payload():
    """Claude Code は UTF-8 で JSON を渡すが、Windows の sys.stdin は cp932 で
    デコードしようとして落ちる。必ずバイト列で受けて自前で decode する。"""
    try:
        return json.loads(sys.stdin.buffer.read().decode("utf-8"))
    except Exception as e:
        sys.stderr.write("validate_card: フック入力を読めませんでした: %r\n" % (e,))
        return None


def main_hook():
    """PostToolUse フック。触られたファイルだけを見て、無関係なら黙って終わる。"""
    payload = read_hook_payload()
    if payload is None:
        return 0
    path = (payload.get("tool_input") or {}).get("file_path") or ""
    if not path or not is_card_source(path):
        return 0

    src_name = os.path.basename(os.path.abspath(path))
    errors, notices = report([src_name], include_git=False)

    if errors:
        sys.stderr.write(
            "ポケットカードの検証に失敗しました。配信すると壊れます。\n\n"
            + "\n".join("  ✗ " + e for e in errors)
            + "\n\n修正してから build.py を実行してください。\n")
        return 2

    if notices:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext":
                "ポケットカードに残作業があります:\n"
                + "\n".join("  ・" + n for n in notices)
                + "\n配信チェーン（build.py →実機確認→ commit && push、push は "
                  "dangerouslyDisableSandbox: true で）は同じターンで完走してください。"
                  "フォント下限・表の指摘は CLAUDE.md「カードの内容の原則」によるもので、"
                  "新規・編集中のカードでは直し、既存カードは先生の指示があるときだけ直します。",
        }}, ensure_ascii=False))
    return 0


def main_stop():
    """Stop フック。ターンを終える前に配信チェーン全体を見る。

    Write/Edit を通さず Bash で書いたカードはこちらでしか捕まらない。
    未 commit / 未 push は止めない（作業途中の通常状態なので止めると邪魔になる）。
    """
    payload = read_hook_payload() or {}
    if payload.get("stop_hook_active"):
        return 0  # 無限ループ防止：一度差し戻した後は止めない

    targets = sorted(f for f in os.listdir(VAULT)
                     if is_card_source(os.path.join(VAULT, f)))
    errors, notices = report(targets, include_git=False, verbose_unpublished=False)
    blocking = errors + [n for n in notices if "build.py" in n]
    if not blocking:
        return 0

    sys.stderr.write(
        "ポケットカードの配信チェーンが完走していません。"
        "このまま終わるとスマホ側に反映されません。" + NEWLINE * 2
        + NEWLINE.join("  ・" + b for b in blocking) + NEWLINE * 2
        + "修正 → python pocket-cards-site/build.py → 実機確認 → commit && push "
          "（push は dangerouslyDisableSandbox: true）まで進めてください。" + NEWLINE)
    return 2


if __name__ == "__main__":
    _utf8_stdio()
    if "--stop" in sys.argv:
        sys.exit(main_stop())
    if "--hook" in sys.argv:
        sys.exit(main_hook())
    sys.exit(main_cli([a for a in sys.argv[1:] if not a.startswith("--")]))

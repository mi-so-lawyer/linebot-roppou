from flask import Flask, request, abort
from linebot import LineBotApi, WebhookHandler
from linebot.models import MessageEvent, TextMessage, TextSendMessage
import os, re, json, requests, sys

# e-Gov 法令API は v1（elaws.e-gov.go.jp/api/1）が使えなくなったため、v2 を使う
# 仕様: https://laws.e-gov.go.jp/api/2/swagger-ui
API_BASE = "https://laws.e-gov.go.jp/api/2"
TIMEOUT = 15
LINE_MAX = 4800  # LINEの1通の上限は5000文字。余裕を持たせる

app = Flask(__name__)
line_bot_api = LineBotApi(os.getenv("LINE_CHANNEL_ACCESS_TOKEN"))
handler = WebhookHandler(os.getenv("LINE_CHANNEL_SECRET"))


def log(msg):
    sys.stderr.write(f"{msg}\n")
    sys.stderr.flush()


# ---------- 数字の正規化 ----------
KANJI_DIGIT = {"〇": 0, "零": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
               "六": 6, "七": 7, "八": 8, "九": 9}
KANJI_UNIT = {"十": 10, "百": 100, "千": 1000}


def to_int_str(s):
    """'709' '７０９' '七百九' '七〇九' をすべて '709' にする"""
    s = s.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    if s.isdigit():
        return str(int(s))
    # 単位（十百千）を含まない漢数字は1字ずつ読む（七〇九）
    if not any(c in KANJI_UNIT for c in s):
        return "".join(str(KANJI_DIGIT.get(c, c)) for c in s)
    total, cur = 0, 0
    for c in s:
        if c in KANJI_DIGIT:
            cur = KANJI_DIGIT[c]
        elif c in KANJI_UNIT:
            total += (cur or 1) * KANJI_UNIT[c]
            cur = 0
    return str(total + cur)


NUM = r"[0-9０-９〇零一二三四五六七八九十百千]+"
# 例: 民法709条 / 民法第709条 / 民法709条の2 / 会社法四百二十三条
QUERY_RE = re.compile(rf"^\s*(.+?)\s*第?({NUM})条(?:の({NUM}))?")


# ---------- 法令名 → 法令ID ----------
try:
    with open("lawlist.json", encoding="utf-8") as f:
        lawlist = json.load(f)
    law_map = {}
    for entry in lawlist:
        law_map[entry["lawName"]] = entry["lawId"]
        for alias in entry.get("aliases", []):
            law_map[alias] = entry["lawId"]
    log(f"law_map 読込 {len(law_map)}件")
except Exception as e:
    log(f"lawlist.json 読み込み失敗: {e}")
    law_map = {}

_search_cache = {}


def find_law_id(name):
    """lawlist.json に無い法令名は e-Gov の法令一覧APIで探す"""
    if name in law_map:
        return law_map[name]
    if name in _search_cache:
        return _search_cache[name]
    law_id = None
    try:
        res = requests.get(f"{API_BASE}/laws",
                           params={"law_title": name, "limit": 50,
                                   "response_format": "json"},
                           timeout=TIMEOUT)
        res.raise_for_status()
        laws = res.json().get("laws", [])
        # 題名の完全一致（略称も含む）を優先し、無ければ一番短い題名のもの
        best = None
        for law in laws:
            rev = law.get("revision_info") or law.get("current_revision_info") or {}
            title = rev.get("law_title", "")
            abbrev = rev.get("abbrev", "") or ""
            lid = (law.get("law_info") or {}).get("law_id")
            if not lid:
                continue
            if title == name or name in abbrev.split(","):
                best = (0, lid)
                break
            cand = (len(title), lid)
            if best is None or cand < best:
                best = cand
        if best:
            law_id = best[1]
    except Exception as e:
        log(f"法令検索失敗 {name}: {e}")
    _search_cache[name] = law_id
    return law_id


# ---------- 条文の取得 ----------
def node_text(node):
    if isinstance(node, str):
        return node
    return "".join(node_text(c) for c in node.get("children", []))


def find_tag(node, tag):
    if isinstance(node, dict):
        for c in node.get("children", []):
            if isinstance(c, dict) and c.get("tag") == tag:
                yield c


def render_article(article):
    """Article ノードを読みやすい文字列にする（項・号まで）"""
    lines = []
    for cap in find_tag(article, "ArticleCaption"):
        lines.append(node_text(cap))
    for para in find_tag(article, "Paragraph"):
        pnum = node_text(next(find_tag(para, "ParagraphNum"), {"children": []}))
        sent = "".join(node_text(s) for s in find_tag(para, "ParagraphSentence"))
        lines.append((pnum + "　" if pnum else "") + sent)
        for item in find_tag(para, "Item"):
            title = node_text(next(find_tag(item, "ItemTitle"), {"children": []}))
            body = "".join(node_text(s) for s in find_tag(item, "ItemSentence"))
            lines.append(f"　{title}　{body}")
    return "\n".join(l for l in lines if l.strip())


def fetch_article(law_id, num_key):
    """num_key は '709' や '709_2'。見つからなければ None"""
    res = requests.get(f"{API_BASE}/law_data/{law_id}",
                       params={"elm": f"MainProvision-Article_{num_key}",
                               "response_format": "json"},
                       timeout=TIMEOUT)
    # 存在しない条番号は 400 か 404 が返る
    if res.status_code in (400, 404):
        return None, None
    res.raise_for_status()
    data = res.json()
    title = (data.get("revision_info") or {}).get("law_title")
    node = data.get("law_full_text")
    if not node:
        return title, None
    if node.get("tag") != "Article":
        # 念のため、下の階層から Article を探す
        stack = [node]
        found = None
        while stack:
            n = stack.pop()
            if isinstance(n, dict):
                if n.get("tag") == "Article":
                    found = n
                    break
                stack.extend(n.get("children", []))
        node = found
    if not node:
        return title, None
    return title, render_article(node)


def build_reply(text):
    m = QUERY_RE.match(text)
    if not m:
        return "法令名＋条番号の形式で送ってください（例：民法709条、会社法423条、民法398条の2）"
    law, main_num, sub_num = m.groups()
    num_key = to_int_str(main_num)
    label = f"第{num_key}条"
    if sub_num:
        num_key += "_" + to_int_str(sub_num)
        label += "の" + to_int_str(sub_num)
    law_id = find_law_id(law)
    log(f"法令名={law} law_id={law_id} 条={num_key}")
    if not law_id:
        return f"「{law}」という法令が見つかりませんでした。正式名称で送ってみてください。"
    try:
        title, body = fetch_article(law_id, num_key)
    except Exception as e:
        log(f"条文取得失敗: {e}")
        return "条文の取得に失敗しました。時間をおいてもう一度送ってください。"
    if not body:
        return f"{title or law}に{label}は見つかりませんでした。"
    reply = f"【{title or law} {label}】\n{body}"
    link = f"\n\n📎 https://laws.e-gov.go.jp/law/{law_id}#Mp-At_{num_key}"
    if len(reply) + len(link) > LINE_MAX:
        reply = reply[:LINE_MAX - len(link) - 10] + "\n…（以下略）"
    return reply + link


# ---------- LINE ----------
@app.route("/", methods=["GET"])
def health():
    return "OK"


@app.route("/callback", methods=["POST"])
def callback():
    signature = request.headers.get("X-Line-Signature")
    if not signature:
        abort(400)
    body = request.get_data(as_text=True)
    try:
        handler.handle(body, signature)
    except Exception as e:
        log(f"handle error: {e}")
        abort(400)
    return "OK"


@handler.add(MessageEvent, message=TextMessage)
def handle_message(event):
    reply = build_reply(event.message.text.strip())
    log(f"reply = {reply[:80]!r}")
    line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)

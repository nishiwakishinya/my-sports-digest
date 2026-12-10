import os
import re
import time
import json
import hashlib
import urllib.parse
import urllib.request
import http.cookiejar
import feedparser
from google import genai
from google.genai import types
from supabase import create_client, Client

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]

client = genai.Client(api_key=GEMINI_API_KEY)
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

# 全15チーム・34選手ホワイトリスト
WATCHLIST = {
    "bleague": [
        "シーホース三河", "西田優大", "ダバンテ・ガードナー",
        "仙台89ERS", "ネイサン・クレイマン", "シェーファーアヴィ幸樹", "ジャレット・カルバー",
        "琉球ゴールデンキングス", "ジャック・クーリー", "デイビッド・ヌワバ"
    ],
    "nba": [
        "レイカーズ 八村塁", "レブロン・ジェームズ",
        "ウォリアーズ", "ステフィン・カリー",
        "河村勇輝", "ジャ・モラント", "トレイ・ヤング"
    ],
    "npb": [
        "中日ドラゴンズ", "髙橋宏斗", "金丸夢斗", "岡林勇希", "石川昂弥",
        "ソフトバンクホークス", "柳田悠岐", "森下翔太", "周東佑京", "近藤健介"
    ],
    "jleague": [
        "川崎フロンターレ", "伊藤達哉", "山本悠樹",
        "柏レイソル", "久保藤次郎", "山之内佑成",
        "名古屋グランパス", "小屋松知哉"
    ],
    "world_soccer": [
        "マンチェスター・シティ", "ハーランド", "ライアン・シェルキ",
        "リヴァプール", "サラー", "マック・アリスター",
        "クリスタル・パレス", "鎌田大地", "冨安健洋",
        "FCバルセロナ", "ペドリ", "フレンキー・デ・ヨング",
        "レアル・ソシエダ", "オヤルサバル", "久保建英"
    ]
}

def get_current_edition(jst_now: datetime) -> str:
    hour = jst_now.hour
    if hour < 11:
        return "morning"
    elif hour < 18:
        return "afternoon"
    else:
        return "night"

def generate_topic_hash(league: str, targets: list[str], category: str, title: str) -> str:
    sorted_targets = "_".join(sorted(targets))
    raw_key = f"{league}:{category}:{sorted_targets}:{title[:15]}"
    return hashlib.md5(raw_key.encode("utf-8")).hexdigest()

def clean_html(raw_html: str) -> str:
    return re.sub(r"<[^>]+>", " ", raw_html or "").strip()

def is_valid_news_image(url: str) -> bool:
    if not url or not url.startswith("http"):
        return False
    blocked = ["googleusercontent.com", "gstatic.com", "google.com/images", "favicon", "logo", "icon", "blank.gif"]
    lower = url.lower()
    return not any(b in lower for b in blocked)

def extract_og_image(article_url: str, fallback_img: str | None = None) -> str | None:
    """記事URL（Googleニュースのリダイレクト・JS遷移を含む）から掲載画像を抽出する"""
    if fallback_img and is_valid_news_image(fallback_img):
        return fallback_img
    if not article_url:
        return None

    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    opener.addheaders = [
        ("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"),
        ("Accept-Language", "ja,en-US;q=0.9,en;q=0.8")
    ]

    try:
        with opener.open(article_url, timeout=4.0) as resp:
            final_url = resp.geturl()
            html = resp.read(200000).decode("utf-8", errors="ignore")

        # Googleニュースの中間ページに留まっている場合、ページ内の元記事URLを探して再取得
        if "news.google.com" in final_url:
            m_redirect = re.search(r'data-n-au=["\'](https?://[^"\']+)["\']', html)
            if not m_redirect:
                m_redirect = re.search(r'<a[^>]+href=["\'](https?://(?!news\.google\.com)[^"\']+)["\']', html)
            if m_redirect:
                target_url = m_redirect.group(1)
                with opener.open(target_url, timeout=4.0) as resp2:
                    final_url = resp2.geturl()
                    html = resp2.read(200000).decode("utf-8", errors="ignore")

        patterns = [
            r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
            r'<meta[^>]+name=["\']twitter:image(?::src)?["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']twitter:image(?::src)?["\']'
        ]
        for pat in patterns:
            m = re.search(pat, html, re.IGNORECASE)
            if m:
                img_url = urllib.parse.urljoin(final_url, m.group(1).strip())
                if is_valid_news_image(img_url):
                    return img_url
    except Exception:
        pass
    return None

def fetch_rss_articles(keywords: list[str]) -> list[dict]:
    articles = []
    for i in range(0, len(keywords), 5):
        chunk = keywords[i:i+5]
        query = " OR ".join(f'"{k}"' for k in chunk) + " when:1d"
        encoded_q = urllib.parse.quote(query)
        rss_url = f"https://news.google.com/rss/search?q={encoded_q}&hl=ja&gl=JP&ceid=JP:ja"
        feed = feedparser.parse(rss_url)
        for entry in feed.entries[:15]:
            raw_summary = getattr(entry, "summary", "")
            snippet = clean_html(raw_summary)

            # RSS内のimgタグやmedia_contentから画像候補を拾う
            rss_img = None
            if hasattr(entry, "media_content") and entry.media_content:
                rss_img = entry.media_content[0].get("url")
            if not rss_img:
                m_img = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', raw_summary)
                if m_img:
                    rss_img = m_img.group(1)

            articles.append({
                "title": entry.title,
                "snippet": snippet[:400],
                "link": entry.link,
                "rss_img": rss_img if is_valid_news_image(rss_img or "") else None,
                "source": entry.source.title if hasattr(entry, "source") else "News"
            })
    return articles

def curate_with_gemini(league: str, keywords: list[str], raw_articles: list[dict]) -> list[dict]:
    if not raw_articles:
        return []

    # AIへ渡す軽量リスト（トークン節約）
    ai_input = [
        {"title": a["title"], "snippet": a["snippet"], "link": a["link"], "source": a["source"]}
        for a in raw_articles
    ]

    prompt = f"""
あなたはユーザー専用のスポーツ編集者です。
以下のニュース一覧から、指定された【推しチーム・選手】に直接関係する重要情報だけを抽出し、有限ダイジェスト用のカードデータを作成してください。

【対象ジャンル】: {league}
【推しチーム・選手リスト】: {", ".join(keywords)}

【編集・分類ルール】:
1. 推しリストと無関係な記事は完全に除外する。
2. 同じ話題を報じる複数メディアの記事は「1つのカード」に統合し、sources配列にまとめる。
3. 1ジャンルあたり最大3〜4件に厳選する。
4. category は以下の5つから必ず1つ選ぶ：
   - "score": 試合結果・勝敗・個人スタッツの報告
   - "transfer": 移籍・トレード・FA・契約獲得/退団の噂や発表
   - "injury": 怪我・負傷・登録抹消・体調不良・リハビリ情報
   - "incident": 不祥事・規約違反・出場停止処分・監督解任など重大トラブル
   - "news": 上記以外の一般的なニュース（契約更改、コメント、記録達成など）
5. summary_points には事実ベースの簡潔な3行要約（配列3要素）を入れる。
6. **category が "score"（試合結果）の場合の重要指示**：
   記事タイトルやスニペットから読み取れる試合詳細を `score_data` に可能な限り詳しく格納すること（推測や捏造は厳禁。記事に記載がない配列は空配列 `[]` にする）：
   - `home_team` / `away_team` / `home_score` / `away_score`: チーム名と最終スコア
   - `period_scores`: クォーター別や前後半・イニング別の経過
   - `scoring_plays`: 得点選手・得点時間・得点シーンの詳細
   - `starting_lineup`: 判明しているスタメン選手一覧
   - `substitutions`: 交代選手情報
   - `box_score`: バスケットボール（bleague / nba）の場合の主要選手ボックススコア配列（`player`, `pts`, `reb`, `ast`, `fg` を格納）
   - `player_highlight`: 推し選手の活躍まとめ

【生のニュース一覧】:
{json.dumps(ai_input, ensure_ascii=False)}
"""

    response_schema = {
        "type": "ARRAY",
        "items": {
            "type": "OBJECT",
            "properties": {
                "category": {"type": "STRING", "enum": ["score", "transfer", "injury", "incident", "news"]},
                "matched_targets": {"type": "ARRAY", "items": {"type": "STRING"}},
                "title": {"type": "STRING"},
                "summary_points": {"type": "ARRAY", "items": {"type": "STRING"}},
                "score_data": {
                    "type": "OBJECT",
                    "properties": {
                        "home_team": {"type": "STRING"},
                        "away_team": {"type": "STRING"},
                        "home_score": {"type": "STRING"},
                        "away_score": {"type": "STRING"},
                        "period_scores": {"type": "ARRAY", "items": {"type": "STRING"}},
                        "scoring_plays": {"type": "ARRAY", "items": {"type": "STRING"}},
                        "starting_lineup": {"type": "ARRAY", "items": {"type": "STRING"}},
                        "substitutions": {"type": "ARRAY", "items": {"type": "STRING"}},
                        "box_score": {
                            "type": "ARRAY",
                            "items": {
                                "type": "OBJECT",
                                "properties": {
                                    "player": {"type": "STRING"},
                                    "pts": {"type": "STRING"},
                                    "reb": {"type": "STRING"},
                                    "ast": {"type": "STRING"},
                                    "fg": {"type": "STRING"}
                                }
                            }
                        },
                        "player_highlight": {"type": "STRING"}
                    }
                },
                "sources": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "media": {"type": "STRING"},
                            "url": {"type": "STRING"}
                        }
                    }
                }
            },
            "required": ["category", "matched_targets", "title", "summary_points", "sources"]
        }
    }

    models_to_try = ["gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3.5-flash"]
    last_err = None

    for idx, model_name in enumerate(models_to_try):
        try:
            res = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=response_schema,
                    temperature=0.2
                )
            )
            return json.loads(res.text)
        except Exception as e:
            last_err = e
            print(f"[{league}] {model_name} failed (attempt {idx+1}): {e}")
            time.sleep(10)

    raise last_err

def main():
    jst = timezone(timedelta(hours=9))
    now_jst = datetime.now(jst)
    today_str = now_jst.strftime("%Y-%m-%d")
    edition = get_current_edition(now_jst)

    for league, keywords in WATCHLIST.items():
        raw = fetch_rss_articles(keywords)
        url_to_rss_img = {a["link"]: a["rss_img"] for a in raw if a.get("rss_img")}
        curated_cards = curate_with_gemini(league, keywords, raw)

        for card in curated_cards:
            t_hash = generate_topic_hash(league, card["matched_targets"], card["category"], card["title"])

            image_url = None
            for src in card.get("sources", [])[:3]:
                src_url = src.get("url", "")
                image_url = extract_og_image(src_url, url_to_rss_img.get(src_url))
                if image_url:
                    break

            score_payload = card.get("score_data") or {}
            if image_url:
                score_payload["image_url"] = image_url

            supabase.table("daily_digests").upsert({
                "digest_date": today_str,
                "edition": edition,
                "topic_hash": t_hash,
                "league": league,
                "category": card["category"],
                "matched_targets": card["matched_targets"],
                "title": card["title"],
                "summary_points": card["summary_points"],
                "score_data": score_payload if score_payload else None,
                "sources": card["sources"]
            }, on_conflict="digest_date,topic_hash").execute()

        time.sleep(2)

if __name__ == "__main__":
    main()

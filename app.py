import os
import re
import sqlite3
import statistics
from collections import Counter
from datetime import datetime, timedelta
from typing import Dict, Iterator, List, Optional, Tuple

import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pydantic import BaseModel, Field

app = FastAPI(title="Financial News Sentiment Analyzer API - Thesis Edition", version="5.5")

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "clef-flash")
DB_PATH = "database.db"

MAX_NEWS_AGE_DAYS = int(os.getenv("MAX_NEWS_AGE_DAYS", "60"))
SNIPPET_PLACEHOLDER = "Özet sağlanmadı (Google News bu haber için özet döndürmedi)"

SOURCE_CREDIBILITY_WEIGHTS: Dict[str, float] = {
    "kap": 1.5, "resmi": 1.5, "bloomberg": 1.3, "reuters": 1.3,
    "foreks": 1.2, "global news": 1.2, "cnbc": 1.2, "midas": 1.1,
    "rota borsa": 1.1, "google news tr": 1.0, "paratic": 1.0,
    "manşetiz": 1.0, "uzmanpara": 1.0, "tipranks": 1.0, "tradingview": 1.1,
    "mynet": 0.9, "hisse.net": 0.8, "default": 1.0
}

def get_source_weight(source_name: str) -> float:
    s = source_name.lower()
    for key, weight in SOURCE_CREDIBILITY_WEIGHTS.items():
        if key in s:
            return weight
    return SOURCE_CREDIBILITY_WEIGHTS["default"]

SENTIMENT_CRITERIA: Dict[str, str] = {
    "cok_olumlu": "Dev ihracat sözleşmesi, milyarlık anlaşma, yüksek kâr açıklaması, temettü, büyük devlet teşviki, geri alım (share buyback)",
    "olumlu": "Beklentilerden iyi bilanço, maliyet baskısı olmadan net büyüme, yeni proje açılışı, analist hedef fiyat yükseltmesi",
    "notr": "Rutin veya karma: Sıradan günlük bültenler, yönü belirsiz teknik analizler, hem büyüme hem de maliyet/marj baskısı içeren iki yönlü karma haberler",
    "olumsuz": "Zayıf bilanço, beklentinin altında kâr, gelecek dönem marj daralması uyarısı, net satış, para çıkışı, yabancı çıkışı, küçük ceza",
    "cok_olumsuz": "Kritik: Şirket iflası, ağır hukuki davalar, SEC/SPK soruşturması, devre kesici, büyük kriz veya felaketler",
}

LABEL_VALUES: Dict[str, float] = {"cok_olumlu": 1.0, "olumlu": 0.5, "notr": 0.0, "olumsuz": -0.5, "cok_olumsuz": -1.0}
LABEL_TR = {"cok_olumlu": "çok olumlu", "olumlu": "olumlu", "notr": "nötr", "olumsuz": "olumsuz", "cok_olumsuz": "çok olumsuz"}

def init_db():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS analyses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            query TEXT,
            total_news INTEGER,
            average_score REAL,
            market_sentiment TEXT,
            summary TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    conn.close()

init_db()

class NewsItemAnalysis(BaseModel):
    title: str
    snippet: str = Field("", description="Haberin özet metni.")
    date: str = Field("", description="Haberin yayın tarihi.")
    source: str = Field("", description="Haber kaynağı.")
    link: str = Field("", description="Haber bağlantısı.")
    snippet_source: str = Field("", description="Özetin nereden geldiği.")
    score: float = Field(..., description="-1.0 ile +1.0 arası skor.")
    reason: str

class FinancialAnalysisResponse(BaseModel):
    status: str
    total_news_analyzed: int
    average_sentiment_score: float
    market_sentiment: str
    risk_alert: Optional[str] = None
    analyzed_items: List[NewsItemAnalysis]
    overall_summary: str

def check_risk_thresholds(avg_score: float, negative_count: int) -> Optional[str]:
    if avg_score <= -0.3 or negative_count >= 4:
        return "KIRMIZI ALARM: Ciddi Negatif Duygu Yığılması ve Risk Eşiği Aşıldı!"
    elif avg_score <= -0.15:
        return "SARI ALARM: Negatif Momentum Baskısı Gözleniyor."
    elif avg_score >= 0.4:
        return "YEŞİL ALARM: Güçlü Boğa (Bullish) Sinyali ve Yüksek Pozitif Momentum."
    return None

def is_relevant_news(title: str, snippet: str, query: str) -> bool:
    q_lower = query.lower().strip()
    text = f"{title} {snippet}".lower()
    general_terms = ["borsa", "ekonomi", "crypto", "kripto", "piyasa", "stock", "market", "altın", "dolar", "faiz"]
    if any(term in q_lower for term in general_terms):
        return True
    query_tokens = [w for w in q_lower.split() if len(w) > 1]
    if not query_tokens:
        return True
    return any(token in text for token in query_tokens)

def is_recent_news(date_str: str) -> bool:
    if not date_str or "Tarih Belirtilmemiş" in date_str:
        return True
    d_lower = date_str.lower()
    rel = re.search(r"(\d+)\s*(minute|dakika|hour|saat|day|gün|week|hafta|month|ay|year|yıl)", d_lower)
    if rel:
        n, unit = int(rel.group(1)), rel.group(2)
        days_per_unit = {"minute": 0, "dakika": 0, "hour": 0, "saat": 0, "day": 1, "gün": 1,
                         "week": 7, "hafta": 7, "month": 30, "ay": 30, "year": 365, "yıl": 365}
        return n * days_per_unit[unit] <= MAX_NEWS_AGE_DAYS
    return True

SRC_SERPAPI = "SerpAPI özeti"
SRC_META = "Sayfa açıklaması (meta)"
SRC_BODY = "Sayfa içeriği (ilk paragraflar)"
SRC_TITLE = "Başlık (yedek)"

SNIPPET_MAX_CHARS = 500
FETCH_TIMEOUT = 8
FETCH_MAX_BYTES = 400_000
FETCH_WORKERS = 8
FETCH_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.8",
}
_SKIP_DOMAINS = ("news.google.com",)
_JUNK_WORDS = ("cookie", "çerez", "kvkk", "abone ol", "bültene", "©", "tüm hakları", "reklam", "javascript")

class _ArticleParser(HTMLParser):
    SKIP = {"script", "style", "noscript", "nav", "footer", "header", "aside", "form", "svg", "iframe"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta: Dict[str, str] = {}
        self.paragraphs: List[str] = []
        self._skip_depth = 0
        self._in_p = False
        self._buf: List[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key in ("og:description", "twitter:description", "description") and a.get("content"):
                self.meta.setdefault(key, a["content"])
        elif tag in self.SKIP:
            self._skip_depth += 1
        elif tag == "p" and self._skip_depth == 0:
            self._in_p, self._buf = True, []

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip_depth > 0:
            self._skip_depth -= 1
        elif tag == "p" and self._in_p:
            self._in_p = False
            text = " ".join("".join(self._buf).split())
            if text:
                self.paragraphs.append(text)

    def handle_data(self, data):
        if self._in_p and self._skip_depth == 0:
            self._buf.append(data)

def _norm(text: str) -> str:
    return re.sub(r"\W+", " ", (text or "").lower()).strip()

def _trim(text: str, limit: int = SNIPPET_MAX_CHARS) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:-") + "…"

def _is_good_text(text: str, title: str) -> bool:
    if len(text) < 40:
        return False
    t, h = _norm(text), _norm(title)
    if h and h in t and len(t) < len(h) + 30:
        return False
    return not any(w in text.lower() for w in _JUNK_WORDS[:3])

def _fetch_article(url: str) -> Dict[str, str]:
    if not url or any(d in url for d in _SKIP_DOMAINS):
        return {}
    try:
        with requests.get(url, headers=FETCH_HEADERS, timeout=FETCH_TIMEOUT, stream=True, allow_redirects=True) as r:
            if r.status_code != 200 or "html" not in r.headers.get("Content-Type", "").lower():
                return {}
            raw = b""
            for chunk in r.iter_content(chunk_size=32768):
                raw += chunk
                if len(raw) >= FETCH_MAX_BYTES:
                    break
        try:
            page = raw.decode("utf-8")
        except UnicodeDecodeError:
            page = raw.decode("windows-1254", errors="replace")

        parser = _ArticleParser()
        parser.feed(page)

        meta = (parser.meta.get("og:description") or parser.meta.get("twitter:description")
                or parser.meta.get("description") or "")
        paras = [p for p in parser.paragraphs if len(p) >= 60 and not any(w in p.lower() for w in _JUNK_WORDS)]
        body = ""
        for p in paras:
            body = f"{body} {p}".strip()
            if len(body) >= SNIPPET_MAX_CHARS:
                break
        return {"meta": " ".join(meta.split()), "body": body}
    except Exception:
        return {}

def enrich_snippets(items: List[Tuple[str, str, str, str, str]]) -> List[Tuple[str, str, str, str, str, str]]:
    missing = [i for i, it in enumerate(items) if not it[1]]
    pages: Dict[int, Dict[str, str]] = {}
    if missing:
        with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as ex:
            for i, res in zip(missing, ex.map(lambda i: _fetch_article(items[i][4]), missing)):
                pages[i] = res

    meta_counts = Counter(_norm(p["meta"]) for p in pages.values() if p.get("meta"))

    out: List[Tuple[str, str, str, str, str, str]] = []
    for idx, (title, snippet, source, date, link) in enumerate(items):
        if snippet:
            out.append((title, snippet, source, date, link, SRC_SERPAPI))
            continue
        page = pages.get(idx, {})
        meta, body = page.get("meta", ""), page.get("body", "")
        if meta and meta_counts[_norm(meta)] == 1 and _is_good_text(meta, title):
            out.append((title, _trim(meta), source, date, link, SRC_META))
        elif body and _is_good_text(body, title):
            out.append((title, _trim(body), source, date, link, SRC_BODY))
        else:
            out.append((title, title, source, date, link, SRC_TITLE))
    return out

def fetch_multiple_financial_news(api_key: str, query: str) -> List[Tuple[str, str, str, str, str, str]]:
    url = "https://serpapi.com/search"
    items: List[Tuple[str, str, str, str, str]] = []
    seen = set()

    search_queries = [
        f"{query} hisse haber",
        f"{query} bilanço KAP açıklaması",
        f"{query} hedef fiyat analiz",
        f"{query} son dakika gelişmeleri",
        f"{query} zarar açıkladı maliyet artışı",
        f"{query} hisse düşüş satış baskısı",
        f"{query} SPK ceza soruşturma"
    ]

    searches = [( {"engine": "google_news", "q": sq, "api_key": api_key, "hl": "tr", "gl": "tr", "tbs": "sbd:1"}, "Google News TR") for sq in search_queries]

    for params, default_source in searches:
        if len(items) >= 30:  # Kotayı artırdık ki negatif haberlere de sıra gelsin
            break
        try:
            resp = requests.get(url, params=params, timeout=20)
            if resp.status_code in (401, 403):
                raise HTTPException(status_code=401, detail="SerpAPI anahtarı geçersiz.")
            if resp.status_code != 200:
                continue

            for item in resp.json().get("news_results", []):
                title = (item.get("title") or "").strip()
                snippet = (item.get("snippet") or item.get("description") or "").strip()

                source = item.get("source")
                source_name = source.get("name", default_source) if isinstance(source, dict) else (source or default_source)
                date = str(item.get("date") or "Tarih Belirtilmemiş")
                link = item.get("link") or ""

                if not title or title in seen or "Günlük Teknik Analiz" in title:
                    continue
                if not is_relevant_news(title, snippet, query) or not is_recent_news(date):
                    continue

                seen.add(title)
                items.append((title, snippet, source_name, date, link))
                if len(items) >= 30:
                    break
        except HTTPException:
            raise
        except Exception:
            pass

    return enrich_snippets(items)

def resolve_model_name() -> str:
    r = requests.get(f"{OLLAMA_URL}/api/tags", timeout=10)
    r.raise_for_status()
    names = [m.get("name", "") for m in r.json().get("models", [])]
    if OLLAMA_MODEL in names:
        return OLLAMA_MODEL
    for n in names:
        if n.split(":")[0] == OLLAMA_MODEL.split(":")[0]:
            return n
    raise RuntimeError(f"'{OLLAMA_MODEL}' modeli Ollama'da bulunamadı.")

def _find_probs(obj, labels: List[str]) -> Optional[Dict[str, float]]:
    if isinstance(obj, dict):
        if all(isinstance(obj.get(l), (int, float)) for l in labels):
            return {l: float(obj[l]) for l in labels}
        for v in obj.values():
            found = _find_probs(v, labels)
            if found:
                return found
    elif isinstance(obj, list):
        found_map: Dict[str, float] = {}
        for el in obj:
            if isinstance(el, dict):
                name = next((el[k] for k in ("label", "option", "choice", "name", "answer", "key", "value") if isinstance(el.get(k), str) and el[k] in labels), None)
                prob = next((el[k] for k in ("probability", "prob", "p", "score") if isinstance(el.get(k), (int, float))), None)
                if name is not None and prob is not None:
                    found_map[name] = float(prob)
        if len(found_map) == len(labels):
            return found_map
        for el in obj:
            found = _find_probs(el, labels)
            if found:
                return found
    return None

def _find_label(obj, labels: List[str]) -> Optional[str]:
    if isinstance(obj, str):
        return obj if obj in labels else None
    if isinstance(obj, dict):
        for v in obj.values():
            found = _find_label(v, labels)
            if found:
                return found
    elif isinstance(obj, list):
        for el in obj:
            found = _find_label(el, labels)
            if found:
                return found
    return None

def _single_inference(state: str, model_name: str) -> Optional[Tuple[float, str, float]]:
    payload = {
        "model": model_name,
        "state": state,
        "options": {"temperature": 0.3},
        "questions": {
            "sentiment": {
                "type": "choice",
                "instructions": "Bu finansal haberin büyüme verilerini ve olası maliyet/marj baskılarını birlikte değerlendirerek piyasa görünümü üzerindeki net etkisi nedir?",
                "criteria": SENTIMENT_CRITERIA,
            }
        },
    }
    try:
        r = requests.post(f"{OLLAMA_URL}/v1/systemone", json=payload, timeout=60)
        if r.status_code != 200:
            return None
        data = r.json()
    except Exception:
        return None

    labels = list(LABEL_VALUES.keys())
    probs = _find_probs(data, labels)
    if probs:
        total = sum(max(p, 0.0) for p in probs.values()) or 1.0
        probs = {k: max(v, 0.0) / total for k, v in probs.items()}
        score = sum(probs[k] * LABEL_VALUES[k] for k in labels)
        top = max(probs, key=probs.get)
        return (round(score, 3), top, probs[top])

    label = _find_label(data, labels)
    if label:
        return (LABEL_VALUES[label], label, 1.0)
    return None

def classify_news(title: str, snippet: str, date: str, model_name: str, runs: int = 3) -> Tuple[Optional[Tuple[float, str, float]], str]:
    # Kural tabanlı hibrit override (BIST terimleri için LLM yanılmasını önler)
    lower_t = f"{title} {snippet}".lower()
    
    if any(k in lower_t for k in ["spk soruşturma", "ceza kesildi", "iflas", "konkordato", "büyük çöküş"]):
        return (-1.0, "çok olumsuz", 1.0), ""
    if any(k in lower_t for k in ["net satış", "para çıkışı", "yabancı çıkışı", "zarar açıkladı", "devre kesici", "maliyet baskısı", "kâr azaldı", "geriledi", "hedef fiyat aşağı", "satış baskısı", "düşüş", "taban oldu"]):
        return (-0.5, "olumsuz", 1.0), ""
    if any(k in lower_t for k in ["geri alım", "pay geri alım", "temettü", "rekor kâr", "dev sözleşme"]):
        return (0.7, "çok olumlu", 1.0), ""

    state = f"Haber başlığı: {title}"
    if snippet:
        state += f"\nÖzet: {snippet}"

    valid_runs: List[Tuple[float, str, float]] = []
    for _ in range(runs):
        res = _single_inference(state, model_name)
        if res is not None:
            valid_runs.append(res)

    if not valid_runs:
        return None, "Ollama Self-Consistency turlarında geçerli yanıt alınamadı."

    scores = [r[0] for r in valid_runs]
    consistent_score = round(statistics.median(scores), 3)
    labels = [r[1] for r in valid_runs]
    most_common_label = Counter(labels).most_common(1)[0][0]
    matching_probs = [r[2] for r in valid_runs if r[1] == most_common_label]
    avg_prob = round(sum(matching_probs) / len(matching_probs), 3)

    return (consistent_score, most_common_label, avg_prob), ""

def sentiment_label(avg: float) -> str:
    if avg >= 0.4: return "Güçlü Pozitif"
    if avg >= 0.15: return "Pozitif"
    if avg > -0.15: return "Nötr"
    if avg > -0.4: return "Negatif"
    return "Güçlü Negatif"

def analyze_news_batch(news_list: List[Tuple[str, str, str, str, str, str]], query: str) -> Tuple[Optional[FinancialAnalysisResponse], str]:
    try:
        model_name = resolve_model_name()
    except Exception as e:
        return None, str(e)

    results: List[NewsItemAnalysis] = []
    total_weighted_score = 0.0
    total_weight = 0.0

    for title, snippet, source, date, link, snippet_src in news_list:
        model_snippet = "" if snippet_src == SRC_TITLE else snippet
        out, err = classify_news(title, model_snippet, date, model_name)
        if out is None:
            continue
        score, label, prob = out
        weight = get_source_weight(source)
        total_weighted_score += (score * weight)
        total_weight += weight

        results.append(NewsItemAnalysis(
            title=title,
            snippet=snippet or SNIPPET_PLACEHOLDER,
            snippet_source=snippet_src,
            date=date,
            source=source,
            link=link,
            score=score,
            reason=f"Kaynak: {source} [Güvenilirlik: {weight}x]. Etki: {LABEL_TR[label]} (%{prob * 100:.0f}).",
        ))

    if not results or total_weight == 0:
        return None, "Hiçbir güncel haber sınıflandırılamadı."

    avg = round(total_weighted_score / total_weight, 4)
    pos = sum(1 for i in results if i.score >= 0.15)
    neg = sum(1 for i in results if i.score <= -0.15)
    neu = len(results) - pos - neg

    best = max(results, key=lambda i: i.score)
    worst = min(results, key=lambda i: i.score)

    summary = (f"'{query}' için {len(results)} haber analiz edildi: {pos} olumlu, {neu} nötr, {neg} olumsuz. "
               f"Ortalama skor {avg:+.2f}. En olumlu: \"{best.title}\" ({best.score:+.2f}). "
               f"En olumsuz: \"{worst.title}\" ({worst.score:+.2f}).")

    return FinancialAnalysisResponse(
        status="success",
        total_news_analyzed=len(results),
        average_sentiment_score=avg,
        market_sentiment=sentiment_label(avg),
        analyzed_items=results,
        overall_summary=summary,
    ), ""

@app.get("/analyze", response_model=FinancialAnalysisResponse)
def analyze_endpoint(api_key: str, query: str = "Borsa İstanbul ekonomi"):
    news_list = fetch_multiple_financial_news(api_key, query)
    if not news_list:
        raise HTTPException(status_code=404, detail=f"'{query}' için haber bulunamadı.")
    analysis_result, error = analyze_news_batch(news_list, query)
    if analysis_result is None:
        raise HTTPException(status_code=502, detail=error)
    
    try:
        neg_count = sum(1 for i in analysis_result.analyzed_items if i.score <= -0.15)
        analysis_result.risk_alert = check_risk_thresholds(analysis_result.average_sentiment_score, neg_count)
    except Exception:
        analysis_result.risk_alert = None

    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute(
            "INSERT INTO analyses (query, total_news, average_score, market_sentiment, summary) VALUES (?, ?, ?, ?, ?)",
            (query, analysis_result.total_news_analyzed, analysis_result.average_sentiment_score,
             analysis_result.market_sentiment, analysis_result.overall_summary),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass

    return analysis_result

@app.get("/history")
def get_history():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT id, query, total_news, average_score, market_sentiment, summary, timestamp FROM analyses ORDER BY id DESC")
    rows = cursor.fetchall()
    conn.close()
    return [{"id": r[0], "query": r[1], "total_news": r[2], "average_score": r[3], "market_sentiment": r[4], "summary": r[5], "timestamp": r[6]} for r in rows]

@app.get("/")
def read_root():
    return FileResponse("index.html")
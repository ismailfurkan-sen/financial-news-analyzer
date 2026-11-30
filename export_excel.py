import os

import pandas as pd
import requests
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

# İstediğin hisseler
hisseler = ["THYAO", "ASELS", "TUPRS", "FROTO", "SASA"]

# >>> SerpAPI anahtarını aşağıdaki tırnakların içine yapıştır (https://serpapi.com/manage-api-key) <<<
API_KEY = os.getenv("SERPAPI_KEY") or "f435f1341b556927ba839ec0595d31d45ae5de4386027efb7e0ef01513bacd88"

if API_KEY == "BURAYA_SERPAPI_ANAHTARINI_YAZ":
    raise SystemExit("API_KEY ayarlanmamış: export_excel.py içindeki API_KEY satırına kendi SerpAPI anahtarını yaz.")

BASE_URL = "http://127.0.0.1:8000/analyze"
dosya_adi = "Haber_Analiz_Sonuclari_Yeni.xlsx"

haber_satirlari = []
ozet_satirlari = []

print("Haberler ve analizler API'den çekiliyor, lütfen bekleyin (her hisse birkaç dakika sürebilir)...")

for hisse in hisseler:
    print(f"-> {hisse} analiz ediliyor...")
    try:
        r = requests.get(BASE_URL, params={"api_key": API_KEY, "query": hisse}, timeout=1800)
        data = r.json()
    except Exception as e:
        print(f"   [HATA] {hisse}: istek başarısız: {e}")
        continue

    if r.status_code != 200:
        print(f"   [HATA] {hisse}: HTTP {r.status_code} - {data.get('detail', data)}")
        continue

    items = data.get("analyzed_items", [])
    bos_ozet = 0

    for item in items:
        ozet = item.get("snippet") or ""
        ozet_kaynagi = item.get("snippet_source", "")
        if ozet_kaynagi.startswith("Başlık"):
            bos_ozet += 1  # gerçek özet bulunamadı, başlık yedek olarak kullanıldı

        haber_satirlari.append({
            "Hisse": hisse,
            "Haber Tarihi": item.get("date", ""),
            "Kaynak": item.get("source", ""),
            "Haber Başlığı": item.get("title", ""),
            "Haber Özeti (Snippet)": ozet,
            "Özet Kaynağı": ozet_kaynagi,
            "Duygu Skoru": item.get("score"),
            "Model Etiketi / Detay": item.get("reason", ""),
            "Haber Linki": item.get("link", ""),
        })

    ozet_satirlari.append({
        "Hisse": hisse,
        "Analiz Edilen Haber": data.get("total_news_analyzed"),
        "Ortalama Duygu Skoru": data.get("average_sentiment_score"),
        "Piyasa Duyarlılığı": data.get("market_sentiment"),
        "Risk Uyarısı": data.get("risk_alert") or "-",
        "Genel Özet": data.get("overall_summary"),
    })

    print(f"   {len(items)} haber alındı, {bos_ozet} tanesinde gerçek özet bulunamadı (başlık yedek).")

if not haber_satirlari:
    raise SystemExit("Hiç veri alınamadı. API (uvicorn) çalışıyor mu ve anahtar doğru mu kontrol et.")

df_haberler = pd.DataFrame(haber_satirlari)

# "10/24/2026, 07:00 AM, +0000 UTC" -> gerçek tarih-saat (UTC). Event Study / fiyat korelasyonu için gerekli.
df_haberler.insert(
    2, "Haber Tarihi (UTC)",
    pd.to_datetime(
        df_haberler["Haber Tarihi"].astype(str).str.replace(r",\s*\+0000 UTC", "", regex=True),
        format="%m/%d/%Y, %I:%M %p", errors="coerce",
    ),
)
df_ozet = pd.DataFrame(ozet_satirlari)

with pd.ExcelWriter(dosya_adi, engine="openpyxl") as writer:
    df_haberler.to_excel(writer, sheet_name="Haberler", index=False)
    df_ozet.to_excel(writer, sheet_name="Hisse Özeti", index=False)

    # Okunabilirlik: başlık stili, sütun genişliği, metin kaydırma
    genislikler = {
        "Haberler": {"A": 10, "B": 30, "C": 20, "D": 22, "E": 60, "F": 80, "G": 26, "H": 12, "I": 60, "J": 45},
        "Hisse Özeti": {"A": 10, "B": 20, "C": 20, "D": 20, "E": 45, "F": 100},
    }
    for sayfa, genislik in genislikler.items():
        ws = writer.sheets[sayfa]
        for hucre in ws[1]:
            hucre.font = Font(bold=True, color="FFFFFF")
            hucre.fill = PatternFill("solid", fgColor="1F4E78")
        for kolon, w in genislik.items():
            ws.column_dimensions[kolon].width = w
        for satir in ws.iter_rows(min_row=2):
            for hucre in satir:
                hucre.alignment = Alignment(wrap_text=True, vertical="top")
        ws.freeze_panes = "A2"
        if sayfa == "Haberler":
            for hucre in ws["C"][1:]:
                hucre.number_format = "yyyy-mm-dd hh:mm"

print(f"Excel dosyası başarıyla oluşturuldu: {dosya_adi}")
print(f"Toplam {len(df_haberler)} haber satırı yazıldı.")
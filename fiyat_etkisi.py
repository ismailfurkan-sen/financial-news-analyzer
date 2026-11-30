"""
Haber -> Fiyat Etkisi tablosu (Event Study)

Girdi : export_excel.py'nin ürettiği Excel ("Haberler" sayfası; Clef sonuçları dahil)
Çıktı : Haber_Fiyat_Etkisi.xlsx
        - "Haber-Fiyat Analizi": her haber için t0 fiyatı, -3s/+3s, -1g/+1g, -1h/+1h fiyatları ve getirileri
        - "Özet"               : Clef etiketine göre ortalama getiriler ve yön uyumu
        - "Açıklama"           : yöntem, varsayımlar ve sınırlar (hocaya iletmek için)

Kullanım (Clef analizini YENİDEN çalıştırmaya gerek yok):
    python fiyat_etkisi.py                                   # varsayılan dosya adlarıyla
    python fiyat_etkisi.py girdi.xlsx cikti.xlsx

Fiyat kaynağı: Yahoo Finance chart API (ek paket gerekmez: pandas, numpy, requests, openpyxl).
"""
import os
import re
import sys
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import requests
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

GIRDI = sys.argv[1] if len(sys.argv) > 1 else "Haber_Analiz_Sonuclari_Yeni3.xlsx"
CIKTI = sys.argv[2] if len(sys.argv) > 2 else "Haber_Fiyat_Etkisi.xlsx"
SHEET = "Haberler"
SEMBOL_EKI = ".IS"                       # Borsa İstanbul: THYAO -> THYAO.IS

SAAT, GUN = 3600, 86400
SIMDI = int(datetime.now(timezone.utc).timestamp())
SAATLIK_GERI = 728 * GUN                 # Yahoo 1 saatlik veriyi yalnızca son ~730 gün için verir
MAX_HABER_YASI_GUN = int(os.getenv("MAX_NEWS_AGE_DAYS", "120"))   # bundan eski haberler tabloya alınmaz
ISTANBUL = 3 * SAAT                      # İstanbul = UTC+3 (2016'dan beri sabit)
GUNLUK_SEANS = 8 * SAAT                  # BIST sürekli işlem: 10:00-18:00 İstanbul = 07:00-15:00 UTC

# (kısa ad, saniye) -> sütun adları "t-3 saat", "t+3 saat" ... şeklinde üretilir
PENCERELER = [("3 saat", 3 * SAAT), ("1 gün", GUN), ("1 hafta", 7 * GUN)]

YAHOO_BASE = os.getenv("YAHOO_BASE")     # yalnızca test için (sahte sunucu)
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}

# classify_news içindeki anahtar kelime kuralları (app.py ile aynı olmalı)
KURAL_NEGATIF = [
    "net satış", "para çıkışı", "yabancı çıkışı", "zarar açıkladı", "devre kesici",
    "maliyet baskısı", "kâr azaldı", "geriledi", "hedef fiyat aşağı", "satış baskısı", 
    "düşüş", "taban oldu", "spk soruşturma", "ceza kesildi"
]
KURAL_POZITIF = ["geri alım", "pay geri alım", "temettü", "rekor kâr"]
KURAL_SKORLARI = {"neg": -0.5, "pos": 0.7}

ETIKET_SIRASI = ["çok olumlu", "olumlu", "nötr", "olumsuz", "çok olumsuz"]


# ----------------------------------------------------------------------------- Yahoo Finance
def yahoo_fiyatlari(sembol: str, bas: int, bit: int, aralik: str):
    """Yahoo chart API'den (ts, open, close) döndürür. Başarısızsa (None, hata_metni)."""
    params = {"period1": int(bas), "period2": int(bit), "interval": aralik,
              "includePrePost": "false", "events": "history"}
    urller = ([f"{YAHOO_BASE}/v8/finance/chart/{sembol}"] if YAHOO_BASE else
              [f"https://{h}/v8/finance/chart/{sembol}" for h in ("query1.finance.yahoo.com", "query2.finance.yahoo.com")])
    son_hata = ""
    for deneme in range(4):
        for url in urller:
            try:
                r = requests.get(url, params=params, headers=HEADERS, timeout=30)
                if r.status_code == 429:
                    son_hata = "429 Too Many Requests (Yahoo çok sık istek sınırı)"
                    time.sleep(3 * (deneme + 1))
                    continue
                veri = r.json()
            except Exception as e:
                son_hata = f"{type(e).__name__}: {e}"
                continue
            chart = veri.get("chart", {})
            if chart.get("error"):
                son_hata = f"{chart['error'].get('code')}: {chart['error'].get('description')}"
                if "Not Found" in son_hata or "delisted" in son_hata.lower():
                    return None, son_hata
                continue
            sonuc = (chart.get("result") or [None])[0]
            if not sonuc or not sonuc.get("timestamp"):
                return None, "Yahoo bu aralık için veri döndürmedi"
            q = sonuc["indicators"]["quote"][0]
            df = pd.DataFrame({"ts": sonuc["timestamp"], "open": q.get("open"), "close": q.get("close")})
            df = df.apply(pd.to_numeric, errors="coerce").dropna().sort_values("ts")
            if df.empty:
                return None, "Yahoo boş veri döndürdü"
            return df, ""
        time.sleep(1.5)
    return None, son_hata or "bilinmeyen hata"


def noktalar_olustur(df: pd.DataFrame, bar_suresi: int):
    """Barlardan 'şu an bilinen son fiyat' serisi: bar başlangıcında open, seans sonunda close."""
    ts = df["ts"].to_numpy(dtype="int64")
    op = df["open"].to_numpy(dtype=float)
    cl = df["close"].to_numpy(dtype=float)
    zaman, fiyat = [], []
    for i, t in enumerate(ts):
        zaman.append(t)
        fiyat.append(op[i])
        sonraki_bitisik = i + 1 < len(ts) and ts[i + 1] - t <= bar_suresi
        if not sonraki_bitisik:            # seansın/günün son barı: kapanış fiyatını da ekle
            zaman.append(t + bar_suresi)
            fiyat.append(cl[i])
    zaman = np.array(zaman, dtype="int64")
    fiyat = np.array(fiyat, dtype=float)
    sira = np.argsort(zaman, kind="stable")  # bar süreleri düzensizse bile seri zamana göre sıralı kalsın
    return zaman[sira], fiyat[sira], ts


class Seri:
    def __init__(self, df: pd.DataFrame, bar_suresi: int):
        self.bar = bar_suresi
        self.zaman, self.fiyat, self.bar_baslangic = noktalar_olustur(df, bar_suresi)

    def fiyat_at(self, t: int):
        """t anında bilinen son fiyat. (fiyat, durum) ; durum: ok | gelecek | veri_yok"""
        if t > SIMDI:
            return None, "gelecek"
        if t < self.zaman[0]:
            return None, "veri_yok"
        i = int(np.searchsorted(self.zaman, t, side="right")) - 1
        if i == len(self.zaman) - 1 and t - self.zaman[i] > 12 * GUN:
            return None, "veri_yok"        # veri bu tarihten önce bitmiş (örn. işlem durdurma/eksik veri)
        return float(self.fiyat[i]), "ok"

    def piyasa_acik(self, t: int) -> bool:
        i = int(np.searchsorted(self.bar_baslangic, t, side="right")) - 1
        return i >= 0 and t < self.bar_baslangic[i] + self.bar


# ----------------------------------------------------------------------------- Girdi hazırlığı
def kural_mi(baslik: str, ozet: str, ozet_kaynagi: str, skor: float):
    """app.py'deki anahtar kelime override'ı bu satırı mı belirledi? (kural + skor eşleşmesiyle doğrulanır)"""
    ozet_model = "" if str(ozet_kaynagi).startswith("Başlık") else str(ozet)
    metin = f"{baslik} {ozet_model}".lower()
    tur = "neg" if any(k in metin for k in KURAL_NEGATIF) else ("pos" if any(k in metin for k in KURAL_POZITIF) else "")
    return bool(tur) and abs(float(skor) - KURAL_SKORLARI[tur]) < 1e-6


def girdiyi_oku() -> pd.DataFrame:
    if not os.path.exists(GIRDI):
        raise SystemExit(f"Girdi dosyası bulunamadı: {GIRDI}\n(export_excel.py'nin ürettiği Excel'i bu klasöre koy.)")
    df = pd.read_excel(GIRDI, sheet_name=SHEET)
    gerekli = ["Hisse", "Haber Başlığı", "Duygu Skoru", "Model Etiketi / Detay"]
    eksik = [c for c in gerekli if c not in df.columns]
    if eksik:
        raise SystemExit(f"Girdi dosyasında eksik sütun(lar): {eksik}")

    t = pd.to_datetime(df["Haber Tarihi (UTC)"], errors="coerce") if "Haber Tarihi (UTC)" in df.columns \
        else pd.Series(pd.NaT, index=df.index)
    if t.isna().any() and "Haber Tarihi" in df.columns:
        yedek = pd.to_datetime(df["Haber Tarihi"].astype(str).str.replace(r",\s*\+0000 UTC", "", regex=True),
                               format="%m/%d/%Y, %I:%M %p", errors="coerce")
        t = t.fillna(yedek)
    df["_t0"] = ((t - pd.Timestamp("1970-01-01")).dt.total_seconds()).round()
    atilan = int(df["_t0"].isna().sum())
    if atilan:
        print(f"[UYARI] {atilan} haberin tarihi çözümlenemedi, bu satırlar atlandı.")
    df = df.dropna(subset=["_t0"]).copy()
    df["_t0"] = df["_t0"].astype("int64")
    eski = df["_t0"] < SIMDI - MAX_HABER_YASI_GUN * GUN
    if eski.any():
        print(f"[BİLGİ] {int(eski.sum())} haber {MAX_HABER_YASI_GUN} günden eski olduğu için hariç tutuldu.")
        df = df[~eski].copy()

    m = df["Model Etiketi / Detay"].astype(str).str.extract(r"Etki:\s*([^\(\[]+?)\s*\(%(\d+)")
    df["_etiket"] = m[0].str.strip()
    df["_olasilik"] = pd.to_numeric(m[1], errors="coerce") / 100.0
    ozet = df["Haber Özeti (Snippet)"] if "Haber Özeti (Snippet)" in df.columns else pd.Series("", index=df.index)
    oz_k = df["Özet Kaynağı"] if "Özet Kaynağı" in df.columns else pd.Series("", index=df.index)
    df["_ozet"], df["_ozet_kaynagi"] = ozet.fillna(""), oz_k.fillna("")
    df["_kural"] = [kural_mi(b, o, k, s) for b, o, k, s in
                    zip(df["Haber Başlığı"], df["_ozet"], df["_ozet_kaynagi"], df["Duygu Skoru"])]
    return df.reset_index(drop=True)


# ----------------------------------------------------------------------------- Hesaplama
def sembol_serileri(hisse: str, t0_listesi):
    sembol = f"{hisse}{SEMBOL_EKI}"
    tmin, tmax = min(t0_listesi), max(t0_listesi)
    gunluk = saatlik = None

    df, hata = yahoo_fiyatlari(sembol, tmin - 20 * GUN, SIMDI + GUN, "1d")
    if df is None:
        print(f"   [UYARI] {sembol} günlük veri alınamadı: {hata}")
    else:
        gunluk = Seri(df, GUNLUK_SEANS)

    if tmax >= SIMDI - SAATLIK_GERI + 7 * GUN:       # saatlik veriyle ölçülebilecek en az bir haber var
        bas = max(tmin - 10 * GUN, SIMDI - SAATLIK_GERI)
        df, hata = yahoo_fiyatlari(sembol, bas, SIMDI, "1h")
        if df is None:
            print(f"   [UYARI] {sembol} saatlik veri alınamadı: {hata}")
        else:
            saatlik = Seri(df, SAAT)
    return gunluk, saatlik


def satir_hesapla(t0: int, gunluk, saatlik):
    """Tek haber için fiyatlar, getiriler ve notlar."""
    sonuc = {"cozunurluk": "Veri yok", "acik": "", "p0": None, "fiyat": {}, "getiri": {}, "not": []}
    if saatlik is not None and t0 - 7 * GUN >= saatlik.zaman[0]:
        seri, sonuc["cozunurluk"], saatlik_mi = saatlik, "Saatlik", True
    elif gunluk is not None and t0 - 7 * GUN >= gunluk.zaman[0]:
        seri, sonuc["cozunurluk"], saatlik_mi = gunluk, "Günlük (3 saatlik pencere yok)", False
    else:
        sonuc["not"].append("bu tarih için Yahoo verisi yok")
        return sonuc

    sonuc["acik"] = "Evet" if seri.piyasa_acik(t0) else "Hayır"
    p0, durum = seri.fiyat_at(t0)
    if p0 is None:
        sonuc["not"].append("t0 fiyatı bulunamadı")
        return sonuc
    sonuc["p0"] = p0

    nedenler = {"gelecek": "süre henüz dolmadı", "veri_yok": "fiyat verisi yok"}
    for ad, sn in PENCERELER:
        if sn < GUN and not saatlik_mi:
            sonuc["not"].append(f"±{ad}: günlük veriyle hesaplanamaz")
            continue
        for isaret, anahtar in ((-1, "once"), (1, "sonra")):
            p, durum = seri.fiyat_at(t0 + isaret * sn)
            sonuc["fiyat"][(ad, anahtar)] = p
            if p is None:
                sonuc["not"].append(f"{'t-' if isaret < 0 else 't+'}{ad}: {nedenler[durum]}")
                continue
            sonuc["getiri"][(ad, anahtar)] = (p0 / p - 1.0) if isaret < 0 else (p / p0 - 1.0)
    return sonuc


def tablo_olustur(df: pd.DataFrame) -> pd.DataFrame:
    satirlar = {}
    for hisse, g in df.groupby("Hisse"):
        print(f"-> {hisse}: {len(g)} haber için Yahoo fiyatları çekiliyor...")
        gunluk, saatlik = sembol_serileri(str(hisse), list(g["_t0"]))
        for idx, r in g.iterrows():
            satirlar[idx] = satir_hesapla(int(r["_t0"]), gunluk, saatlik)

    cikti = []
    for idx, r in df.iterrows():
        s = satirlar[idx]
        t0 = int(r["_t0"])
        utc = datetime.fromtimestamp(t0, tz=timezone.utc).replace(tzinfo=None)
        ist = datetime.fromtimestamp(t0 + ISTANBUL, tz=timezone.utc).replace(tzinfo=None)
        saat_belirsiz = utc.strftime("%H:%M") == "07:00"
        satir = {
            "Hisse": r["Hisse"],
            "Haber Başlığı": r["Haber Başlığı"],
            "Haber Tarihi (İstanbul)": ist,
            "Haber Tarihi (UTC)": utc,
            "Haber Özeti": r["_ozet"],
            "Kaynak": r.get("Kaynak", ""),
            "Clef Etiketi": r["_etiket"],
            "Clef Olasılığı": None if r["_kural"] else r["_olasilik"],
            "Duygu Skoru": r["Duygu Skoru"],
            "Skor Kaynağı": "Kural (anahtar kelime)" if r["_kural"] else "Clef (model)",
            "Saat Güvenilirliği": "Belirsiz (tam 07:00 UTC)" if saat_belirsiz else "Normal",
            "Piyasa Açık (t0)": s["acik"],
            "Fiyat Verisi": s["cozunurluk"],
            "Fiyat t0": s["p0"],
        }
        for ad, _ in PENCERELER:
            satir[f"Fiyat t-{ad}"] = s["fiyat"].get((ad, "once"))
            satir[f"Fiyat t+{ad}"] = s["fiyat"].get((ad, "sonra"))
        for ad, _ in PENCERELER:
            satir[f"Getiri öncesi {ad}"] = s["getiri"].get((ad, "once"))
            satir[f"Getiri sonrası {ad}"] = s["getiri"].get((ad, "sonra"))
        satir["Not"] = "; ".join(s["not"])
        satir["Haber Linki"] = r.get("Haber Linki", "")
        cikti.append(satir)
    return pd.DataFrame(cikti)


# ----------------------------------------------------------------------------- Özet tabloları
def etikete_gore(tab: pd.DataFrame) -> pd.DataFrame:
    sut = {f"Ort. getiri sonrası {ad}": f"Getiri sonrası {ad}" for ad, _ in PENCERELER}
    satirlar = []
    for etiket in ETIKET_SIRASI:
        g = tab[tab["Clef Etiketi"] == etiket]
        if g.empty:
            continue
        s = {"Clef Etiketi": etiket, "Haber Sayısı": len(g)}
        for yeni, kaynak in sut.items():
            gecerli = g[kaynak].dropna()
            if kaynak.endswith("3 saat"):                      # 3 saatlik pencere: yalnızca piyasa açıkken anlamlı
                gecerli = g.loc[g["Piyasa Açık (t0)"] == "Evet", kaynak].dropna()
            s[yeni] = gecerli.mean() if len(gecerli) else None
            s[yeni.replace("Ort. getiri", "n")] = len(gecerli)
        satirlar.append(s)
    return pd.DataFrame(satirlar)


def yon_uyumu(tab: pd.DataFrame, ad_alt_kume: str) -> pd.DataFrame:
    satirlar = []
    gruplar = [("Olumlu (olumlu + çok olumlu)", ["olumlu", "çok olumlu"], 1),
               ("Olumsuz (olumsuz + çok olumsuz)", ["olumsuz", "çok olumsuz"], -1)]
    for grup_adi, etiketler, yon in gruplar:
        g = tab[tab["Clef Etiketi"].isin(etiketler)]
        for ad, _ in PENCERELER:
            kol = f"Getiri sonrası {ad}"
            veri = g.loc[g["Piyasa Açık (t0)"] == "Evet", kol].dropna() if ad == "3 saat" else g[kol].dropna()
            veri = veri[veri != 0]                              # hiç fiyat değişmeyen satırlar yön ölçmez
            isabet = ((veri > 0) if yon > 0 else (veri < 0)).mean() if len(veri) else None
            satirlar.append({"Alt küme": ad_alt_kume, "Clef grubu": grup_adi, "Ufuk": ad,
                             "n": len(veri), "Yön uyumu (isabet)": isabet})
    return pd.DataFrame(satirlar)


# ----------------------------------------------------------------------------- Excel yazımı
BASLIK_DOLGU = PatternFill("solid", fgColor="1F4E78")
BASLIK_FONT = Font(bold=True, color="FFFFFF")


def baslik_stili(ws, satir: int, ilk_kol: int, son_kol: int):
    for c in range(ilk_kol, son_kol + 1):
        h = ws.cell(row=satir, column=c)
        h.font, h.fill = BASLIK_FONT, BASLIK_DOLGU
        h.alignment = Alignment(wrap_text=True, vertical="center")


def excel_yaz(tab: pd.DataFrame):
    aciklama = [
        "HABER → FİYAT ETKİSİ: YÖNTEM VE SINIRLAR",
        "",
        "Veri",
        "• Haberler SerpAPI/Google News'ten, duygu etiketi yerel Clef-flash modelinden gelir; fiyatlar Yahoo Finance'ten (THYAO.IS vb.).",
        "• t0 = haberin yayın zamanı (UTC). Haber Tarihi (İstanbul) sütunu t0 + 3 saattir.",
        f"• Yalnızca son {MAX_HABER_YASI_GUN} gün içinde yayımlanan haberler dahildir; daha eski haberler hariç tutulmuştur.",
        "",
        "Fiyat tanımı",
        "• 'Fiyat t' = t anında bilinen SON fiyat. Saatlik veride bar başlangıcındaki açılış fiyatı ya da seans sonunda kapanış fiyatı kullanılır; çözünürlük ±1 saattir.",
        "• Piyasa kapalıyken (gece, hafta sonu, tatil) fiyat, son kapanıştır; bu yüzden kapalı saatlerdeki 3 saatlik getiri 0 çıkabilir. 'Piyasa Açık (t0)' sütunu bunu gösterir.",
        "• Pencereler takvim zamanıdır (işlem saati değil): 3 saat = 3×60 dk, 1 gün = 24 saat, 1 hafta = 7 gün.",
        "",
        "Getiri tanımı",
        "• Getiri sonrası = Fiyat(t+Δ) / Fiyat(t0) − 1   (haberden sonraki tepki)",
        "• Getiri öncesi = Fiyat(t0) / Fiyat(t−Δ) − 1   (habere kadar olan hareket; haber önceden fiyatlanmış mı?)",
        "• Getiriler ham fiyat getirisidir; BIST100 / piyasa getirisi çıkarılmamıştır (anormal getiri değildir).",
        "",
        "Veri sınırları",
        "• Yahoo saatlik veriyi yalnızca son ~730 gün için verir. Daha eski haberlerde yalnızca günlük pencereler (1 gün, 1 hafta) hesaplanır; 'Fiyat Verisi' sütunu hangisi olduğunu gösterir.",
        "• t+Δ henüz gelmediyse (ör. son 7 günün haberlerinde t+1 hafta) hücre boş bırakılır; 'Not' sütunu nedenini yazar.",
        "• 'Saat Güvenilirliği = Belirsiz' satırlarda haber saati tam 07:00 UTC'dir. Bu, kaynağın yalnızca tarih verip saati varsayılan koyduğu anlamına gelebilir; bu satırlarda 3 saatlik pencerelere temkinli yaklaşın.",
        "",
        "Skor kaynağı",
        "• 'Skor Kaynağı = Kural (anahtar kelime)' satırlarda skoru Clef değil, app.py içindeki anahtar kelime kuralları (ör. temettü, geri alım, net satış) belirlemiştir. Clef değerlendirmesi için 'Clef (model)' satırlarına bakın; Özet sayfasında iki alt küme ayrı verilmiştir.",
        "",
        "Yorum notu",
        "• Örneklem küçüktür (haber sayısı sınırlı), getiriler piyasa etkisinden arındırılmamıştır; sonuçlar betimleyicidir, nedensellik veya istatistiksel anlamlılık kanıtı değildir.",
    ]

    with pd.ExcelWriter(CIKTI, engine="openpyxl", datetime_format="yyyy-mm-dd hh:mm") as w:
        tab.to_excel(w, sheet_name="Haber-Fiyat Analizi", index=False)
        ws = w.sheets["Haber-Fiyat Analizi"]
        baslik_stili(ws, 1, 1, ws.max_column)
        ws.row_dimensions[1].height = 32
        kolonlar = {c.value: c.column for c in ws[1]}
        genislik = {"Hisse": 9, "Haber Tarihi (İstanbul)": 17, "Haber Tarihi (UTC)": 17, "Haber Başlığı": 55,
                    "Haber Özeti": 60, "Kaynak": 18, "Clef Etiketi": 12, "Clef Olasılığı": 10, "Duygu Skoru": 10,
                    "Skor Kaynağı": 21, "Saat Güvenilirliği": 22, "Piyasa Açık (t0)": 11, "Fiyat Verisi": 22,
                    "Not": 50, "Haber Linki": 40}
        for ad, kol in kolonlar.items():
            ws.column_dimensions[get_column_letter(kol)].width = genislik.get(ad, 12)
            bicim = ("0.00%" if str(ad).startswith("Getiri") or ad == "Clef Olasılığı"
                     else "0.00" if str(ad).startswith("Fiyat t") else None)
            if ad == "Duygu Skoru":
                bicim = "0.000"
            if bicim:
                for satir in range(2, ws.max_row + 1):
                    ws.cell(row=satir, column=kol).number_format = bicim
        for satir in range(2, ws.max_row + 1):
            ws.cell(row=satir, column=kolonlar["Haber Başlığı"]).alignment = Alignment(wrap_text=True, vertical="top")
        ws.freeze_panes = ws.cell(row=2, column=kolonlar["Haber Başlığı"] + 1)   # Hisse + Başlık sabit
        ws.auto_filter.ref = ws.dimensions

        # ---- Özet sayfası
        ozet = w.book.create_sheet("Özet")
        w.sheets["Özet"] = ozet
        satir = 1
        tum = tab
        sadece_clef = tab[tab["Skor Kaynağı"] == "Clef (model)"]
        bloklar = [
            ("1) Clef etiketine göre ortalama getiri — TÜM haberler (kural satırları dahil)", etikete_gore(tum)),
            ("2) Clef etiketine göre ortalama getiri — YALNIZCA Clef (model) satırları", etikete_gore(sadece_clef)),
            ("3) Yön uyumu (etiket yönü ile sonraki getiri yönü) — TÜM haberler", yon_uyumu(tum, "Tüm")),
            ("4) Yön uyumu — YALNIZCA Clef (model) satırları", yon_uyumu(sadece_clef, "Yalnızca Clef")),
        ]
        for baslik, blok in bloklar:
            ozet.cell(row=satir, column=1, value=baslik).font = Font(bold=True, size=12)
            satir += 1
            if blok.empty:
                ozet.cell(row=satir, column=1, value="(veri yok)")
                satir += 2
                continue
            for j, ad in enumerate(blok.columns, start=1):
                ozet.cell(row=satir, column=j, value=ad)
            baslik_stili(ozet, satir, 1, len(blok.columns))
            for _, r in blok.iterrows():
                satir += 1
                for j, ad in enumerate(blok.columns, start=1):
                    v = r[ad]
                    v = None if (isinstance(v, float) and np.isnan(v)) else v
                    c = ozet.cell(row=satir, column=j, value=v.item() if hasattr(v, "item") else v)
                    if str(ad).startswith("Ort.") or str(ad).startswith("Yön"):
                        c.number_format = "0.00%"
            satir += 3
        ozet.cell(row=satir, column=1,
                  value="n = o hücreye giren geçerli haber sayısı. 3 saatlik sütunlar yalnızca t0'da piyasa açık olan satırları kullanır.")
        for j, w_ in enumerate([32, 16, 20, 20, 20, 12, 12, 12], start=1):
            ozet.column_dimensions[get_column_letter(j)].width = w_

        # ---- Açıklama sayfası
        ac = w.book.create_sheet("Açıklama")
        w.sheets["Açıklama"] = ac
        for i, satir_metni in enumerate(aciklama, start=1):
            c = ac.cell(row=i, column=1, value=satir_metni)
            if satir_metni and not satir_metni.startswith(("•", " ")):
                c.font = Font(bold=True, size=12 if i == 1 else 11)
            c.alignment = Alignment(wrap_text=True, vertical="top")
        ac.column_dimensions["A"].width = 140


def main():
    print(f"Girdi: {GIRDI}")
    df = girdiyi_oku()
    print(f"{len(df)} haber, {df['Hisse'].nunique()} hisse. Kural tabanlı skorlu satır: {int(df['_kural'].sum())}")
    tab = tablo_olustur(df)
    excel_yaz(tab)

    print(f"\nExcel oluşturuldu: {CIKTI}")
    print("Fiyat verisi çözünürlüğü:", tab["Fiyat Verisi"].value_counts().to_dict())
    for ad, _ in PENCERELER:
        for yon in ("öncesi", "sonrası"):
            kol = f"Getiri {yon} {ad}"
            print(f"  {kol:<24} dolu: {int(tab[kol].notna().sum()):>3} / {len(tab)}")
    if tab["Fiyat t0"].notna().sum() == 0:
        print("\n[UYARI] Hiç fiyat alınamadı. İnternet/Yahoo erişimini ve yukarıdaki [UYARI] satırlarını kontrol et.")


if __name__ == "__main__":
    main()
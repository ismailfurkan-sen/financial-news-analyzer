"""
Haber -> Fiyat Etkisi tablosu (Event Study) - Birleştirilmiş & 1 Ay Pencereli Sürüm

Kullanım:
    python fiyat_etkisi.py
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

GIRDILER = ["Haber_Analiz_Sonuclari_Yeni2.xlsx", "Haber_Analiz_Sonuclari_Yeni3.xlsx"]
CIKTI = sys.argv[1] if len(sys.argv) > 1 else "Haber_Fiyat_Etkisi_Final.xlsx"
SHEET = "Haberler"
SEMBOL_EKI = ".IS"                       # Borsa İstanbul: THYAO -> THYAO.IS

SAAT, GUN = 3600, 86400
SIMDI = int(datetime.now(timezone.utc).timestamp())
SAATLIK_GERI = 728 * GUN                 # Yahoo 1 saatlik veriyi yalnızca son ~730 gün için verir
MAX_HABER_YASI_GUN = int(os.getenv("MAX_NEWS_AGE_DAYS", "120"))
ISTANBUL = 3 * SAAT                      # İstanbul = UTC+3
GUNLUK_SEANS = 8 * SAAT                  # BIST sürekli işlem: 10:00-18:00 İstanbul = 07:00-15:00 UTC

# 3 saat, 1 gün, 1 hafta ve 1 ay (30 gün) pencereleri
PENCERELER = [
    ("3 saat", 3 * SAAT),
    ("1 gün", GUN),
    ("1 hafta", 7 * GUN),
    ("1 ay", 30 * GUN),
]

YAHOO_BASE = os.getenv("YAHOO_BASE")
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}

KURAL_NEGATIF = [
    "net satış", "para çıkışı", "yabancı çıkışı", "zarar açıkladı", "devre kesici",
    "maliyet baskısı", "kâr azaldı", "geriledi", "hedef fiyat aşağı", "satış baskısı",
    "düşüş", "taban oldu", "spk soruşturma", "ceza kesildi"
]
KURAL_POZITIF = ["geri alım", "pay geri alım", "temettü", "rekor kâr", "dev sözleşme"]
KURAL_SKORLARI = {"neg": -0.5, "pos": 0.7}

ETIKET_SIRASI = ["çok olumlu", "olumlu", "nötr", "olumsuz", "çok olumsuz"]


# ----------------------------------------------------------------------------- Yahoo Finance
def yahoo_fiyatlari(sembol: str, bas: int, bit: int, aralik: str):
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
                    son_hata = "429 Too Many Requests"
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
    ts = df["ts"].to_numpy(dtype="int64")
    op = df["open"].to_numpy(dtype=float)
    cl = df["close"].to_numpy(dtype=float)
    zaman, fiyat = [], []
    for i, t in enumerate(ts):
        zaman.append(t)
        fiyat.append(op[i])
        sonraki_bitisik = i + 1 < len(ts) and ts[i + 1] - t <= bar_suresi
        if not sonraki_bitisik:
            zaman.append(t + bar_suresi)
            fiyat.append(cl[i])
    zaman = np.array(zaman, dtype="int64")
    fiyat = np.array(fiyat, dtype=float)
    sira = np.argsort(zaman, kind="stable")
    return zaman[sira], fiyat[sira], ts


class Seri:
    def __init__(self, df: pd.DataFrame, bar_suresi: int):
        self.bar = bar_suresi
        self.zaman, self.fiyat, self.bar_baslangic = noktalar_olustur(df, bar_suresi)

    def fiyat_at(self, t: int):
        if t > SIMDI:
            return None, "gelecek"
        if t < self.zaman[0]:
            return None, "veri_yok"
        i = int(np.searchsorted(self.zaman, t, side="right")) - 1
        if i == len(self.zaman) - 1 and t - self.zaman[i] > 12 * GUN:
            return None, "veri_yok"
        return float(self.fiyat[i]), "ok"

    def piyasa_acik(self, t: int) -> bool:
        i = int(np.searchsorted(self.bar_baslangic, t, side="right")) - 1
        return i >= 0 and t < self.bar_baslangic[i] + self.bar


# ----------------------------------------------------------------------------- Girdi Birleştirme & Hazırlık
def kural_mi(baslik: str, ozet: str, ozet_kaynagi: str, skor: float):
    ozet_model = "" if str(ozet_kaynagi).startswith("Başlık") else str(ozet)
    metin = f"{baslik} {ozet_model}".lower()
    tur = "neg" if any(k in metin for k in KURAL_NEGATIF) else ("pos" if any(k in metin for k in KURAL_POZITIF) else "")
    return bool(tur) and abs(float(skor) - KURAL_SKORLARI[tur]) < 1e-6


def girdiyi_oku() -> pd.DataFrame:
    parcalar = []
    for dosya in GIRDILER:
        if os.path.exists(dosya):
            print(f"[OKUMA] {dosya} yükleniyor...")
            parcalar.append(pd.read_excel(dosya, sheet_name=SHEET))
        else:
            print(f"[UYARI] {dosya} bulunamadı, atlanıyor.")

    if not parcalar:
        raise SystemExit("Hiçbir girdi Excel dosyası bulunamadı!")

    df = pd.concat(parcalar, ignore_index=True)
    # Aynı hisse ve aynı haber başlığına sahip mükerrer satırları temizle (güncel olanı tut)
    df = df.drop_duplicates(subset=["Hisse", "Haber Başlığı"], keep="last").reset_index(drop=True)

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

    # 1 aylık (30 gün) öncesi verisi için geriye doğru 45 gün pay bırakıyoruz
    df, hata = yahoo_fiyatlari(sembol, tmin - 45 * GUN, SIMDI + GUN, "1d")
    if df is None:
        print(f"   [UYARI] {sembol} günlük veri alınamadı: {hata}")
    else:
        gunluk = Seri(df, GUNLUK_SEANS)

    if tmax >= SIMDI - SAATLIK_GERI + 30 * GUN:
        bas = max(tmin - 40 * GUN, SIMDI - SAATLIK_GERI)
        df, hata = yahoo_fiyatlari(sembol, bas, SIMDI, "1h")
        if df is None:
            print(f"   [UYARI] {sembol} saatlik veri alınamadı: {hata}")
        else:
            saatlik = Seri(df, SAAT)
    return gunluk, saatlik


def satir_hesapla(t0: int, gunluk, saatlik):
    sonuc = {"cozunurluk": "Veri yok", "acik": "", "p0": None, "fiyat": {}, "getiri": {}, "not": []}
    if saatlik is not None and t0 - 30 * GUN >= saatlik.zaman[0]:
        seri, sonuc["cozunurluk"], saatlik_mi = saatlik, "Saatlik", True
    elif gunluk is not None and t0 - 30 * GUN >= gunluk.zaman[0]:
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
            if kaynak.endswith("3 saat"):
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
            veri = veri[veri != 0]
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
        "HABER → FİYAT ETKİSİ: YÖNTEM VE SINIRLAR (5 HİSSE BİRLEŞTİRİLMİŞ + 1 AY PENCERELİ)",
        "",
        "Veri",
        "• THYAO, ASELS, TUPRS, FROTO ve SASA hisselerine ait son 120 günlük haber havuzu birleştirilmiştir.",
        "• t0 = haberin yayın zamanı (UTC). Haber Tarihi (İstanbul) sütunu t0 + 3 saattir.",
        "",
        "Pencereler",
        "• Kısa ve orta vadeli fiyat etkisini ölçmek için ±3 saat, ±1 gün, ±1 hafta ve ±1 ay (30 gün) pencereleri kullanılmıştır.",
        "• Getiri sonrası = Fiyat(t+Δ) / Fiyat(t0) − 1   (haberden sonraki tepki)",
        "• Getiri öncesi = Fiyat(t0) / Fiyat(t−Δ) − 1   (habere kadar olan fiyatlanma)",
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
        ws.freeze_panes = ws.cell(row=2, column=kolonlar["Haber Başlığı"] + 1)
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
        for j, w_ in enumerate([32, 16, 20, 20, 20, 12, 12, 12, 20, 12], start=1):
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
    df = girdiyi_oku()
    print(f"Birleştirilmiş toplam güncel haber: {len(df)} | Hisseler: {df['Hisse'].value_counts().to_dict()}")
    tab = tablo_olustur(df)
    excel_yaz(tab)

    print(f"\nExcel başarıyla oluşturuldu: {CIKTI}")
    print("Fiyat verisi çözünürlüğü:", tab["Fiyat Verisi"].value_counts().to_dict())
    for ad, _ in PENCERELER:
        for yon in ("öncesi", "sonrası"):
            kol = f"Getiri {yon} {ad}"
            print(f"  {kol:<24} dolu: {int(tab[kol].notna().sum()):>3} / {len(tab)}")


if __name__ == "__main__":
    main()
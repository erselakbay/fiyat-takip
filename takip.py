"""urunler.json'daki ürünlerin Akakçe fiyatlarını çeker, kaydeder ve Telegram'a bildirim gönderir.

Her ürün Akakçe'nin son 6 aylık fiyat geçmişine göre değerlendirilir:
- "Normal fiyat": son 90 günün günlük fiyatlarının ortancası
- 🟢 Al:    hedefin altında, ya da son 3 ayın dibine yakın (%2) ve normalden en az %5 ucuz
- 🟡 Bekle: normalden en az %3 ucuz ama dipte değil
- ⚪ Normal: geri kalanlar

Anlık bildirim: ürün 🟢'ye geçince veya %7+ ani düşüşle normalin en az %5 altına ve 3 ayın dibine %10 yakına inince.
Her sabah 09:00'dan sonraki ilk çalışmada günlük özet gönderilir.
"""
import bisect
import csv
import json
import os
import random
import statistics
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from magazalar import MAGAZALAR
from ortak import gecmisi_oku, sayfa_getir, teklifleri_oku

KLASOR = Path(__file__).parent
VERI = KLASOR / "veri"
FIYATLAR = VERI / "fiyatlar.csv"
DURUM = VERI / "durum.json"
TR = timezone(timedelta(hours=3))

ETIKETLI_SATICILAR = {"kapidakifirsat": "Kapıdaki Fırsat"}
OZEL_GUNLER = [("Efsane Cuma", date(2026, 11, 27))]
ANI_DUSUS_ESIGI = 0.93
ANI_DUSUS_DIBE_YAKINLIK = 1.10  # 3 ayın dibinin en fazla %10 üstü
OZET_SURUMU = 2  # özet biçimi değişince aynı gün yeniden gönderilsin diye
AYLAR = ["", "Oca", "Şub", "Mar", "Nis", "May", "Haz", "Tem", "Ağu", "Eyl", "Eki", "Kas", "Ara"]


def tl(x):
    return f"{x:,.0f}".replace(",", ".") + " TL"


def etiket(satici):
    for anahtar, ad in ETIKETLI_SATICILAR.items():
        if anahtar in satici.lower():
            return ad
    return None


def telegram(mesaj, sessiz=False):
    token = os.environ.get("TELEGRAM_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("[telegram yok]\n" + mesaj + "\n")
        return
    # Telegram 4096 karakter sınırı: uzun mesajı paragraf sınırlarından böl.
    parcalar, parca = [], ""
    for paragraf in mesaj.split("\n\n"):
        if parca and len(parca) + len(paragraf) > 3500:
            parcalar.append(parca)
            parca = ""
        parca = f"{parca}\n\n{paragraf}" if parca else paragraf
    parcalar.append(parca)
    for p in parcalar:
        veri = urllib.parse.urlencode({
            "chat_id": chat, "text": p, "parse_mode": "HTML",
            "disable_web_page_preview": "true", "disable_notification": "true" if sessiz else "false",
        }).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", veri, timeout=30)


def telegram_api(metod, **params):
    token = os.environ["TELEGRAM_TOKEN"]
    veri = urllib.parse.urlencode(params).encode()
    with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/{metod}", veri, timeout=30) as y:
        return json.loads(y.read().decode("utf-8"))["result"]


def durum_mesaji(metin, kayit, anahtar="durum_mesaj_id"):
    """Sohbette tek bir 'çalışıyorum' mesajını sessizce günceller; yoksa yeni gönderip sabitler.
    Mesajın numarası kayit[anahtar]'da saklanır."""
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not os.environ.get("TELEGRAM_TOKEN") or not chat:
        print("[durum mesajı]\n" + metin)
        return
    ortak = {"chat_id": chat, "text": metin, "parse_mode": "HTML", "disable_web_page_preview": "true"}
    if kayit.get(anahtar):
        try:
            telegram_api("editMessageText", message_id=kayit[anahtar], **ortak)
            return
        except Exception as e:
            print(f"durum mesajı güncellenemedi, yenisi gönderilecek: {e}", file=sys.stderr)
    try:
        sonuc = telegram_api("sendMessage", disable_notification="true", **ortak)
        kayit[anahtar] = sonuc["message_id"]
        telegram_api("pinChatMessage", chat_id=chat, message_id=sonuc["message_id"], disable_notification="true")
    except Exception as e:
        print(f"durum mesajı gönderilemedi/sabitlenemedi: {e}", file=sys.stderr)


def istatistik(gecmis, fiyat, bugun):
    """Akakçe geçmişinden (değişim noktaları) son 180 günün günlük fiyat serisini kurup özetler."""
    noktalar = [(t, p) for t, p in gecmis if t < bugun] + [(bugun, fiyat)]
    tarihler = [t for t, _ in noktalar]
    gunluk = []
    for k in range(179, -1, -1):
        gun = bugun - timedelta(days=k)
        i = bisect.bisect_right(tarihler, gun) - 1
        if i >= 0:
            gunluk.append((gun, noktalar[i][1]))
    # Normalin %60'ının altı neredeyse her zaman Akakçe'de yanlış eşleşmiş/hatalı fiyattır.
    orta = statistics.median(p for _, p in gunluk)
    gunluk = [(g, p) for g, p in gunluk if p >= orta * 0.6] or [(bugun, fiyat)]
    # Dip: en düşük %5'lik dilim. Akakçe'de 1-2 gün görünen hatalı fiyatlar dibi bozmasın.
    son90 = sorted(p for _, p in gunluk[-90:])
    dip90 = son90[len(son90) // 20]
    sirali = sorted(gunluk, key=lambda x: x[1])
    dip180_gun, dip180 = sirali[len(sirali) // 20]
    return {"normal": statistics.median(son90), "dip90": dip90, "dip180": dip180,
            "dip180_ay": f"{AYLAR[dip180_gun.month]} {dip180_gun.year}", "gun": len(gunluk)}


def karar(u, fiyat, ist):
    """('al' | 'bekle' | 'normal', kısa açıklama)"""
    if u.get("hedef") and fiyat <= u["hedef"]:
        return "al", "Hedef fiyatın altında"
    if ist["gun"] < 30:
        return "normal", "Yeterli fiyat geçmişi yok"
    indirim = 1 - fiyat / ist["normal"]
    if fiyat <= ist["dip90"] * 1.02 and indirim >= 0.05:
        return "al", "Son 3 ayın en düşük fiyatı"
    if indirim >= 0.03:
        return "bekle", f"İndirimde ama 3 ay içinde {tl(ist['dip90'])} görmüştü"
    return "normal", ""


def fark_yazisi(fiyat, normal):
    oran = 1 - fiyat / normal
    if oran >= 0.01:
        return f"normali {tl(normal)} → <b>%{oran * 100:.0f} ucuz</b>"
    if oran <= -0.01:
        return f"normali {tl(normal)} → %{-oran * 100:.0f} pahalı"
    return f"normal fiyatında ({tl(normal)})"


KARAR_RENK = {"al": ("🟢", "alınabilir"), "bekle": ("🟡", "indirimde ama bekle"), "normal": ("⚪", "normal fiyat")}


def kart(u, d):
    """Bir ürün için okunaklı, çok satırlı açıklama."""
    s, ist = d["son"], d["ist"]
    _, aciklama = karar(u, s["fiyat"], ist)
    satirlar = [f"<b>{u['ad']}</b> ({u['esya']})",
                f"<a href=\"{s['link']}\">{tl(s['fiyat'])}</a> · {s['satici']}"]
    if ist["gun"] >= 30:
        satirlar.append(fark_yazisi(s["fiyat"], ist["normal"]))
    if aciklama:
        satirlar.append(aciklama)
    if ist["gun"] >= 30 and ist["dip180"] < s["fiyat"] * 0.97:
        satirlar.append(f"6 ayın en düşüğü: {tl(ist['dip180'])} ({ist['dip180_ay']})")
    if etiket(s["satici"]) and s.get("guvenli"):
        satirlar.append(f"⚠️ {etiket(s['satici'])}. Diğer satıcılarda en ucuz: {tl(s['guvenli'])}")
    if u.get("hedef"):
        satirlar.append(f"🎯 Hedef: {tl(u['hedef'])}")
    return "\n".join(satirlar)


# Bilgisayardaki yerel.py bu mağazalara doğrudan bakıyor; diğerlerinde tek kaynak Akakçe.
DOGRULANAN_MAGAZALAR = {"vatan", "vatan bilgisayar", "mediamarkt", "amazon", "amazon türkiye", "amazon (site)"}


def kontrol_et(u, teklifler, gecmis, d, simdi):
    """Ürün durumunu günceller; anlık bildirim gerekiyorsa mesaj döndürür."""
    en_ucuz = teklifler[0]
    guvenli = next((t for t in teklifler if not etiket(t["satici"])), None)
    fiyat = en_ucuz["fiyat"]
    ist = istatistik(gecmis, fiyat, simdi.date())
    kod, _ = karar(u, fiyat, ist)

    # Bildirdiğimiz bir 🟢 fırsat bittiyse haber ver; yoksa linke tıklayıp eski fiyatı arıyorsun.
    # Satıcı gidip gelince (Akakçe'de sık olur) aynı fırsat için tekrar tekrar "kapandı" yazmasın.
    acik_firsat = d.get("karar") == "al" and not d.get("kapanis_bildirildi") and d.get("son_bildirim")
    eski_satici = d.get("son", {}).get("satici", "")

    sebepler = []
    # İlk kayıtta da bildir: listeye yeni eklenen ürün zaten indirimdeyse bir sonraki değişimi beklemeyelim.
    if kod == "al" and d.get("karar") != "al":
        sebepler.append("🟢 <b>Alınabilir seviyeye indi</b>")
    # Ani düşüş sadece gerçek bir indirime iniyorsa önemli; zamdan geri dönüş veya hâlâ pahalı fiyat değil.
    # Ayrıca son 3 ayın dibine en fazla %10 uzak olmalı (64 bine düşen ama 51 bini görmüş TV haber değil).
    if ("son_fiyat" in d and fiyat <= d["son_fiyat"] * ANI_DUSUS_ESIGI
            and ist["gun"] >= 30 and fiyat <= ist["normal"] * 0.95
            and fiyat <= ist["dip90"] * ANI_DUSUS_DIBE_YAKINLIK):
        renk, durum = KARAR_RENK[kod]
        sebepler.append(f"{renk} ⚡ <b>Ani düşüş</b> ({durum}): {tl(d['son_fiyat'])} → {tl(fiyat)}")

    # Aynı fiyat için tekrar tekrar bildirim gönderme; fiyat %3 yükselirse sıfırla.
    son_bildirim = d.get("son_bildirim")
    if son_bildirim and fiyat > son_bildirim * 1.03:
        d.pop("son_bildirim")
        son_bildirim = None

    d.setdefault("ilk_kayit", simdi.isoformat())
    d["en_dusuk"] = min(fiyat, d.get("en_dusuk", fiyat))
    d["son_fiyat"] = fiyat
    d["karar"] = kod
    d["ist"] = ist
    d["son"] = {"fiyat": fiyat, "satici": en_ucuz["satici"], "link": en_ucuz["link"],
                "guvenli": guvenli["fiyat"] if guvenli else None}

    if sebepler and (son_bildirim is None or fiyat < son_bildirim * 0.995):
        d["son_bildirim"] = fiyat
        d.pop("kapanis_bildirildi", None)
        mesaj = "\n".join(sebepler) + "\n\n" + kart(u, d)
        if en_ucuz["satici"].split("/")[0].strip().lower() not in DOGRULANAN_MAGAZALAR:
            # Teknosa, Hepsiburada vb. bizi engelliyor; Akakçe'nin bu mağazalardaki fiyatı saatlerce eski kalabiliyor.
            mesaj += "\n<i>ℹ️ Fiyat Akakçe'den; kampanya bitmiş olabilir, linke tıklayıp mağazada kontrol et.</i>"
        magaza, _, satici = en_ucuz["satici"].partition("/")
        if satici and satici.strip().lower() != magaza.strip().lower():
            mesaj += (f"\n<i>🏪 Pazaryeri satıcısı ({satici.strip()}): sayfada başka fiyat görürsen "
                      f"\"Diğer satıcılar\"a bak. Bu tür fiyatlar çoğu zaman dakikalar içinde biter.</i>")
        return mesaj, False
    if acik_firsat and kod != "al":
        d["kapanis_bildirildi"] = True
        return (f"⌛ <b>Fırsat kapandı</b>: {u['ad']}\n"
                f"{tl(acik_firsat)} ({eski_satici}) artık yok, en ucuz şimdi "
                f"<a href=\"{en_ucuz['link']}\">{tl(fiyat)}</a> · {en_ucuz['satici']}"), True
    return None, False


# Bu turda hata veren mağaza bir daha denenmez (ör. GitHub sunucularına 403). Yoksa her üründe
# beklenip tur 15 dakikayı aşar ve hiç kayıt yazılmaz (13-21 Aralık'ta böyle oldu).
KAPALI_MAGAZALAR = set()


def dogrudan_teklifler(u, akakce_fiyati):
    """Mağaza sitelerinden (Vatan, MediaMarkt) fiyat. Akakçe'nin %70'inin altı aksesuar/yanlış eşleşme sayılır."""
    sonuc = []
    for magaza in MAGAZALAR:
        if magaza.__name__ in KAPALI_MAGAZALAR:
            continue
        try:
            sonuc += [t for t in magaza(u) if t["fiyat"] >= akakce_fiyati * 0.7]
        except Exception as e:
            KAPALI_MAGAZALAR.add(magaza.__name__)
            print(f"  {magaza.__name__} bu tur kapatıldı ({u['id']}: {e})", file=sys.stderr)
        time.sleep(0.5 + random.random())
    return sonuc


def kara_liste():
    """KARA_LISTE (GitHub secret): her satırda bir satıcı. "n11/magaza" yalnızca o pazaryerindeki mağazayı,
    "magaza" ise mağazayı her pazaryerinde (Hepsiburada/magaza, Trendyol/magaza...) engeller.
    Büyük/küçük harf fark etmez. Depo açık olduğu için liste depoda değil, gizli ayarda durur."""
    return {sadelestir(s) for s in os.environ.get("KARA_LISTE", "").splitlines() if s.strip()}


def sadelestir(ad):
    """Türkçe I/İ/ı farkı eşleşmeyi bozmasın: GÜLŞEHİRAVM = gülşehiravm, MEDIAMARKT = mediamarkt."""
    return ad.strip().replace("İ", "i").replace("I", "i").replace("ı", "i").lower()


def yasakli_mi(satici, yasakli):
    satici = sadelestir(satici)
    return satici in yasakli or satici.rsplit("/", 1)[-1] in yasakli


def guncel_mi(d, simdi):
    """Son 24 saatte geçerli teklifle güncellenmiş mi? (Teklifi kalmayan / sadece kara listedeki
    satıcıda kalan ürünün eski kaydı özete ve durum mesajına girmesin.)"""
    son = d.get("son_kontrol")
    return bool(son) and simdi - datetime.fromisoformat(son) < timedelta(hours=24)


def gunluk_ozet(urunler, durum, bugun, simdi):
    gruplar = {"al": [], "bekle": [], "normal": []}
    for u in urunler:
        d = durum["urunler"].get(u["id"], {})
        if "ist" not in d or not guncel_mi(d, simdi):
            continue
        ind = 1 - d["son"]["fiyat"] / d["ist"]["normal"]
        gruplar[d["karar"]].append((ind, u, d))
    for g in gruplar.values():
        g.sort(key=lambda x: -x[0])

    bolumler = [f"☀️ <b>Fiyat özeti · {bugun.day} {AYLAR[bugun.month]}</b>"]
    for ad, gun in OZEL_GUNLER:
        kalan = (gun - bugun).days
        if 0 < kalan <= 30:
            bolumler[0] += f"\n⏳ {ad}'ya {kalan} gün var. 🟢 olmayanlar için acele etme."
        elif kalan == 0:
            bolumler[0] += f"\n🔥 Bugün {ad}!"

    if gruplar["al"]:
        bolumler.append("🟢 <b>ALINABİLİR</b>")
        bolumler += [kart(u, d) for _, u, d in gruplar["al"]]
    else:
        bolumler.append("🟢 Şu an gerçekten indirimde olan ürün yok.")

    if gruplar["bekle"]:
        satirlar = ["🟡 <b>İNDİRİMDE AMA BEKLE</b>"]
        for ind, u, d in gruplar["bekle"]:
            satirlar.append(f"• <a href=\"{d['son']['link']}\">{u['ad']}</a>: {tl(d['son']['fiyat'])}"
                            f" (%{ind * 100:.0f} ucuz, 3 ayın dibi {tl(d['ist']['dip90'])})")
        bolumler.append("\n".join(satirlar))

    if gruplar["normal"]:
        sayilar = {}
        for _, u, _ in gruplar["normal"]:
            sayilar[u["esya"]] = sayilar.get(u["esya"], 0) + 1
        ozet = ", ".join(f"{esya} {n}" for esya, n in sayilar.items())
        bolumler.append(f"⚪ <b>Normal fiyatında ({len(gruplar['normal'])} ürün):</b> {ozet}")
    return "\n\n".join(bolumler)


def main():
    urunler = json.loads((KLASOR / "urunler.json").read_text(encoding="utf-8"))
    VERI.mkdir(exist_ok=True)
    durum = json.loads(DURUM.read_text(encoding="utf-8")) if DURUM.exists() else {}
    durum.setdefault("urunler", {})
    simdi = datetime.now(TR).replace(microsecond=0)

    yeni_dosya = not FIYATLAR.exists()
    hatalar = []
    giden = 0
    yasakli = kara_liste()
    with FIYATLAR.open("a", newline="", encoding="utf-8") as f:
        yazici = csv.writer(f)
        if yeni_dosya:
            yazici.writerow(["zaman", "id", "fiyat", "satici", "teklif_sayisi", "guvenli_fiyat", "link"])
        for u in urunler:
            try:
                html = sayfa_getir(u["akakce"])
                teklifler = teklifleri_oku(html)
                gecmis = gecmisi_oku(html)
            except Exception as e:
                hatalar.append(f"{u['id']}: {e}")
                continue
            if not teklifler:
                hatalar.append(f"{u['id']}: teklif bulunamadı")
                continue
            teklifler = [t for t in teklifler if not yasakli_mi(t["satici"], yasakli)]
            if not teklifler:
                hatalar.append(f"{u['id']}: sadece kara listedeki satıcılar var")
                continue
            teklifler += dogrudan_teklifler(u, teklifler[0]["fiyat"])
            teklifler.sort(key=lambda t: t["fiyat"])
            d = durum["urunler"].setdefault(u["id"], {})
            mesaj, sessiz = kontrol_et(u, teklifler, gecmis, d, simdi)
            d["son_kontrol"] = simdi.isoformat()
            yazici.writerow([simdi.isoformat(), u["id"], teklifler[0]["fiyat"], teklifler[0]["satici"],
                             len(teklifler), d["son"]["guvenli"] or "", teklifler[0]["link"]])
            print(f"{u['id']}: {tl(teklifler[0]['fiyat'])} ({teklifler[0]['satici']}) [{d['karar']}]")
            if mesaj:
                telegram(mesaj, sessiz)
                giden += 1
            time.sleep(1 + random.random())

    bugun = simdi.date()
    if simdi.hour >= 9 and (durum.get("son_ozet") != bugun.isoformat()
                            or durum.get("ozet_surumu") != OZET_SURUMU):
        telegram(gunluk_ozet(urunler, durum, bugun, simdi))
        durum["son_ozet"] = bugun.isoformat()
        durum["ozet_surumu"] = OZET_SURUMU

    if hatalar:
        print("HATALAR:\n" + "\n".join(hatalar), file=sys.stderr)
        # Çoğu ürün okunamadıysa site engellemiş olabilir; günde bir kez haber ver.
        if len(hatalar) > len(urunler) / 2 and durum.get("son_hata_bildirimi") != bugun.isoformat():
            telegram(f"⚠️ Fiyat takibi: {len(hatalar)}/{len(urunler)} ürün okunamadı. Site engellemiş olabilir.")
            durum["son_hata_bildirimi"] = bugun.isoformat()

    sayac = {"al": 0, "bekle": 0}
    for u in urunler:
        d = durum["urunler"].get(u["id"], {})
        k = d.get("karar") if guncel_mi(d, simdi) else None
        if k in sayac:
            sayac[k] += 1
    okunan = len(urunler) - len(hatalar)
    durum["son_tur"] = simdi.isoformat()
    durum_mesaji(
        f"🤖 <b>Akakçe botu çalışıyor</b> {'✅' if not hatalar else '⚠️'}\n"
        f"Son tur: <b>{simdi:%d.%m %H:%M}</b>\n"
        f"{okunan}/{len(urunler)} ürün kontrol edildi"
        + (f" ({len(hatalar)} okunamadı)" if hatalar else "") + "\n"
        f"Bu turda giden bildirim: {giden}\n"
        f"Şu an 🟢 {sayac['al']} · 🟡 {sayac['bekle']} ürün\n"
        f"<i>20 dakikada bir güncellenir. Saat 1 saatten eskiyse bot durmuş olabilir.</i>",
        durum)

    DURUM.write_text(json.dumps(durum, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()

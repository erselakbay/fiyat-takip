"""Bu bilgisayardan (ev interneti) mağazaların kendi sitelerine doğrudan bakar: gece indirimleri Akakçe'ye
düşmeden yakalansın diye. GitHub'daki bot bu sitelere erişemiyor (403); ev interneti erişebiliyor.

Windows Görev Zamanlayıcı 15 dakikada bir çalıştırır; bilgisayar kapalıyken/uykudayken çalışmaz.
"Normal fiyat" ve "3 ayın dibi" GitHub'daki botun hesapladığı durumdan okunur (veri/durum.json).

Ayar ve kayıtlar depoda değil, ..\\yerel klasöründe durur (Telegram anahtarı orada):
  yerel/ayar.json   {"TELEGRAM_TOKEN": "...", "TELEGRAM_CHAT_ID": "..."}
  yerel/durum.json  mağaza bazında son görülen ve son bildirilen fiyatlar
  yerel/gunluk.txt  çalışma kaydı
"""
import json
import os
import random
import sys
import threading
import time
import traceback
import urllib.request
from datetime import datetime
from pathlib import Path

KLASOR = Path(__file__).parent
YEREL = KLASOR.parent / "yerel"
HAM = "https://raw.githubusercontent.com/erselakbay/fiyat-takip/main/"


def gunluge(metin):
    YEREL.mkdir(exist_ok=True)
    with (YEREL / "gunluk.txt").open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {metin}\n")


def ham_json(yol):
    istek = urllib.request.Request(f"{HAM}{yol}?t={int(time.time())}", headers={"Cache-Control": "no-cache"})
    with urllib.request.urlopen(istek, timeout=30) as y:
        return json.loads(y.read().decode("utf-8"))


def mesaj_yaz(u, magaza, teklif, d, sebepler, takip):
    ist, akakce = d["ist"], d["son"]["fiyat"]
    p = teklif["fiyat"]
    satirlar = [f"<b>{u['ad']}</b> ({u['esya']})",
                f"<a href=\"{teklif['link']}\">{takip.tl(p)}</a> · {magaza} (kendi sitesi)",
                takip.fark_yazisi(p, ist["normal"])]
    if p < akakce * 0.99:
        satirlar.append(f"Akakçe'de şu an en ucuz: {takip.tl(akakce)} (henüz görmemiş olabilir)")
    if ist["dip180"] < p * 0.97:
        satirlar.append(f"6 ayın en düşüğü: {takip.tl(ist['dip180'])} ({ist['dip180_ay']})")
    return "🌙 <b>Mağazada doğrudan</b>\n" + "\n".join(sebepler) + "\n\n" + "\n".join(satirlar)


def calistir():
    ayar = json.loads((YEREL / "ayar.json").read_text(encoding="utf-8-sig"))
    os.environ["TELEGRAM_TOKEN"] = ayar["TELEGRAM_TOKEN"].strip()
    os.environ["TELEGRAM_CHAT_ID"] = str(ayar["TELEGRAM_CHAT_ID"]).strip()
    sys.path.insert(0, str(KLASOR))
    import takip  # noqa: E402  (tl, karar, telegram... aynı kurallar)
    from magazalar import MAGAZALAR  # noqa: E402

    urunler = ham_json("urunler.json")
    bot_durum = ham_json("veri/durum.json")
    bot = bot_durum["urunler"]
    durum_yolu = YEREL / "durum.json"
    durum = json.loads(durum_yolu.read_text(encoding="utf-8")) if durum_yolu.exists() else {}
    kapali, bakilan, giden = set(), 0, 0

    for u in urunler:
        d = bot.get(u["id"], {})
        if "ist" not in d or d["ist"]["gun"] < 30:
            continue
        ist, akakce = d["ist"], d["son"]["fiyat"]
        for magaza in MAGAZALAR:
            ad = magaza.__name__
            if ad in kapali:
                continue
            try:
                teklifler = [t for t in magaza(u) if t["fiyat"] >= akakce * 0.7]
            except Exception as e:
                kapali.add(ad)
                gunluge(f"{ad} bu tur kapatıldı ({u['id']}: {e})")
                continue
            finally:
                time.sleep(0.7 + random.random())
            bakilan += 1
            if not teklifler:
                continue
            t = min(teklifler, key=lambda x: x["fiyat"])
            p = t["fiyat"]
            k = durum.setdefault(f"{u['id']}|{ad}", {})
            onceki = k.get("son_fiyat")
            kod, _ = takip.karar(u, p, ist)
            renk, yazi = takip.KARAR_RENK[kod]

            sebepler = []
            if kod == "al":
                sebepler.append("🟢 <b>Alınabilir seviyede</b>")
            if (onceki and p <= onceki * takip.ANI_DUSUS_ESIGI and p <= ist["normal"] * 0.95
                    and p <= ist["dip90"] * takip.ANI_DUSUS_DIBE_YAKINLIK):
                sebepler.append(f"{renk} ⚡ <b>Ani düşüş</b> ({yazi}): {takip.tl(onceki)} → {takip.tl(p)}")

            son_bildirim = k.get("son_bildirim")
            if son_bildirim and p > son_bildirim * 1.03:
                k.pop("son_bildirim")
                son_bildirim = None
            k.update(son_fiyat=p, zaman=datetime.now().isoformat(timespec="seconds"), link=t["link"])
            if sebepler and (son_bildirim is None or p < son_bildirim * 0.995):
                takip.telegram(mesaj_yaz(u, ad.capitalize() if ad != "mediamarkt" else "MediaMarkt",
                                         t, d, sebepler, takip))
                k["son_bildirim"] = p
                giden += 1

    # Bekçi: GitHub'daki bot 70 dakikadır tur atmadıysa sesli uyar (durunca bir kez, düzelince bir kez)
    bot_son = bot_durum.get("son_tur")
    bot_yazi = "bilinmiyor"
    if bot_son:
        bot_zaman = datetime.fromisoformat(bot_son).replace(tzinfo=None)
        dakika = (datetime.now() - bot_zaman).total_seconds() / 60
        bot_yazi = f"{bot_zaman:%H:%M}" + (" ⚠️" if dakika > 70 else "")
        if dakika > 70 and not durum.get("_bot_uyarildi"):
            takip.telegram(f"⚠️ <b>Akakçe botu {int(dakika)} dakikadır çalışmadı</b>\n"
                           f"Son tur: {bot_zaman:%d.%m %H:%M}. GitHub Actions ya da Firebase tetikleyicisine bakmak lazım.")
            durum["_bot_uyarildi"] = True
        elif dakika <= 70 and durum.pop("_bot_uyarildi", None):
            takip.telegram(f"✅ Akakçe botu yeniden çalışıyor (son tur {bot_zaman:%H:%M}).")

    simdi = datetime.now()
    takip.durum_mesaji(
        f"💻 <b>Bilgisayar kontrolü çalışıyor</b> {'✅' if not kapali else '⚠️'}\n"
        f"Son tur: <b>{simdi:%d.%m %H:%M}</b>\n"
        f"Vatan, MediaMarkt, Amazon: {bakilan} bakış\n"
        f"Engelleyen site: {', '.join(sorted(kapali)) or 'yok'}\n"
        f"Bu turda giden bildirim: {giden}\n"
        f"Akakçe botunun son turu: {bot_yazi}\n"
        f"<i>15 dakikada bir güncellenir; bilgisayar kapalıyken durur.</i>",
        durum, "_durum_mesaj_id")

    durum_yolu.write_text(json.dumps(durum, ensure_ascii=False, indent=1), encoding="utf-8")
    gunluge(f"tamam: {bakilan} bakış, {giden} bildirim, kapanan: {', '.join(sorted(kapali)) or '-'}")


def main():
    YEREL.mkdir(exist_ok=True)
    kilit = YEREL / "calisiyor.kilit"
    # Önceki tur hâlâ sürüyorsa (30 dk'dan yeni kilit) bu turu atla
    if kilit.exists() and time.time() - kilit.stat().st_mtime < 1800:
        gunluge("önceki tur sürüyor, atlandı")
        return
    kilit.write_text(str(os.getpid()))
    # Bir site yanıtı damla damla gönderirse urlopen timeout'u hiç dolmuyor ve tur saatlerce asılı kalıyordu
    # (22.12.2026 21:52). Görev zamanlayıcısı da IgnoreNew yüzünden yeni turları başlatmıyordu. 18 dakikada zorla bitir.
    def zorla_bitir():
        gunluge("tur 18 dakikayı aştı, zorla bitirildi")
        kilit.unlink(missing_ok=True)
        os._exit(1)
    bekci = threading.Timer(18 * 60, zorla_bitir)
    bekci.daemon = True
    bekci.start()
    try:
        calistir()
    except Exception:
        gunluge("HATA\n" + traceback.format_exc())
    finally:
        kilit.unlink(missing_ok=True)


if __name__ == "__main__":
    main()

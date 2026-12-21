"""Akakçe'yi beklemeden mağazaların kendi sitelerinden fiyat okuma (gece / saatlik fırsatlar için).

Her mağaza fonksiyonu ürünü sitenin aramasında model koduyla bulur ve
[{"fiyat", "satici", "link"}] döndürür. Bulamazsa boş liste döner.
"""
import html as htmlmod
import json
import re
import urllib.parse

from ortak import sayfa_getir


def sade(metin):
    """Karşılaştırma için: küçük harf, sadece harf ve rakam."""
    return re.sub(r"[^a-z0-9]", "", metin.lower().replace("ı", "i").replace("ç", "c"))


def arama_sozcukleri(u):
    """Ürün adından (marka hariç) eşleşmesi gereken parçalar. Örn. 'TCL 55P8K' -> ['55p8k']."""
    return [sade(s) for s in u["ad"].split()[1:] if sade(s)]


def eslesir(u, ad):
    ad = sade(ad)
    for s in arama_sozcukleri(u):
        if s in ad:
            continue
        # TV'lerde boy ayrı yazılabiliyor: 'TCL P8K 55 inç' ~ '55P8K'
        m = re.match(r"^(\d{2})([a-z].*)$", s)
        if m and m.group(2) in ad and m.group(1) in ad:
            continue
        return False
    return True


def sorgu(u):
    return (u.get("magaza_ara") or u["ad"]).replace("/", " ")


def vatan(u):
    url = "https://www.vatanbilgisayar.com/arama/" + urllib.parse.quote(sorgu(u)) + "/"
    sayfa = sayfa_getir(url)
    sonuc = []
    for parca in sayfa.split('class="product-list-link"')[1:]:
        link = re.search(r'href="([^"]+)"', parca)
        ad = re.search(r'product-list__product-name">\s*<h3>(.*?)</h3>', parca, re.S)
        fiyat = re.search(r"class='product-list__price'>([\d.]+)<", parca)
        if not (link and ad and fiyat):
            continue
        if eslesir(u, htmlmod.unescape(ad.group(1))):
            sonuc.append({"fiyat": float(fiyat.group(1).replace(".", "")),
                          "satici": "Vatan (site)", "link": link.group(1)})
    return sonuc


def mediamarkt(u):
    url = "https://www.mediamarkt.com.tr/tr/search.html?query=" + urllib.parse.quote(sorgu(u))
    sayfa = sayfa_getir(url)
    sonuc = []
    for blok in re.findall(r'application/ld\+json"[^>]*>(.*?)</script>', sayfa, re.S):
        try:
            veri = json.loads(blok)
        except ValueError:
            continue
        for oge in veri.get("itemListElement", []) if isinstance(veri, dict) else []:
            urun = oge.get("item", {})
            fiyat = urun.get("offers", {}).get("price")
            if fiyat and eslesir(u, urun.get("name", "")):
                sonuc.append({"fiyat": float(fiyat), "satici": "MediaMarkt (site)", "link": urun.get("url", "")})
    return sonuc


def amazon(u):
    url = "https://www.amazon.com.tr/s?k=" + urllib.parse.quote_plus(sorgu(u))
    sayfa = sayfa_getir(url)
    sonuc = []
    for parca in sayfa.split('data-component-type="s-search-result"')[1:]:
        ad = re.search(r'<h2[^>]*aria-label="([^"]+)"', parca) or re.search(r"<h2.*?<span[^>]*>(.*?)</span>", parca, re.S)
        fiyat = re.search(r'a-price-whole">([\d.]+)', parca)
        link = re.search(r'href="(/[^"]*?/dp/(\w+))', parca)
        if not (ad and fiyat and link):
            continue
        ad = htmlmod.unescape(ad.group(1))
        if "yenile" in (ad + link.group(1)).lower() or "renewed" in ad.lower():
            continue  # yenilenmiş ürün istemiyoruz
        if eslesir(u, ad):
            sonuc.append({"fiyat": float(fiyat.group(1).replace(".", "")), "satici": "Amazon (site)",
                          "link": "https://www.amazon.com.tr/dp/" + link.group(2)})
    return sonuc


MAGAZALAR = [vatan, mediamarkt, amazon]

# -*- coding: utf-8 -*-
"""
매칭 엔진
1) 고객 상품명 → 카페24 상품   (매칭기록 → 정확일치 → 유사후보)
2) 고객 옵션   → 카페24 품목   (매칭기록 → 정확일치 → 유사후보)
3) 상가/공급가 → 기존 매칭앱 마스터DB 우선, 없으면 카페24(모델/판매가)
"""
import re

from rapidfuzz import fuzz, process
from sqlalchemy import text

import logic_option as lo
import logic_text as lt
from db import (BoC24Product, BoC24Variant, BoOptionAlias, BoProductAlias,
                get_db, get_engine)
from name_utils import make_key, option_key, product_key, strip_kc


# ─────────────────────────────────────────────
# 카페24 상품 카탈로그 (메모리에 올려서 빠르게 비교)
# ─────────────────────────────────────────────
class Catalog:
    def __init__(self):
        self.products = {}   # product_no -> dict
        self.variants = {}   # product_no -> [dict]
        self.by_key = {}     # norm_key -> [product_no]
        self.keys = []       # 유사검색용 키 목록
        self.key_owner = []  # keys 와 같은 순서의 product_no
        self.by_brand = {}   # brand_key -> [product_no] (같은 브랜드 후보 찾기용)
        self.load()

    def load(self):
        """상품만 메모리에 올림 (옵션은 필요한 상품만 그때그때 DB에서 불러옴 → 메모리 절약)
        ORM 객체 대신 필요한 열만 튜플로 읽어서 메모리를 적게 씀"""
        cols = (BoC24Product.product_no, BoC24Product.product_name, BoC24Product.brand,
                BoC24Product.name_clean, BoC24Product.norm_key, BoC24Product.model_name,
                BoC24Product.price, BoC24Product.image_url, BoC24Product.selling, BoC24Product.display)
        with get_db() as db:
            for (pno, pname, brand, name, key, model, price, img, selling, display) in db.query(*cols).yield_per(5000):
                brand = strip_kc(brand)           # 이전에 동기화된 데이터에도 KC 삭제 적용
                key = product_key(brand, name)
                self.products[pno] = {
                    "product_no": pno, "product_name": pname, "brand": brand, "name": name,
                    "key": key, "brand_key": make_key(brand), "model_name": model, "price": price,
                    "image_url": img, "selling": selling, "display": display,
                }
                self.by_key.setdefault(key, []).append(pno)
        for pno, p in self.products.items():
            self.keys.append(p["key"])
            self.key_owner.append(pno)
            self.by_brand.setdefault(p["brand_key"], []).append(pno)

    def prefetch_variants(self, product_nos):
        """여러 상품의 옵션을 한 번에 DB에서 불러와 캐시"""
        need = [int(p) for p in set(product_nos) if p is not None and p not in self.variants]
        for i in range(0, len(need), 500):
            chunk = need[i:i + 500]
            found = {p: [] for p in chunk}
            with get_db() as db:
                rows = db.query(BoC24Variant.product_no, BoC24Variant.variant_code, BoC24Variant.color,
                                BoC24Variant.size, BoC24Variant.selling, BoC24Variant.display) \
                    .filter(BoC24Variant.product_no.in_(chunk)).all()
            for pno, code, color, size, selling, display in rows:
                found[pno].append({"variant_code": code, "color": color or "", "size": size or "",
                                   "selling": selling, "display": display})
            for pno, vs in found.items():
                vs.sort(key=lambda v: (v["color"], _size_sort(v["size"])))
                self.variants[pno] = vs

    def _vlist(self, product_no):
        if product_no not in self.variants:
            self.prefetch_variants([product_no])
        return self.variants.get(product_no, [])

    @property
    def size(self):
        return len(self.products)

    def exact(self, brand: str, name: str):
        """정확 일치 상품 (같은 키가 1개일 때만 자동확정)"""
        found = self.by_key.get(product_key(brand, name), [])
        return found[0] if len(found) == 1 else None

    def candidates(self, brand: str, name: str, limit: int = 5):
        """유사 상품 후보 [(product_no, 점수)] - 브랜드가 같으면 가산점"""
        if not self.keys:
            return []
        q = product_key(brand, name)
        bkey = make_key(brand)
        raw = process.extract(q, self.keys, scorer=fuzz.WRatio, limit=limit * 6)
        scored = {}
        for _key, score, idx in raw:
            pno = self.key_owner[idx]
            p = self.products[pno]
            s = float(score)
            if bkey and p["brand_key"] == bkey:
                s += 15
            # 상품명만 비교한 점수도 반영 (브랜드 표기가 다른 경우 대비)
            s = max(s, fuzz.ratio(make_key(name), make_key(p["name"])) + (15 if bkey and p["brand_key"] == bkey else 0))
            scored[pno] = max(scored.get(pno, 0), s)
        ranked = sorted(scored.items(), key=lambda x: -x[1])[:limit]
        return [(pno, min(round(s, 1), 100.0)) for pno, s in ranked]

    def search(self, keyword: str, limit: int = 10):
        """고객이 직접 입력한 검색어로 상품 찾기"""
        k = make_key(keyword)
        if not k:
            return []
        hits = [pno for pno, p in self.products.items()
                if k in p["key"] or k in make_key(p["product_name"])]
        if len(hits) < limit:
            extra = process.extract(k, self.keys, scorer=fuzz.partial_ratio, limit=limit)
            for _key, _s, idx in extra:
                pno = self.key_owner[idx]
                if pno not in hits:
                    hits.append(pno)
        return hits[:limit]

    # 같은 브랜드 전용 후보 / 검색 ----------------------------------
    SIMILAR_MIN = 50  # 상품명 유사도 기준 (이 점수 미만이면 '비슷한 상품 없음')

    def _brand_pool(self, brand: str):
        """같은 브랜드 + 판매중(판매중지 제외) 상품 번호 목록. 브랜드를 못 읽으면 전체에서 찾음"""
        bkey = make_key(strip_kc(brand))
        if bkey:
            pool = self.by_brand.get(bkey, [])
        else:
            pool = list(self.products.keys())
        return [p for p in pool if self.products[p].get("selling") != "F"]

    def brand_candidates(self, brand: str, name: str, limit: int = 5):
        """같은 브랜드에서 상품명이 비슷한 판매중 상품만 [(product_no, 점수)]
        - 브랜드가 다른 상품, 판매중지 상품은 제외
        - 같은 브랜드 상품이 1개면 1개만, 비슷한 상품이 없으면 빈 목록"""
        pool = self._brand_pool(brand)
        if not pool:
            return []
        q = make_key(name)
        names = [make_key(self.products[p]["name"]) for p in pool]
        raw = process.extract(q, names, scorer=fuzz.WRatio, limit=limit, score_cutoff=self.SIMILAR_MIN)
        return [(pool[idx], round(float(score), 1)) for _n, score, idx in raw]

    def brand_search(self, brand: str, keyword: str, limit: int = 10):
        """고객이 입력한 검색어로 같은 브랜드 + 판매중 상품만 검색"""
        k = make_key(keyword)
        if not k:
            return []
        pool = self._brand_pool(brand)
        hits = [p for p in pool if k in self.products[p]["key"] or k in make_key(self.products[p]["product_name"])]
        if len(hits) < limit and pool:
            names = [make_key(self.products[p]["name"]) for p in pool]
            for _n, _s, idx in process.extract(k, names, scorer=fuzz.partial_ratio, limit=limit,
                                               score_cutoff=self.SIMILAR_MIN):
                if pool[idx] not in hits:
                    hits.append(pool[idx])
        return hits[:limit]

    # 옵션 ------------------------------------------------
    def exact_variant(self, product_no: int, color: str, size: str):
        target = option_key(color, size)
        for v in self._vlist(product_no):
            if option_key(v["color"], v["size"]) == target:
                return v["variant_code"]
        # 사이즈 하나뿐인 상품(FREE 등)에서 고객이 사이즈를 안 적은 경우
        vs = self._vlist(product_no)
        c_norm = lo.normalize_for_comparison(color)
        same_color = [v for v in vs if lo.normalize_for_comparison(v["color"]) == c_norm]
        if not size and len(same_color) == 1:
            return same_color[0]["variant_code"]
        return None

    def ranked_variants(self, product_no: int, color: str, size: str):
        """옵션 후보를 비슷한 순서로 정렬 (추천 순서일 뿐, 자동확정은 하지 않음)"""
        c = lo.normalize_for_comparison(color)
        s = lo.normalize_for_comparison(size)
        c_canon = _color_canon(c)
        out = []
        for v in self._vlist(product_no):
            vc = lo.normalize_for_comparison(v["color"])
            vs = lo.normalize_for_comparison(v["size"])
            if c == vc:
                sc = 100
            elif c_canon and c_canon == _color_canon(vc):
                sc = 90   # 아이보리 ↔ ivory ↔ 아이 처럼 같은 색 다른 표기
            elif c and vc and (c in vc or vc in c):
                sc = 85
            else:
                sc = fuzz.ratio(c, vc)
            ss = 100 if s == vs else fuzz.ratio(s, vs)
            out.append((v, sc * 0.6 + ss * 0.4))
        out.sort(key=lambda x: -x[1])
        return out

    def variant(self, product_no: int, variant_code: str):
        for v in self._vlist(product_no):
            if v["variant_code"] == variant_code:
                return v
        return None


# 같은 색의 다른 표기 (옵션 '추천 순서'에만 사용)
_COLOR_GROUPS = {
    "아이보리": ["아이보리", "아이", "ivory", "iv"],
    "블랙": ["블랙", "검정", "검정색", "black", "bk"],
    "화이트": ["화이트", "흰색", "white", "wh"],
    "네이비": ["네이비", "곤색", "navy"],
    "그레이": ["그레이", "회색", "gray", "grey", "gy"],
    "레드": ["레드", "빨강", "빨간색", "red"],
    "핑크": ["핑크", "분홍", "pink"],
    "베이지": ["베이지", "beige"],
    "브라운": ["브라운", "갈색", "brown"],
    "블루": ["블루", "파랑", "blue"],
    "옐로우": ["옐로우", "엘로우", "노랑", "yellow"],
    "그린": ["그린", "초록", "green"],
    "오트밀": ["오트밀", "oatmeal"],
    "크림": ["크림", "cream"],
    "차콜": ["차콜", "charcoal"],
    "카키": ["카키", "khaki"],
    "민트": ["민트", "mint"],
    "퍼플": ["퍼플", "보라", "purple"],
    "멜란지": ["멜란지", "메란지", "melange"],
}
_COLOR_LOOKUP = {w: k for k, words in _COLOR_GROUPS.items() for w in words}


def _color_canon(norm_color: str) -> str:
    return _COLOR_LOOKUP.get(norm_color, "")


def _size_sort(size: str):
    order = ["xs", "s", "m", "l", "xl", "2xl", "xxl", "3xl", "4xl", "5xl",
             "js", "jm", "jl", "jxl", "free"]
    s = str(size).lower()
    if s in order:
        return (1, order.index(s), s)
    m = re.match(r"^(\d+)", s)
    if m:
        return (0, int(m.group(1)), s)
    return (2, 0, s)


# ─────────────────────────────────────────────
# 매칭기록(고객별) 읽기/저장
# ─────────────────────────────────────────────
def load_aliases(user_id: int):
    with get_db() as db:
        p = {a.raw_key: a.product_no for a in db.query(BoProductAlias).filter(BoProductAlias.user_id == user_id)}
        o = {(a.product_no, a.raw_key): a.variant_code
             for a in db.query(BoOptionAlias).filter(BoOptionAlias.user_id == user_id)}
    return p, o


def save_product_alias(user_id: int, raw_key: str, raw_text: str, product_no: int):
    with get_db() as db:
        row = db.query(BoProductAlias).filter_by(user_id=user_id, raw_key=raw_key).first()
        if row:
            row.product_no = product_no
            row.raw_text = raw_text
        else:
            db.add(BoProductAlias(user_id=user_id, raw_key=raw_key, raw_text=raw_text, product_no=product_no))
        db.commit()


def save_product_aliases(user_id: int, items):
    """items = [(raw_key, raw_text, product_no), ...] 를 한 번에 저장"""
    if not items:
        return
    with get_db() as db:
        keys = [k for k, _, _ in items]
        existing = {a.raw_key: a for a in db.query(BoProductAlias)
                    .filter(BoProductAlias.user_id == user_id, BoProductAlias.raw_key.in_(keys))}
        for raw_key, raw_text, pno in items:
            row = existing.get(raw_key)
            if row:
                row.product_no, row.raw_text = pno, raw_text
            else:
                db.add(BoProductAlias(user_id=user_id, raw_key=raw_key, raw_text=raw_text, product_no=pno))
        db.commit()


def save_option_aliases(user_id: int, items):
    """items = [(product_no, raw_key, raw_text, variant_code), ...] 를 한 번에 저장"""
    if not items:
        return
    with get_db() as db:
        pnos = list({p for p, _, _, _ in items})
        existing = {(a.product_no, a.raw_key): a for a in db.query(BoOptionAlias)
                    .filter(BoOptionAlias.user_id == user_id, BoOptionAlias.product_no.in_(pnos))}
        for pno, raw_key, raw_text, code in items:
            row = existing.get((pno, raw_key))
            if row:
                row.variant_code, row.raw_text = code, raw_text
            else:
                db.add(BoOptionAlias(user_id=user_id, product_no=pno, raw_key=raw_key,
                                     raw_text=raw_text, variant_code=code))
        db.commit()


def delete_product_alias(user_id: int, raw_key: str):
    """고객이 '상품 다시 선택'을 누르면 저장된 매칭기록 삭제"""
    with get_db() as db:
        db.query(BoProductAlias).filter_by(user_id=user_id, raw_key=raw_key).delete()
        db.commit()


def delete_option_alias(user_id: int, product_no: int, raw_key: str):
    with get_db() as db:
        db.query(BoOptionAlias).filter_by(user_id=user_id, product_no=product_no, raw_key=raw_key).delete()
        db.commit()


def save_option_alias(user_id: int, product_no: int, raw_key: str, raw_text: str, variant_code: str):
    with get_db() as db:
        row = db.query(BoOptionAlias).filter_by(user_id=user_id, product_no=product_no, raw_key=raw_key).first()
        if row:
            row.variant_code = variant_code
            row.raw_text = raw_text
        else:
            db.add(BoOptionAlias(user_id=user_id, product_no=product_no, raw_key=raw_key,
                                 raw_text=raw_text, variant_code=variant_code))
        db.commit()


# ─────────────────────────────────────────────
# 기존 매칭앱 마스터DB (읽기 전용)
# ─────────────────────────────────────────────
class MasterIndex:
    """master_products 에서 상가(wholesale_name) / 공급가(supply_price)를 찾기"""

    def __init__(self):
        self.index = {}
        self.keywords = []
        self.synonyms = []
        self.loaded = False
        self.error = ""
        self.load()

    def load(self):
        try:
            with get_engine().connect() as conn:
                try:
                    self.keywords = [r[0] for r in conn.execute(text("SELECT keyword_text FROM keywords")) if r[0]]
                except Exception:
                    conn.rollback()
                    self.keywords = []
                try:
                    rows = conn.execute(text(
                        "SELECT standard_word, synonym_word, apply_brand, apply_product, apply_option, "
                        "is_exact_match FROM synonyms WHERE is_active = TRUE"))
                    self.synonyms = []
                    for r in rows:
                        scope = [n for n, flag in (("brand", r[2]), ("product", r[3]), ("option", r[4])) if flag]
                        self.synonyms.append({"std": str(r[0]).lower(), "syn": str(r[1]).lower(),
                                              "scope": scope, "exact": bool(r[5])})
                except Exception:
                    conn.rollback()
                    self.synonyms = []
                rows = conn.execute(text(
                    "SELECT brand, product_name, options, wholesale_name, supply_price FROM master_products"))
                for brand, pname, options, wholesale, price in rows:
                    key = self._key(brand, pname)
                    colors, sizes = lo.get_db_option_list(options)
                    self.index.setdefault(key, []).append({
                        "brand": brand, "product_name": pname, "colors": colors, "sizes": sizes,
                        "wholesale": (wholesale or "").strip(), "price": price,
                    })
            self.loaded = True
        except Exception as e:  # 마스터DB가 없어도 앱은 동작 (카페24 값 사용)
            self.loaded = False
            self.error = str(e)[:200]

    def _key(self, brand, pname):
        b = lt.apply_smart_synonyms(str(brand or ""), self.synonyms, "brand")
        b = "".join(re.sub(r"[\[\]\(\)]", "", b).lower().split())
        p = lt.normalize_name(str(pname or ""), self.keywords, self.synonyms, "product")
        return f"{b}|{p}"

    def lookup(self, brand, pname, color="", size=""):
        rows = self.index.get(self._key(brand, pname), [])
        if not rows:
            return None
        for r in rows:  # 같은 상품이 여러 줄이면 옵션이 맞는 줄 우선
            if lo.check_option_inclusion(color, r["colors"]) and lo.check_option_inclusion(size, r["sizes"]):
                return r
        return rows[0]


def resolve_price_and_market(master: MasterIndex, product: dict, color: str, size: str):
    """상가/공급가 결정: 마스터DB 값 우선 → 비어있으면 카페24 모델명/판매가"""
    market = product.get("model_name", "") or ""
    price = product.get("price", 0) or 0
    source = "카페24"
    m = master.lookup(product["brand"], product["name"], color, size) if master and master.loaded else None
    if m:
        if m.get("wholesale"):
            market = m["wholesale"]
            source = "마스터DB"
        try:
            if m.get("price") is not None and float(m["price"]) > 0:
                price = float(m["price"])
                source = "마스터DB"
        except Exception:
            pass
    try:
        price = int(round(float(price)))
    except Exception:
        price = 0
    return market, price, source

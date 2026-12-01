# -*- coding: utf-8 -*-
"""
카페24 Admin API 연동
- OAuth 2.0 인증 (Access Token 2시간 / Refresh Token 14일)
- 상품 + 옵션(품목) 전체 동기화 → bo_c24_products / bo_c24_variants 테이블에 저장
"""
import base64
import json
import time
from datetime import datetime, timedelta
from urllib.parse import urlencode

import requests

from config import get_setting
from db import (BoC24Product, BoC24Variant, get_db, get_setting_value,
                set_setting_value)
from name_utils import product_key, split_brand_product

TOKEN_KEY = "c24_token"
API_VERSION_HEADER = None  # 필요하면 "2025-12-01" 처럼 버전 지정 가능


class Cafe24Error(Exception):
    pass


def _cfg():
    cfg = {
        "mall_id": get_setting("CAFE24_MALL_ID", ""),
        "client_id": get_setting("CAFE24_CLIENT_ID", ""),
        "client_secret": get_setting("CAFE24_CLIENT_SECRET", ""),
        "redirect_uri": get_setting("CAFE24_REDIRECT_URI", ""),
    }
    return cfg


def is_configured() -> bool:
    return all(_cfg().values())


def _base_url():
    return f"https://{_cfg()['mall_id']}.cafe24api.com/api/v2"


def _basic_auth_header():
    c = _cfg()
    raw = f"{c['client_id']}:{c['client_secret']}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


# ─────────────────────────────────────────────
# 인증
# ─────────────────────────────────────────────
def build_auth_url(state: str, scope: str = "mall.read_product") -> str:
    c = _cfg()
    params = {
        "response_type": "code",
        "client_id": c["client_id"],
        "state": state,
        "redirect_uri": c["redirect_uri"],
        "scope": scope,
    }
    return f"{_base_url()}/oauth/authorize?{urlencode(params)}"


def _parse_time(value: str, fallback: datetime) -> datetime:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "")[:19])
    except Exception:
        return fallback


def _save_token(data: dict):
    now = datetime.now()
    token = {
        "access_token": data.get("access_token", ""),
        "refresh_token": data.get("refresh_token", ""),
        "expires_at": _parse_time(data.get("expires_at"), now + timedelta(hours=2)).isoformat(),
        "refresh_token_expires_at": _parse_time(
            data.get("refresh_token_expires_at"), now + timedelta(days=14)).isoformat(),
        "saved_at": now.isoformat(),
    }
    set_setting_value(TOKEN_KEY, json.dumps(token))
    return token


def load_token():
    raw = get_setting_value(TOKEN_KEY, "")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def exchange_code(code: str):
    """인증코드(1분간 유효) → Access/Refresh Token 발급"""
    resp = requests.post(
        f"{_base_url()}/oauth/token",
        headers={"Authorization": _basic_auth_header(),
                 "Content-Type": "application/x-www-form-urlencoded"},
        data={"grant_type": "authorization_code", "code": code,
              "redirect_uri": _cfg()["redirect_uri"]},
        timeout=30,
    )
    if resp.status_code != 200:
        raise Cafe24Error(f"토큰 발급 실패 ({resp.status_code}): {resp.text[:300]}")
    return _save_token(resp.json())


def refresh_token():
    token = load_token()
    if not token or not token.get("refresh_token"):
        raise Cafe24Error("저장된 토큰이 없습니다. 관리자 화면에서 카페24 연결을 먼저 진행해주세요.")
    resp = requests.post(
        f"{_base_url()}/oauth/token",
        headers={"Authorization": _basic_auth_header(),
                 "Content-Type": "application/x-www-form-urlencoded"},
        data={"grant_type": "refresh_token", "refresh_token": token["refresh_token"]},
        timeout=30,
    )
    if resp.status_code != 200:
        raise Cafe24Error(
            f"토큰 갱신 실패 ({resp.status_code}). Refresh Token(14일)이 만료됐을 수 있습니다. "
            f"관리자 화면에서 카페24 연결을 다시 진행해주세요. {resp.text[:200]}")
    return _save_token(resp.json())


def _access_token() -> str:
    token = load_token()
    if not token:
        raise Cafe24Error("카페24 연결이 되어있지 않습니다.")
    expires_at = _parse_time(token.get("expires_at"), datetime.now())
    if expires_at - datetime.now() < timedelta(minutes=5):
        token = refresh_token()
    return token["access_token"]


# ─────────────────────────────────────────────
# API 호출 (호출 한도 자동 조절)
# ─────────────────────────────────────────────
def api_get(path: str, params: dict = None, _retry: int = 0) -> dict:
    headers = {"Authorization": f"Bearer {_access_token()}",
               "Content-Type": "application/json"}
    if API_VERSION_HEADER:
        headers["X-Cafe24-Api-Version"] = API_VERSION_HEADER
    resp = requests.get(f"{_base_url()}{path}", headers=headers, params=params or {}, timeout=60)

    if resp.status_code == 429 and _retry < 5:  # 호출 한도 초과 → 잠깐 쉬고 재시도
        time.sleep(2 + _retry)
        return api_get(path, params, _retry + 1)
    if resp.status_code == 401 and _retry < 1:  # 토큰 만료 → 갱신 후 재시도
        refresh_token()
        return api_get(path, params, _retry + 1)
    if resp.status_code != 200:
        raise Cafe24Error(f"API 오류 {resp.status_code}: {resp.text[:300]}")

    # 버킷이 거의 찼으면 잠깐 쉬기 (X-Api-Call-Limit: 12/40)
    limit = resp.headers.get("X-Api-Call-Limit", "")
    try:
        used, total = [int(x) for x in limit.split("/")]
        if used >= total - 5:
            time.sleep(1.0)
    except Exception:
        pass
    return resp.json()


# ─────────────────────────────────────────────
# 상품 동기화
# ─────────────────────────────────────────────
def _variant_color_size(options: list):
    """카페24 품목 옵션 [{'name':'색상','value':'레드'},{'name':'사이즈','value':'XL'}] → ('레드','XL')"""
    color, size, others = "", "", []
    for opt in options or []:
        name = str(opt.get("name", "")).strip().lower()
        value = str(opt.get("value", "")).strip()
        if any(k in name for k in ("색상", "컬러", "color", "colour")) and not color:
            color = value
        elif any(k in name for k in ("사이즈", "size", "치수")) and not size:
            size = value
        else:
            others.append(value)
    # 옵션명이 색상/사이즈가 아닌 경우: 첫 번째 = 색상, 두 번째 = 사이즈
    for v in others:
        if not color:
            color = v
        elif not size:
            size = v
    return color, size


def _image_url(p: dict) -> str:
    for key in ("list_image", "small_image", "tiny_image", "detail_image"):
        url = p.get(key)
        if url:
            url = str(url)
            if url.startswith("//"):
                url = "https:" + url
            return url
    return ""


SYNC_STATE_KEY = "c24_sync_state"  # 진행 중인 동기화 위치 (끊겨도 이어서 하기 위함)


def _rows_from_page(products, now):
    """카페24 응답 1페이지(최대 100개) → DB에 넣을 상품/옵션 행"""
    product_rows, variant_rows, seen_codes = [], [], set()
    for p in products:
        pno = int(p["product_no"])
        brand, name = split_brand_product(p.get("product_name", ""))
        try:
            price = float(p.get("price") or 0)
        except Exception:
            price = 0.0
        product_rows.append({
            "product_no": pno,
            "product_code": str(p.get("product_code", "") or ""),
            "product_name": str(p.get("product_name", "") or ""),
            "brand": brand,
            "name_clean": name,
            "norm_key": product_key(brand, name),
            "model_name": str(p.get("model_name", "") or "").strip(),
            "price": price,
            "image_url": _image_url(p),
            "display": str(p.get("display", "T")),
            "selling": str(p.get("selling", "T")),
            "synced_at": now,
        })
        variants = p.get("variants")
        if variants is None:  # embed 미지원 시 개별 조회
            variants = api_get(f"/admin/products/{pno}/variants").get("variants", [])
        for v in variants or []:
            code = str(v.get("variant_code"))
            if code in seen_codes:
                continue
            seen_codes.add(code)
            color, size = _variant_color_size(v.get("options"))
            if not color and not size and not v.get("options"):
                color = "단일옵션"
            variant_rows.append({
                "variant_code": code, "product_no": pno, "color": color, "size": size,
                "option_text": " / ".join(f"{o.get('name')}:{o.get('value')}" for o in (v.get("options") or [])),
                "display": str(v.get("display", "T")), "selling": str(v.get("selling", "T")),
            })
    return product_rows, variant_rows


def _save_page(product_rows, variant_rows):
    """1페이지 분량을 DB에 바로 저장 (같은 상품은 지우고 새로 넣음)"""
    pnos = [r["product_no"] for r in product_rows]
    codes = [r["variant_code"] for r in variant_rows]
    with get_db() as db:
        db.query(BoC24Variant).filter(BoC24Variant.product_no.in_(pnos)).delete(synchronize_session=False)
        if codes:  # 다른 상품으로 옮겨간 옵션코드가 있을 경우 대비
            db.query(BoC24Variant).filter(BoC24Variant.variant_code.in_(codes)).delete(synchronize_session=False)
        db.query(BoC24Product).filter(BoC24Product.product_no.in_(pnos)).delete(synchronize_session=False)
        db.bulk_insert_mappings(BoC24Product, product_rows)
        if variant_rows:
            db.bulk_insert_mappings(BoC24Variant, variant_rows)
        db.commit()


def get_sync_state():
    raw = get_setting_value(SYNC_STATE_KEY, "")
    try:
        return json.loads(raw) if raw else None
    except Exception:
        return None


def sync_products(progress_cb=None, resume: bool = True) -> dict:
    """카페24 상품을 DB로 동기화
    - 100개씩 받자마자 바로 DB에 저장 → 상품이 수만 개여도 메모리를 거의 쓰지 않음
    - 진행 위치를 저장 → 중간에 끊겨도 다시 누르면 이어서 진행
    - 끝까지 완료되면, 이번에 받지 못한 상품(카페24에서 삭제된 상품)만 DB에서 정리"""
    state = get_sync_state() if resume else None
    if state:
        started = datetime.fromisoformat(state["started"])
        since_no = int(state["since"])
        done = int(state.get("done", 0))
    else:
        started = datetime.now().replace(microsecond=0)
        since_no, done = 0, 0
    n_variants = 0
    limit = 100
    while True:
        data = api_get("/admin/products", {"limit": limit, "embed": "variants", "since_product_no": since_no})
        products = [p for p in data.get("products", []) if int(p["product_no"]) > since_no]
        if not products:
            break
        product_rows, variant_rows = _rows_from_page(products, started)
        _save_page(product_rows, variant_rows)
        done += len(product_rows)
        n_variants += len(variant_rows)
        since_no = max(int(p["product_no"]) for p in products)
        set_setting_value(SYNC_STATE_KEY, json.dumps({"started": started.isoformat(), "since": since_no, "done": done}))
        if progress_cb:
            progress_cb(f"상품 {done:,}개 저장 완료... (계속 진행 중)")
        if len(data.get("products", [])) < limit:
            break

    # 완료 → 이번 동기화에서 갱신되지 않은 상품 = 카페24에서 삭제된 상품 → 정리
    if progress_cb:
        progress_cb("삭제된 상품 정리 중...")
    with get_db() as db:
        old = [r[0] for r in db.query(BoC24Product.product_no).filter(BoC24Product.synced_at < started).all()]
        for i in range(0, len(old), 1000):
            chunk = old[i:i + 1000]
            db.query(BoC24Variant).filter(BoC24Variant.product_no.in_(chunk)).delete(synchronize_session=False)
            db.query(BoC24Product).filter(BoC24Product.product_no.in_(chunk)).delete(synchronize_session=False)
        db.commit()
        total_p = db.query(BoC24Product).count()
        total_v = db.query(BoC24Variant).count()
    set_setting_value(SYNC_STATE_KEY, "")
    set_setting_value("c24_last_sync", datetime.now().strftime("%Y-%m-%d %H:%M"))
    return {"products": total_p, "variants": total_v, "removed": len(old)}

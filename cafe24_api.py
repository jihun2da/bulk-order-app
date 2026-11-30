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


def fetch_all_products(progress_cb=None):
    """전체 상품 + 품목 조회. (상품, 품목리스트) 목록을 반환"""
    results = []
    offset, limit = 0, 100
    since_no = None
    while True:
        params = {"limit": limit, "embed": "variants"}
        if since_no is None:
            params["offset"] = offset
        else:
            params["since_product_no"] = since_no
        try:
            data = api_get("/admin/products", params)
        except Cafe24Error as e:
            # offset 최대치를 넘으면 since_product_no 방식으로 전환
            if since_no is None and offset > 0 and results:
                since_no = max(p["product_no"] for p, _ in results)
                continue
            raise e
        products = data.get("products", [])
        if not products:
            break
        for p in products:
            variants = p.get("variants")
            if variants is None:  # embed 미지원 시 개별 조회
                vdata = api_get(f"/admin/products/{p['product_no']}/variants")
                variants = vdata.get("variants", [])
            results.append((p, variants))
        if progress_cb:
            progress_cb(len(results))
        if len(products) < limit:
            break
        if since_no is None:
            offset += limit
        else:
            since_no = max(p["product_no"] for p in products)
    return results


def sync_products(progress_cb=None) -> dict:
    """카페24 상품을 DB로 동기화. 결과 개수를 반환"""
    items = fetch_all_products(progress_cb)
    now = datetime.now()
    seen_products = set()
    n_variants = 0
    with get_db() as db:
        for p, variants in items:
            pno = int(p["product_no"])
            seen_products.add(pno)
            brand, name = split_brand_product(p.get("product_name", ""))
            try:
                price = float(p.get("price") or 0)
            except Exception:
                price = 0.0
            row = db.get(BoC24Product, pno) or BoC24Product(product_no=pno)
            row.product_code = str(p.get("product_code", "") or "")
            row.product_name = str(p.get("product_name", "") or "")
            row.brand = brand
            row.name_clean = name
            row.norm_key = product_key(brand, name)
            row.model_name = str(p.get("model_name", "") or "").strip()
            row.price = price
            row.image_url = _image_url(p)
            row.display = str(p.get("display", "T"))
            row.selling = str(p.get("selling", "T"))
            row.synced_at = now
            db.merge(row)

            # 품목은 상품 단위로 지우고 다시 저장 (삭제된 옵션 반영)
            db.query(BoC24Variant).filter(BoC24Variant.product_no == pno).delete()
            for v in variants or []:
                color, size = _variant_color_size(v.get("options"))
                if not color and not size and not v.get("options"):
                    color = "단일옵션"
                db.add(BoC24Variant(
                    variant_code=str(v.get("variant_code")),
                    product_no=pno,
                    color=color, size=size,
                    option_text=" / ".join(f"{o.get('name')}:{o.get('value')}" for o in (v.get("options") or [])),
                    display=str(v.get("display", "T")),
                    selling=str(v.get("selling", "T")),
                ))
                n_variants += 1
        # 카페24에서 삭제된 상품은 DB에서도 제거
        if seen_products:
            for old in db.query(BoC24Product).all():
                if old.product_no not in seen_products:
                    db.query(BoC24Variant).filter(BoC24Variant.product_no == old.product_no).delete()
                    db.delete(old)
        db.commit()
    set_setting_value("c24_last_sync", now.strftime("%Y-%m-%d %H:%M"))
    return {"products": len(seen_products), "variants": n_variants}

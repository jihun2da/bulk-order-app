# -*- coding: utf-8 -*-
"""
주문 엑셀 읽기 → 매칭 상태 계산 → 결과(11 엑셀 양식) 만들기
"""
import io
import json
import re
from datetime import datetime, timedelta, timezone

import pandas as pd
from openpyxl import Workbook

from db import BoOrderBatch, BoOrderLine, get_db
from matcher import resolve_price_and_market
from name_utils import (build_receiver_label, make_key, option_key,
                        parse_customer_option, split_brand_product,
                        split_surcharge, strip_kc)

KST = timezone(timedelta(hours=9))

# 미등록 상품 표시값 (상품번호 0은 카페24에 없음). 매칭기록(DB)에는 저장하지 않음
UNREG = 0

# 고객 업로드 양식 (푸른달키즈 양식, 13개 열) - 열 '위치'로 읽습니다 (고객명 열이 2개라서)
INPUT_HEADERS = ["주문일", "주문자ID(주문번호)", "주문자명", "고객명", "브랜드/상품명", "옵션",
                 "수량", "옵션가", "고객명", "전화번호", "주소", "배송메세지", "판매자상품코드"]
INPUT_FIELDS = ["order_date", "buyer_id", "seller_name", "customer_name", "raw_product", "raw_option",
                "qty", "option_price", "recv_name", "phone", "address", "message", "seller_code"]

# 결과 양식 (11 엑셀 Sheet1, 24개 열, 같은 순서)
OUTPUT_HEADERS = ["영문", "미결제", "주문일", "주문자ID", "고유번호", "판매자명", "주문자명", "브랜드",
                  "상품명", "색상", "사이즈", "수량", "상가", "공급가", "미송", "비고", "수령자명",
                  "연락처", "주소", "주문자ID", "배송메세지", "입고일", "출고일", "코드"]


class InputFormatError(Exception):
    pass


def _cell(v) -> str:
    if v is None:
        return ""
    s = str(v).strip()
    if s.lower() in ("nan", "none"):
        return ""
    if re.fullmatch(r"\d+\.0", s):  # 엑셀 숫자 20261130.0 → 20261130
        s = s[:-2]
    return s


def read_customer_excel(file) -> pd.DataFrame:
    """고객 주문 엑셀을 읽어 표준 열 이름으로 변환 (모든 값을 글자로 읽어 전화번호 0 보존)"""
    try:
        df = pd.read_excel(file, dtype=str, keep_default_na=False, header=0)
    except Exception as e:
        raise InputFormatError(f"엑셀 파일을 읽을 수 없습니다: {e}")
    if df.shape[1] < 12:
        raise InputFormatError(
            f"열 개수가 부족합니다 (현재 {df.shape[1]}개). 주문 양식(13개 열)으로 올려주세요.")
    df = df.iloc[:, :13].copy()
    while df.shape[1] < 13:
        df[f"extra{df.shape[1]}"] = ""
    df.columns = INPUT_FIELDS
    for c in INPUT_FIELDS:
        df[c] = df[c].map(_cell)
    # 완전히 빈 줄 제거
    df = df[(df["raw_product"] != "") | (df["recv_name"] != "") | (df["address"] != "")].reset_index(drop=True)
    if df.empty:
        raise InputFormatError("주문 내용이 없습니다.")
    df["excel_row"] = df.index + 2  # 엑셀 기준 행번호 (헤더가 1행)
    # 상품/옵션 분해
    brands, names, colors, sizes, pkeys, okeys = [], [], [], [], [], []
    for raw_p, raw_o in zip(df["raw_product"], df["raw_option"]):
        b, n = split_brand_product(raw_p)
        c, s = parse_customer_option(raw_o)
        brands.append(b); names.append(n); colors.append(c); sizes.append(s)
        pkeys.append(make_key(raw_p)); okeys.append(option_key(c, s))
    df["in_brand"], df["in_name"], df["in_color"], df["in_size"] = brands, names, colors, sizes
    df["pkey"], df["okey"] = pkeys, okeys
    return df


def next_order_date(now: datetime = None) -> str:
    """주문일 = 업로드한 날의 다음날 (한국시간 기준) 예) 11일 업로드 → 12일"""
    now = now or datetime.now(KST)
    return (now + timedelta(days=1)).strftime("%Y%m%d")


# ─────────────────────────────────────────────
# 자동 매칭
# ─────────────────────────────────────────────
def auto_resolve(df: pd.DataFrame, catalog, p_alias: dict, o_alias: dict,
                 prod_choice: dict, opt_choice: dict):
    """
    prod_choice: {pkey: product_no}            (이번 업로드에서 확정된 상품)
    opt_choice : {(product_no, okey): variant} (이번 업로드에서 확정된 옵션)
    자동으로 정할 수 있는 것은 채워 넣고, 못 정한 목록을 돌려줌
    """
    unresolved_products = {}
    for _, r in df.drop_duplicates("pkey").iterrows():
        k = r["pkey"]
        if k in prod_choice:
            continue
        if k in p_alias and p_alias[k] in catalog.products:
            prod_choice[k] = p_alias[k]
            continue
        exact = catalog.exact(r["in_brand"], r["in_name"])
        if exact:
            prod_choice[k] = exact
            continue
        unresolved_products[k] = r

    # 이번 주문에 나온 상품들의 옵션만 한 번에 불러오기 (메모리 절약)
    catalog.prefetch_variants([p for p in prod_choice.values() if p != UNREG])
    unresolved_options = {}
    for _, r in df.iterrows():
        pno = prod_choice.get(r["pkey"])
        if pno is None or pno == UNREG:  # 미등록 상품은 옵션 선택 없음
            continue
        ok = (pno, r["okey"])
        if ok in opt_choice or ok in unresolved_options:
            continue
        alias_v = o_alias.get(ok)
        if alias_v and catalog.variant(pno, alias_v):
            opt_choice[ok] = alias_v
            continue
        exact = catalog.exact_variant(pno, r["in_color"], r["in_size"])
        if exact:
            opt_choice[ok] = exact
            continue
        unresolved_options[ok] = r
    return unresolved_products, unresolved_options


# ─────────────────────────────────────────────
# 검증 + 결과 만들기
# ─────────────────────────────────────────────
_PHONE_RE = re.compile(r"^0\d{1,3}-?\d{3,4}-?\d{4}$")


def validate_rows(df: pd.DataFrame, catalog, prod_choice, opt_choice):
    """줄별 오류 목록 [(엑셀행, 내용)]"""
    errors, warnings = [], []
    for _, r in df.iterrows():
        row_no = r["excel_row"]
        pno = prod_choice.get(r["pkey"])
        if pno is None:
            errors.append((row_no, f"상품 미선택: {r['raw_product']}"))
        elif pno == UNREG:
            warnings.append((row_no, f"미등록 상품 주문: {r['raw_product']} / {r['raw_option']}"))
        elif (pno, r["okey"]) not in opt_choice:
            errors.append((row_no, f"옵션 미선택: {r['raw_product']} / {r['raw_option']}"))
        else:
            v = catalog.variant(pno, opt_choice[(pno, r["okey"])])
            p = catalog.products[pno]
            if p.get("selling") == "F" or (v and v.get("selling") == "F"):
                warnings.append((row_no, f"판매중지(품절) 상품: {p['product_name']} {v['color'] if v else ''}/{v['size'] if v else ''}"))
        q = r["qty"]
        if not re.fullmatch(r"\d+", q or "") or int(q) <= 0:
            errors.append((row_no, f"수량 오류: '{q}'"))
        if not r["recv_name"]:
            errors.append((row_no, "수령인(고객명) 없음"))
        if not r["address"]:
            errors.append((row_no, "주소 없음"))
        if not r["phone"]:
            errors.append((row_no, "전화번호 없음"))
        elif not _PHONE_RE.match(r["phone"].replace(" ", "")):
            warnings.append((row_no, f"전화번호 형식 확인: {r['phone']}"))
    return errors, warnings


def recipient_count(df: pd.DataFrame) -> int:
    """수령인(이름+전화+주소)이 같으면 같은 주문으로 묶음 → 주문 건수"""
    keys = df["recv_name"].str.replace(" ", "") + "|" + df["phone"].str.replace(r"\D", "", regex=True) \
        + "|" + df["address"].str.replace(" ", "")
    return keys.nunique()


def build_output_rows(df, catalog, master, prod_choice, opt_choice, eng_code: str, order_date: str):
    """11 엑셀 양식(24열) 값 목록을 만들기"""
    rows = []
    for _, r in df.iterrows():
        pno = prod_choice[r["pkey"]]
        memo = ""
        if pno == UNREG:
            # 미등록 상품: 고객이 적은 브랜드/상품명/옵션 그대로, 상가·공급가는 마스터DB에 있으면 사용
            p = {"brand": strip_kc(r["in_brand"]), "name": r["in_name"], "model_name": "", "price": 0}
            v = {"color": r["in_color"], "size": r["in_size"]}
            memo = "미등록상품"
        else:
            p = catalog.products[pno]
            v = catalog.variant(pno, opt_choice[(pno, r["okey"])]) or {"color": "", "size": ""}
        color = "" if v["color"] == "단일옵션" else v["color"]
        # 옵션값의 추가금 괄호 분리: 'XL(+2000)' → 'XL' + 추가금 2000
        color, extra_c = split_surcharge(color)
        size, extra_s = split_surcharge(v["size"])
        market, price, _src = resolve_price_and_market(master, p, color, size)
        qty = int(r["qty"])
        supply_total = (price + extra_c + extra_s) * qty   # (1개 공급가 + 추가금) × 수량
        order_name = build_receiver_label(r["customer_name"] or r["recv_name"], r["address"])
        recv_name = build_receiver_label(r["recv_name"] or r["customer_name"], r["address"])
        rows.append([
            eng_code,                     # 영문
            "미결제",                      # 미결제
            int(order_date),              # 주문일 (업로드 다음날)
            r["buyer_id"],                # 주문자ID
            "",                           # 고유번호 (나중에 일괄 입력)
            r["seller_name"],             # 판매자명 = 손님 엑셀 '주문자명'
            order_name,                   # 주문자명 = 고객명(주소 3번째 단어)
            strip_kc(p["brand"]),         # 브랜드 (KC 삭제)
            p["name"],                    # 상품명
            color,                        # 색상
            size,                         # 사이즈
            qty,                          # 수량
            market,                       # 상가
            supply_total,                 # 공급가 = (1개 공급가 + 추가금) × 수량
            "", memo,                     # 미송, 비고 (미등록 상품이면 '미등록상품')
            recv_name,                    # 수령자명
            r["phone"],                   # 연락처
            r["address"],                 # 주소
            "",                           # 주문자ID (T열, 새 주문은 비워둠)
            r["message"],                 # 배송메세지
            "", "", "",                   # 입고일, 출고일, 코드
        ])
    return rows


def rows_to_excel_bytes(rows) -> bytes:
    """Sheet1 한 장, 11 엑셀과 같은 열 순서로 저장"""
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(OUTPUT_HEADERS)
    text_cols = {i for i, h in enumerate(OUTPUT_HEADERS) if h in ("연락처", "주소", "주문자ID", "고유번호")}
    for row in rows:
        ws.append(row)
        if text_cols:
            r = ws.max_row
            for i in text_cols:
                ws.cell(row=r, column=i + 1).number_format = "@"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def save_batch(user, file_name: str, order_date: str, rows, n_recipients: int) -> int:
    with get_db() as db:
        batch = BoOrderBatch(user_id=user["id"], login_id=user["login_id"], file_name=file_name,
                             order_date=order_date, line_count=len(rows), recipient_count=n_recipients)
        db.add(batch)
        db.flush()
        for i, row in enumerate(rows, start=1):
            db.add(BoOrderLine(batch_id=batch.id, line_no=i, data_json=json.dumps(row, ensure_ascii=False)))
        db.commit()
        return batch.id


def load_batch_rows(batch_ids):
    with get_db() as db:
        lines = (db.query(BoOrderLine).filter(BoOrderLine.batch_id.in_(list(batch_ids)))
                 .order_by(BoOrderLine.batch_id, BoOrderLine.line_no).all())
        return [json.loads(l.data_json) for l in lines]

# -*- coding: utf-8 -*-
"""
도매몰 엑셀 대량주문 시스템 (Streamlit)
- 고객: 로그인 → 주문 엑셀 업로드 → 다른 상품명/옵션은 후보(사진 포함)에서 직접 선택 → 주문 접수
- 관리자: 고객 계정(영문 코드) 관리, 카페24 상품 동기화, 접수 주문을 11 엑셀 양식으로 다운로드
"""
import io
import secrets as pysecrets
from datetime import datetime

import pandas as pd
import streamlit as st
from openpyxl import Workbook

import cafe24_api
from db import (BoC24Product, BoC24Variant, BoOptionAlias, BoOrderBatch,
                BoOrderLine, BoProductAlias, BoUser, check_password,
                ensure_admin_account, get_db, get_setting_value,
                hash_password, init_db, set_setting_value)
from matcher import (Catalog, MasterIndex, delete_option_alias,
                     delete_product_alias, load_aliases, save_option_alias,
                     save_option_aliases, save_product_alias,
                     save_product_aliases)
from name_utils import display_name, md_safe
from order_logic import (INPUT_HEADERS, UNREG, InputFormatError, auto_resolve,
                         build_output_rows, load_batch_rows, next_order_date,
                         read_customer_excel, recipient_count,
                         rows_to_excel_bytes, save_batch, validate_rows)

st.set_page_config(page_title="엑셀 대량주문", page_icon="📦", layout="wide")


# ─────────────────────────────────────────────
# 공통 준비 (앱 시작 시 1번)
# ─────────────────────────────────────────────
@st.cache_resource(show_spinner="DB 준비 중...")
def _startup():
    init_db()
    ensure_admin_account()
    return True


@st.cache_resource(show_spinner="상품 정보를 불러오는 중...", max_entries=1)
def get_catalog(version: str):
    return Catalog()


@st.cache_resource(show_spinner="마스터DB를 불러오는 중...")
def get_master():
    return MasterIndex()


def catalog_now():
    return get_catalog(get_setting_value("c24_last_sync", "none"))


try:
    _startup()
except Exception as e:
    st.error(f"DB 연결에 실패했습니다: {e}")
    st.stop()


# ─────────────────────────────────────────────
# 카페24 인증 콜백 (카페24가 ?code=...&state=... 로 되돌려 보냄)
# ─────────────────────────────────────────────
def handle_oauth_callback():
    qp = st.query_params
    if "code" in qp and "state" in qp:
        code, state = qp["code"], qp["state"]
        saved_state = get_setting_value("c24_oauth_state", "")
        st.query_params.clear()
        if not saved_state or state != saved_state:
            st.error("카페24 인증 확인값(state)이 맞지 않습니다. 관리자 화면에서 다시 연결해주세요.")
            return
        try:
            cafe24_api.exchange_code(code)
            set_setting_value("c24_oauth_state", "")
            st.success("✅ 카페24 연결이 완료되었습니다. 로그인 후 '카페24 연동' 메뉴에서 상품 동기화를 진행하세요.")
        except Exception as e:
            st.error(f"카페24 토큰 발급 실패: {e}")


handle_oauth_callback()


# ─────────────────────────────────────────────
# 로그인
# ─────────────────────────────────────────────
def login_page():
    st.title("📦 엑셀 대량주문")
    with st.form("login"):
        login_id = st.text_input("아이디")
        pw = st.text_input("비밀번호", type="password")
        ok = st.form_submit_button("로그인", width="stretch")
    if ok:
        with get_db() as db:
            u = db.query(BoUser).filter(BoUser.login_id == login_id.strip()).first()
            if u and u.is_active and check_password(pw, u.pw_hash):
                st.session_state.user = {"id": u.id, "login_id": u.login_id, "role": u.role,
                                         "eng_code": u.eng_code or "", "display_name": u.display_name or ""}
                st.rerun()
        st.error("아이디 또는 비밀번호가 맞지 않습니다.")


# ─────────────────────────────────────────────
# 주문 업로드 (고객 화면)
# ─────────────────────────────────────────────
def template_bytes() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(INPUT_HEADERS)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _reset_upload():
    for k in list(st.session_state.keys()):
        if k == "up" or k.startswith(("pr_", "ps_", "op_", "fix_")):
            del st.session_state[k]


def page_upload(user, acting):
    """acting = 실제 주문 고객 계정 (관리자가 대신 올릴 때는 선택한 고객)"""
    st.header("📤 주문 엑셀 업로드")
    catalog = catalog_now()
    if catalog.size == 0:
        st.warning("쇼핑몰 상품 정보가 아직 준비되지 않았습니다. 관리자에게 문의해주세요.")
        return

    c1, c2 = st.columns([3, 1])
    with c2:
        st.download_button("📄 주문 양식 받기", template_bytes(), "주문양식.xlsx", width="stretch")
    with c1:
        f = st.file_uploader("주문 엑셀(.xlsx)을 올려주세요", type=["xlsx", "xls"])
    if f is None:
        _reset_upload()
        st.info("양식에 맞춰 작성한 주문 엑셀을 올리면, 쇼핑몰 상품명/옵션으로 자동 변환됩니다.")
        return

    file_id = f"{acting['id']}|{f.name}|{f.size}"
    if st.session_state.get("up", {}).get("file_id") != file_id:
        _reset_upload()
        try:
            df = read_customer_excel(f)
        except InputFormatError as e:
            st.error(str(e))
            return
        st.session_state.up = {"file_id": file_id, "file_name": f.name, "df": df,
                               "prod_choice": {}, "opt_choice": {}, "done": None}
    up = st.session_state.up
    df = up["df"]

    if up.get("done"):
        st.success(f"✅ 주문이 접수되었습니다. (접수번호 {up['done']['batch_id']}, 주문일 {up['done']['order_date']}, "
                   f"{up['done']['lines']}줄 / {up['done']['recipients']}건)")
        if st.button("새 주문 올리기"):
            _reset_upload()
            st.rerun()
        return

    p_alias, o_alias = load_aliases(acting["id"])
    unresolved_p, unresolved_o = auto_resolve(df, catalog, p_alias, o_alias, up["prod_choice"], up["opt_choice"])

    n_lines = len(df)
    n_need = sum((df["pkey"] == k).sum() for k in unresolved_p) + \
        sum(((df["okey"] == ok[1]) & (df["pkey"].map(up["prod_choice"]) == ok[0])).sum() for ok in unresolved_o)
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("주문 줄 수", f"{n_lines:,}")
    m2.metric("주문 건수(수령인)", f"{recipient_count(df):,}")
    m3.metric("자동 변환 완료", f"{n_lines - n_need:,}")
    m4.metric("선택 필요", f"{n_need:,}")

    # ① 상품 선택 - 번호를 모두 고른 뒤 한 번에 확정 (폼 안에서는 번호를 눌러도 화면이 다시 그려지지 않음)
    if unresolved_p:
        st.subheader(f"① 상품 선택 ({len(unresolved_p)}개)")
        st.caption("쇼핑몰 상품명과 다른 상품입니다. 맞는 상품 번호를 **모두 고른 다음**, 맨 아래 "
                   "**[✅ 고른 상품 한 번에 확정]**을 한 번만 눌러주세요. 한번 고르면 다음 주문부터는 자동으로 변환됩니다.")
        items_p = list(unresolved_p.items())
        with st.form("form_products", border=False):
            for k, r in items_p:
                product_picker(k, r, df, catalog, up)
            f1, f2 = st.columns([1, 2])
            f1.form_submit_button("🔍 검색어 적용", width="stretch")
            f2.form_submit_button("✅ 고른 상품 한 번에 확정", type="primary", width="stretch",
                                  on_click=_confirm_products_all,
                                  args=(up, acting["id"], [(k, r["raw_product"]) for k, r in items_p]))

    # ② 옵션 선택 - 마찬가지로 모두 고른 뒤 한 번에 확정
    if unresolved_o:
        st.subheader(f"② 옵션 선택 ({len(unresolved_o)}개)")
        st.caption("쇼핑몰 옵션명과 다른 옵션입니다. 맞는 옵션을 **모두 고른 다음**, 맨 아래 "
                   "**[✅ 고른 옵션 한 번에 확정]**을 눌러주세요.")
        items_o = list(unresolved_o.items())
        with st.form("form_options", border=False):
            for ok, r in items_o:
                option_picker(ok, r, df, catalog, up)
            st.form_submit_button("✅ 고른 옵션 한 번에 확정", type="primary", width="stretch",
                                  on_click=_confirm_options_all,
                                  args=(up, acting["id"], [(ok, r["raw_option"], r["pkey"]) for ok, r in items_o]))

    msg = up.pop("flash", None)
    if msg:
        st.success(msg)

    if unresolved_p or unresolved_o:
        st.warning("위 항목을 모두 선택하면 주문 미리보기와 접수 버튼이 나타납니다.")
        return

    # ③ 확인 및 접수
    st.subheader("③ 변환 결과 확인 및 주문 접수")
    errors, warnings = validate_rows(df, catalog, up["prod_choice"], up["opt_choice"])
    preview = []
    for _, r in df.iterrows():
        pno = up["prod_choice"][r["pkey"]]
        if pno == UNREG:
            preview.append({"행": r["excel_row"], "수령인": r["recv_name"], "주문 상품명": r["raw_product"],
                            "주문 옵션": r["raw_option"], "→ 쇼핑몰 상품": "🆕 미등록 상품 (주문 내용 그대로)",
                            "→ 색상": r["in_color"], "→ 사이즈": r["in_size"], "수량": r["qty"]})
            continue
        p = catalog.products[pno]
        v = catalog.variant(pno, up["opt_choice"][(pno, r["okey"])]) or {}
        preview.append({"행": r["excel_row"], "수령인": r["recv_name"], "주문 상품명": r["raw_product"],
                        "주문 옵션": r["raw_option"], "→ 쇼핑몰 상품": display_name(p["product_name"]),
                        "→ 색상": v.get("color", ""), "→ 사이즈": v.get("size", ""), "수량": r["qty"]})
    st.dataframe(pd.DataFrame(preview), width="stretch", hide_index=True, height=400)

    with st.expander("✏️ 잘못 변환된 상품이 있으면 여기서 다시 선택"):
        options = sorted(df["pkey"].unique(), key=lambda k: df.loc[df["pkey"] == k, "raw_product"].iloc[0])
        label = {k: f"{df.loc[df['pkey'] == k, 'raw_product'].iloc[0]} → "
                    + ("🆕 미등록 상품" if up['prod_choice'][k] == UNREG
                       else display_name(catalog.products[up['prod_choice'][k]]['product_name'])) for k in options}
        fix = st.selectbox("다시 선택할 상품", options, index=None, format_func=lambda k: label[k], key="fix_sel")
        if fix:
            st.button("이 상품 다시 선택하기", key="fix_btn", on_click=_undo_product,
                      args=(up, acting["id"], fix, True))

    if warnings:
        with st.expander(f"⚠️ 확인 필요 {len(warnings)}건 (접수는 가능)", expanded=False):
            st.dataframe(pd.DataFrame(warnings, columns=["엑셀 행", "내용"]), hide_index=True, width="stretch")
    if errors:
        st.error(f"❌ 오류 {len(errors)}건 - 엑셀을 수정해서 다시 올려주세요.")
        st.dataframe(pd.DataFrame(errors, columns=["엑셀 행", "내용"]), hide_index=True, width="stretch")
        return

    order_date = next_order_date()
    st.info(f"주문일은 **{order_date[:4]}-{order_date[4:6]}-{order_date[6:]}** 로 접수됩니다.")
    if st.button("✅ 주문 접수하기", type="primary", width="stretch"):
        rows = build_output_rows(df, catalog, get_master(), up["prod_choice"], up["opt_choice"],
                                 acting.get("eng_code", ""), order_date)
        batch_id = save_batch(acting, up["file_name"], order_date, rows, recipient_count(df))
        up["done"] = {"batch_id": batch_id, "order_date": order_date,
                      "lines": len(rows), "recipients": recipient_count(df)}
        st.rerun()


# ─────────────────────────────────────────────
# 선택 확정 버튼 동작 (버튼을 누르는 순간 실행 → 화면이 바로 갱신됨)
# ─────────────────────────────────────────────
def _confirm_product(up, user_id, pkey, raw_text, widget_key):
    choice = st.session_state.get(widget_key)
    if choice is None:
        return
    up["prod_choice"][pkey] = choice
    save_product_alias(user_id, pkey, raw_text, choice)


def _confirm_option(up, user_id, ok, raw_text, widget_key):
    choice = st.session_state.get(widget_key)
    if choice is None:
        return
    up["opt_choice"][ok] = choice
    save_option_alias(user_id, ok[0], ok[1], raw_text, choice)


def _confirm_products_all(up, user_id, items):
    """폼에서 고른 상품 번호를 한 번에 확정 + 매칭기록 저장 (고르지 않은 항목은 그대로 남음)"""
    chosen, unreg = [], 0
    for pkey, raw_text in items:
        if st.session_state.get(f"ur_{pkey}"):
            # 미등록 상품 주문: 이번 주문에만 적용, 매칭기록(DB)에는 저장하지 않음 → 다음 주문에 다시 선택
            up["prod_choice"][pkey] = UNREG
            unreg += 1
            continue
        choice = st.session_state.get(f"pr_{pkey}")
        if choice is not None:
            up["prod_choice"][pkey] = choice
            chosen.append((pkey, raw_text, choice))
    save_product_aliases(user_id, chosen)
    left = len(items) - len(chosen) - unreg
    up["flash"] = (f"상품 {len(chosen)}개를 확정했습니다."
                   + (f" 미등록 상품 주문 {unreg}개." if unreg else "")
                   + (f" (아직 고르지 않은 상품 {left}개)" if left else ""))


def _confirm_options_all(up, user_id, items):
    """폼에서 고른 옵션을 한 번에 확정. '상품을 잘못 골랐어요' 체크한 항목은 상품 선택으로 되돌림"""
    chosen, undone = [], set()
    for ok, raw_text, pkey in items:
        pno, okey = ok
        if st.session_state.get(f"orb_{pno}_{okey}"):
            if pkey not in undone:
                _undo_product(up, user_id, pkey)
                undone.add(pkey)
            continue
        choice = st.session_state.get(f"op_{pno}_{okey}")
        if choice is not None:
            up["opt_choice"][ok] = choice
            chosen.append((pno, okey, raw_text, choice))
    save_option_aliases(user_id, chosen)
    msg = f"옵션 {len(chosen)}개를 확정했습니다."
    if undone:
        msg += f" 상품 {len(undone)}개는 다시 선택하도록 되돌렸습니다."
    up["flash"] = msg


def _undo_product(up, user_id, pkey, also_options=False):
    """상품 선택 취소 (저장된 매칭기록도 삭제). also_options=True 면 그 상품의 옵션 선택도 취소"""
    pno = up["prod_choice"].pop(pkey, None)
    delete_product_alias(user_id, pkey)
    if also_options and pno is not None:
        df = up["df"]
        okeys = set(df.loc[df["pkey"] == pkey, "okey"])
        for ok in [ok for ok in up["opt_choice"] if ok[0] == pno and ok[1] in okeys]:
            up["opt_choice"].pop(ok)
            delete_option_alias(user_id, pno, ok[1])


def _product_card(col, catalog, pno, number):
    p = catalog.products[pno]
    with col:
        if p.get("image_url"):
            st.image(p["image_url"], width="stretch")
        sold = " (판매중지)" if p.get("selling") == "F" else ""
        st.markdown(f"**{number}.** {md_safe(display_name(p['product_name']))}{sold}")
        st.caption(f"{int(p['price'] or 0):,}원")


def product_picker(k, r, df, catalog, up):
    """폼 안에서 그리는 상품 후보 1개 묶음 (확정 버튼은 폼 맨 아래 하나만)"""
    cnt = int((df["pkey"] == k).sum())
    cache = up.setdefault("cand_cache", {})
    with st.container(border=True):
        st.markdown(f"**주문 상품명:** `{r['raw_product']}`  ·  옵션 예: `{r['raw_option']}`  ·  **{cnt}줄**")
        keyword = st.text_input("찾는 상품이 없으면 검색어 입력 후 아래 [🔍 검색어 적용]", key=f"ps_{k}",
                                placeholder="예) 구비팬츠")
        ck = (k, keyword or "")
        if ck not in cache:  # 같은 항목은 다시 계산하지 않음 (화면이 빨라짐)
            # 같은 브랜드 + 판매중 상품만 (브랜드가 다르거나 판매중지인 상품은 제외)
            cands = [pno for pno, _ in catalog.brand_candidates(r["in_brand"], r["in_name"], limit=5)]
            if keyword:
                found = catalog.brand_search(r["in_brand"], keyword, limit=10)
                cands = found + [c for c in cands if c not in found]
            cache[ck] = cands[:10]
        cands = cache[ck]
        if not cands:
            st.warning(f"상품이 없습니다. ('{r['in_brand'] or '브랜드 없음'}' 브랜드에 비슷한 판매중 상품이 없습니다) "
                       "→ 검색어를 바꿔보거나, 아래 '미등록 상품으로 주문'을 체크해주세요.")
        else:
            for start in range(0, len(cands), 5):
                cols = st.columns(5)
                for i, pno in enumerate(cands[start:start + 5]):
                    _product_card(cols[i], catalog, pno, start + i + 1)
            number = {pno: i + 1 for i, pno in enumerate(cands)}
            st.radio("맞는 상품 번호를 고르세요", cands, index=None, horizontal=True, key=f"pr_{k}",
                     format_func=lambda pno: f"{number[pno]}번")
        st.checkbox("🆕 미등록 상품으로 주문 (쇼핑몰에 없는 상품 · 이번 주문에만 적용, 저장 안 함)", key=f"ur_{k}")


def option_picker(ok, r, df, catalog, up):
    """폼 안에서 그리는 옵션 선택 1개 (확정 버튼은 폼 맨 아래 하나만)"""
    pno, okey = ok
    p = catalog.products[pno]
    cnt = int(((df["okey"] == okey) & (df["pkey"].map(up["prod_choice"]) == pno)).sum())
    ranked = catalog.ranked_variants(pno, r["in_color"], r["in_size"])
    with st.container(border=True):
        c1, c2 = st.columns([1, 5])
        with c1:
            if p.get("image_url"):
                st.image(p["image_url"], width="stretch")
        with c2:
            st.markdown(f"**{md_safe(display_name(p['product_name']))}**  ·  주문 옵션: `{r['raw_option']}`  ·  **{cnt}줄**")
            if not ranked:
                st.error("이 상품은 쇼핑몰에 옵션 정보가 없습니다. 아래 '상품을 잘못 골랐어요'를 체크하거나 관리자에게 문의해주세요.")
            else:
                codes = [v["variant_code"] for v, _ in ranked]
                info = {v["variant_code"]: (v, s) for v, s in ranked}

                def label(code):
                    v, s = info[code]
                    txt = " / ".join(x for x in (v["color"], v["size"]) if x)
                    if v.get("selling") == "F":
                        txt += " (품절)"
                    if code == codes[0] and s >= 60:
                        txt += "  ⭐추천"
                    return txt

                st.selectbox("맞는 옵션을 고르세요", codes, index=None, format_func=label,
                             key=f"op_{pno}_{okey}", placeholder="옵션 선택")
            st.checkbox("상품을 잘못 골랐어요 (확정 시 상품 선택으로 되돌림)", key=f"orb_{pno}_{okey}")


# ─────────────────────────────────────────────
# 내 주문 내역 (고객)
# ─────────────────────────────────────────────
def page_my_orders(acting):
    st.header("🧾 접수한 주문")
    with get_db() as db:
        rows = (db.query(BoOrderBatch).filter(BoOrderBatch.user_id == acting["id"])
                .order_by(BoOrderBatch.id.desc()).limit(200).all())
        data = [{"접수번호": b.id, "주문일": b.order_date, "파일": b.file_name, "줄 수": b.line_count,
                 "주문 건수": b.recipient_count, "업로드 시각": b.uploaded_at.strftime("%Y-%m-%d %H:%M")}
                for b in rows]
    if not data:
        st.info("접수한 주문이 없습니다.")
        return
    st.dataframe(pd.DataFrame(data), hide_index=True, width="stretch")


# ─────────────────────────────────────────────
# 관리자: 접수 주문 다운로드
# ─────────────────────────────────────────────
def page_admin_orders():
    st.header("📥 접수 주문 (결과 엑셀 다운로드)")
    with get_db() as db:
        dates = sorted({b.order_date for b in db.query(BoOrderBatch.order_date).distinct()}, reverse=True)
    if not dates:
        st.info("접수된 주문이 없습니다.")
        return
    d = st.selectbox("주문일", dates)
    with get_db() as db:
        batches = db.query(BoOrderBatch).filter(BoOrderBatch.order_date == d).order_by(BoOrderBatch.id).all()
        users = {u.id: u for u in db.query(BoUser).all()}
        table = pd.DataFrame([{
            "선택": True, "접수번호": b.id, "아이디": b.login_id,
            "영문": users[b.user_id].eng_code if b.user_id in users else "",
            "파일": b.file_name, "줄 수": b.line_count, "주문 건수": b.recipient_count,
            "업로드 시각": b.uploaded_at.strftime("%m-%d %H:%M")} for b in batches])
    edited = st.data_editor(table, hide_index=True, width="stretch",
                            disabled=[c for c in table.columns if c != "선택"], key=f"ed_{d}")
    chosen = edited.loc[edited["선택"], "접수번호"].tolist()
    st.write(f"선택: {len(chosen)}개 묶음 / {int(edited.loc[edited['선택'], '줄 수'].sum()):,}줄")
    if chosen:
        rows = load_batch_rows(chosen)
        st.download_button("⬇️ 결과 엑셀 다운로드 (Sheet1)", rows_to_excel_bytes(rows),
                           f"대량주문_{d}.xlsx", type="primary")
    with st.expander("🗑️ 접수 취소(삭제)"):
        del_id = st.selectbox("삭제할 접수번호", [b for b in table["접수번호"]], index=None)
        sure = st.checkbox("삭제하면 되돌릴 수 없습니다. 확인했습니다.")
        if st.button("삭제", disabled=not (del_id and sure)):
            with get_db() as db:
                db.query(BoOrderLine).filter(BoOrderLine.batch_id == del_id).delete()
                db.query(BoOrderBatch).filter(BoOrderBatch.id == del_id).delete()
                db.commit()
            st.success(f"접수번호 {del_id} 삭제 완료")
            st.rerun()


# ─────────────────────────────────────────────
# 관리자: 고객 계정 (영문 코드 부여)
# ─────────────────────────────────────────────
def page_admin_users():
    st.header("👥 고객 계정 관리")
    with st.form("new_user", clear_on_submit=True):
        st.subheader("새 계정 만들기")
        c1, c2, c3, c4 = st.columns(4)
        login_id = c1.text_input("아이디 (카페24 회원 아이디 권장)")
        pw = c2.text_input("비밀번호", type="password")
        eng = c3.text_input("영문 (결과 A열 값)", placeholder="예) D")
        name = c4.text_input("고객명(메모)")
        role = st.radio("권한", ["customer", "admin"], horizontal=True,
                        format_func=lambda x: "고객" if x == "customer" else "관리자")
        if st.form_submit_button("계정 만들기"):
            if not login_id.strip() or not pw:
                st.error("아이디와 비밀번호를 입력해주세요.")
            else:
                with get_db() as db:
                    if db.query(BoUser).filter(BoUser.login_id == login_id.strip()).first():
                        st.error("이미 있는 아이디입니다.")
                    else:
                        db.add(BoUser(login_id=login_id.strip(), pw_hash=hash_password(pw),
                                      eng_code=eng.strip().upper(), display_name=name.strip(), role=role))
                        db.commit()
                        st.success(f"'{login_id}' 계정을 만들었습니다.")

    with get_db() as db:
        users = db.query(BoUser).order_by(BoUser.role, BoUser.login_id).all()
        table = pd.DataFrame([{"id": u.id, "아이디": u.login_id, "영문": u.eng_code or "",
                               "고객명": u.display_name or "", "권한": u.role, "사용": bool(u.is_active)}
                              for u in users])
    st.subheader("계정 목록 (영문·고객명·사용 여부는 표에서 바로 수정)")
    edited = st.data_editor(table, hide_index=True, width="stretch",
                            disabled=["id", "아이디", "권한"], key="users_ed")
    if st.button("변경 내용 저장"):
        with get_db() as db:
            for _, r in edited.iterrows():
                u = db.get(BoUser, int(r["id"]))
                u.eng_code = str(r["영문"]).strip().upper()
                u.display_name = str(r["고객명"]).strip()
                u.is_active = 1 if r["사용"] else 0
            db.commit()
        st.success("저장했습니다.")

    with st.expander("✏️ 아이디 / 비밀번호 수정", expanded=True):
        st.caption("수정할 계정을 고른 뒤 새 아이디나 새 비밀번호를 입력하세요. "
                   "비밀번호 칸을 비워두면 비밀번호는 그대로 유지됩니다. 매칭기록·접수주문은 그대로 이어집니다.")
        target = st.selectbox("수정할 계정", table["아이디"].tolist(), index=None, key="acc_target")
        if target:
            new_id = st.text_input("아이디", value=target, key=f"acc_id_{target}")
            new_pw = st.text_input("새 비밀번호 (변경하지 않으려면 비워두세요)", type="password", key=f"acc_pw_{target}")
            new_pw2 = st.text_input("새 비밀번호 확인", type="password", key=f"acc_pw2_{target}")
            if st.button("수정 내용 저장", type="primary", key="acc_save"):
                new_id = new_id.strip()
                id_changed = new_id != target
                if not new_id:
                    st.error("아이디를 입력해주세요.")
                elif not id_changed and not new_pw:
                    st.info("바뀐 내용이 없습니다.")
                elif new_pw and new_pw != new_pw2:
                    st.error("새 비밀번호와 비밀번호 확인이 서로 다릅니다.")
                else:
                    with get_db() as db:
                        if id_changed and db.query(BoUser).filter(BoUser.login_id == new_id).first():
                            st.error(f"'{new_id}'는 이미 사용 중인 아이디입니다.")
                        else:
                            u = db.query(BoUser).filter(BoUser.login_id == target).first()
                            if id_changed:
                                u.login_id = new_id
                                # 접수 주문 목록에 표시되는 아이디도 함께 변경
                                db.query(BoOrderBatch).filter(BoOrderBatch.user_id == u.id) \
                                    .update({BoOrderBatch.login_id: new_id}, synchronize_session=False)
                            if new_pw:
                                u.pw_hash = hash_password(new_pw)
                            uid = u.id
                            db.commit()
                            # 지금 로그인한 본인 계정의 아이디를 바꾼 경우 화면 정보도 갱신
                            me = st.session_state.get("user")
                            if me and me["id"] == uid and id_changed:
                                me["login_id"] = new_id
                            done = []
                            if id_changed:
                                done.append(f"아이디 '{target}' → '{new_id}'")
                            if new_pw:
                                done.append("비밀번호")
                            st.success(" / ".join(done) + " 수정을 완료했습니다. 고객에게 바뀐 정보를 알려주세요.")


# ─────────────────────────────────────────────
# 관리자: 카페24 연동
# ─────────────────────────────────────────────
def page_admin_cafe24():
    st.header("🔗 카페24 연동 / 상품 동기화")
    if not cafe24_api.is_configured():
        st.error("카페24 설정값(CAFE24_MALL_ID, CAFE24_CLIENT_ID, CAFE24_CLIENT_SECRET, CAFE24_REDIRECT_URI)이 없습니다.")
    else:
        token = cafe24_api.load_token()
        if token:
            st.success(f"연결됨 · Access Token 만료 {token['expires_at'][:16].replace('T', ' ')} · "
                       f"Refresh Token 만료 {token['refresh_token_expires_at'][:10]}")
            st.caption("Refresh Token은 14일 유효합니다. 14일 안에 한 번이라도 동기화하면 자동으로 연장됩니다.")
        else:
            st.warning("아직 카페24와 연결되지 않았습니다.")
        if st.button("카페24 연결(재연결) 링크 만들기"):
            state = pysecrets.token_urlsafe(16)
            set_setting_value("c24_oauth_state", state)
            st.link_button("👉 카페24 로그인 후 권한 동의하기", cafe24_api.build_auth_url(state))
            st.caption("동의하면 이 앱으로 자동으로 돌아오며 연결이 완료됩니다. (인증코드는 1분간 유효)")

    st.divider()
    with get_db() as db:
        n_p = db.query(BoC24Product).count()
        n_v = db.query(BoC24Variant).count()
    st.write(f"저장된 상품 **{n_p:,}개** / 옵션 **{n_v:,}개** · 마지막 동기화: "
             f"**{get_setting_value('c24_last_sync', '없음')}**")
    state = cafe24_api.get_sync_state()
    if state:
        st.warning(f"⚠️ 이전 동기화가 중간에 멈췄습니다 (상품 {int(state.get('done', 0)):,}개까지 저장됨). "
                   f"아래 버튼을 누르면 멈춘 곳부터 이어서 진행합니다.")
    label = "▶️ 이어서 동기화" if state else "🔄 지금 상품 동기화"
    if st.button(label, type="primary", disabled=not cafe24_api.is_configured()):
        status = st.empty()
        st.caption("상품이 많으면 수 분 걸립니다. 끝날 때까지 이 화면을 닫지 마세요. 중간에 끊겨도 다시 누르면 이어서 진행합니다.")
        try:
            res = cafe24_api.sync_products(lambda msg: status.write(msg))
            get_catalog.clear()
            st.success(f"동기화 완료: 상품 {res['products']:,}개 / 옵션 {res['variants']:,}개 "
                      f"(카페24에서 삭제된 상품 {res['removed']:,}개 정리)")
        except Exception as e:
            st.error(f"동기화 실패: {e}  → 다시 누르면 멈춘 곳부터 이어서 진행합니다.")
    if state and st.button("처음부터 다시 동기화"):
        set_setting_value(cafe24_api.SYNC_STATE_KEY, "")
        st.rerun()

    st.divider()
    master = get_master()
    if master.loaded:
        st.write(f"기존 매칭앱 마스터DB: **{sum(len(v) for v in master.index.values()):,}건** 연결됨 "
                 f"(상가/공급가는 마스터DB 우선, 없으면 카페24 모델명/판매가 사용)")
    else:
        st.warning(f"마스터DB를 읽지 못했습니다 → 상가/공급가는 카페24 값만 사용합니다. ({master.error})")
    if st.button("마스터DB 다시 불러오기"):
        get_master.clear()
        st.rerun()


# ─────────────────────────────────────────────
# 관리자: 매칭기록
# ─────────────────────────────────────────────
def page_admin_alias():
    st.header("🧠 고객별 매칭기록")
    catalog = catalog_now()
    with get_db() as db:
        users = {u.id: u.login_id for u in db.query(BoUser).all()}
        pa = db.query(BoProductAlias).order_by(BoProductAlias.id.desc()).limit(2000).all()
        oa = db.query(BoOptionAlias).order_by(BoOptionAlias.id.desc()).limit(2000).all()
        p_rows = [{"id": a.id, "고객": users.get(a.user_id, a.user_id), "주문 상품명": a.raw_text,
                   "→ 쇼핑몰 상품": catalog.products.get(a.product_no, {}).get("product_name", f"(삭제됨 {a.product_no})"),
                   "저장일": a.created_at.strftime("%Y-%m-%d")} for a in pa]
        o_rows = []
        for a in oa:
            v = catalog.variant(a.product_no, a.variant_code) or {}
            o_rows.append({"id": a.id, "고객": users.get(a.user_id, a.user_id),
                           "상품": catalog.products.get(a.product_no, {}).get("product_name", ""),
                           "주문 옵션": a.raw_text, "→ 쇼핑몰 옵션": f"{v.get('color', '')} / {v.get('size', '')}",
                           "저장일": a.created_at.strftime("%Y-%m-%d")})
    t1, t2 = st.tabs([f"상품 ({len(p_rows)})", f"옵션 ({len(o_rows)})"])
    with t1:
        st.dataframe(pd.DataFrame(p_rows), hide_index=True, width="stretch")
        del_p = st.number_input("삭제할 상품 매칭기록 id", min_value=0, step=1, key="del_pa")
        if st.button("상품 매칭기록 삭제", disabled=del_p == 0):
            with get_db() as db:
                db.query(BoProductAlias).filter(BoProductAlias.id == int(del_p)).delete()
                db.commit()
            st.rerun()
    with t2:
        st.dataframe(pd.DataFrame(o_rows), hide_index=True, width="stretch")
        del_o = st.number_input("삭제할 옵션 매칭기록 id", min_value=0, step=1, key="del_oa")
        if st.button("옵션 매칭기록 삭제", disabled=del_o == 0):
            with get_db() as db:
                db.query(BoOptionAlias).filter(BoOptionAlias.id == int(del_o)).delete()
                db.commit()
            st.rerun()


# ─────────────────────────────────────────────
# 메인
# ─────────────────────────────────────────────
def main():
    user = st.session_state.get("user")
    if not user:
        login_page()
        return

    with st.sidebar:
        st.markdown(f"**{user['display_name'] or user['login_id']}** 님")
        if user["role"] == "admin":
            menu = st.radio("메뉴", ["주문 업로드(대리)", "접수 주문", "고객 계정", "카페24 연동", "매칭기록"])
        else:
            menu = st.radio("메뉴", ["주문 업로드", "접수한 주문"])
        if st.button("로그아웃"):
            st.session_state.clear()
            st.rerun()

    if user["role"] == "admin":
        if menu == "주문 업로드(대리)":
            with get_db() as db:
                customers = [{"id": u.id, "login_id": u.login_id, "eng_code": u.eng_code or "",
                              "display_name": u.display_name or "", "role": u.role}
                             for u in db.query(BoUser).filter(BoUser.role == "customer", BoUser.is_active == 1)
                             .order_by(BoUser.login_id)]
            if not customers:
                st.info("먼저 '고객 계정' 메뉴에서 고객 계정을 만들어주세요.")
                return
            pick = st.selectbox("어느 고객의 주문을 올리나요?", customers,
                                format_func=lambda c: f"{c['login_id']} ({c['display_name']}, 영문 {c['eng_code']})")
            page_upload(user, pick)
        elif menu == "접수 주문":
            page_admin_orders()
        elif menu == "고객 계정":
            page_admin_users()
        elif menu == "카페24 연동":
            page_admin_cafe24()
        else:
            page_admin_alias()
    else:
        if menu == "주문 업로드":
            page_upload(user, user)
        else:
            page_my_orders(user)


main()

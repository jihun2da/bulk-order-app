# -*- coding: utf-8 -*-
"""
상품명/옵션/주소 문자열 처리 도우미
- 브랜드/상품명 분리 규칙은 기존 매칭앱(logic_text)의 규칙을 그대로 재사용합니다.
"""
import re

import logic_option as lo
import logic_text as lt


def clean_product_text(full_name: str) -> str:
    """카페24 상품명에서 <색상안내>, *사이즈안내* 같은 부가표기를 제거
    예) '호두아이KC 베베레인보우기모맨투맨상하 <레드/엘로우> *S~L*' → '호두아이KC 베베레인보우기모맨투맨상하'"""
    s = str(full_name or "")
    s = re.sub(r"<[^>]*>", " ", s)
    s = re.sub(r"\*[^*]*\*", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def strip_kc(brand: str) -> str:
    """브랜드에서 'KC' 표기 삭제  예) '마이베베KC' → '마이베베'"""
    return re.sub(r"\s+", " ", str(brand or "").replace("KC", "")).strip()


_SURCHARGE_RE = re.compile(r"\(\s*([+-])\s*([\d,]+)\s*원?\s*\)")


def split_surcharge(text: str):
    """옵션값의 추가금 괄호를 분리  예) 'XL(+2,000원)' → ('XL', 2000), '130(-500)' → ('130', -500)
    추가금 괄호가 없으면 (원래값, 0)"""
    s = str(text or "")
    extra = 0
    for sign, amount in _SURCHARGE_RE.findall(s):
        value = int(amount.replace(",", "") or 0)
        extra += value if sign == "+" else -value
    cleaned = re.sub(r"\s+", " ", _SURCHARGE_RE.sub("", s)).strip()
    return cleaned, extra


def split_brand_product(full_name: str):
    """첫 번째 띄어쓰기 기준으로 브랜드 / 상품명 분리 (기존 매칭앱과 동일한 규칙)
    예) '오조드파파 구비팬츠(S~XL)' → ('오조드파파', '구비팬츠')"""
    s = clean_product_text(full_name)
    parts = s.split(" ", 1)
    if len(parts) == 2:
        brand = lt.remove_size_patterns_from_brand(parts[0])
        name = lt.remove_front_parentheses(lt.remove_size_range_from_product(parts[1]))
    else:
        brand = ""
        name = lt.remove_front_parentheses(lt.remove_size_range_from_product(s))
    return strip_kc(brand), name.strip()


def make_key(text: str) -> str:
    """비교용 키: 소문자, 한글·영문·숫자만 남김 (띄어쓰기·괄호·특수문자 제거)"""
    return re.sub(r"[^0-9a-z가-힣]", "", str(text or "").lower())


def product_key(brand: str, name: str) -> str:
    return make_key(f"{brand}{name}")


def option_key(color: str, size: str) -> str:
    return f"{lo.normalize_for_comparison(color)}|{lo.normalize_for_comparison(size)}"


def parse_customer_option(option_text: str):
    """'컬러: 레드 / 사이즈: FREE' → ('레드', 'FREE')  (기존 매칭앱 parse_options 재사용)"""
    return lo.parse_options(option_text)


# ─────────────────────────────────────────────
# 주소 → 이름(괄호) 규칙 : 마스터님이 주신 파이썬 파일과 동일한 규칙
# ─────────────────────────────────────────────
def extract_target_word(address: str):
    """주소의 3번째 단어(두 번째 띄어쓰기 다음 단어). 3단어 미만이면 None"""
    if not isinstance(address, str):
        return None
    words = address.strip().split()
    if len(words) >= 3:
        return words[2]
    return None


def build_receiver_label(receiver: str, address: str) -> str:
    """'김소희' + '서울특별시 서초구 서초대로29길 ...' → '김소희(서초대로29길)'
    이미 같은 (단어)로 끝나면 중복으로 붙이지 않음. 주소가 3단어 미만이면 이름만."""
    receiver = "" if receiver is None else str(receiver).strip()
    word = extract_target_word(address)
    if word is None:
        return receiver
    suffix = f"({word})"
    if receiver.endswith(suffix):
        return receiver
    return f"{receiver}{suffix}"


def display_name(name: str) -> str:
    """화면 표시용: 카페24 상품명의 <br> 줄바꿈 태그를 띄어쓰기로 바꿈
    예) '마이베베KC 입체하트핀<br><2개한세트><br>*FREE*' → '마이베베KC 입체하트핀 <2개한세트> *FREE*'"""
    s = re.sub(r"<br\s*/?>", " ", str(name or ""), flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", s).strip()


def md_safe(text: str) -> str:
    """마크다운에서 *, _ 가 기울임/굵게로 바뀌지 않도록 처리"""
    return str(text).replace("\\", "\\\\").replace("*", "\\*").replace("_", "\\_").replace("~", "\\~")

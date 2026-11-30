# -*- coding: utf-8 -*-
import re


# 빈값으로 취급할 문자열 목록
_EMPTY_VALUES = {'nan', 'none', 'n/a', 'na', '-', '--', '없음', '미입력', ''}


def _is_empty(val) -> bool:
    """빈값 여부 확인 (nan, None, 없음, N/A 등 다양한 표기 포함)"""
    if val is None:
        return True
    return str(val).strip().lower() in _EMPTY_VALUES


def normalize_for_comparison(val):
    """비교를 위해 괄호 앞부분 추출, 공백 제거, 소문자화, ~를 -로, 끝 호/호수 제거"""
    if not val: return ""
    v = str(val).split('(')[0].split('\uff08')[0].strip()  # 반각·전각 괄호 모두 제거
    v = v.lower().replace(" ", "")
    v = v.replace("~", "-")
    v = re.sub(r'호수?$', '', v)  # 15호 → 15, 15호수 → 15
    return v


def _clean_option_val(val: str) -> str:
    """옵션값 전처리: 반각·전각 괄호 앞부분만 추출, ~를 -로 통일"""
    return val.split('(')[0].split('\uff08')[0].strip().replace('~', '-')


# 괄호 종류 (반각 + 전각)
_OPEN_PARENS = '(（'
_CLOSE_PARENS = ')）'


def _split_outside_parens(text: str, delims: str) -> list:
    """괄호 '밖'에 있는 구분자로만 나눔 (괄호 안의 / , - ; | 는 구분자로 보지 않음)
    예: '블랙(레드-진)/100' → ['블랙(레드-진)', '100']
    괄호 짝이 맞지 않으면(예: '블랙(기모/100') 기존 방식(단순 분리)으로 처리"""
    parts, buf, depth = [], [], 0
    for ch in text:
        if ch in _OPEN_PARENS:
            depth += 1
        elif ch in _CLOSE_PARENS:
            depth = max(0, depth - 1)
        if ch in delims and depth == 0:
            parts.append(''.join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append(''.join(buf))
    if depth != 0:  # 괄호 짝이 안 맞음 → 기존처럼 모든 구분자에서 분리
        return re.split('[' + re.escape(delims) + ']', text)
    return parts


def _paren_depth_at(text: str, pos: int) -> int:
    """text의 pos 위치가 괄호 안이면 1 이상, 괄호 밖이면 0"""
    depth = 0
    for ch in text[:pos]:
        if ch in _OPEN_PARENS:
            depth += 1
        elif ch in _CLOSE_PARENS:
            depth = max(0, depth - 1)
    return depth


def _find_label_value(segment: str, label_pattern: str):
    """'색상:블랙' 처럼 라벨(색상/사이즈 등) 뒤의 값을 찾음. 괄호 안에 있는 라벨은 무시. 못 찾으면 None"""
    for m in re.finditer(label_pattern + r'\s*[=:]\s*(.+)', segment, re.IGNORECASE | re.DOTALL):
        if _paren_depth_at(segment, m.start()) == 0:
            return m.group(1).strip()
    return None


def parse_options(option_text):
    """발주서 옵션 텍스트에서 색상/사이즈 분리
    - 색상: 괄호와 괄호 안의 값을 그대로 유지  예) 블랙(기모) → 블랙(기모)
    - 사이즈: 괄호와 괄호 안의 값을 삭제       예) 100(12호) → 100
    - 괄호 안의 / , - ; | 는 구분자로 취급하지 않음"""
    if _is_empty(option_text):
        return "", ""
    text = str(option_text).strip()
    color, size = "", ""
    # 색상/컬러/Color/Colour, 사이즈/Size 라벨 지원 (한글·영문·대소문자 혼용 모두 처리)
    for seg in _split_outside_parens(text, ',/;'):
        if not color:
            v = _find_label_value(seg, r'(?:색상|컬러|Colou?r)')
            if v: color = v                      # 색상은 괄호 유지
        if not size:
            v = _find_label_value(seg, r'(?:사이즈|Size)')
            if v: size = _clean_option_val(v)    # 사이즈는 괄호 제거
    if not color and not size:
        parts = _split_outside_parens(text, '/|;-')
        if len(parts) >= 2:
            color, size = parts[0].strip(), _clean_option_val(parts[1].strip())
        else:
            color = text                         # 값이 하나면 색상으로 처리 (괄호 유지)
    return color, size


def get_db_option_list(db_options_raw):
    """DB의 옵션(예: 색상{아이|퍼플}//사이즈{90|100})을 파싱하여 리스트로 반환"""
    if not db_options_raw:
        return [], []
    colors, sizes = [], []
    parts = str(db_options_raw).split("//")
    for part in parts:
        if "색상{" in part:
            match = re.search(r"색상\{([^}]*)\}", part)
            if match:
                colors = [c.strip() for c in match.group(1).split("|") if c.strip()]
        elif "사이즈{" in part:
            match = re.search(r"사이즈\{([^}]*)\}", part)
            if match:
                sizes = [s.strip() for s in match.group(1).split("|") if s.strip()]
    return colors, sizes


def check_option_inclusion(input_val, db_list):
    """
    발주서 옵션이 DB 옵션 리스트 중 하나와 일치하는지 검사.

    개선 전: 단순 in 연산 → "90" in "190" = True (오탐 발생)
    개선 후:
      1단계 - 정확 일치 우선 확인
      2단계 - 3자 이상일 때만 부분 포함 허용 (짧은 숫자 오탐 방지)
    """
    if not input_val:
        return True
    # 괄호만 있는 값처럼 비교할 내용이 남지 않으면 빈값과 동일하게 처리
    # (색상에 괄호를 유지하게 되면서 필요해진 안전장치)
    if not normalize_for_comparison(input_val):
        return True
    if not db_list:
        return False

    target = normalize_for_comparison(input_val)

    # 1단계: 정확 일치 확인 (가장 신뢰도 높음)
    for item in db_list:
        if normalize_for_comparison(item) == target:
            return True

    # 2단계: 부분 포함 확인 (단, 3자 이상인 경우에만 허용)
    # 예: "빨간" in "빨간색" → OK (3자)
    # 예: "90" in "190" → NG (2자, 2단계에서 걸러짐)
    for item in db_list:
        db_item = normalize_for_comparison(item)
        if len(target) >= 3 and target in db_item:
            return True
        if len(db_item) >= 3 and db_item in target:
            return True

    return False


def check_size_match(up_size, db_pattern):
    _, db_sizes = get_db_option_list(db_pattern)
    return 100.0 if check_option_inclusion(up_size, db_sizes) else 0.0


def extract_db_color(text):
    c, _ = get_db_option_list(text)
    return " ".join(c)


def extract_db_size(text):
    _, s = get_db_option_list(text)
    return " ".join(s)

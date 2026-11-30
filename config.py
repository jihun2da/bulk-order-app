# -*- coding: utf-8 -*-
"""
설정값 읽기
- 우선순위: 환경변수(Render 환경변수) → .streamlit/secrets.toml
- 비밀번호/키 값은 절대 코드에 직접 적지 않습니다.
"""
import os


def get_setting(key: str, default=None):
    value = os.environ.get(key)
    if value:
        return value
    try:
        import streamlit as st
        if key in st.secrets:
            return str(st.secrets[key])
    except Exception:
        pass
    return default

# -*- coding: utf-8 -*-
"""
DB 연결 및 테이블 정의
- 기존 매칭앱 DB(PostgreSQL)에 'bo_' 로 시작하는 새 테이블만 추가합니다.
- 기존 테이블(master_products, synonyms, keywords)은 '읽기'만 하고 절대 수정하지 않습니다.
"""
import hashlib
import os
from contextlib import contextmanager
from datetime import datetime
from functools import lru_cache

from sqlalchemy import (Column, DateTime, Float, Integer, String, Text,
                        UniqueConstraint, create_engine)
from sqlalchemy.orm import declarative_base, sessionmaker

from config import get_setting

Base = declarative_base()


# ─────────────────────────────────────────────
# 테이블 정의 (모두 bo_ 로 시작 → 기존 테이블과 겹치지 않음)
# ─────────────────────────────────────────────
class BoUser(Base):
    """고객/관리자 로그인 계정"""
    __tablename__ = "bo_users"
    id = Column(Integer, primary_key=True)
    login_id = Column(String(64), unique=True, index=True, nullable=False)
    pw_hash = Column(String(256), nullable=False)
    eng_code = Column(String(16), default="")       # 결과 A열 '영문' 값
    display_name = Column(String(100), default="")  # 고객명(메모용)
    role = Column(String(16), default="customer")   # customer / admin
    is_active = Column(Integer, default=1)
    created_at = Column(DateTime, default=datetime.now)


class BoSetting(Base):
    """키-값 설정 저장 (카페24 토큰, 마지막 동기화 시각 등)"""
    __tablename__ = "bo_settings"
    key = Column(String(64), primary_key=True)
    value = Column(Text, default="")


class BoC24Product(Base):
    """카페24에서 동기화한 상품"""
    __tablename__ = "bo_c24_products"
    product_no = Column(Integer, primary_key=True)
    product_code = Column(String(32), default="")
    product_name = Column(Text, default="")     # 카페24 원래 상품명
    brand = Column(String(200), default="")     # 분리한 브랜드
    name_clean = Column(String(300), default="")  # 분리·정리한 상품명
    norm_key = Column(String(400), index=True, default="")  # 매칭용 키
    model_name = Column(String(100), default="")  # 모델 = 상가명
    price = Column(Float, default=0)              # 판매가 = 공급가
    image_url = Column(Text, default="")
    display = Column(String(4), default="T")
    selling = Column(String(4), default="T")
    synced_at = Column(DateTime, default=datetime.now)


class BoC24Variant(Base):
    """카페24 상품의 옵션(품목)"""
    __tablename__ = "bo_c24_variants"
    variant_code = Column(String(32), primary_key=True)
    product_no = Column(Integer, index=True)
    color = Column(String(200), default="")
    size = Column(String(200), default="")
    option_text = Column(Text, default="")
    display = Column(String(4), default="T")
    selling = Column(String(4), default="T")


class BoProductAlias(Base):
    """고객이 한번 선택한 상품 매칭 기록 (고객별)"""
    __tablename__ = "bo_product_alias"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, index=True)
    raw_key = Column(String(400), index=True)
    raw_text = Column(Text, default="")
    product_no = Column(Integer)
    created_at = Column(DateTime, default=datetime.now)
    __table_args__ = (UniqueConstraint("user_id", "raw_key", name="uq_bo_palias"),)


class BoOptionAlias(Base):
    """고객이 한번 선택한 옵션 매칭 기록 (고객별·상품별)"""
    __tablename__ = "bo_option_alias"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, index=True)
    product_no = Column(Integer, index=True)
    raw_key = Column(String(400))
    raw_text = Column(Text, default="")
    variant_code = Column(String(32))
    created_at = Column(DateTime, default=datetime.now)
    __table_args__ = (UniqueConstraint("user_id", "product_no", "raw_key", name="uq_bo_oalias"),)


class BoOrderBatch(Base):
    """접수된 주문 묶음 (엑셀 1회 업로드 = 1묶음)"""
    __tablename__ = "bo_order_batches"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, index=True)
    login_id = Column(String(64), default="")
    file_name = Column(String(300), default="")
    order_date = Column(String(8), index=True)  # YYYYMMDD (업로드 다음날)
    line_count = Column(Integer, default=0)
    recipient_count = Column(Integer, default=0)
    uploaded_at = Column(DateTime, default=datetime.now)


class BoOrderLine(Base):
    """접수된 주문의 각 줄 (결과 엑셀 1행)"""
    __tablename__ = "bo_order_lines"
    id = Column(Integer, primary_key=True)
    batch_id = Column(Integer, index=True)
    line_no = Column(Integer)
    data_json = Column(Text)  # 결과 24개 열 값(JSON)


# ─────────────────────────────────────────────
# 연결
# ─────────────────────────────────────────────
def _database_url() -> str:
    # 방법 1) DB_PASSWORD 만 넣으면 기존 매칭앱과 똑같이 주소를 자동으로 만듭니다.
    #         (특수문자 * 등은 quote_plus 로 자동 변환 → %2A 로 직접 바꿀 필요 없음)
    db_password = get_setting("DB_PASSWORD", "")
    if db_password:
        from urllib.parse import quote_plus
        user = get_setting("DB_USER", "postgres")
        host = get_setting("DB_HOST", "matching-db-2026.cozmuw2eq103.us-east-1.rds.amazonaws.com")
        port = get_setting("DB_PORT", "5432")
        name = get_setting("DB_NAME", "matching_db")
        return f"postgresql+psycopg2://{user}:{quote_plus(db_password.strip())}@{host}:{port}/{name}"

    # 방법 2) DATABASE_URL 전체 주소를 직접 넣은 경우
    url = get_setting("DATABASE_URL", "").strip().strip('"').strip("'")
    if not url:
        raise RuntimeError(
            "DB 설정이 없습니다. Render 환경변수에 DB_PASSWORD (또는 DATABASE_URL)를 추가해주세요."
        )
    # SQLAlchemy 2.x 에서 psycopg2 드라이버를 명시 (기존 매칭앱과 동일한 이유)
    if url.startswith("postgres://"):
        url = "postgresql+psycopg2://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg2://" + url[len("postgresql://"):]
    return url


@lru_cache(maxsize=1)
def get_engine():
    url = _database_url()
    if url.startswith("sqlite"):
        return create_engine(url)
    return create_engine(url, pool_pre_ping=True, pool_recycle=300)


@lru_cache(maxsize=1)
def _session_factory():
    return sessionmaker(autocommit=False, autoflush=False, bind=get_engine())


@contextmanager
def get_db():
    db = _session_factory()()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def init_db():
    """bo_ 테이블만 생성 (이미 있으면 건너뜀). 기존 테이블은 건드리지 않음."""
    Base.metadata.create_all(bind=get_engine())


# ─────────────────────────────────────────────
# 비밀번호 / 설정 도우미
# ─────────────────────────────────────────────
def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return f"{salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        salt_hex, digest_hex = stored.split("$", 1)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), 200_000)
        return digest.hex() == digest_hex
    except Exception:
        return False


def get_setting_value(key: str, default: str = "") -> str:
    with get_db() as db:
        row = db.get(BoSetting, key)
        return row.value if row else default


def set_setting_value(key: str, value: str):
    with get_db() as db:
        row = db.get(BoSetting, key)
        if row:
            row.value = value
        else:
            db.add(BoSetting(key=key, value=value))
        db.commit()


def ensure_admin_account():
    """관리자 계정이 하나도 없으면 설정값(ADMIN_ID / ADMIN_PASSWORD)으로 최초 1회 생성"""
    admin_id = get_setting("ADMIN_ID", "")
    admin_pw = get_setting("ADMIN_PASSWORD", "")
    if not admin_id or not admin_pw:
        return
    with get_db() as db:
        exists = db.query(BoUser).filter(BoUser.role == "admin").first()
        if exists:
            return
        db.add(BoUser(login_id=admin_id, pw_hash=hash_password(admin_pw),
                      role="admin", display_name="관리자", eng_code=""))
        db.commit()

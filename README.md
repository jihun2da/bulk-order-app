# 엑셀 대량주문 시스템

고객이 주문 엑셀(푸른달키즈 양식)을 올리면, 상품명과 옵션을 쇼핑몰(카페24) 상품명·옵션으로 바꿔서 11 엑셀 양식(Sheet1, 24개 열)으로 정리합니다.

## 파일 구성
| 파일 | 하는 일 |
|---|---|
| app.py | 화면 (고객: 업로드·선택·접수 / 관리자: 계정·카페24·접수주문·매칭기록) |
| order_logic.py | 주문 엑셀 읽기, 자동 매칭, 검증, 결과 엑셀 만들기 |
| matcher.py | 상품/옵션 후보 찾기, 매칭기록 저장, 마스터DB 상가/공급가 조회 |
| cafe24_api.py | 카페24 인증(OAuth), 상품+옵션 동기화 |
| db.py | DB 연결, bo_ 테이블 정의 (기존 테이블은 읽기만) |
| name_utils.py | 브랜드/상품명 분리, 주소 3번째 단어 → 이름(괄호) |
| logic_text.py, logic_option.py | 기존 매칭앱 파일 그대로 복사 (수정 없음) |

## 결과 열 채우는 규칙
| 열 | 값 |
|---|---|
| 영문 | 고객 계정에 관리자가 지정한 값 |
| 미결제 | "미결제" |
| 주문일 | 업로드한 날 + 1일 (한국시간) |
| 주문자ID | 고객 엑셀 B열 |
| 고유번호 | 빈칸 (나중에 일괄 입력) |
| 판매자명 | 고객 엑셀 C열(주문자명) 그대로 |
| 주문자명 / 수령자명 | 고객명 + (주소 3번째 단어) |
| 브랜드 / 상품명 / 색상 / 사이즈 | 고객이 고른 카페24 상품·옵션 (브랜드의 'KC' 삭제, 옵션의 추가금 괄호 삭제) |
| 상가 | 마스터DB 우선 → 없으면 카페24 모델 |
| 공급가 | (1개 공급가 + 옵션 추가금) × 수량. 1개 공급가는 마스터DB 우선 → 없으면 카페24 판매가 |
| 연락처 / 주소 / 배송메세지 / 수량 | 고객 엑셀 값 |
| 미송, 비고, T열 주문자ID, 입고일, 출고일, 코드 | 빈칸 |

## 설치 순서
1. **카페24 개발자센터**(developers.cafe24.com)에서 앱을 만듭니다.
   - Redirect URI: Render에 배포한 앱 주소 (예: `https://bulk-order.onrender.com`)
   - 권한(Scope): 상품 읽기 (`mall.read_product`)
   - Client ID / Client Secret 복사
2. GitHub에 **새 저장소**를 만들고 이 폴더 파일을 올립니다. `.streamlit/secrets.toml`은 올리지 않습니다.
3. **Render** → New Web Service
   - Build Command: `pip install -r requirements.txt`
   - Start Command: `streamlit run app.py --server.port $PORT --server.address 0.0.0.0`
   - Environment에 아래 값 등록:
     `DATABASE_URL`, `ADMIN_ID`, `ADMIN_PASSWORD`, `CAFE24_MALL_ID`, `CAFE24_CLIENT_ID`, `CAFE24_CLIENT_SECRET`, `CAFE24_REDIRECT_URI`
4. 앱에 관리자로 로그인 → **카페24 연동** → 연결 링크 → 카페24 동의 → **지금 상품 동기화**
5. **고객 계정** 메뉴에서 고객 아이디·비밀번호·영문 코드를 만들어 전달

## 주의
- Refresh Token은 14일 유효합니다. 14일 안에 한 번 이상 동기화해야 재연결하지 않아도 됩니다.
- 상품을 새로 등록하면 '지금 상품 동기화'를 눌러야 고객 후보에 나타납니다.

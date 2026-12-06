# 돌봄연대 RAG MVP

공개 법령·복지사업·기관 FAQ를 문항과 조문 단위로 색인하고, 자연어 질문에 기관명과 원문 링크가 붙은 답변을 반환한다. 클라우드 요약을 켜면 검색 결과 맨 위에 쉬운 말로 정리한 답변이 나온다. 문단 끝의 번호로 공식 근거를 확인할 수 있다.

프로젝트 기준 문서: [간소 PRD](docs/PRD.md) · [데이터·구현 계획](docs/implementation-plan.md) · [보안·개인정보보호 계획](docs/security-and-privacy.md)

## 웹 서버와 모바일 클라이언트

웹 서버가 사용자 계정·세션, RAG 색인, 질의응답, 관리자 자료 갱신을 담당한다. 모바일 앱은 서버에 로그인해 동일한 질의응답 API를 사용하는 별도 클라이언트로 개발한다.

```bash
python3 webapp.py add-user 'admin@example.com' --admin
python3 webapp.py serve --trading-smtp-env ../nastack-trading/.env
```

등록된 이메일로 받은 6자리 코드로 로그인한다. 코드는 발송 요청에 사용한 브라우저 또는 모바일 인증 요청에 묶이고, 10분 후 만료되며 한 번만 사용할 수 있다. 재발송 간격은 60초다. 일반 사용자는 `python3 webapp.py add-user 사용자이메일`로 미리 등록한다.

기존 비밀번호 계정은 아래처럼 한 번만 연결한다. 계정명과 권한을 보존하며, 이메일을 연결하고 발급한 세션으로 로그인한다.

```bash
python3 webapp.py bind-email admin --from-trading-env ../nastack-trading/.env
```

발송 설정은 서버가 참조 파일의 SMTP 항목만 읽는다. 별도 설정이 필요하면 서버 환경에서 `DOLBOM_SMTP_HOST`, `DOLBOM_SMTP_FROM_EMAIL`, `DOLBOM_SMTP_PORT`, `DOLBOM_SMTP_USERNAME`, `DOLBOM_SMTP_PASSWORD`, `DOLBOM_SMTP_SECURITY`(`starttls` 또는 `tls`)를 사용한다. 환경변수 설정이 참조 파일에 우선한다.

같은 컴퓨터에서 [localhost:8010](http://localhost:8010/) 또는 [127.0.0.1:8010](http://127.0.0.1:8010/)으로 접속한다. 브라우저는 주소별로 로그인 세션을 관리하며, 같은 계정으로 로그인하면 두 주소에서 같은 검색 기록과 설정을 볼 수 있다. 첫 실행에 계정 DB `data/accounts.sqlite3`와 [지역 공식 자료집](data/regional-care-corpus.json)으로 구성한 서비스 색인 `data/service.sqlite3`를 준비한다. 둘은 별도로 백업한다. 원문 PDF와 출처 안내는 [data/sources](data/sources/README.md)에 있다.

같은 Wi-Fi의 휴대폰에서 접속하려면 기존 `serve` 명령에 `--wifi-ip`와 Mac의 Wi-Fi IPv4 주소를 추가한다. 이 Mac에서는 `ipconfig getifaddr en0`으로 주소를 확인한다. 서버가 출력하는 `http://<Wi-Fi IP>:8010/`을 휴대폰 브라우저에 입력하고 등록된 이메일로 로그인한다. Wi-Fi 주소가 바뀌면 새 주소로 서버를 다시 시작한다. 이 개발용 연결은 HTTP를 사용한다.

관리자는 로그인 후 `/admin`에서 새 자료를 검토·추가하거나 전체 JSON 스냅샷을 교체하고, 서버의 답변 모델을 설정한다. 새 자료 추출에는 Poppler의 `pdftotext`와 `requirements-web.txt`의 Python 의존성이 필요하다. 하이브리드 검색에는 `requirements-rag.txt`를 설치하고 `.venv/bin/python webapp.py serve --semantic --index data/service-hybrid.sqlite3`로 실행한다.

### 원문과 색인 운영

1. 새 자료 추가에서 PDF, HWP 5.0, HWPX 원문을 올리면 `data/sources/uploads/<SHA-256>/`에 원문과 검토 초안을 저장한다.
2. 발행 기관, 공식 HTTPS 주소, 검색 지역, 확인일과 필요시 적용일을 입력한다. 원문 위치와 추출 문장을 확인하고 승인할 단락을 선택한다. 스캔 PDF처럼 텍스트 추출이 어려운 문서는 원문을 열어 본문과 위치를 직접 입력할 수 있다.
3. 승인 때 새 단락의 키워드 색인과 활성 검색 모드에 필요한 임베딩만 트랜잭션으로 추가한다. 전체 검색 자료 교체는 별도 JSON 기능에서 실행한다. 승인 결과는 서비스 SQLite 색인에 있으므로, 복구용 백업에는 기존 자료집과 함께 서비스 색인 및 `data/sources/uploads`도 포함한다.

한글 파일의 본문 구역은 [한컴 HWP·HWPX 포맷 설명](https://blog.hancom.com/en/hwp-hwpx-data-extraction-format-library/)을 기준으로 텍스트를 읽는다.

| API | 인증 | 용도 |
| --- | --- | --- |
| `POST /api/v1/session/request-code` | 웹 동일 출처 | `email`로 코드 요청. HttpOnly 인증 요청 쿠키 발급 |
| `POST /api/v1/session` | 웹 동일 출처·인증 요청 쿠키 | `email`, `code` 확인 후 HttpOnly 세션 쿠키 발급 |
| `POST /api/v1/token/request-code` | 모바일 | `email`로 코드 요청. 응답의 `challenge`를 코드 확인 요청에 사용 |
| `POST /api/v1/token` | 모바일 인증 요청 | `email`, `code`, `challenge` 확인 후 Bearer 토큰 발급. 만료 12시간 |
| `GET /api/v1/me` | 웹 쿠키 또는 모바일 토큰 | 세션 사용자 확인 |
| `POST /api/v1/ask` | 웹 쿠키 또는 모바일 토큰 | `question`, 선택 필드 `region`, `as_of`로 검색. `search_info`에는 검색 색인, 모델 구성과 서버 처리 시간을 반환한다. 관리자 웹 세션은 `retrieval`을 명시해 비교할 수 있다. |
| `GET/POST/DELETE /api/v1/memory` | 웹 쿠키 또는 모바일 토큰 | 본인의 기본 검색 지역 조회·동의 후 저장·삭제 |
| `GET/POST /api/v1/search-preferences` | 웹 쿠키 또는 모바일 토큰 | 검색 지역과 클라우드 보완 선택 조회·갱신. 검색 방식 설정은 관리자 웹 세션만 가능 |
| `GET/POST /api/v1/history` | 웹 쿠키 또는 모바일 토큰 | 본인 기록 목록 조회와 저장 동의 설정. 조회 필터는 `q`(질문 검색어), `from`·`to`(한국 날짜, 양끝 포함), `before`(다음 목록 위치) |
| `POST /api/v1/history/save-result` | 웹 쿠키 또는 모바일 토큰 | 현재 결과의 계정별 서명과 동의 버전으로 한 건 저장 |
| `GET/DELETE /api/v1/history/{id}` | 웹 쿠키 또는 모바일 토큰 | 저장된 질문·결과·출처 조회와 개별 삭제 |
| `POST /api/v1/logout` | 웹 쿠키 또는 모바일 토큰 | 현재 세션 폐기 |
| `POST /api/v1/admin/corpus` | 관리자 웹 쿠키 및 동일 출처 | 검토된 JSON 전체 스냅샷 적용 |
| `GET /api/v1/admin/passages` | 관리자 웹 쿠키 | 색인된 내용·출처 조회. 선택 필드 `q`, `region` |
| `GET/POST /api/v1/admin/source-drafts` | 관리자 웹 쿠키 | 원문 목록 또는 `filename`과 이진 본문으로 추출 초안 생성 |
| `GET/POST /api/v1/admin/source-drafts/{id}` | 관리자 웹 쿠키 | 초안 열기 또는 승인 단락 추가. `/original`에서 원문 다운로드 |
| `GET/POST /api/v1/admin/model-settings` | 관리자 웹 쿠키 | 서버 답변 모델 설정 조회·변경 |
| `GET/POST /api/v1/user-settings` | 로그인 | 본인 거주지역, 이메일과 텔레그램 수신처 목록 조회·저장 |
| `GET/POST /api/v1/care-profiles` | 로그인 | 본인 돌봄 대상 목록과 신규 등록. `POST/DELETE /api/v1/care-profiles/{id}`로 수정·삭제 |

현재 서버 실행 방식은 로컬 개발용이다. 클라우드 배포 전에는 운영용 HTTP 서버와 HTTPS·고정 공개 출처, 상태 저장소 백업, 계정 운영 정책을 구성한다. 첫 배포에서 SQLite를 사용할 경우 단일 인스턴스의 영구 디스크를 전제로 하며, 다중 인스턴스로 확장할 때 계정·세션과 검색 색인의 공유 저장 방식을 다시 정한다. 운영용 모바일 앱은 HTTPS로 접속한다.

## 사용자 기록과 개인정보 보호 개발 기준

로그인 화면은 계정의 이메일과 권한을 표시하고 직전 검색 지역과 클라우드 보완 선택을 복원한다. 관리자 검색 방식도 계정에 저장된다. 자동 저장을 켠 계정에는 이후 질문·답변·출처·검색 시각을 비공개로 저장한다. 자동 저장이 꺼져 있어도 결과 아래의 ‘이 질문과 결과 저장’으로 한 건을 보관할 수 있다. 로그인 후 목록에서 당시 결과를 열 수 있으며, 개별 삭제하거나 자동 저장을 꺼 전체 기록을 삭제할 수 있다.

로그인 사용자는 `/settings`에서 검색 기본값, 기록 자동 저장, 거주지역과 알림 수신처 목록, 돌봄 프로필을 관리한다. 수신처 목록은 이후 알림 기능에서 사용하기 위한 설정이다. 로컬 검색은 기본 돌봄 대상을 참고한다. 설정에서 기본 대상을 지정할 수 있으며, 지정하기 전에는 가장 먼저 등록한 대상을 사용한다. 개인정보 암호화 키는 계정 DB 옆 `accounts.care-profile.key`에 저장하며 DB와 분리해 보호·백업한다.

- 공개 RAG 자료와 비공개 사용자 기록을 분리한다. 이력의 소유자는 인증 세션에서 가져온 안정적인 사용자 ID로 결정한다. 웹·모바일에 같은 기준을 적용하고, 일상적인 자료 관리 권한으로 다른 사람의 질의 기록에 접근할 수 없도록 한다.
- 기능별로 처리 목적, 필요한 최소 항목, 처리 근거, 보유 기간과 접근 주체를 먼저 정한다. 동의를 근거로 처리할 때는 목적·항목·보유기간·거부권과 영향 등을 알리고, 동의 문서 버전·일시·철회 여부를 기록한다. 서비스 제공에 필요한 기록과 선택 분석용 이벤트는 목적과 설정을 구분한다.
- 질문에 건강·장애나 가족 정보가 담길 수 있어 질문 원문은 로컬 서버에서 처리한다. 개인·가족 관련 기록을 별도로 저장하는 기능을 만들 때는 처리 근거와 필요한 별도 동의를 검토한다.
- 본인의 기록 열람·정정·삭제와 동의 철회 흐름을 제공하고, 보유기간이 종료된 기록의 자동 파기와 백업 처리 절차를 마련한다. 관리자 접근을 최소화하고 접근 기록, 전송·저장 보호, 사용자 간 접근 차단을 검증한다.

법적 요건은 기능과 데이터 항목을 확정할 때 [개인정보 보호법](https://www.law.go.kr/lsInfoP.do?ancYnChk=0&lsId=011357)의 수집·이용(제15조), 최소 수집(제16조), 파기(제21조), 민감정보(제23조), 안전조치(제29조)를 기준으로 검토한다.

### 개인 메모리로 이어서 질문하기

사용자 설정의 **저장한 검색 기록을 후속 질문에 참고하기**를 켜면 이 계정에 이미 저장된 최근 질문·답변을 이용한다. 최근 20건의 질문과 공식 근거 제목을 로컬에서 확인한다. “그럼 어디서 신청해?”는 직전 주제를, “아까 유족연금 서류는?”은 해당 주제의 기록을 찾는다. 서버는 현재 색인에서 근거를 새로 검색한다. 참조한 주제는 검색 환경 상세에서 볼 수 있다.

기록 활용과 자동 저장은 각각 선택한다. 직접 저장한 기록도 맥락으로 사용할 수 있다. 등록한 돌봄 대상과 거주지역의 검색 활용도 개별 설정할 수 있다. 과거 질문, 나이·진단 등 개인 정보는 클라우드 입력에서 제외한다.

## 로컬 실행

Python 3.10 이상과 SQLite의 FTS5 trigram 지원이 필요하다. 아래 첫 실행은 외부 Python 패키지 없이 동작한다.

```bash
python3 rag.py index data/seed-corpus.json data/sample.sqlite3
python3 rag.py ask data/sample.sqlite3 "최중증 통합돌봄서비스는 어디에서 신청하나요?"
python3 rag.py ask data/sample.sqlite3 "공주 시설 빈자리가 있나요?" --region gongju
```

의미 검색은 Python 3.12 가상환경을 권장한다. 첫 실행에 Hugging Face에서 모델 가중치를 다운로드하고, 임베딩과 리랭킹 추론은 로컬에서 수행한다.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-rag.txt
.venv/bin/python rag.py index data/seed-corpus.json data/semantic.sqlite3 --semantic
.venv/bin/python rag.py ask data/semantic.sqlite3 "부모가 세상을 떠난 경우 남은 가족이 받을 수 있는 연금은?" --semantic
```

JSON 응답의 `answer`에는 인용 가능한 단락, `related_evidence`에는 그래프로 연결된 보조 자료와 관계 근거가 들어간다. 답변 후보가 없으면 `insufficient_evidence`를 반환한다. 앱에서는 Python의 `rag.answer(Path(...), question, region=..., models=...)`를 호출할 수 있다. 의미 검색을 쓸 때는 `SemanticModels`를 한 번 초기화해 재사용한다.

로컬 Ollama 서버와 모델이 준비되어 있으면 `ask`에 `--ollama 모델명`을 붙여 질문에 직접 답하는 근거만 선택하거나 답변을 보류하게 할 수 있다. 모델은 [구조화 응답](https://docs.ollama.com/capabilities/structured-outputs)으로 근거 ID만 제출하고, 앱은 허용된 ID에 연결된 검토 문장을 그대로 표시한다.

## 검색 흐름

1. 현재 확인일과 유효기간, 지정 지역으로 후보를 제한한다. 지역을 지정하면 전국 자료와 해당 지역 자료가 검색 범위에 들어간다. `--as-of YYYY-MM-DD`는 조회 기준일을 지정한다.
2. SQLite FTS5의 한국어 문자 trigram·BM25로 키워드를 검색한다. 의미 검색 모드에서는 정규화한 [BGE-M3 임베딩](https://huggingface.co/BAAI/bge-m3)의 코사인 검색 결과를 RRF로 합친다.
3. 의미 검색 모드에서는 [BGE 다국어 교차 인코더](https://huggingface.co/BAAI/bge-reranker-v2-m3)로 후보를 다시 비교한다. 점수 기준은 초기값이며 한국어 평가 질문으로 보정해야 한다.
4. 상위 직접 근거에서 검토자가 연결한 근거 관계를 한 단계 탐색한다. FAQ에서 공식 청구 안내로 이어지는 식이다. 그래프 이웃도 같은 지역·날짜 조건을 통과해야 한다. 이 구현은 근거 탐색을 위한 소규모 그래프이며, 자동 개체 추출과 전체 그래프 요약은 이후 단계다.

SQLite 벡터 검색은 작은 자료집에서 전수 비교한다. 자료 규모가 커지면 먼저 지연을 측정한 뒤 ANN 인덱스 도입 여부를 결정한다. 평가 질문은 검색 재현율, 순위, 인용 정확성, 답변 보류율을 함께 확인한다. 운영 전에는 질문에 지역과 개인별 요건이 섞인 사례, 개정 전후 사례, 검색 범위에 없는 질문을 포함해 평가한다.

### 모델 실행 프로필

관리자 화면의 **공통 답변 시스템 프롬프트**에서 새 AI 답변에 적용할 작성 지침을 검토하고 저장할 수 있다. 기본 지침은 근거가 충분한 질문에 핵심 답, 판단 기준과 그에 따른 결과, 이용자가 확인할 사항을 2~4문단으로 설명하도록 한다. 클라우드 AI와 로컬 Ollama가 같은 작성 지침을 사용한다. 클라우드에는 전송 승인된 공개 근거만 보내고 온도는 0으로 유지한다. 서버는 각 문단의 출처와 근거 문장 번호를 확인하고 근거에서 확인할 수 없는 수치를 거른다. 검색 기록에는 당시의 답변과 인용, 프롬프트 버전이 보관된다. [기본 작성 지침](prompts/care-explanation-v4.txt) · [근거·인용 규칙](prompts/care-summary-v4.txt)

| 프로필 | 답변 모델 |
| --- | --- |
| `test` | 클라우드 AI 테스트 프로필 |
| `implementation` | 클라우드 AI 구현 검증 프로필, 테스트 프로필과 같은 `temperature: 0` 보완 모델 |
| `local` | `--ollama 모델명`으로 선택하는 로컬 LLM |
| `evidence` | 외부 호출 없이 검색·관계 탐색 결과 출력 |

`serve --answer-profile test`로 테스트 프로필을 실행한다. 키는 서버 설정에서 읽는다. 웹과 모바일은 사용자가 보완을 선택했을 때 요청별로 `allow_external_model: true`를 보낸다. 클라우드 요청은 [전송 승인 목록](data/cloud-public-evidence.json)과 내용 리비전이 일치하는 공개 자료의 제목과 문장만 담는다. 질문·조회 기준일·계정·개인 메모리는 로컬에서 처리하고, 새 자료나 바뀐 리비전은 별도로 검토해 승인할 때까지 로컬 검색에만 사용한다.

## 자료 적재

웹 서버의 기본 자료집은 [광명·공주 지역 공식 자료집](data/regional-care-corpus.json)이다. CLI 예제의 `seed-corpus.json`은 검색 동작 확인용 샘플 3건이다. 현재 공석과 실제 대기기간은 시설 확인이 필요한 항목으로 다룬다. 정식 수집 절차는 [데이터 수집 계획](data/collection-plan.md)에 따른다.

- `passages`에 독립적으로 인용 가능한 조문, 정책 섹션 또는 FAQ 문항을 한 건씩 넣는다. 공식 원문 URL, 인용 위치, 기관, 자료 유형, 적용 지역, 확인일, 확인 가능한 적용 시작일·종료일을 함께 넣는다. `reviewed: true`인 것만 색인된다.
- `relations`에는 검토한 문서 관계의 양쪽 ID, 유형, 관계를 확인할 원문 위치를 기록한다. 지원 유형은 `legal_basis`, `application`, `explains`, `local_implementation`이다.
- 스냅샷 갱신은 새 DB 파일을 만들고 검증한 후 앱에서 사용할 경로를 바꾸는 방식이다. 생성된 SQLite DB는 Git에서 제외한다.

```bash
python3 -m unittest discover -s tests -v
```

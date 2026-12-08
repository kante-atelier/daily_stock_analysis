# 한국 변화 보고서 (1단계)

매일 18:00(한국 시간)에 관심 종목마다 "어제와 달라진 사실"을 출처와 함께 텔레그램으로 보내는 기능입니다. 이 포크에만 있는 기능이며, 기존 DSA 분석 흐름과 따로 동작합니다.

- 실행 파일: `scripts/kr_change_report.py`
- 코드: `src/change_report/`
- 예약 실행: `.github/workflows/01-kr-change-report.yml` (월~금 18:00 KST, 휴장일은 자동으로 건너뜀)
- 투자 권유가 아니라 사실 정리 자료이며, 자동 매매는 하지 않습니다.

## 보고서에 담기는 것

| 항목 | 출처 | 필요한 키 |
| --- | --- | --- |
| 정규장 종가·등락률·거래량, 코스피 | FinanceDataReader(네이버 금융 일별 시세), 실패 시 yfinance | 없음 |
| 새 공시·정정공시(증자, 자사주, 잠정실적 등 분류) | 금융감독원 OpenDART | `DART_API_KEY` |
| 거래정지·관리종목·투자경고·투자위험 | KRX KIND 공개 목록 | 없음 |
| 기준금리·원/달러 환율·국고채 3년 | 한국은행 ECOS | `ECOS_API_KEY` |
| 분석·독립 검토·(조건부) 토론 | Claude | `ANTHROPIC_API_KEY` |
| 발송 | 텔레그램(본인 채팅방만) | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` |

아직 없는 것: 투자자별 수급·공매도·신용(2단계, KIS 계좌 필요), 시장 컨센서스(무료 합법 경로 없음), 배당·권리 일정(다음 작업), 사후 채점(기록은 첫날부터 쌓임). 이런 항목은 보고서의 "자료 상태"에 "미지원"으로 표시되며 0이나 "변화 없음"으로 취급하지 않습니다.

## 지키는 규칙

1. **숫자는 프로그램이 넣습니다.** AI는 `{E7}`처럼 근거 카드 번호만 쓰고, 값·부호·단위는 코드가 카드에서 넣습니다. AI가 숫자를 직접 쓴 문장은 삭제됩니다.
2. **코드가 출처를 검사합니다.** 없는 카드, 다른 회사의 카드, 방향(올랐다/내렸다)이 카드 값과 반대인 문장, 정보 마감 뒤의 자료를 쓴 문장은 삭제됩니다.
3. **핵심 근거가 탈락하면 판정을 낮춥니다.** 강세·약세 판정의 핵심 카드가 모두 탈락하면 "보류", 일부만 탈락하면 확신도를 한 단계 낮춥니다. 시세를 확인하지 못했거나 거래정지·시장경보 종목이면 "보류"입니다.
4. **기본은 분석 1회 + 독립 검토 1회입니다.** 검토 담당은 분석 결론을 보지 못합니다. 중요한 공시가 있거나, 분석과 검토가 정반대이거나, 판정이 전날과 뒤집힌 날에만 강세·약세 토론(2라운드)과 상위 모델의 최종 판단이 열립니다.
5. **방송 의견은 판정이 기록된 뒤에만 붙습니다.** 유튜브 기능(PR #1)이 병합되면 "참고: 방송 의견" 칸에만 표시되고 판정에는 쓰이지 않습니다.
6. **판정은 첫날부터 기록됩니다.** 근거 카드, 판정, 정보 마감 시각, 실제 발송 시각, 역할별 토큰 사용량이 `verdicts/연도.jsonl`에 한 줄씩 쌓입니다. 줄마다 앞줄의 해시가 들어 있어 나중에 고치면 `--verify-log`로 드러납니다.
7. **18:00 보고서는 "정규장 종가 기준"입니다.** KRX 애프터마켓(16~20시)은 반영되지 않았다고 보고서에 적습니다.

## 설정 방법 (GitHub Actions)

키는 채팅이나 코드에 적지 말고 GitHub 저장소의 Secrets에만 넣습니다.

1. 포크 저장소(`kante-atelier/daily_stock_analysis`) → **Settings** → **Secrets and variables** → **Actions** → **New repository secret**
2. 아래 이름으로 하나씩 추가합니다.

| Secret 이름 | 받는 곳 |
| --- | --- |
| `DART_API_KEY` | https://opendart.fss.or.kr → 인증키 신청/관리 → 인증키 신청 (이메일 인증 후 바로 발급) |
| `ECOS_API_KEY` | https://ecos.bok.or.kr/api/ → 인증키 신청 (회원가입 필요) |
| `ANTHROPIC_API_KEY` | https://platform.claude.com → API Keys → Create Key (결제 수단 등록 필요) |
| `TELEGRAM_BOT_TOKEN` | 텔레그램에서 `@BotFather`에게 `/newbot` → 받은 토큰 |
| `TELEGRAM_CHAT_ID` | 만든 봇에게 아무 말이나 보낸 뒤 `@userinfobot`에게 말을 걸어 받은 숫자 ID |

3. 저장소 **Actions** 탭에서 워크플로 사용을 허용합니다(포크는 처음에 꺼져 있습니다).
4. **Actions** → **KR change report (18:00 KST)** → **Run workflow** 로 시험 실행합니다. `dry_run`을 켜면 텔레그램 발송 없이 실행 기록에서만 결과를 볼 수 있고, `no_ai`를 켜면 AI 비용 없이 자료 수집만 확인합니다.

키가 일부만 있어도 동작합니다. 없는 키의 자료는 "권한 없음"으로 표시되고, `ANTHROPIC_API_KEY`가 없으면 사실 목록만 보내며 판정은 "보류"입니다.

판정 기록과 실행 상태는 같은 저장소의 `change-report-data` 브랜치에 저장됩니다. 저장소가 공개라면 이 브랜치도 공개입니다(API 키는 들어가지 않습니다).

## 바꿀 수 있는 설정

저장소 **Settings** → **Secrets and variables** → **Actions** → **Variables** 탭(또는 로컬 `.env`)에 넣습니다.

| 이름 | 기본값 | 뜻 |
| --- | --- | --- |
| `CHANGE_REPORT_KR_WATCHLIST` | 삼성전자·SK하이닉스·GS·S-Oil·한화에어로스페이스 | `코드:이름`을 쉼표로 구분 |
| `CHANGE_REPORT_ANALYSIS_MODEL` | `claude-sonnet-5-5` | 매일 분석 모델. 더 높은 모델로 바꾸려면 이 값만 수정 |
| `CHANGE_REPORT_REVIEW_MODEL` | 분석 모델과 동일 | 독립 검토 모델 |
| `CHANGE_REPORT_DEBATE_MODEL` | 분석 모델과 동일 | 강세·약세 토론 모델 |
| `CHANGE_REPORT_JUDGE_MODEL` | `claude-opus-5-5` | 토론이 열린 종목의 최종 판단 모델 |
| `CHANGE_REPORT_DEBATE_MODE` | `conditional` | `off` / `conditional`(중요한 날만) / `all`(전 종목) |
| `CHANGE_REPORT_MAX_DEBATES_PER_DAY` | `1` | `conditional`일 때 하루 토론 종목 수 상한 |
| `CHANGE_REPORT_DATA_DIR` | `data/change_report` | 판정 기록·상태 저장 위치 |

## 로컬 실행

```bash
pip install -r requirements-change-report.txt
python scripts/kr_change_report.py --dry-run --no-ai   # 자료 수집만 확인 (비용 없음)
python scripts/kr_change_report.py --dry-run           # AI 포함 미리보기 (발송·기록 없음)
python scripts/kr_change_report.py --force             # 지금 실행해 텔레그램으로 발송
python scripts/kr_change_report.py --verify-log        # 판정 기록이 수정되지 않았는지 확인
```

## 시장 추가 (미국 등)

시장별 차이는 `src/change_report/markets.py`의 `MarketSpec`(시간대, 통화, 거래일 달력, 공급자 목록)과 `src/change_report/providers/`에만 있습니다. 미국을 붙일 때는 미국 공급자를 만들고 `register_market("US", builder)`로 등록하면 되고, 분석·출처 검사·보고서·기록 코드는 그대로 씁니다.

공급자는 주제(시세, 공시, 수급 …)마다 "제공 / 없음"을 신고하고, 결과는 여섯 가지 상태 중 하나입니다: 정상 조회, 사건 없음, 미지원, 아직 미공표, 권한 없음, 조회 실패. 뒤의 네 가지는 0이나 중립으로 바꾸지 않습니다. 예비 공급자는 뜻이 같은 값(통화·단위·수정주가 기준)을 주는 경우에만 대신 쓰입니다.

## 알려진 한계

- KIND 목록 조회는 공식 API가 아니라 공개 화면을 읽는 방식이라 화면이 바뀌면 "조회 실패"가 됩니다. 이때는 "사건 없음"으로 보지 않고 확신도를 "낮음"으로 제한합니다.
- OpenDART 목록에는 공시 시각이 없어 접수일만 기록합니다.
- 공시는 제목·분류·링크만 AI에 전달합니다(본문 요약은 다음 단계).
- GitHub 예약 실행은 붐비면 늦어질 수 있어, 실제 정보 마감 시각과 발송 시각을 기록합니다.

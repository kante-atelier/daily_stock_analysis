# 멀린 테크놀로지 (신호 검증소)

멀린이 쓰는 가격 기법을 과거 자료로 먼저 시험하고, 통과한 것만 쓰고, 안 통하게 되면 끄는 장치입니다. AI를 부르지 않고 아무것도 발송하지 않습니다. 코드는 `src/change_report/signal_lab/`, 실행은 `scripts/merlin_signal_lab.py`입니다.

## 순서

```bash
python scripts/merlin_signal_lab.py fetch      # 코스피 시가총액 상위 200종목 + 관심종목, 10년 일별 가격
python scripts/merlin_signal_lab.py audit      # 가격 표의 결함 찾기 -> audit.json
python scripts/merlin_signal_lab.py backtest   # 기법 시험 -> base_rates.json
python scripts/merlin_signal_lab.py daily      # 오늘 전 종목에서 켜진 기법 기록, 실전 성적 -> live.json
python scripts/merlin_signal_lab.py pages --out <볼트>/해적단/wiki/_generated
```

파일은 모두 `<CHANGE_REPORT_DATA_DIR>/signal_lab/` 아래에 생깁니다(`/data/`는 git 제외). `fetch`는 한국 사이트에 접속하므로 맥북 본체에서만 됩니다.

## 기법 장부

`signal_lab/techniques.json`이 정본입니다. 기법마다 정의, 가설, 예상 방향, 값, 버전을 **시험하기 전에** 적습니다. 값을 바꾸면 `version`을 올립니다. 비용, 매매 문턱, 채택·폐기 기준, 비중 규칙도 이 파일의 `rules`에 있습니다.

## 시험 방법

- 기법이 켜진 날의 다음 거래일 시가에 사서 N거래일째 종가에 판 것으로 계산합니다(예측 원장의 채점 구간과 같음). N은 1·5·20.
- 같은 날 같은 기간 전체 종목의 평균 수익과 비교합니다. 시장이 오른 덕을 기법의 공으로 치지 않습니다.
- 같은 날 켜진 종목들은 함께 움직이므로 건수가 아니라 날짜 단위로 통계를 내고, 겹치는 기간만큼 깎습니다.
- 기간을 앞 70%(찾는 기간)와 뒤 30%(확인 기간)로 나눕니다. 양쪽 모두에서 가설 방향으로 시장을 이기고, 확인 기간 t값 2 이상, 확인 기간 100건 이상이면 `adopted`입니다.
- 방향이 같은 두 기법이 같은 날 겹친 경우도 시험합니다. 가설을 먼저 적지 않은 조합이라 t값 3 이상을 요구합니다.
- 채택한 기법도 등록일 뒤 최근 100건이 시장을 못 이기면 `retired`입니다.

## 종목 간 순위 기법 (논문에서 확인된 이상 현상)

`cross_section: true`인 기법은 한 종목의 모양이 아니라 그날 전체 종목 안에서의 순위로 고릅니다. 매달(1주 반전은 매주) 마지막 거래일에 측정값 상위 또는 하위 20%를 고르고, 순위를 매긴 종목이 50개 미만인 날은 고르지 않습니다. 12-1개월 모멘텀, 1개월·1주 반전, 저변동성·고변동성, 52주 신고가 근접, 복권형 종목(최근 하루 최대 상승)이 있습니다. 실적 발표 뒤 주가 표류는 실적 자료가 필요해 `needs_other_data`에 적어 두었습니다.

겹치는 기간 할인은 실제 간격으로 셉니다. 날짜 간격이 `g`거래일이면 `min(1, g / N)`만큼 독립 표본으로 칩니다.

가설이 많으면 운으로 통과하는 칸이 생깁니다. `expected_lucky_adoptions`는 효과가 전혀 없을 때 채택될 칸 수의 대략값입니다.

## 비용과 매매 문턱

코스피 매도 세금 0.20%, 수수료 한쪽 0.015%, 호가 차이 한쪽 0.05%로 왕복 0.33%를 가정합니다. 수수료와 호가 차이는 가정값이니 실제 값으로 바꾸십시오. 매매 의견은 시험된 우위가 왕복 비용의 2배(0.66%)를 넘을 때만 낼 가치가 있다고 봅니다(`costs.worth_trading`).

## 신호별 성적과 비중

`scoreboard.sources`는 원장의 판정 프로그램, AI 의견, 방송 추천, 그림자 규칙을 같은 잣대(5·20거래일, 따랐을 때의 수익, 첫 표본만)로 채점합니다. `scoreboard.calibration`은 AI 의견의 확신 등급별 실제 적중률을, `scoreboard.weights`는 등급별 비중(켈리 공식의 절반, 상한 25%)을 냅니다. 등급마다 30건이 쌓이기 전에는 높음 3 : 보통 2 : 낮음 1입니다.

## AI 의견과 수첩에 넘길 것 (연결은 아직)

- `daily.firing(frames, trade_date, registry)`: 오늘 종목별로 켜진 기법.
- `daily.base_rate_lines(code, names, results, registry, live)`: AI 의견 지시문에 넣을 과거 기록 줄.
- `daily.note_line(code, names, direction, results, registry)`: 수첩에 실을 한 줄(의견 방향과 같은 채택 기법 중 가장 강한 것).
- `costs.worth_trading(edge_pct, rules)`: 매매 의견을 낼지.

## 알려진 한계

- 종목 목록은 오늘 기준이라 상장폐지된 종목이 빠집니다(생존 편향). 같은 종목군과 비교하므로 시장 대비 값에서는 대부분 상쇄되지만 전부는 아닙니다.
- FinanceDataReader 종목 값은 대체거래소 개장 뒤로는 KRX+NXT 통합 값입니다. 정규장 값과 다를 수 있습니다.
- 일별 자료뿐이라 장중 움직임은 보지 못합니다. 다음 날 시가에 살 수 있다고 가정합니다.
- AI 의견 자체는 과거로 시험할 수 없습니다. 과거 시험은 여기 있는 가격 규칙에만 해당합니다.

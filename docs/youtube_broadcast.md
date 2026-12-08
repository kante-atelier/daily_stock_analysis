# 유튜브 주식 방송 분석 (방송 의견 참고)

이 포크에만 있는 기능입니다. 지정한 유튜브 채널에 **오늘 새로 올라온 공개 영상**을 찾아서,
영상 주소를 Gemini에 그대로 넘겨 분석합니다. 자막이 없어도 되고, 음성과 화면(차트)을 같이 봅니다.

## 무엇을 뽑아내나요

- 방송에서 언급한 종목, 종목코드(알 수 있을 때)
- 출연자의 견해: 긍정(매수 관점) / 부정(매도 관점) / 중립, 그리고 그 근거
- 화면에 나온 차트·자료 설명
- 시장 전반 전망, 핵심 요점

결과는 종목별 분석에 **"방송 의견 (참고)"** 블록으로 붙습니다. 검증된 사실이 아니라
출연자 의견이라는 점을 AI에게 함께 알려 줍니다. 오늘 방송에서 그 종목을 직접 언급하지 않았으면
시장 전반 전망만 붙습니다.

## 동작 순서

1. `YOUTUBE_CHANNELS`의 채널마다 유튜브 채널 RSS(키 필요 없음)에서 최근 영상 목록을 가져옵니다.
2. 최근 `YOUTUBE_LOOKBACK_HOURS`(기본 24시간) 안에 올라온 영상만 고릅니다. 쇼츠는 제외합니다.
3. 영상 페이지에서 길이와 상태를 확인해 **지금 라이브 중 / 예정된 라이브 / 멤버십 전용 / 비공개 / 일부 공개** 영상은 건너뜁니다.
   (끝난 라이브의 다시보기는 분석합니다.)
4. Gemini `generateContent`에 유튜브 주소를 넘깁니다. 토큰을 아끼려고 화면 해상도는 낮게,
   화면 캡처는 5초에 1장(`YOUTUBE_VIDEO_FPS=0.2`), 영상은 앞 60분까지만(`YOUTUBE_MAX_VIDEO_MINUTES`) 봅니다.
5. 결과는 `data/youtube_broadcast/날짜.json`에 저장되어 같은 날 다시 분석하지 않습니다.

## 무료 등급 한도와 안전장치

- Gemini 무료 등급은 **하루 유튜브 영상 8시간**까지, **공개 영상만** 됩니다. 이 기능은 아직 미리보기(preview)라 바뀔 수 있습니다.
- `YOUTUBE_DAILY_MINUTES_CAP`(기본 240분, 최대 480분)에 닿으면 그날은 더 분석하지 않습니다.
- `YOUTUBE_MAX_VIDEOS_PER_DAY`(기본 10개)도 함께 적용됩니다.
- 어떤 오류가 나도 종목 분석 자체는 멈추지 않고, 방송 의견만 빠집니다.

## 켜는 방법

### 맥북에서

`.env` 파일에 아래를 넣습니다. (`GEMINI_API_KEY`는 이미 있으면 그대로 둡니다.)

```
YOUTUBE_ANALYSIS_ENABLED=true
YOUTUBE_CHANNELS=@채널핸들1,@채널핸들2
```

방송 요약만 따로 보고 싶으면:

```
python scripts/youtube_broadcast_digest.py --dry-run   # 어떤 영상을 볼지 목록만
python scripts/youtube_broadcast_digest.py             # 실제 분석, 결과를 화면과 파일로
python scripts/youtube_broadcast_digest.py --notify    # 설정된 알림 채널로도 보내기
```

평소처럼 `python main.py`를 실행하면 종목 분석 전에 방송을 먼저 분석해서 각 종목에 붙입니다.

### GitHub Actions에서

저장소 **Settings → Secrets and variables → Actions**에서

- Secrets: `GEMINI_API_KEY` (이미 있으면 그대로)
- Variables: `YOUTUBE_ANALYSIS_ENABLED` = `true`, `YOUTUBE_CHANNELS` = `@채널핸들1,@채널핸들2`

방송 요약 파일은 실행 결과(Artifacts)의 `data/youtube_broadcast/`에 함께 올라갑니다.

## 설정 목록

| 이름 | 기본값 | 설명 |
| --- | --- | --- |
| `YOUTUBE_ANALYSIS_ENABLED` | `false` | 기능 켜기 |
| `YOUTUBE_CHANNELS` | (없음) | 쉼표로 구분한 `@핸들`, 채널 ID(`UC...`), 채널 주소 |
| `YOUTUBE_GEMINI_API_KEY` | `GEMINI_API_KEY` 사용 | 따로 쓸 키가 있을 때만 |
| `YOUTUBE_GEMINI_MODEL` | `gemini-flash-latest` | 영상 분석에 쓸 Gemini 모델 |
| `YOUTUBE_LOOKBACK_HOURS` | `24` | 최근 몇 시간 영상을 볼지 |
| `YOUTUBE_MAX_VIDEOS_PER_DAY` | `10` | 하루 최대 분석 영상 수 |
| `YOUTUBE_DAILY_MINUTES_CAP` | `240` | 하루 최대 분석 분량(분), 최대 480 |
| `YOUTUBE_MAX_VIDEO_MINUTES` | `60` | 영상 1개당 앞에서부터 분석할 분량(분) |
| `YOUTUBE_MIN_VIDEO_SECONDS` | `120` | 이보다 짧은 영상은 건너뜀 |
| `YOUTUBE_VIDEO_FPS` | `0.2` | 초당 화면 캡처 수 (0.01~1) |
| `YOUTUBE_TIMEZONE` | `Asia/Seoul` | "오늘" 기준 시간대 |
| `YOUTUBE_CACHE_DIR` | `./data/youtube_broadcast` | 결과 저장 폴더 |

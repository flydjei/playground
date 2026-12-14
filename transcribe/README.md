# transcribe

Google [Gemini Transcribe 1](https://aistudio.google.com/docs/transcribe)(`gemini-transcribe-1`)로
m4a · mp3 오디오를 한국어 텍스트로 전사하는 파이썬 스크립트.

- 오디오를 나누지 않고 한 번에 보낸다 (모델 한도: 요청 하나에 8시간, 파일 2GB).
- 사용자 어휘 사전을 Gemini 의 `custom_vocabulary` 로 넘긴다.
- 화자 분리 · 타임스탬프 없이 본문만 저장한다.
- 서버에 남기지 않는다: 전사 요청은 `store: false` 로 보내고, 업로드한 오디오는 끝나면 바로 삭제한다.

## 준비

- Python 3.9 이상 (추가 패키지 설치 불필요, 표준 라이브러리만 사용)
- ffmpeg 불필요

```bash
cp config.example.json config.json   # api_key 입력
```

## 실행

```bash
python transcribe.py 회의록.m4a
```

터미널에는 진행 단계(준비 → 업로드 → 전사 → 저장)만 표시된다.
업로드 진행률과 전사 경과 시간은 한 줄에서 갱신되고, 끝나면 지워진다.

```
[1/4] 준비: 회의록.m4a (58.3MB)
  · 모델: gemini-transcribe-1, 모드: verbatim, 언어: ko-KR, 어휘 사전: 5개, 요청: 동기(서버 저장 안 함)
[2/4] 오디오 업로드 중…
  · 업로드 완료 (00:03)
[3/4] 전사 중…
  · 전사 완료 (00:15, 14719자)
  · 사용량: 오디오 약 38:27, 입력 57,676 / 출력 7,216 토큰, 약 $0.13
[4/4] 결과 저장 중…
완료: /path/to/회의록_transcribe_20261213_154210381.txt
```

결과는 오디오와 같은 폴더에 `{원본파일명}_transcribe_{YYYYMMDD}_{hhmmss+밀리초}.txt` 로 저장된다.
업로드한 오디오는 전사가 끝나면 서버에서 바로 삭제한다 (실패해도 48시간 뒤 자동 삭제).
사용량의 비용은 유료 등급 공식 가격(입력 $1.25 · 출력 $7.50 / 100만 토큰)으로 계산한 추정치다.

## config.json

| 키 | 필수 | 설명 |
| --- | --- | --- |
| `api_key` | ✔ | Google AI Studio API 키 |
| `model` | ✔ | 모델명 (`gemini-transcribe-1`) |
| `base_url` | ✔ | `https://generativelanguage.googleapis.com/v1beta` |
| `mode` | | `verbatim`(기본, 들리는 그대로) 또는 `smart`(군말 제거 · 문장 정리 · 목록 서식) |
| `background` | | `false`(기본) 또는 `true` — 아래 설명 참고 |
| `transcribe_timeout_seconds` | | 동기 전사 요청의 응답 대기 한도(초), 기본 1200 (20분) |
| `timeout_seconds` | | 그 밖의 HTTP 요청(업로드 등) 응답 대기 한도(초), 기본 300 |
| `poll_interval_seconds` | | 파일 처리 · background 전사 상태 확인 간격(초), 기본 5 |
| `max_retries` | | 429 · 5xx · 연결 오류 재시도 횟수, 기본 5 |

`smart` 모드는 voice editing 이 기본으로 켜져 있어, 녹음 속 "이렇게 바꿔" 같은 말을
편집 명령으로 처리할 수 있다. 회의 녹음에는 `verbatim` 을 권장한다.

### background

| | `false` (기본) | `true` |
| --- | --- | --- |
| 방식 | 요청 한 번에 결과를 기다려 받음 | 서버가 뒤에서 처리, 스크립트가 진행 상태를 확인 |
| 서버 저장 | `store: false` — **저장 안 됨** | 저장 필요 → 결과를 받은 직후(중단 시에도) 삭제 |
| 긴 녹음 | 응답 대기 중 연결이 끊기면 실패 | 안정적 |

38분 녹음이 약 15초 걸리므로 보통은 `false` 로 충분하다.
`transcribe_timeout_seconds` 안에 응답이 오지 않으면 그 한도를 늘리거나 `true` 로 바꾼다.

## vocabulary.txt

인식 품질을 높이기 위한 사용자 어휘 사전. 없으면 생략된다.

- 단어는 **줄바꿈** 또는 **쉼표(,)** 로 구분하고, 두 방식을 섞어 써도 된다.
- 최대 1,000개 (넘으면 앞의 1,000개만 사용).
- `#` 으로 시작하는 줄은 주석으로 무시한다.
- 흔한 단어보다 약어 · 제품명 · 고유명사처럼 틀리기 쉬운 용어를 넣는 게 효과적이다.

```text
NIMS
K8s
가비아, 하이웍스
```

## 문제가 생겼을 때

- 응답에서 전사 텍스트를 찾지 못하면, 받은 응답 원문을
  `{원본파일명}_transcribe_..._response.json` 으로 저장하고 멈춘다.
- 429(요청 한도 초과) · 5xx · 연결 오류는 자동으로 다시 시도한다.

# transcribe

Google AI Studio(OpenAI 호환 엔드포인트)로 m4a · mp3 오디오를 한국어 텍스트로 전사하는 파이썬 스크립트.

## 준비

- Python 3.9 이상 (추가 패키지 설치 불필요, 표준 라이브러리만 사용)
- ffmpeg / ffprobe 가 PATH 에 있어야 함 (macOS: `brew install ffmpeg`)

```bash
cp config.example.json config.json   # api_key 입력
```

## 실행

```bash
python transcribe.py 회의록.m4a
```

터미널에는 진행 단계(준비 → 분석 → 분할 → 전사 → 저장)만 표시되고, 전사 결과는 오디오와 같은 폴더에
`transcribe_{YYYYMMDD}_{hhmmss+밀리초}.txt` 로 저장된다. (예: `transcribe_20261210_093156085.txt`)

## config.json

| 키 | 필수 | 설명 |
| --- | --- | --- |
| `api_key` | ✔ | Google AI Studio API 키 |
| `model` | ✔ | 모델명 (`gemini-3.5-transcribe`) |
| `base_url` | ✔ | `https://generativelanguage.googleapis.com/v1beta/openai` |
| `chunk_min_seconds` | | 조각 길이 하한(초), 기본 300 (5분) |
| `chunk_max_seconds` | | 조각 길이 상한(초), 기본 330 (5분 30초) — 이 두 값 사이에서 가장 조용한 지점을 찾아 자른다 |
| `request_interval_seconds` | | 요청 간 최소 간격(초), 기본 60 — TPM 10K 대응 |
| `api_mode` | | `chat`(기본, chat/completions + input_audio) 또는 `transcriptions`(audio/transcriptions) |
| `max_retries` | | 429 · 5xx · 연결 오류 재시도 횟수, 기본 5 |
| `timeout_seconds` | | 요청 한 건의 응답 대기 한도(초), 기본 300 |

## vocabulary.txt

인식 품질을 높이기 위한 사용자 어휘 사전. 없으면 생략된다.

- 단어는 **줄바꿈** 또는 **쉼표(,)** 로 구분하고, 두 방식을 섞어 써도 된다.
- **`표기(발음)`** 으로 쓰면 그 발음이 들릴 때 표기로 적도록 지시한다. 결과에 괄호는 남지 않는다.
- 발음이 여럿이면 괄호 안에서 `/` 로 나눈다.
- 괄호 없이 쓴 단어는 "이런 용어가 나올 수 있다"는 힌트로만 쓰인다.
- `#` 으로 시작하는 줄은 주석으로 무시한다.

```text
# 영문 약어·외래어는 발음을 함께 적는 것이 좋다
NIMS(님스)
K8s(케이에잇에스/쿠버네티스)
# 소리와 표기가 같은 고유명사는 괄호 없이
가비아, 하이웍스
```

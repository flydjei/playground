# transcribe

Google AI Studio(OpenAI 호환 엔드포인트)로 m4a · mp3 오디오를 한국어 텍스트로 전사하는 파이썬 스크립트.

## 준비

```bash
pip install openai
# ffmpeg / ffprobe 가 PATH 에 있어야 함 (macOS: brew install ffmpeg)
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
| `chunk_seconds` | | 분할 길이(초), 기본 360 (6분) |
| `request_interval_seconds` | | 요청 간 최소 간격(초), 기본 60 — TPM 10K 대응 |
| `api_mode` | | `chat`(기본, chat/completions + input_audio) 또는 `transcriptions`(audio/transcriptions) |
| `max_retries` | | 429 · 5xx · 연결 오류 재시도 횟수, 기본 5 |

## vocabulary.json

인식 품질을 높이기 위한 사용자 어휘 사전. 없으면 생략된다.

```json
{
  "words": [
    "가비아",
    { "word": "IDC", "description": "인터넷 데이터 센터" }
  ]
}
```

문자열 목록(`["가비아", "IDC"]`)만 써도 된다.

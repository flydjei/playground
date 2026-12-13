#!/usr/bin/env python3
"""
Gemini Transcribe 1(gemini-transcribe-1)로 오디오 파일(m4a, mp3)을 한국어 텍스트로 전사한다.

사용법:
    python transcribe.py <오디오파일>

- config.json     : API 키 · 모델명 · 엔드포인트 · 모드 (이 파일과 같은 폴더)
- vocabulary.txt  : 사용자 어휘 사전 — 단어를 줄바꿈 또는 쉼표로 구분 (같은 폴더, 없으면 생략)
- 결과는 오디오 파일과 같은 폴더에
  {원본파일명}_transcribe_{YYYYMMDD}_{hhmmss+밀리초}.txt 로 저장한다.

흐름: Files API 로 오디오 업로드 → Interactions API 로 전사 요청(background) →
완료될 때까지 상태 확인 → 결과 저장 → 업로드한 파일 삭제.
표준 라이브러리만 사용한다 (추가 패키지 설치 불필요).
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = SCRIPT_DIR / "config.json"
VOCAB_PATH = SCRIPT_DIR / "vocabulary.txt"

MIME_TYPES = {".m4a": "audio/m4a", ".mp3": "audio/mp3"}
LANGUAGE_CODES = ["ko-KR"]         # 인식 언어는 한국어로 고정
MODES = ("verbatim", "smart")
MAX_VOCABULARY = 1000              # custom_vocabulary 최대 개수
MAX_FILE_BYTES = 2 * 1024 ** 3     # Files API 파일당 최대 2GB

# 기본값 (config.json 에서 덮어쓸 수 있음)
DEFAULT_MODE = "verbatim"
DEFAULT_TIMEOUT = 300              # HTTP 요청 한 건의 응답 대기 한도(초)
DEFAULT_POLL_INTERVAL = 5          # 전사 · 파일 처리 상태 확인 간격(초)
DEFAULT_MAX_RETRIES = 5
MIN_RATE_LIMIT_WAIT = 60           # 429 를 받으면 서버가 시간을 알려 주지 않는 한 최소 이만큼 기다림


# ---------------------------------------------------------------- 출력

def log(message: str) -> None:
    print(message, flush=True)


class StatusLine:
    """터미널의 한 줄을 계속 덮어쓰며 진행 상황을 보여 주고, 끝나면 지운다.

    터미널이 아닌 곳(파일로 리다이렉트 등)에서는 아무것도 출력하지 않는다.
    """

    def __init__(self) -> None:
        self.enabled = sys.stdout.isatty()
        self.width = 0

    def update(self, text: str) -> None:
        if not self.enabled:
            return
        # 한글은 두 칸을 차지하므로 넉넉히 계산해, 이전 글자가 남지 않게 공백으로 덮는다
        self.width = max(self.width, sum(2 if ord(c) > 0x2E80 else 1 for c in text))
        sys.stdout.write("\r" + text.ljust(self.width))
        sys.stdout.flush()

    def clear(self) -> None:
        if self.enabled and self.width:
            sys.stdout.write("\r" + " " * self.width + "\r")
            sys.stdout.flush()
            self.width = 0


def _mmss(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:d}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60:02d}:{s % 60:02d}"


def _size(num_bytes: float) -> str:
    return f"{num_bytes / 1024 ** 2:.1f}MB"


class TranscribeError(Exception):
    """더 진행할 수 없는 오류."""


# ---------------------------------------------------------------- 설정 / 사전

def load_config() -> dict:
    if not CONFIG_PATH.exists():
        raise TranscribeError(f"설정 파일이 없습니다: {CONFIG_PATH}")
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise TranscribeError(f"config.json 형식 오류: {e}") from None

    missing = [k for k in ("api_key", "model", "base_url") if not cfg.get(k)]
    if missing:
        raise TranscribeError(f"config.json 에 다음 값이 필요합니다: {', '.join(missing)}")

    base = cfg["base_url"].rstrip("/")
    if base.endswith("/openai"):
        # 이전 버전(OpenAI 호환 엔드포인트) 설정을 그대로 써도 동작하도록
        base = base[: -len("/openai")]
        log(f"  · 참고: base_url 의 '/openai' 는 더 이상 쓰지 않습니다 → {base}")
    cfg["base_url"] = base

    mode = cfg.get("mode", DEFAULT_MODE)
    if mode not in MODES:
        raise TranscribeError(f"config.json: mode 는 {' 또는 '.join(MODES)} 이어야 합니다 (현재: {mode})")
    cfg["mode"] = mode
    return cfg


def load_vocabulary() -> list[str]:
    """vocabulary.txt 를 읽어 단어 목록을 돌려준다.

    - 단어는 줄바꿈 또는 쉼표(,)로 구분한다.
    - 빈 칸과 중복은 무시하고, '#' 으로 시작하는 줄은 주석으로 건너뛴다.
    - 최대 1,000개까지만 사용한다.
    """
    if not VOCAB_PATH.exists():
        return []
    # utf-8-sig: 메모장 등이 붙이는 BOM 도 처리
    text = VOCAB_PATH.read_text(encoding="utf-8-sig").replace("，", ",")

    words: list[str] = []
    for line in text.splitlines():
        if line.strip().startswith("#"):
            continue
        for word in line.split(","):
            word = word.strip()
            if word and word not in words:
                words.append(word)

    if len(words) > MAX_VOCABULARY:
        log(f"  · 경고: 어휘 사전이 {len(words)}개라 앞의 {MAX_VOCABULARY}개만 사용합니다.")
        words = words[:MAX_VOCABULARY]
    return words


# ---------------------------------------------------------------- HTTP

class ApiError(Exception):
    """HTTP 오류 응답. status 가 None 이면 연결 · 시간 초과 오류."""

    def __init__(self, status: int | None, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after


class Api:
    def __init__(self, cfg: dict):
        self.api_key = cfg["api_key"]
        self.base_url = cfg["base_url"]
        self.timeout = float(cfg.get("timeout_seconds", DEFAULT_TIMEOUT))
        self.max_retries = int(cfg.get("max_retries", DEFAULT_MAX_RETRIES))

    # ---- 저수준 요청

    def _send(self, method: str, url: str, body=None, headers: dict | None = None,
              want_headers: bool = False):
        req = urllib.request.Request(url, data=body, method=method, headers={
            "x-goog-api-key": self.api_key,
            **(headers or {}),
        })
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as res:
                raw = res.read()
                data = json.loads(raw.decode("utf-8")) if raw.strip() else {}
                return (data, res.headers) if want_headers else data
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            try:
                detail = json.loads(raw)
                if isinstance(detail, list) and detail:  # [{"error": ...}] 형태도 있음
                    detail = detail[0]
                message = detail.get("error", {}).get("message") or raw
            except (ValueError, AttributeError):
                message = raw or str(e.reason)
            try:
                retry_after = float(e.headers.get("Retry-After", ""))
            except (TypeError, ValueError):
                retry_after = None
            raise ApiError(e.code, message.strip(), retry_after) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            raise ApiError(None, str(getattr(e, "reason", e))) from None
        except json.JSONDecodeError:
            raise ApiError(None, "응답을 JSON 으로 읽을 수 없습니다") from None

    def request(self, method: str, url: str, body=None, headers: dict | None = None,
                want_headers: bool = False, what: str = "요청"):
        """재시도(429 · 5xx · 연결 오류)를 포함한 요청. 그 밖의 오류는 바로 ApiError."""
        for attempt in range(1, self.max_retries + 1):
            try:
                payload = body() if callable(body) else body  # 스트림은 재시도마다 새로 연다
                return self._send(method, url, payload, headers, want_headers)
            except ApiError as e:
                if e.status == 429:
                    wait = e.retry_after if e.retry_after else MIN_RATE_LIMIT_WAIT
                    reason = "요청 한도 초과(429)"
                elif e.status is None:
                    wait, reason = min(10 * attempt, 60), f"연결 오류: {e.message}"
                elif e.status >= 500:
                    wait, reason = min(10 * attempt, 60), f"서버 오류 {e.status}"
                else:
                    raise
                if attempt == self.max_retries:
                    raise ApiError(e.status, f"{what} 실패 — {reason} (재시도 {self.max_retries}회 초과)") from None
                log(f"  · {what}: {reason}, {wait:.0f}초 후 재시도 ({attempt}/{self.max_retries})")
                time.sleep(wait)
        raise AssertionError("unreachable")

    def json_request(self, method: str, path_or_url: str, payload: dict | None = None, what: str = "요청"):
        url = path_or_url if path_or_url.startswith("http") else f"{self.base_url}/{path_or_url.lstrip('/')}"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        return self.request(method, url, body, headers, what=what)

    # ---- Files API

    def upload_url(self) -> str:
        """https://host/v1beta → https://host/upload/v1beta/files"""
        p = urllib.parse.urlsplit(self.base_url)
        return urllib.parse.urlunsplit((p.scheme, p.netloc, "/upload" + p.path + "/files", "", ""))

    def upload_file(self, path: Path, mime_type: str) -> dict:
        size = path.stat().st_size
        _, headers = self.request(
            "POST", self.upload_url(),
            json.dumps({"file": {"display_name": path.name}}, ensure_ascii=False).encode("utf-8"),
            {
                "X-Goog-Upload-Protocol": "resumable",
                "X-Goog-Upload-Command": "start",
                "X-Goog-Upload-Header-Content-Length": str(size),
                "X-Goog-Upload-Header-Content-Type": mime_type,
                "Content-Type": "application/json",
            },
            want_headers=True, what="업로드 시작",
        )
        upload_url = headers.get("X-Goog-Upload-URL")
        if not upload_url:
            raise TranscribeError("업로드 주소(X-Goog-Upload-URL)를 받지 못했습니다.")

        status = StatusLine()
        try:
            res = self.request(
                "POST", upload_url,
                lambda: ProgressReader(path, size, status),
                {
                    "Content-Length": str(size),
                    "X-Goog-Upload-Offset": "0",
                    "X-Goog-Upload-Command": "upload, finalize",
                },
                what="업로드",
            )
        finally:
            status.clear()
        file = res.get("file", res)
        if not file.get("uri") or not file.get("name"):
            raise TranscribeError(f"업로드 응답에 파일 정보가 없습니다: {str(res)[:300]}")
        return file

    def wait_file_active(self, file: dict, poll: float) -> dict:
        """업로드한 파일이 처리 중(PROCESSING)이면 ACTIVE 가 될 때까지 기다린다."""
        status = StatusLine()
        started = time.monotonic()
        try:
            while str(file.get("state", "ACTIVE")).upper() == "PROCESSING":
                status.update(f"  · 파일 처리 대기 중… {_mmss(time.monotonic() - started)}")
                time.sleep(poll)
                file = {**file, **self.json_request("GET", file["name"], what="파일 상태 확인")}
        finally:
            status.clear()
        if str(file.get("state", "ACTIVE")).upper() == "FAILED":
            raise TranscribeError(f"서버에서 파일 처리에 실패했습니다: {file.get('error', '')}")
        return file

    def delete_file(self, name: str) -> None:
        self._send("DELETE", f"{self.base_url}/{name}")


class ProgressReader:
    """업로드하는 파일을 읽으면서 진행률을 한 줄로 보여 준다 (파일 전체를 메모리에 올리지 않음)."""

    def __init__(self, path: Path, size: int, status: StatusLine):
        self.f = path.open("rb")
        self.size = size
        self.sent = 0
        self.shown = 0.0
        self.status = status

    def read(self, n: int = -1) -> bytes:
        chunk = self.f.read(n if n and n > 0 else 1024 * 1024)
        if not chunk:
            self.f.close()
            return b""
        self.sent += len(chunk)
        now = time.monotonic()
        if now - self.shown >= 0.2 or self.sent >= self.size:  # 화면 갱신은 0.2초에 한 번
            self.shown = now
            pct = self.sent / self.size * 100 if self.size else 100
            self.status.update(f"  · 업로드 중… {pct:5.1f}% ({_size(self.sent)} / {_size(self.size)})")
        return chunk


# ---------------------------------------------------------------- 전사

FINISHED = {"completed", "failed", "cancelled", "canceled", "expired", "incomplete"}


def start_transcription(api: Api, cfg: dict, file: dict, mime_type: str, vocab: list[str]) -> dict:
    transcription_config: dict = {
        "language_codes": LANGUAGE_CODES,
        "mode": {"type": cfg["mode"]},
    }
    if vocab:
        transcription_config["custom_vocabulary"] = vocab
    payload = {
        "model": cfg["model"],
        "input": [{"type": "audio", "uri": file["uri"], "mime_type": file.get("mimeType", mime_type)}],
        "generation_config": {"transcription_config": transcription_config},
        "background": True,  # 긴 녹음에서 HTTP 응답 대기 시간 초과를 피함 (공식 권장)
    }
    try:
        return api.json_request("POST", "interactions", payload, what="전사 요청")
    except ApiError as e:
        if e.status == 400 and "background" in e.message.lower():
            log("  · background 요청이 거부되어 일반 요청으로 다시 보냅니다 (끝날 때까지 응답을 기다림)")
            payload.pop("background")
            return api.json_request("POST", "interactions", payload, what="전사 요청")
        raise


def wait_transcription(api: Api, interaction: dict, poll: float) -> dict:
    """status 가 끝 상태가 될 때까지 interactions.get 으로 확인한다."""
    status = StatusLine()
    started = time.monotonic()
    try:
        while str(interaction.get("status", "completed")).lower() not in FINISHED:
            iid = interaction.get("id") or interaction.get("name")
            if not iid:
                raise TranscribeError(f"전사 요청 응답에 id 가 없습니다: {str(interaction)[:300]}")
            status.update(f"  · 전사 중… 경과 {_mmss(time.monotonic() - started)}"
                          f" (상태: {interaction.get('status')})")
            time.sleep(poll)
            path = iid if iid.startswith("interactions/") else f"interactions/{iid}"
            interaction = api.json_request("GET", path, what="진행 상태 확인")
    finally:
        status.clear()
    return interaction


def extract_text(interaction: dict) -> str | None:
    """응답에서 전사 텍스트를 꺼낸다. 찾지 못하면 None.

    문서에 나온 위치를 차례로 확인한다: output_text → steps[].content[] → outputs[].
    """
    if isinstance(interaction.get("output_text"), str):
        return interaction["output_text"].strip()

    texts: list[str] = []
    for step in interaction.get("steps") or []:
        if isinstance(step, dict) and step.get("type", "model_output") == "model_output":
            for content in step.get("content") or []:
                if isinstance(content, dict) and content.get("type") == "text":
                    texts.append(content.get("text", ""))
    if not texts:
        for out in interaction.get("outputs") or []:
            if isinstance(out, dict) and out.get("type") == "text":
                texts.append(out.get("text", ""))
    return "".join(texts).strip() if texts else None


# ---------------------------------------------------------------- main

def output_path(audio: Path, suffix: str = ".txt") -> Path:
    """{원본파일명}_transcribe_{YYYYMMDD}_{hhmmss+밀리초}{suffix}"""
    now = datetime.now()
    stamp = f"{now:%Y%m%d}_{now:%H%M%S}{now.microsecond // 1000:03d}"
    return audio.parent / f"{audio.stem}_transcribe_{stamp}{suffix}"


def run(audio: Path) -> None:
    log(f"[1/4] 준비: {audio.name} ({_size(audio.stat().st_size)})")
    cfg = load_config()
    vocab = load_vocabulary()
    poll = float(cfg.get("poll_interval_seconds", DEFAULT_POLL_INTERVAL))
    mime_type = MIME_TYPES[audio.suffix.lower()]
    log(f"  · 모델: {cfg['model']}, 모드: {cfg['mode']}, 언어: {', '.join(LANGUAGE_CODES)}, "
        f"어휘 사전: {len(vocab)}개")
    if audio.stat().st_size > MAX_FILE_BYTES:
        raise TranscribeError("파일이 2GB 를 넘어 업로드할 수 없습니다.")

    api = Api(cfg)
    file: dict | None = None
    try:
        log("[2/4] 오디오 업로드 중…")
        started = time.monotonic()
        file = api.upload_file(audio, mime_type)
        file = api.wait_file_active(file, poll)
        log(f"  · 업로드 완료 ({_mmss(time.monotonic() - started)})")

        log("[3/4] 전사 중…")
        started = time.monotonic()
        interaction = start_transcription(api, cfg, file, mime_type, vocab)
        interaction = wait_transcription(api, interaction, poll)
        state = str(interaction.get("status", "completed")).lower()
        if state != "completed":
            detail = interaction.get("error") or interaction.get("status_details") or ""
            if isinstance(detail, dict):
                detail = detail.get("message") or json.dumps(detail, ensure_ascii=False)
            raise TranscribeError(f"전사가 끝나지 못했습니다 (상태: {state}) {detail}".strip())
        text = extract_text(interaction)
        if text is None:
            dump = output_path(audio, "_response.json")
            dump.write_text(json.dumps(interaction, ensure_ascii=False, indent=2), encoding="utf-8")
            raise TranscribeError(
                f"응답에서 전사 텍스트를 찾지 못했습니다. 받은 응답을 저장했습니다: {dump}")
        log(f"  · 전사 완료 ({_mmss(time.monotonic() - started)}, {len(text)}자)")

        log("[4/4] 결과 저장 중…")
        out = output_path(audio)
        out.write_text(text + "\n", encoding="utf-8")
        log(f"완료: {out}")
    finally:
        if file and file.get("name"):
            try:
                api.delete_file(file["name"])
            except ApiError:
                log(f"  · 참고: 업로드한 파일을 지우지 못했습니다 ({file['name']}). 48시간 뒤 자동 삭제됩니다.")


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("사용법: python transcribe.py <오디오파일(m4a|mp3)>")

    audio = Path(sys.argv[1]).expanduser().resolve()
    if not audio.is_file():
        sys.exit(f"파일을 찾을 수 없습니다: {audio}")
    if audio.suffix.lower() not in MIME_TYPES:
        sys.exit(f"지원하지 않는 형식입니다: {audio.suffix} (m4a, mp3 만 지원)")

    try:
        run(audio)
    except TranscribeError as e:
        log("")
        sys.exit(f"중단: {e}")
    except ApiError as e:
        log("")
        code = f" {e.status}" if e.status else ""
        sys.exit(f"중단: API 오류{code}: {e.message}")
    except KeyboardInterrupt:
        log("")
        sys.exit("중단: 사용자가 중단함 (Ctrl+C)")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
Gemini Transcribe 1(gemini-transcribe-1)로 오디오 파일(m4a, mp3)을 한국어 텍스트로 전사한다.

사용법:
    python transcribe.py <오디오파일>

- config.json     : API 키 · 모델명 · 엔드포인트 · 모드 (이 파일과 같은 폴더)
- vocabulary.txt  : 사용자 어휘 사전 — 단어를 줄바꿈 또는 쉼표로 구분 (같은 폴더, 없으면 생략)
- 결과는 오디오 파일과 같은 폴더에
  {원본파일명}_transcribe_{YYYYMMDD}_{hhmmss+밀리초}.txt 로 저장한다.

흐름: Files API 로 오디오 업로드 → Interactions API 로 전사 요청 → 결과 저장 → 업로드한 파일 삭제.
전사 요청은 기본적으로 동기 방식 + store=false 라서 서버에 전사 결과가 남지 않는다.
표준 라이브러리만 사용한다 (추가 패키지 설치 불필요).
"""

from __future__ import annotations

import json
import sys
import threading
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
DEFAULT_TRANSCRIBE_TIMEOUT = 1200  # 동기 전사 요청의 응답 대기 한도(초) — 38분 녹음이 약 15초 걸림
DEFAULT_POLL_INTERVAL = 5          # 전사 · 파일 처리 상태 확인 간격(초)
DEFAULT_MAX_RETRIES = 5
MIN_RATE_LIMIT_WAIT = 60           # 429 를 받으면 서버가 시간을 알려 주지 않는 한 최소 이만큼 기다림

# 사용량 요약용 (공식 가격 · 토큰 기준, 유료 등급)
AUDIO_TOKENS_PER_SECOND = 25
PRICE_INPUT_PER_M = 1.25           # USD / 100만 입력 토큰
PRICE_OUTPUT_PER_M = 7.50          # USD / 100만 출력 토큰


# ---------------------------------------------------------------- 출력

def log(message: str) -> None:
    print(message, flush=True)


class StatusLine:
    """터미널의 한 줄을 계속 덮어쓰며 진행 상황을 보여 주고, 끝나면 지운다.

    줄 지우기는 ANSI 명령(ESC[K)을 쓰므로 공백이 남지 않는다.
    터미널이 아닌 곳(파일로 리다이렉트 등)에서는 아무것도 출력하지 않는다.
    """

    def __init__(self) -> None:
        self.enabled = sys.stdout.isatty()
        self.shown = False
        self.lock = threading.Lock()

    def update(self, text: str) -> None:
        if not self.enabled:
            return
        with self.lock:
            sys.stdout.write("\r\033[K" + text)
            sys.stdout.flush()
            self.shown = True

    def clear(self) -> None:
        with self.lock:
            if self.enabled and self.shown:
                sys.stdout.write("\r\033[K")
                sys.stdout.flush()
                self.shown = False


class ElapsedTicker:
    """응답을 기다리는 동안 다른 스레드에서 경과 시간을 1초마다 갱신해 보여 준다."""

    def __init__(self, label: str):
        self.label = label
        self.status = StatusLine()
        self.stop = threading.Event()
        self.started = time.monotonic()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self.stop.is_set():
            self.status.update(f"{self.label} 경과 {_mmss(time.monotonic() - self.started)}")
            self.stop.wait(1)

    def __enter__(self) -> "ElapsedTicker":
        if self.status.enabled:
            self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop.set()
        if self.thread.is_alive():
            self.thread.join()
        self.status.clear()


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
    cfg["background"] = bool(cfg.get("background", False))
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

    def __init__(self, status: int | None, message: str, retry_after: float | None = None,
                 timed_out: bool = False):
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after
        self.timed_out = timed_out


class Api:
    def __init__(self, cfg: dict):
        self.api_key = cfg["api_key"]
        self.base_url = cfg["base_url"]
        self.timeout = float(cfg.get("timeout_seconds", DEFAULT_TIMEOUT))
        self.max_retries = int(cfg.get("max_retries", DEFAULT_MAX_RETRIES))

    # ---- 저수준 요청

    def _send(self, method: str, url: str, body=None, headers: dict | None = None,
              want_headers: bool = False, timeout: float | None = None):
        req = urllib.request.Request(url, data=body, method=method, headers={
            "x-goog-api-key": self.api_key,
            **(headers or {}),
        })
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as res:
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
            reason = getattr(e, "reason", e)
            timed_out = isinstance(reason, TimeoutError) or "timed out" in str(reason)
            raise ApiError(None, str(reason), timed_out=timed_out) from None
        except json.JSONDecodeError:
            raise ApiError(None, "응답을 JSON 으로 읽을 수 없습니다") from None

    def request(self, method: str, url: str, body=None, headers: dict | None = None,
                want_headers: bool = False, what: str = "요청", timeout: float | None = None,
                retry_timeout: bool = True):
        """재시도(429 · 5xx · 연결 오류)를 포함한 요청. 그 밖의 오류는 바로 ApiError.

        retry_timeout=False 이면 응답 대기 시간 초과는 다시 시도하지 않는다
        (오래 걸리는 동기 전사를 같은 한도로 반복해 봐야 또 초과하므로).
        """
        for attempt in range(1, self.max_retries + 1):
            try:
                payload = body() if callable(body) else body  # 스트림은 재시도마다 새로 연다
                return self._send(method, url, payload, headers, want_headers, timeout)
            except ApiError as e:
                if e.timed_out and not retry_timeout:
                    raise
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

    def json_request(self, method: str, path_or_url: str, payload: dict | None = None, what: str = "요청",
                     **kwargs):
        url = path_or_url if path_or_url.startswith("http") else f"{self.base_url}/{path_or_url.lstrip('/')}"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        return self.request(method, url, body, headers, what=what, **kwargs)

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

    def delete_interaction(self, iid: str) -> None:
        self._send("DELETE", f"{self.base_url}/{_interaction_path(iid)}")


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


def _interaction_path(iid: str) -> str:
    return iid if iid.startswith("interactions/") else f"interactions/{iid}"


def transcribe(api: Api, cfg: dict, file: dict, mime_type: str, vocab: list[str],
               created: dict) -> dict:
    """전사를 요청하고, 끝난 interaction 을 돌려준다.

    - 기본(동기): store=false 로 보내 응답에서 바로 결과를 받는다. 서버에 아무것도 남지 않는다.
    - background=true: 서버가 뒤에서 처리하고 id 로 진행 상태를 확인한다.
      이 방식은 서버 저장(store)이 필요하므로, 결과를 받은 뒤 run() 에서 기록을 삭제한다.
      중간에 멈춰도 지울 수 있도록 만들어진 interaction 의 id 를 created 에 바로 기록한다.
    """
    transcription_config: dict = {
        "language_codes": LANGUAGE_CODES,
        "mode": {"type": cfg["mode"]},
    }
    if vocab:
        transcription_config["custom_vocabulary"] = vocab
    payload: dict = {
        "model": cfg["model"],
        "input": [{"type": "audio", "uri": file["uri"], "mime_type": file.get("mimeType", mime_type)}],
        "generation_config": {"transcription_config": transcription_config},
    }

    if not cfg["background"]:
        payload["store"] = False
        timeout = float(cfg.get("transcribe_timeout_seconds", DEFAULT_TRANSCRIBE_TIMEOUT))
        try:
            with ElapsedTicker("  · 전사 중…"):
                return api.json_request("POST", "interactions", payload, what="전사 요청",
                                        timeout=timeout, retry_timeout=False)
        except ApiError as e:
            if e.timed_out:
                raise TranscribeError(
                    f"전사 응답을 {_mmss(timeout)} 안에 받지 못했습니다. config.json 의 "
                    "transcribe_timeout_seconds 를 늘리거나 \"background\": true 로 바꿔 보세요.") from None
            raise

    payload["background"] = True
    interaction = api.json_request("POST", "interactions", payload, what="전사 요청")
    created["id"] = interaction.get("id")
    poll = float(cfg.get("poll_interval_seconds", DEFAULT_POLL_INTERVAL))
    status = StatusLine()
    started = time.monotonic()
    try:
        while str(interaction.get("status", "completed")).lower() not in FINISHED:
            iid = interaction.get("id")
            if not iid:
                raise TranscribeError(f"전사 요청 응답에 id 가 없습니다: {str(interaction)[:300]}")
            status.update(f"  · 전사 중… 경과 {_mmss(time.monotonic() - started)}"
                          f" (상태: {interaction.get('status')})")
            time.sleep(poll)
            interaction = api.json_request("GET", _interaction_path(iid), what="진행 상태 확인")
    finally:
        status.clear()
    return interaction


def usage_summary(interaction: dict) -> str:
    """응답의 usage 로 오디오 길이 · 토큰 수 · 예상 비용(유료 등급 기준)을 한 줄로 만든다."""
    usage = interaction.get("usage")
    if not isinstance(usage, dict):
        return ""
    total_in = int(usage.get("total_input_tokens") or 0)
    total_out = int(usage.get("total_output_tokens") or 0)
    audio = sum(int(m.get("tokens") or 0) for m in usage.get("input_tokens_by_modality") or []
                if isinstance(m, dict) and m.get("modality") == "audio")
    cost = total_in / 1e6 * PRICE_INPUT_PER_M + total_out / 1e6 * PRICE_OUTPUT_PER_M
    parts = []
    if audio:
        parts.append(f"오디오 약 {_mmss(audio / AUDIO_TOKENS_PER_SECOND)}")
    parts.append(f"입력 {total_in:,} / 출력 {total_out:,} 토큰")
    parts.append(f"약 ${cost:.2f}")
    return ", ".join(parts)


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
        f"어휘 사전: {len(vocab)}개, 요청: {'background' if cfg['background'] else '동기(서버 저장 안 함)'}")
    if audio.stat().st_size > MAX_FILE_BYTES:
        raise TranscribeError("파일이 2GB 를 넘어 업로드할 수 없습니다.")

    api = Api(cfg)
    file: dict | None = None
    created: dict = {}  # background 방식에서 만들어진 서버 기록의 id
    try:
        log("[2/4] 오디오 업로드 중…")
        started = time.monotonic()
        file = api.upload_file(audio, mime_type)
        file = api.wait_file_active(file, poll)
        log(f"  · 업로드 완료 ({_mmss(time.monotonic() - started)})")

        log("[3/4] 전사 중…")
        started = time.monotonic()
        interaction = transcribe(api, cfg, file, mime_type, vocab, created)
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
        summary = usage_summary(interaction)
        if summary:
            log(f"  · 사용량: {summary}")

        log("[4/4] 결과 저장 중…")
        out = output_path(audio)
        out.write_text(text + "\n", encoding="utf-8")
        log(f"완료: {out}")
    finally:
        if created.get("id"):
            try:
                api.delete_interaction(created["id"])
            except ApiError:
                log(f"  · 참고: 서버의 전사 기록을 지우지 못했습니다 ({created['id']}). "
                    "AI Studio 로그에서 지울 수 있습니다.")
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

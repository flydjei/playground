#!/usr/bin/env python3
"""
오디오 파일(m4a, mp3)을 한국어 텍스트로 전사한다.

사용법:
    python transcribe.py <오디오파일>

- config.json      : API 키 · 모델명 · 엔드포인트 (이 파일과 같은 폴더)
- vocabulary.txt   : 사용자 어휘 사전 — 줄바꿈 또는 쉼표로 구분 (이 파일과 같은 폴더, 없으면 생략)
- 터미널에는 진행 단계만 표시하고, 결과는 오디오 파일과 같은 폴더에
  transcribe_{YYYYMMDD}_{hhmmss+밀리초}.txt 로 저장한다.
"""

from __future__ import annotations

import base64
import json
import math
from array import array
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = SCRIPT_DIR / "config.json"
VOCAB_PATH = SCRIPT_DIR / "vocabulary.txt"

SUPPORTED_EXTS = {".m4a", ".mp3"}

# 기본값 (config.json 에서 덮어쓸 수 있음)
DEFAULT_CHUNK_MIN_SECONDS = 300    # 조각 길이 하한(5:00) — 이 구간 안의 가장 조용한 지점에서 자른다
DEFAULT_CHUNK_MAX_SECONDS = 330    # 조각 길이 상한(5:30) — TPM 10K(약 6분)에 여유를 둠
QUIET_RATE = 8000                  # 조용한 지점 탐색용 분석 샘플레이트(Hz)
QUIET_FRAME_SECONDS = 0.05         # 소리 크기를 재는 단위(50ms)
QUIET_SPAN_FRAMES = 8              # 이 프레임 수(400ms) 동안 평균이 가장 작은 곳을 고른다
DEFAULT_REQUEST_INTERVAL = 60      # 요청 사이 최소 간격(초) — 분당 1요청
DEFAULT_MAX_RETRIES = 5
DEFAULT_TIMEOUT = 300               # 요청 한 건의 응답 대기 한도(초)
DEFAULT_TPM_LIMIT = 10_000         # 분당 토큰 한도 — 조각당 예상 토큰 점검에 사용
DEFAULT_TOKENS_PER_SECOND = 28     # 오디오 1초당 토큰 추정치 (10K 토큰 ≈ 6분 기준)
DEFAULT_MAX_REQUEST_MB = 20        # 요청 본문 크기 경고 기준(MB)
MIN_RATE_LIMIT_WAIT = 60           # 429 를 받으면 서버가 시간을 알려 주지 않는 한 최소 이만큼 기다림
AUDIO_BITRATE_KBPS = 48            # 조각 mp3 비트레이트
CONTEXT_TAIL_CHARS = 200           # 앞 조각 끝부분을 다음 요청의 문맥으로 전달


# ---------------------------------------------------------------- 설정 / 사전

def load_config() -> dict:
    if not CONFIG_PATH.exists():
        sys.exit(f"설정 파일이 없습니다: {CONFIG_PATH}")
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        sys.exit(f"config.json 형식 오류: {e}")

    missing = [k for k in ("api_key", "model", "base_url") if not cfg.get(k)]
    if missing:
        sys.exit(f"config.json 에 다음 값이 필요합니다: {', '.join(missing)}")
    return cfg


def load_vocabulary() -> dict[str, list[str]]:
    """vocabulary.txt 를 읽어 {표기: [발음, ...]} 로 돌려준다.

    - 단어는 줄바꿈 또는 쉼표(,)로 구분한다.
    - "표기(발음)" 으로 쓰면 괄호 안을 발음으로 본다. 발음이 여럿이면
      "K8s(케이에잇에스/쿠버네티스)" 처럼 / 로 나눈다 (괄호 안 쉼표도 허용).
    - 빈 칸은 무시하고, 같은 표기가 다시 나오면 발음을 합친다.
    - '#' 으로 시작하는 줄은 주석으로 건너뛴다.
    """
    vocab: dict[str, list[str]] = {}
    if not VOCAB_PATH.exists():
        return vocab
    # utf-8-sig: 메모장 등이 붙이는 BOM 도 처리
    text = VOCAB_PATH.read_text(encoding="utf-8-sig")
    text = text.replace("，", ",").replace("（", "(").replace("）", ")")

    for line in text.splitlines():
        if line.strip().startswith("#"):
            continue
        for entry in _split_outside_parens(line):
            m = re.fullmatch(r"(.+?)\s*\((.*)\)", entry)
            if m:
                term = m.group(1).strip()
                sounds = [x.strip() for x in re.split(r"[/,]", m.group(2)) if x.strip()]
            else:
                term, sounds = entry, []
            known = vocab.setdefault(term, [])
            known.extend(x for x in sounds if x not in known and x != term)
    return vocab


def _split_outside_parens(line: str) -> list[str]:
    """괄호 밖의 쉼표로만 나눈다."""
    parts, buf, depth = [], [], 0
    for ch in line:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


# ---------------------------------------------------------------- 오디오 처리

def require_ffmpeg() -> None:
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            sys.exit(f"{tool} 이(가) 필요합니다. ffmpeg 를 설치하고 PATH 에 추가하세요.")


def get_duration(path: Path) -> float:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        capture_output=True, text=True,
    )
    try:
        return float(result.stdout.strip())
    except ValueError:
        sys.exit(f"오디오 길이를 읽을 수 없습니다: {path}\n{result.stderr.strip()}")


def _read_pcm(path: Path, start: float, length: float) -> array:
    """start 부터 length 초를 모노 16bit PCM 샘플로 읽는다."""
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", str(path),
        "-vn", "-ac", "1", "-ar", str(QUIET_RATE), "-f", "s16le", "-",
    ]
    result = subprocess.run(cmd, capture_output=True)
    if result.returncode != 0:
        sys.exit(f"오디오 분석 실패: {result.stderr.decode(errors='replace').strip()}")
    samples = array("h")
    samples.frombytes(result.stdout[: len(result.stdout) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    return samples


def find_quiet_point(path: Path, lo: float, hi: float) -> float:
    """lo~hi 초 사이에서 가장 조용한 400ms 구간의 가운데 시각을 돌려준다.

    잡음 수준과 무관하게 '상대적으로 가장 조용한 곳'을 고르므로,
    문장 사이 쉼이나 숨 쉬는 지점에서 자르게 된다.
    """
    samples = _read_pcm(path, lo, hi - lo)
    frame = int(QUIET_RATE * QUIET_FRAME_SECONDS)
    energies = [
        sum(x * x for x in samples[i:i + frame])
        for i in range(0, len(samples) - frame + 1, frame)
    ]
    if len(energies) < QUIET_SPAN_FRAMES:
        return hi
    window = sum(energies[:QUIET_SPAN_FRAMES])
    best, best_i = window, 0
    for i in range(1, len(energies) - QUIET_SPAN_FRAMES + 1):
        window += energies[i + QUIET_SPAN_FRAMES - 1] - energies[i - 1]
        if window < best:
            best, best_i = window, i
    return lo + (best_i + QUIET_SPAN_FRAMES / 2) * QUIET_FRAME_SECONDS


def plan_cuts(path: Path, duration: float, min_sec: float, max_sec: float) -> list[tuple[float, float]]:
    """(시작, 끝) 구간 목록. 각 조각은 min_sec~max_sec 사이의 조용한 지점에서 끝난다."""
    segments: list[tuple[float, float]] = []
    start = 0.0
    while duration - start > max_sec:
        cut = find_quiet_point(path, start + min_sec, start + max_sec)
        segments.append((start, cut))
        start = cut
    segments.append((start, duration))
    return segments


def split_audio(path: Path, segments: list[tuple[float, float]], out_dir: Path) -> list[Path]:
    """구간별 mp3 조각을 만든다.

    m4a 도 mp3 로 변환하며, 음성 인식용으로 모노 16kHz 로 줄여 용량을 낮춘다.
    """
    chunks: list[Path] = []
    for i, (start, end) in enumerate(segments):
        out = out_dir / f"chunk_{i:03d}.mp3"
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}",
            "-i", str(path),
            "-vn", "-ac", "1", "-ar", "16000", "-b:a", f"{AUDIO_BITRATE_KBPS}k",
            str(out),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            sys.exit(f"오디오 분할 실패 ({i + 1}/{len(segments)}): {result.stderr.strip()}")
        chunks.append(out)
    return chunks


# ---------------------------------------------------------------- 프롬프트

def build_prompt(vocab: dict[str, list[str]], prev_tail: str) -> str:
    lines = [
        "다음 오디오를 한국어로 정확하게 전사하세요.",
        "- 들리는 말을 그대로 받아 적고, 요약·번역·해설을 하지 마세요.",
        "- 오디오의 맨 처음부터 맨 끝까지 빠짐없이 전사하세요. 첫 문장과 마지막 문장도 생략하지 마세요.",
        "- 오디오는 긴 녹음의 일부라서 말 도중에 시작하거나 끝날 수 있습니다. 잘린 말도 들리는 만큼 그대로 적으세요.",
        "- 화자 구분, 타임스탬프, 머리말·맺음말 없이 전사한 본문만 출력하세요.",
        "- 문장 부호를 자연스럽게 넣고, 의미 단위로 줄을 바꾸세요.",
        "- 말이 없는 구간은 출력하지 마세요.",
    ]
    mapped = {t: s for t, s in vocab.items() if s}
    plain = [t for t, s in vocab.items() if not s]
    if mapped:
        lines.append("")
        lines.append("아래 발음이 들리면 오른쪽 표기로 적으세요 (괄호나 발음은 덧붙이지 마세요):")
        lines.extend(f"- {' / '.join(f'「{x}」' for x in s)} → {t}" for t, s in mapped.items())
    if plain:
        lines.append("")
        lines.append("아래 용어가 등장할 수 있습니다. 해당 용어가 들리면 이 표기를 그대로 사용하세요:")
        lines.extend(f"- {t}" for t in plain)
    if prev_tail:
        lines.append("")
        lines.append(
            "참고: 이 오디오는 앞 구간에 바로 이어지며, 앞 구간의 전사는 아래 문장으로 끝났습니다. "
            "이 문장은 문맥과 용어 표기를 맞추는 데만 참고하고 출력에 넣지 마세요. "
            "이 오디오에서 들리는 말은 첫 마디부터 모두 전사해야 합니다."
        )
        lines.append(f"[앞 구간 끝] …{prev_tail}")
    return "\n".join(lines)


# ---------------------------------------------------------------- API 호출

class TranscribeError(Exception):
    """더 진행할 수 없는 오류. main 에서 받아 지금까지의 결과를 저장하고 끝낸다.

    partial_text 가 있으면 (출력 길이 상한으로 잘린 응답 등) 그 조각의 받은 부분이다.
    """

    def __init__(self, message: str, partial_text: str = ""):
        super().__init__(message)
        self.partial_text = partial_text


class ApiError(Exception):
    """HTTP 오류 응답. status 가 None 이면 연결 · 시간 초과 오류."""

    def __init__(self, status: int | None, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after


def _post(url: str, api_key: str, body: bytes, content_type: str, timeout: float) -> dict:
    """POST 요청을 보내고 JSON 응답을 돌려준다. 실패하면 ApiError."""
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": f"Bearer {api_key}",
        "Content-Type": content_type,
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            detail = json.loads(raw)
            # Google 은 [{"error": ...}] 처럼 목록으로 감싸 보내기도 한다
            if isinstance(detail, list) and detail:
                detail = detail[0]
            message = detail.get("error", {}).get("message") or raw
        except (ValueError, AttributeError):
            message = raw or e.reason
        try:
            retry_after = float(e.headers.get("Retry-After", ""))
        except (TypeError, ValueError):
            retry_after = None
        raise ApiError(e.code, message.strip(), retry_after) from None
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        reason = getattr(e, "reason", e)
        raise ApiError(None, str(reason)) from None
    except json.JSONDecodeError:
        raise ApiError(None, "응답을 JSON 으로 읽을 수 없습니다") from None


def _multipart(fields: dict[str, str], file_field: str, file_path: Path) -> tuple[bytes, str]:
    """multipart/form-data 본문을 만든다 (audio/transcriptions 용)."""
    boundary = uuid.uuid4().hex
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; '
        f'filename="{file_path.name}"\r\nContent-Type: audio/mpeg\r\n\r\n'.encode("utf-8")
    )
    parts.append(file_path.read_bytes())
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class Transcriber:
    def __init__(self, cfg: dict, vocab: dict[str, list[str]]):
        self.api_key = cfg["api_key"]
        self.base_url = cfg["base_url"].rstrip("/")
        self.model = cfg["model"]
        self.vocab = vocab
        self.api_mode = cfg.get("api_mode", "chat")  # "chat" | "transcriptions"
        self.interval = float(cfg.get("request_interval_seconds", DEFAULT_REQUEST_INTERVAL))
        self.max_retries = int(cfg.get("max_retries", DEFAULT_MAX_RETRIES))
        self.timeout = float(cfg.get("timeout_seconds", DEFAULT_TIMEOUT))
        self.max_output_tokens = cfg.get("max_output_tokens")  # 지정하지 않으면 모델 기본값
        self._last_request = 0.0

    def wait_for_rate_limit(self) -> None:
        """직전 요청 이후 request_interval_seconds 가 지날 때까지 기다린다."""
        if not self._last_request:
            return
        remain = self.interval - (time.monotonic() - self._last_request)
        if remain > 0:
            countdown(remain, "  · 분당 토큰 한도(TPM) 대기 {}초…")

    def _request(self, chunk: Path, prompt: str) -> str:
        if self.api_mode == "transcriptions":
            body, ctype = _multipart(
                {"model": self.model, "language": "ko", "prompt": prompt, "response_format": "json"},
                "file", chunk,
            )
            res = _post(f"{self.base_url}/audio/transcriptions", self.api_key, body, ctype, self.timeout)
            return (res.get("text") or "").strip()

        audio_b64 = base64.b64encode(chunk.read_bytes()).decode("ascii")
        payload = {
            "model": self.model,
            "temperature": 0,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "input_audio", "input_audio": {"data": audio_b64, "format": "mp3"}},
                ],
            }],
        }
        if self.max_output_tokens:
            payload["max_tokens"] = int(self.max_output_tokens)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        res = _post(f"{self.base_url}/chat/completions", self.api_key, body,
                    "application/json", self.timeout)
        try:
            choice = res["choices"][0]
            text = (choice["message"].get("content") or "").strip()
        except (KeyError, IndexError, TypeError):
            raise ApiError(None, f"예상하지 못한 응답 형식: {str(res)[:300]}") from None
        if str(choice.get("finish_reason", "")).lower() in ("length", "max_tokens"):
            raise TranscribeError(
                "응답이 모델의 출력 길이 상한에 걸려 중간에 잘렸습니다. "
                "config.json 의 chunk_min_seconds · chunk_max_seconds 를 줄이거나 "
                "max_output_tokens 를 늘리세요.",
                partial_text=text,
            )
        return text

    def transcribe(self, chunk: Path, prev_tail: str) -> str:
        prompt = build_prompt(self.vocab, prev_tail)
        for attempt in range(1, self.max_retries + 1):
            self.wait_for_rate_limit()
            self._last_request = time.monotonic()
            try:
                return self._request(chunk, prompt)
            except ApiError as e:
                if e.status == 429:
                    # 서버가 알려 준 시간이 있으면 따르고, 없으면 최소 1분 (분당 한도가 풀리는 시간)
                    wait = e.retry_after if e.retry_after else max(self.interval, MIN_RATE_LIMIT_WAIT)
                    reason = "요청 한도 초과(429)"
                elif e.status is None:
                    wait, reason = min(10 * attempt, 60), f"연결 오류: {e.message}"
                elif e.status >= 500:
                    wait, reason = min(10 * attempt, 60), f"서버 오류 {e.status}"
                else:
                    raise TranscribeError(f"API 오류 {e.status}: {e.message}") from None
            if attempt < self.max_retries:
                log(f"  · {reason}, {wait:.0f}초 후 재시도 ({attempt}/{self.max_retries})")
                time.sleep(wait)
                self._last_request = 0.0  # 이미 기다렸으므로 간격 대기 생략
            else:
                log(f"  · {reason}")
        raise TranscribeError(f"재시도 {self.max_retries}회를 모두 실패했습니다")


# ---------------------------------------------------------------- main

def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("사용법: python transcribe.py <오디오파일(m4a|mp3)>")

    audio = Path(sys.argv[1]).expanduser().resolve()
    if not audio.is_file():
        sys.exit(f"파일을 찾을 수 없습니다: {audio}")
    if audio.suffix.lower() not in SUPPORTED_EXTS:
        sys.exit(f"지원하지 않는 형식입니다: {audio.suffix} (m4a, mp3 만 지원)")

    log(f"[1/5] 준비: {audio.name}")
    require_ffmpeg()
    cfg = load_config()
    vocab = load_vocabulary()
    min_sec = float(cfg.get("chunk_min_seconds", DEFAULT_CHUNK_MIN_SECONDS))
    max_sec = float(cfg.get("chunk_max_seconds", DEFAULT_CHUNK_MAX_SECONDS))
    if not 0 < min_sec < max_sec:
        sys.exit("config.json: chunk_min_seconds 는 0보다 크고 chunk_max_seconds 보다 작아야 합니다.")
    log(f"  · 설정 읽음 — 모델: {cfg['model']}, 어휘 사전: {len(vocab)}개")

    log("[2/5] 오디오 분석 중…")
    duration = get_duration(audio)
    log(f"  · 길이: {_mmss(duration)} ({duration / 60:.1f}분)")
    check_chunk_limits(cfg, min(duration, max_sec))

    transcriber = Transcriber(cfg, vocab)
    texts: list[str] = []

    with tempfile.TemporaryDirectory(prefix="transcribe_") as tmp:
        log(f"[3/5] 오디오 분할 중… ({_mmss(min_sec)}~{_mmss(max_sec)} 사이 조용한 지점에서 자름)")
        segments = plan_cuts(audio, duration, min_sec, max_sec)
        if len(segments) > 1:
            log("  · 분할 지점: " + ", ".join(_mmss(end) for _, end in segments[:-1]))
        chunks = split_audio(audio, segments, Path(tmp))
        log(f"  · {len(chunks)}개 조각 준비 완료")

        log("[4/5] 전사 중…")
        try:
            for i, (chunk, (start, end)) in enumerate(zip(chunks, segments), 1):
                transcriber.wait_for_rate_limit()  # 대기를 먼저 끝내고 '요청 중'을 표시
                log(f"  · 조각 {i}/{len(chunks)} ({_mmss(start)} ~ {_mmss(end)}) 요청 중…")
                prev_tail = texts[-1][-CONTEXT_TAIL_CHARS:] if texts else ""
                text = transcriber.transcribe(chunk, prev_tail)
                if text:
                    texts.append(text)
                log(f"  · 조각 {i}/{len(chunks)} 완료 ({len(text)}자)")
        except (TranscribeError, KeyboardInterrupt) as e:
            if isinstance(e, KeyboardInterrupt):
                reason = "사용자가 중단함 (Ctrl+C)"
            else:
                reason = str(e)
                if e.partial_text:
                    texts.append(e.partial_text)
            log("")
            log(f"중단: 조각 {i}/{len(chunks)} ({_mmss(start)} ~ {_mmss(end)}) — {reason}")
            if texts:
                out_path = save_result(audio, texts, suffix="_partial")
                log(f"  · 여기까지의 결과를 저장했습니다: {out_path}")
            sys.exit(1)

    log("[5/5] 결과 저장 중…")
    out_path = save_result(audio, texts)
    total = sum(len(t) for t in texts)
    log(f"완료: {out_path} (총 {total}자)")


def check_chunk_limits(cfg: dict, longest: float) -> None:
    """가장 긴 조각 기준으로 예상 토큰과 요청 크기를 점검한다.

    TPM 을 넘으면 그 요청은 계속 429 를 받으므로 시작 전에 멈추고,
    한도에 가깝거나 요청이 클 때는 경고만 한다.
    """
    tpm = float(cfg.get("tpm_limit", DEFAULT_TPM_LIMIT))
    per_sec = float(cfg.get("audio_tokens_per_second", DEFAULT_TOKENS_PER_SECOND))
    max_mb = float(cfg.get("max_request_mb", DEFAULT_MAX_REQUEST_MB))

    tokens = longest * per_sec
    mb = longest * AUDIO_BITRATE_KBPS * 1000 / 8 / 1_000_000
    if cfg.get("api_mode", "chat") != "transcriptions":
        mb *= 4 / 3  # chat 방식은 오디오를 base64 로 감싸 보낸다
    ratio = tokens / tpm

    log(f"  · 조각당 예상 (최대 {_mmss(longest)}): 약 {tokens / 1000:.1f}K 토큰 "
        f"(TPM {tpm / 1000:g}K의 {ratio:.0%}), 요청 크기 약 {mb:.1f}MB")
    if ratio > 1:
        sys.exit(
            f"조각 하나의 예상 토큰({tokens / 1000:.1f}K)이 TPM 한도({tpm / 1000:g}K)를 넘습니다. "
            "config.json 의 chunk_max_seconds 를 줄이거나 tpm_limit 을 확인하세요."
        )
    if ratio > 0.95:
        log("  · 경고: 예상 토큰이 TPM 한도에 가깝습니다. 429 가 반복되면 chunk_max_seconds 를 줄이세요.")
    if mb > max_mb:
        log(f"  · 경고: 요청 크기가 {max_mb:g}MB 를 넘습니다. 거부되면 chunk_max_seconds 를 줄이세요.")


def save_result(audio: Path, texts: list[str], suffix: str = "") -> Path:
    """오디오와 같은 폴더에 transcribe_{YYYYMMDD}_{hhmmss+밀리초}{suffix}.txt 로 저장한다."""
    now = datetime.now()
    name = f"transcribe_{now:%Y%m%d}_{now:%H%M%S}{now.microsecond // 1000:03d}{suffix}.txt"
    path = audio.parent / name
    path.write_text("\n".join(texts).strip() + "\n", encoding="utf-8")
    return path


def log(message: str) -> None:
    print(message, flush=True)


def countdown(seconds: float, template: str) -> None:
    """같은 줄에서 남은 초를 1초씩 줄여 보여 주고, 끝나면 그 줄을 지운다.

    터미널이 아닌 곳(파일로 리다이렉트 등)에서는 아무것도 출력하지 않고 기다리기만 한다.
    """
    end = time.monotonic() + seconds
    if not sys.stdout.isatty():
        time.sleep(seconds)
        return
    width = 0
    while (remain := end - time.monotonic()) > 0:
        text = template.format(math.ceil(remain))
        # 한글은 두 칸을 차지하므로 넉넉히 계산해, 이전 글자가 남지 않게 공백으로 덮는다
        width = max(width, sum(2 if ord(c) > 0x2E80 else 1 for c in text))
        sys.stdout.write("\r" + text.ljust(width))
        sys.stdout.flush()
        time.sleep(min(1.0, remain - math.floor(remain - 1e-9)) or 1.0)
    sys.stdout.write("\r" + " " * width + "\r")
    sys.stdout.flush()


def _mmss(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 60:02d}:{s % 60:02d}"


if __name__ == "__main__":
    main()

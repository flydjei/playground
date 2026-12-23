#!/usr/bin/env python3
"""
내 컴퓨터에서 가장 빠르게 응답하는 DNS 서버를 찾는다.

사용법:
    python dns_bench.py [-r 반복] [-t 타임아웃] [-w 동시질의] [--cached]

- dns.txt   : 테스트할 DNS 서버 (IP 또는 호스트, 줄바꿈으로 구분)
- host.txt  : 질의할 도메인 (줄바꿈으로 구분)

캐시를 피하는 방법
- OS 의 이름 풀이 기능을 쓰지 않고 DNS 서버에 UDP 패킷을 직접 보낸다 → 브라우저 · OS 캐시와 무관.
- 질의마다 무작위 하위 도메인(예: x3f9….naver.com)을 붙인다 → DNS 서버에도 캐시된 답이 없다.
  이런 이름은 대개 없으므로 NXDOMAIN 이 돌아오는데, 이것도 정상 응답으로 센다.

표준 라이브러리만 사용한다 (추가 패키지 설치 불필요).
"""

from __future__ import annotations

import argparse
import os
import random
import secrets
import shutil
import socket
import statistics
import struct
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
DNS_PATH = SCRIPT_DIR / "dns.txt"
HOST_PATH = SCRIPT_DIR / "host.txt"

DNS_PORT = 53
GIVE_UP_AFTER = 5       # 한 번도 응답 없이 이만큼 연속 실패하면 그 서버는 건너뜀
MIN_SUCCESS_RATE = 0.95  # 응답률이 이보다 낮으면 빨라도 뒤 순위로 보냄
RCODES = {1: "FORMERR", 2: "SERVFAIL", 4: "NOTIMP", 5: "REFUSED"}


# ---------------------------------------------------------------- 설정 파일

def read_list(path: Path) -> list[str]:
    """줄 단위 목록을 읽는다. 빈 줄과 # 주석은 무시하고 중복은 제거한다."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        sys.exit(f"오류: 파일이 없습니다: {path}")
    except (OSError, UnicodeDecodeError) as exc:
        sys.exit(f"오류: {path.name} 을 읽을 수 없습니다 (UTF-8 로 저장하세요): {exc}")
    items = [line.split("#", 1)[0].strip() for line in text.splitlines()]
    items = list(dict.fromkeys(item for item in items if item))
    if not items:
        sys.exit(f"오류: {path.name} 이 비어 있습니다.")
    return items


# ---------------------------------------------------------------- DNS 질의

class QueryError(Exception):
    """측정 실패. 메시지는 결과표에 표시할 사유."""


def encode_name(name: str) -> bytes:
    """도메인을 DNS 형식으로 바꾼다. 한글 도메인은 퓨니코드로 변환한다."""
    out = b""
    for label in name.rstrip(".").split("."):
        raw = label.encode("ascii") if label.isascii() else label.encode("idna")
        if not 1 <= len(raw) <= 63:
            raise ValueError("이름 조각의 길이가 잘못됨")
        out += bytes([len(raw)]) + raw
    if len(out) > 254:
        raise ValueError("이름이 너무 김")
    return out + b"\0"


def query(family: int, ip: str, name: str, timeout: float) -> float:
    """A 레코드를 한 번 질의하고 응답 시간(ms)을 돌려준다."""
    txid = secrets.token_bytes(2)
    question = encode_name(name) + struct.pack("!HH", 1, 1)
    packet = txid + struct.pack("!5H", 0x0100, 1, 0, 0, 0) + question
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.connect((ip, DNS_PORT))
            start = time.perf_counter()
            deadline = start + timeout
            sock.send(packet)
            while True:
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    raise QueryError("시간 초과")
                sock.settimeout(remaining)
                data = sock.recv(4096)
                elapsed = (time.perf_counter() - start) * 1000
                # 이 질의에 대한 응답이 아니면 무시하고 계속 기다림
                if len(data) >= 12 and data[:2] == txid and data[2] & 0x80:
                    break
    except socket.timeout:
        raise QueryError("시간 초과") from None
    except OSError as exc:
        raise QueryError(exc.strerror or "네트워크 오류") from None
    rcode = data[3] & 0x0F
    if rcode not in (0, 3):  # NOERROR, NXDOMAIN 만 정상
        raise QueryError(RCODES.get(rcode, f"RCODE {rcode}"))
    return elapsed


# ---------------------------------------------------------------- 서버별 결과

class Server:
    def __init__(self, entry: str) -> None:
        self.label = entry
        self.family = self.ip = None
        self.times: list[float] = []
        self.failures = 0
        self.error = ""
        self.dead = False
        self.lock = threading.Lock()
        try:
            infos = socket.getaddrinfo(entry, DNS_PORT, type=socket.SOCK_DGRAM)
        except (OSError, UnicodeError):
            self.dead = True
            self.error = "주소를 찾을 수 없음"
            return
        infos.sort(key=lambda info: info[0] != socket.AF_INET)  # IPv4 우선
        self.family, self.ip = infos[0][0], infos[0][4][0]
        if self.ip != entry:
            self.label = f"{entry} ({self.ip})"

    def measure(self, name: str, timeout: float) -> None:
        if self.dead:
            return
        try:
            elapsed = query(self.family, self.ip, name, timeout)
        except QueryError as exc:
            with self.lock:
                self.failures += 1
                self.error = str(exc)
                if not self.times and self.failures >= GIVE_UP_AFTER:
                    self.dead = True
        else:
            with self.lock:
                self.times.append(elapsed)
                self.dead = False

    @property
    def success_rate(self) -> float:
        total = len(self.times) + self.failures
        return len(self.times) / total if total else 0.0

    @property
    def median(self) -> float:
        return statistics.median(self.times)

    def sort_key(self) -> tuple:
        return (self.success_rate < MIN_SUCCESS_RATE, self.median, statistics.fmean(self.times))


def ranked(servers: list[Server]) -> list[Server]:
    return sorted((s for s in servers if s.times), key=Server.sort_key)


# ---------------------------------------------------------------- 출력

def width(text: str) -> int:
    """터미널에서 차지하는 칸 수 (한글은 두 칸)."""
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def pad(text: str, size: int, right: bool = False) -> str:
    space = " " * max(0, size - width(text))
    return space + text if right else text + space


class Progress:
    """한 줄에서 갱신되는 진행 표시. 터미널이 아니면 10% 마다 한 줄씩 출력한다."""

    def __init__(self, total: int) -> None:
        self.total = total
        self.start = time.monotonic()
        self.last = 0.0
        self.tty = sys.stdout.isatty()

    def update(self, done: int, servers: list[Server]) -> None:
        now = time.monotonic()
        if self.tty:
            if done < self.total and now - self.last < 0.1:
                return
        elif done * 10 // self.total == (done - 1) * 10 // self.total:
            return
        self.last = now
        eta = int((now - self.start) / done * (self.total - done))
        filled = done * 20 // self.total
        text = (f"[{'#' * filled}{'-' * (20 - filled)}] {done * 100 // self.total:3d}% "
                f"{done}/{self.total} 남은 시간 {eta // 60:02d}:{eta % 60:02d}")
        # 측정 스레드가 값을 추가하는 중일 수 있으므로 순위 계산은 그 순간의 값으로 충분함
        leaders = ranked(servers)
        if leaders:
            text += f" | 현재 1위 {leaders[0].label} {leaders[0].median:.1f}ms"
        if self.tty:
            limit = shutil.get_terminal_size().columns - 1
            while width(text) > limit:
                text = text[:-1]
            print(f"\r\033[K{text}", end="", flush=True)
        else:
            print(text, flush=True)

    def clear(self) -> None:
        if self.tty:
            print("\r\033[K", end="", flush=True)


def print_results(servers: list[Server]) -> None:
    order = ranked(servers)
    if order:
        size = max(width(s.label) for s in order)
        header = ["순위", "DNS 서버", "중앙값", "평균", "최소", "최대", "응답률"]
        sizes = [4, size, 9, 9, 9, 9, 7]
        rows = [header] + [
            [str(i), s.label]
            + [f"{v:.1f}ms" for v in (s.median, statistics.fmean(s.times), min(s.times), max(s.times))]
            + [f"{s.success_rate * 100:.1f}%"]
            for i, s in enumerate(order, 1)
        ]
        print("\n결과 (중앙값이 낮을수록 빠름)\n")
        for n, row in enumerate(rows):
            print("  ".join(pad(c, w, right=i != 1) for i, (c, w) in enumerate(zip(row, sizes))))
            if n == 0:
                print("-" * (sum(sizes) + 2 * (len(sizes) - 1)))

    silent = [s for s in servers if not s.times and s.error]
    if silent:
        print("\n응답 없음")
        for s in silent:
            print(f"  - {s.label}: {s.error}")

    if not order:
        print("\n응답한 DNS 서버가 없습니다. 네트워크 연결이나 방화벽(UDP 53)을 확인하세요.")
        return
    best = order[0]
    print(f"\n가장 빠른 DNS: {best.label} (중앙값 {best.median:.1f}ms)")
    second = next((s for s in order[1:] if s.ip != best.ip), None)
    if second:
        print(f"보조 DNS 추천: {second.label} (중앙값 {second.median:.1f}ms)")


# ---------------------------------------------------------------- 실행

def positive(kind):
    def parse(text: str):
        value = kind(text)
        if not 0 < value < 10000:
            raise argparse.ArgumentTypeError("0 보다 큰 값이어야 합니다")
        return value
    parse.__name__ = kind.__name__
    return parse


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="가장 빠른 DNS 서버를 찾는다.")
    parser.add_argument("-r", "--rounds", type=positive(int), default=3,
                        help="도메인마다 반복할 횟수 (기본 3)")
    parser.add_argument("-t", "--timeout", type=positive(float), default=2.0,
                        help="응답 대기 한도(초) (기본 2)")
    parser.add_argument("-w", "--workers", type=positive(int), default=4,
                        help="동시에 보낼 질의 수 (기본 4, 1 이면 하나씩)")
    parser.add_argument("--cached", action="store_true",
                        help="무작위 하위 도메인 없이 질의 (DNS 서버의 캐시 응답 속도 측정)")
    return parser.parse_args()


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    if os.name == "nt":
        os.system("")  # 구형 윈도우 콘솔에서 ANSI 제어 문자 사용
    args = parse_args()

    entries, hosts = read_list(DNS_PATH), read_list(HOST_PATH)
    for host in hosts:
        try:
            encode_name(f"{'x' * 17}.{host}")
        except (ValueError, UnicodeError) as exc:
            sys.exit(f"오류: host.txt 의 '{host}' 은(는) 올바른 도메인이 아닙니다: {exc}")

    print(f"DNS 서버 {len(entries)}개, 도메인 {len(hosts)}개, {args.rounds}회 반복 "
          f"({'서버 캐시 허용' if args.cached else '캐시 없이'})")
    print("서버 주소 확인 중…", flush=True)
    servers = [Server(entry) for entry in entries]

    # 특정 시점의 네트워크 상태가 한 서버에만 영향을 주지 않도록 회차마다 순서를 섞는다
    tasks = []
    for _ in range(args.rounds):
        batch = [(s, h) for s in servers if not s.dead for h in hosts]
        random.shuffle(batch)
        tasks += batch

    def run(server: Server, host: str) -> None:
        name = host if args.cached else f"x{secrets.token_hex(8)}.{host}"
        server.measure(name, args.timeout)

    progress = Progress(len(tasks))
    pool = ThreadPoolExecutor(max_workers=args.workers)
    interrupted = False
    try:
        futures = [pool.submit(run, *task) for task in tasks]
        for done, future in enumerate(as_completed(futures), 1):
            future.result()
            progress.update(done, servers)
    except KeyboardInterrupt:
        interrupted = True
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        progress.clear()

    if interrupted:
        print("중단됨: 지금까지 측정한 결과만 표시합니다.")
    print_results(servers)
    if interrupted:
        return 130
    return 0 if ranked(servers) else 1


if __name__ == "__main__":
    sys.exit(main())

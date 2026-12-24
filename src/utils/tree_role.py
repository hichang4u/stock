"""트리 역할(.stock-role)과 릴리스 상태 판정 — 단일 출처.

운영과 개발이 같은 코드베이스의 서로 다른 체크아웃에서 돈다. 어느 쪽인지
모르는 트리가 프로세스를 띄우면 운영 데이터·계좌를 개발 실수로부터 지킬 수
없으므로, 역할이 불명이면 fail-closed로 막는다.

워치독(scripts/watchdog_check.py)과 런처(scripts/start_main.ps1),
계좌 단위 스크립트가 모두 이 모듈을 쓴다. 판정이 갈리면 우회로가 생긴다.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

ROLE_FILE = ".stock-role"
ROLE_PROD = "prod"
ROLE_DEV = "dev"
ROLE_REAL = "real"
# 역할마다 허용하는 KIS_MODE. 모의 봇(prod)과 실계좌 봇(real)은 다른 폴더에서 돈다.
# 폴더와 모드가 어긋나면 모의로 알고 띄운 봇이 실계좌로 주문할 수 있다.
_ROLE_MODES: dict[str, frozenset[str]] = {
    ROLE_DEV: frozenset({"PAPER"}),
    ROLE_PROD: frozenset({"PAPER", "DRY_RUN"}),
    ROLE_REAL: frozenset({"REAL"}),
}
RELEASE_TAG_PREFIX = "release/"


class ReleaseState(NamedTuple):
    ok: bool
    reason: str
    detail: str


def read_role(root: Path) -> str | None:
    """`.stock-role` 내용을 정규화해 반환한다. 없거나 읽을 수 없으면 None."""
    try:
        raw = (Path(root) / ROLE_FILE).read_text(encoding="utf-8")
    except OSError:
        return None
    value = raw.strip().lower()
    return value or None


def _git(root: Path, *args: str) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, repr(exc)
    return proc.returncode, (proc.stdout or proc.stderr).strip()


def check_release_state(root: Path, role: str | None) -> ReleaseState:
    """역할별 기동 허용 여부. 모의·실계좌 운영 트리만 태그·클린을 요구한다."""
    root = Path(root)
    if role is None:
        return ReleaseState(False, "ROLE_MISSING", f"{ROLE_FILE}이 없다")
    if role == ROLE_DEV:
        return ReleaseState(True, "DEV", "개발 트리 — git 검사 생략")
    if role not in (ROLE_PROD, ROLE_REAL):
        return ReleaseState(False, "ROLE_UNKNOWN", f"알 수 없는 역할: {role}")

    code, dirty = _git(root, "status", "--porcelain")
    if code != 0:
        return ReleaseState(False, "GIT_FAILED", dirty)
    if dirty:
        first = dirty.splitlines()[0]
        return ReleaseState(False, "TREE_DIRTY", f"수정된 파일이 있다: {first}")

    # 릴리스 커밋에는 release/* 태그 외에 다른 태그(개발 트리에서 만들어
    # push된 메모용 태그 등)가 동시에 붙을 수 있다. `describe --exact-match`
    # 는 그중 아무거나 하나를 골라 반환하고 release/*를 우대하지 않으므로,
    # 엉뚱한 태그가 먼저 걸리면 코드는 그대로인데도 운영이 영구히 거부당한다
    # (원인도 그 엉뚱한 태그 이름으로 찍혀 HEAD가 움직인 것처럼 보인다).
    # HEAD를 가리키는 태그를 전부 받아 release/*가 있는지 직접 확인한다.
    #
    # git 명령 자체의 실패(원인: 저장소 손상, git 없음 등)와 "release 태그가
    # 없다"는 서로 다른 사유다. 둘을 같은 reason으로 뭉개면 08:00 재기동
    # 로그의 한 줄만 보는 운영자가 원인을 구분할 수 없다.
    code, tags_out = _git(root, "tag", "--points-at", "HEAD")
    if code != 0:
        return ReleaseState(False, "GIT_FAILED", tags_out)
    tags_here = [t for t in tags_out.splitlines() if t]
    release_tags = [t for t in tags_here if t.startswith(RELEASE_TAG_PREFIX)]
    if release_tags:
        return ReleaseState(True, "AT_RELEASE_TAG", release_tags[0])
    detail = tags_here[0] if tags_here else "태그 없음"
    return ReleaseState(False, "NOT_AT_RELEASE_TAG", detail)


def check_mode(role: str | None, mode: str | None) -> ReleaseState:
    """역할과 KIS_MODE의 짝이 맞는가.

    값은 고치지 않고 그대로 비교한다. 코드가 `== "REAL"`로 판단하므로 소문자나
    빈 값은 어느 쪽 계좌도 아니다. 설정이 아예 없을 때만 main.py의 기본값인
    PAPER로 본다.
    """
    if role is None:
        return ReleaseState(False, "ROLE_MISSING", f"{ROLE_FILE}이 없다")
    allowed = _ROLE_MODES.get(role)
    if allowed is None:
        return ReleaseState(False, "ROLE_UNKNOWN", f"알 수 없는 역할: {role}")
    effective = "PAPER" if mode is None else mode
    if effective not in allowed:
        return ReleaseState(
            False,
            "MODE_MISMATCH",
            f"역할 {role} 폴더에서 KIS_MODE={effective}는 쓸 수 없다"
            f"(허용: {', '.join(sorted(allowed))})",
        )
    return ReleaseState(True, "MODE_OK", f"역할 {role}, KIS_MODE={effective}")


def _setting(
    root: Path, name: str, environ: Mapping[str, str] | None = None
) -> str | None:
    """main.py가 보게 될 설정 값. 이미 있는 환경변수가 `.env`를 이긴다."""
    # 지연 임포트: --check는 .env를 보지 않으므로 dotenv 없이도 돌아야 한다.
    from dotenv import dotenv_values

    env = os.environ if environ is None else environ
    if name in env:
        return env[name]
    return dotenv_values(Path(root) / ".env").get(name)


def read_mode(root: Path, environ: Mapping[str, str] | None = None) -> str | None:
    """main.py가 보게 될 KIS_MODE."""
    return _setting(root, "KIS_MODE", environ)


def _state_dir(root: Path, environ: Mapping[str, str] | None = None) -> Path:
    """봇이 today_state.json을 쓸 폴더. DRY_RUN이면 main.py가 바꿔 쓴다."""
    if _setting(root, "DRY_RUN", environ) == "1":
        value = _setting(root, "DRY_RUN_STATE_DIR", environ) or "data/dry_run/state"
    else:
        value = _setting(root, "STATE_DIR", environ) or "data/state"
    return Path(root) / value


def check_start_state(
    root: Path, environ: Mapping[str, str] | None = None
) -> ReleaseState:
    """봇을 띄워도 되는가 — 릴리스 상태, 모드, 상태 폴더를 함께 본다.

    워치독·런처·재시작 스크립트가 모두 이것을 쓴다.
    """
    role = read_role(root)
    state = check_release_state(root, role)
    if not state.ok:
        return state
    mode_state = check_mode(role, read_mode(root, environ))
    if not mode_state.ok:
        return mode_state
    # 봇은 이 폴더를 만들지 않는다. 없으면 기동은 되지만 첫 매수 때 상태 저장이 실패한다.
    state_dir = _state_dir(root, environ)
    if not state_dir.is_dir():
        return ReleaseState(False, "STATE_DIR_MISSING", f"상태 폴더를 먼저 만든다: {state_dir}")
    return state


def require_prod(root: Path) -> None:
    """계좌 전체를 건드리는 스크립트는 운영 트리에서만 돈다.

    개발 트리는 운영과 모의계좌를 공유한다. 여기서 전량 청산 같은 계좌 단위
    작업을 돌리면 운영이 들고 있는 포지션까지 팔린다. 역할이 prod가 아니면
    (역할이 없어도 마찬가지로) 즉시 거부한다 — fail-closed.
    """
    role = read_role(root)
    if role != ROLE_PROD:
        print(
            f"[거부] 계좌 전체를 건드리는 작업은 운영 트리에서만 실행합니다. "
            f"현재 역할: {role or '(.stock-role 없음)'}"
        )
        raise SystemExit(2)


def main(argv: list[str] | None = None) -> int:
    """통과 0, 실패 1.

    `--check`는 역할과 릴리스 상태만, `--check-start`는 KIS_MODE까지 본다.
    """
    args = sys.argv[1:] if argv is None else argv
    root = Path(__file__).resolve().parents[2]
    role = read_role(root)
    if "--check-start" in args:
        state = check_start_state(root)
    else:
        state = check_release_state(root, role)
    print(f"role={role or '(없음)'} ok={state.ok} reason={state.reason} detail={state.detail}")
    return 0 if state.ok else 1


if __name__ == "__main__":
    sys.exit(main())

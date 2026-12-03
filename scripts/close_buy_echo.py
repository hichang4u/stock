"""E1: record a 14:55 prediction of the external close-buy list, then score it.

Spec: docs/superpowers/specs/2026-11-30-close-buy-echo-collector-design.md (registered at 302deea).
Public Naver quotes only. No KIS calls, no access to the production tree, no orders.

    python scripts/close_buy_echo.py snapshot --date 2026-12-01 [--trial]
    python scripts/close_buy_echo.py truth --date 2026-12-01 --url <post> --posted 14:58
        --pick 263860:지니언스:1 --pick 042510:라온시큐어:1 --pick 009150:삼성전기:3  (one line)
    python scripts/close_buy_echo.py report
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import math
import re
import sys
import time as _time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from datetime import time as wall_time
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.market_calendar import is_late_open  # noqa: E402

KST = timezone(timedelta(hours=9))
RULE_VERSION = "R0@302deea"
RANK_URL = "https://m.stock.naver.com/api/stocks/priceTop/{market}"
QUOTE_URL = "https://polling.finance.naver.com/api/realtime/domestic/stock/{code}"
MARKETS = ("KOSPI", "KOSDAQ")
PAGE_SIZE = 100
TOP_N = 30
MIN_CHANGE_PCT = 2.0
MIN_PRICE_TO_HIGH = 0.94
PICKS = 3
START = wall_time(14, 54, 30)
DEADLINE = wall_time(14, 56, 0)
LATE_OPEN_SHIFT = timedelta(hours=1)
MAX_WAIT_SEC = 900
REQUEST_TIMEOUT = 5.0
OUTPUT = ROOT / "data" / "close_buy_echo"
VERDICT_DAYS = 20
MIN_MEAN_HIT = 1.0
MIN_MEAN_EXCESS = 0.5
MIN_POOL_RECALL = 0.6


# ── 순수 규칙 ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Row:
    code: str
    name: str
    kind: str  # stock | etf | etn | ...
    change_pct: float
    value: float  # 누적 거래대금(원)
    price: float
    halted: bool


def _number(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field}: boolean")
    if isinstance(value, str):
        value = value.replace(",", "").strip()
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field}: not a number ({value!r})") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field}: not finite")
    return number


def parse_rank_rows(payload: Any) -> list[Row]:
    """`priceTop` 응답의 `stocks`를 Row로 바꾼다. 형식이 어긋나면 ValueError."""
    if not isinstance(payload, dict) or not isinstance(payload.get("stocks"), list):
        raise ValueError("rank payload without stocks")
    rows = []
    for item in payload["stocks"]:
        if not isinstance(item, dict):
            raise ValueError("rank row is not an object")
        code = item.get("itemCode")
        if not isinstance(code, str) or not re.fullmatch(r"[0-9A-Z]{6}", code):
            raise ValueError(f"invalid itemCode {code!r}")
        stop = item.get("tradeStopType")
        rows.append(Row(
            code=code,
            name=str(item.get("stockName") or ""),
            kind=str(item.get("stockEndType") or ""),
            change_pct=_number(item.get("fluctuationsRatio"), "fluctuationsRatio"),
            value=_number(item.get("accumulatedTradingValueRaw"), "accumulatedTradingValueRaw"),
            price=_number(item.get("closePriceRaw"), "closePriceRaw"),
            halted=isinstance(stop, dict) and stop.get("name") not in (None, "TRADING"),
        ))
    return rows


def universe(rows: Iterable[Row]) -> list[Row]:
    """4절 1단계: 주식만, 우선주(코드 끝자리 0 아님)·거래정지 제외. 같은 코드는 한 번만."""
    seen: dict[str, Row] = {}
    for row in rows:
        if row.kind == "stock" and row.code.endswith("0") and not row.halted:
            seen.setdefault(row.code, row)
    return list(seen.values())


def by_value(rows: Iterable[Row]) -> list[Row]:
    return sorted(rows, key=lambda r: (-r.value, r.code))


def risers(rows: Iterable[Row]) -> list[Row]:
    """4절 1 ~ 3단계: 거래대금 상위 30 중 등락률 +2.0% 이상."""
    top = by_value(universe(rows))[:TOP_N]
    return [r for r in top if r.change_pct >= MIN_CHANGE_PCT]


def finalize(candidates: Iterable[Row], highs: dict[str, float]) -> dict[str, Any]:
    """4절 4 ~ 6단계. highs에 없는 종목이 있으면 ValueError(조용히 빼지 않는다)."""
    candidates = list(candidates)
    missing = [r.code for r in candidates if r.code not in highs]
    if missing:
        raise ValueError(f"missing high prices: {missing}")
    pool = [r for r in candidates
            if highs[r.code] > 0 and r.price / highs[r.code] >= MIN_PRICE_TO_HIGH]
    ranked = sorted(pool, key=lambda r: (-(r.change_pct * r.value), -r.value, r.code))
    predicted = ranked[:PICKS]
    r1 = by_value(pool)[:PICKS]
    star = by_value(predicted)[0].code if predicted else None
    return {
        "pool": [r.code for r in pool],
        "predicted": [r.code for r in predicted],
        "r1": [r.code for r in r1],
        "star": star,
    }


def evaluate_day(prediction: dict[str, Any], truth_codes: list[str],
                 truth_star: str | None) -> dict[str, Any]:
    """6절의 날마다 재는 값."""
    pool, predicted = set(prediction["pool"]), set(prediction["predicted"])
    truth = set(truth_codes)
    in_pool = len(pool & truth)
    expected = len(predicted) * in_pool / len(pool) if pool else 0.0
    hit = len(predicted & truth)
    return {
        "hit": hit,
        "in_pool": in_pool,
        "random_expected": expected,
        "excess": hit - expected,
        "pool_recall": in_pool / len(truth) if truth else 0.0,
        "star_hit": (prediction.get("star") == truth_star) if truth_star else None,
    }


def verdict(days: list[dict[str, Any]]) -> dict[str, Any]:
    """6절 판정. 평가일이 20일 미만이면 PENDING."""
    n = len(days)
    if n == 0:
        return {"days": 0, "status": "PENDING"}
    mean = {k: sum(d[k] for d in days) / n for k in ("hit", "excess", "pool_recall")}
    result = {"days": n, "mean_hit": mean["hit"], "mean_excess": mean["excess"],
              "mean_pool_recall": mean["pool_recall"]}
    if n < VERDICT_DAYS:
        return {**result, "status": "PENDING"}
    ok = (mean["hit"] >= MIN_MEAN_HIT and mean["excess"] >= MIN_MEAN_EXCESS
          and mean["pool_recall"] >= MIN_POOL_RECALL)
    return {**result, "status": "PARTIAL" if ok else "NOT_REPRODUCED"}


def rows_from_krx(rows: Iterable[dict[str, Any]]) -> tuple[list[Row], dict[str, float]]:
    """KRX 일별매매정보(종가 기준) → Row·고가. 설계 표본 회귀 시험용."""
    out, highs = [], {}
    for r in rows:
        row = Row(code=r["ISU_CD"], name=r["ISU_NM"], kind="stock",
                  change_pct=_number(r["FLUC_RT"], "FLUC_RT"),
                  value=_number(r["ACC_TRDVAL"], "ACC_TRDVAL"),
                  price=_number(r["TDD_CLSPRC"], "TDD_CLSPRC"), halted=False)
        out.append(row)
        highs[row.code] = _number(r["TDD_HGPRC"], "TDD_HGPRC")
    return out, highs


# ── 시각 ──────────────────────────────────────────────────────────────────


def window(day: date) -> tuple[datetime, datetime]:
    shift = LATE_OPEN_SHIFT if is_late_open(day.strftime("%Y%m%d")) else timedelta(0)
    start = datetime.combine(day, START, KST) + shift
    return start, datetime.combine(day, DEADLINE, KST) + shift


# ── 저장 ──────────────────────────────────────────────────────────────────


def write_once(path: Path, obj: Any) -> str:
    """새 파일로만 쓴다(있으면 FileExistsError). 쓴 바이트의 SHA-256을 돌려준다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(obj, ensure_ascii=False, allow_nan=False, indent=1) + "\n").encode()
    temporary = None
    try:
        with NamedTemporaryFile("wb", dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(data)
        path.hardlink_to(temporary)
    finally:
        if temporary is not None:
            temporary.unlink()
    return hashlib.sha256(data).hexdigest()


def append_index(out_dir: Path, entry: dict[str, Any]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(entry, ensure_ascii=False) + "\n").encode()
    with open(out_dir / "index.jsonl", "ab") as handle:
        handle.write(line)


# ── 수집 ──────────────────────────────────────────────────────────────────


class Collector:
    def __init__(self, client: httpx.Client, clock: Callable[[], datetime] | None = None,
                 sleep: Callable[[float], None] = _time.sleep) -> None:
        self.client = client
        self.clock = clock or (lambda: datetime.now(KST))
        self.sleep = sleep
        self.requests: list[dict[str, Any]] = []

    def _get(self, url: str, params: dict[str, Any] | None = None) -> Any:
        last: Exception | None = None
        for attempt in (1, 2):
            started = self.clock()
            try:
                response = self.client.get(url, params=params, timeout=REQUEST_TIMEOUT)
                self.requests.append({"url": url, "params": params, "attempt": attempt,
                                      "requested_at": started.isoformat(),
                                      "received_at": self.clock().isoformat(),
                                      "status": response.status_code})
                response.raise_for_status()
                return response.json()
            except (httpx.HTTPError, ValueError) as exc:
                last = exc
                self.requests.append({"url": url, "attempt": attempt, "error": repr(exc)})
        raise RuntimeError(f"source failed: {url}: {last!r}")

    def collect(self, day: date) -> tuple[dict[str, Any], dict[str, Any]]:
        start, deadline = window(day)
        wait = (start - self.clock()).total_seconds()
        if wait > MAX_WAIT_SEC:
            raise RuntimeError(f"too early: window opens {start.isoformat()}")
        if wait > 0:
            self.sleep(wait)
        snapshot: dict[str, Any] = {"date": day.isoformat(), "rule": RULE_VERSION,
                                    "window": [start.isoformat(), deadline.isoformat()],
                                    "late_open_day": start.time() != START,
                                    "started_at": self.clock().isoformat()}
        prediction: dict[str, Any] = {"date": day.isoformat(), "rule": RULE_VERSION}
        try:
            pages = {m: self._get(RANK_URL.format(market=m), {"page": 1, "pageSize": PAGE_SIZE})
                     for m in MARKETS}
            snapshot["rank_pages"] = pages
            if not any(isinstance(p, dict) and p.get("marketStatus") == "OPEN"
                       for p in pages.values()):
                status = "SKIP_CLOSED"
            else:
                rows = [r for p in pages.values() for r in parse_rank_rows(p)]
                chosen = risers(rows)
                quotes = {r.code: self._get(QUOTE_URL.format(code=r.code)) for r in chosen}
                snapshot["quotes"] = quotes
                highs = {code: _number(q["datas"][0]["highPriceRaw"], "highPriceRaw")
                         for code, q in quotes.items()}
                result = finalize(chosen, highs)
                names = {r.code: r.name for r in rows}
                prediction.update(result)
                prediction["top30_risers"] = [asdict(r) for r in chosen]
                prediction["names"] = {c: names.get(c, "") for c in result["pool"]}
                status = "OK"
        except (RuntimeError, ValueError, KeyError, IndexError, TypeError) as exc:
            status = "SOURCE_ERROR"
            snapshot["error"] = repr(exc)
        finished = self.clock()
        if status == "OK" and finished >= deadline:
            status = "LATE"
        snapshot.update(requests=self.requests, finished_at=finished.isoformat())
        prediction.update(status=status, recorded_at=finished.isoformat())
        return snapshot, prediction


def save_snapshot(out_dir: Path, day: date, snapshot: dict[str, Any],
                  prediction: dict[str, Any]) -> dict[str, Any]:
    folder = out_dir / f"{day:%Y%m%d}"
    entry = {"date": day.isoformat(), "status": prediction["status"],
             "snapshot_sha256": write_once(folder / "snapshot.json", snapshot),
             "prediction_sha256": write_once(folder / "prediction.json", prediction),
             "written_at": datetime.now(KST).isoformat()}
    append_index(out_dir, entry)
    return entry


# ── 정답 ──────────────────────────────────────────────────────────────────


def parse_pick(text: str) -> dict[str, Any]:
    parts = text.split(":")
    if len(parts) != 3 or not re.fullmatch(r"[0-9A-Z]{6}", parts[0]) or not parts[1]:
        raise argparse.ArgumentTypeError("--pick CODE:NAME:STARS")
    stars = int(parts[2])
    if not 1 <= stars <= 5:
        raise argparse.ArgumentTypeError("stars must be 1..5")
    return {"code": parts[0], "name": parts[1], "stars": stars}


def fetch_post(client: httpx.Client, url: str) -> dict[str, Any]:
    page = client.get(url, timeout=REQUEST_TIMEOUT)
    page.raise_for_status()
    text = page.text

    def meta(pattern: str) -> str | None:
        found = re.search(pattern, text, re.S | re.I)
        return html.unescape(found.group(1).strip()) if found else None

    image_url = meta(r'property="og:image" content="([^"]+)"')
    if not image_url:
        raise ValueError("attachment (og:image) not found")
    image = client.get(image_url, timeout=REQUEST_TIMEOUT)
    image.raise_for_status()
    return {"url": url, "canonical": meta(r'<link rel="canonical" href="([^"]+)"'),
            "title": meta(r"<title>(.*?)</title>"),
            "author": meta(r'<meta name="author" content="([^"]+)"'),
            "attachment_url": image_url,
            "attachment_sha256": hashlib.sha256(image.content).hexdigest(),
            "attachment_bytes": len(image.content),
            "attachment_last_modified": image.headers.get("last-modified")}


def build_truth(day: date, posted: str, picks: list[dict[str, Any]],
                post: dict[str, Any]) -> dict[str, Any]:
    wall_time.fromisoformat(posted)
    marker = f"{day:%m.%d}"
    if marker not in (post.get("title") or ""):
        raise ValueError(f"post title does not carry {marker}: {post.get('title')!r}")
    codes = [p["code"] for p in picks]
    if len(set(codes)) != len(codes):
        raise ValueError("duplicate pick codes")
    stars = [p for p in picks if p["stars"] == 3]
    return {"date": day.isoformat(), "posted_at": posted, "picks": picks,
            "star": stars[0]["code"] if len(stars) == 1 else None,
            "post": post, "entered_at": datetime.now(KST).isoformat()}


# ── 평가표 ────────────────────────────────────────────────────────────────


def load_days(out_dir: Path) -> tuple[list[dict[str, Any]], dict[str, int]]:
    days: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for folder in sorted(p for p in out_dir.glob("[0-9]" * 8) if p.is_dir()):
        pred_path, truth_path = folder / "prediction.json", folder / "truth.json"
        if not pred_path.exists():
            continue
        prediction = json.loads(pred_path.read_text(encoding="utf-8"))
        counts[prediction["status"]] = counts.get(prediction["status"], 0) + 1
        if prediction["status"] != "OK" or not truth_path.exists():
            continue
        truth = json.loads(truth_path.read_text(encoding="utf-8"))
        scored = evaluate_day(prediction, [p["code"] for p in truth["picks"]], truth.get("star"))
        days.append({"date": folder.name, "pool_size": len(prediction["pool"]),
                     "predicted": prediction["predicted"],
                     "truth": [p["code"] for p in truth["picks"]], **scored})
    return days, counts


def report(out_dir: Path) -> str:
    days, counts = load_days(out_dir)
    lines = ["| 날짜 | 후보군 | 예측 | 정답 | 적중 | 후보군 포함 | 우연 기대 | ★★★ |",
             "|---|---:|---|---|---:|---:|---:|---|"]
    for d in days:
        star = "—" if d["star_hit"] is None else ("적중" if d["star_hit"] else "빗나감")
        lines.append(f"| {d['date']} | {d['pool_size']} | {','.join(d['predicted'])} | "
                     f"{','.join(d['truth'])} | {d['hit']} | {d['in_pool']} | "
                     f"{d['random_expected']:.2f} | {star} |")
    lines.append(f"\n상태별 기록: {counts}")
    lines.append(f"판정: {json.dumps(verdict(days), ensure_ascii=False)}")
    return "\n".join(lines)


# ── 진입점 ────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    snap = sub.add_parser("snapshot")
    snap.add_argument("--date", type=date.fromisoformat, default=None,
                      help="YYYY-MM-DD (기본: 오늘. 작업 스케줄러는 날짜 없이 부른다)")
    snap.add_argument("--trial", action="store_true", help="0단계 확인용. 평가일로 세지 않는다")
    snap.add_argument("--out-dir", type=Path, default=OUTPUT)
    tru = sub.add_parser("truth")
    tru.add_argument("--date", type=date.fromisoformat, required=True)
    tru.add_argument("--url", required=True)
    tru.add_argument("--posted", required=True, help="게시 시각 HH:MM(사이트 표시)")
    tru.add_argument("--pick", type=parse_pick, action="append", required=True)
    tru.add_argument("--out-dir", type=Path, default=OUTPUT)
    rep = sub.add_parser("report")
    rep.add_argument("--out-dir", type=Path, default=OUTPUT)
    args = parser.parse_args(argv)

    headers = {"User-Agent": "Mozilla/5.0"}
    if args.command == "snapshot":
        args.date = args.date or datetime.now(KST).date()
        if args.date != datetime.now(KST).date() or args.date.weekday() >= 5:
            parser.error("snapshot runs live on today's weekday only")
        out_dir = args.out_dir / "trial" if args.trial else args.out_dir
        if (out_dir / f"{args.date:%Y%m%d}" / "prediction.json").exists():
            parser.error("already recorded for this date")
        with httpx.Client(headers=headers) as client:
            snapshot, prediction = Collector(client).collect(args.date)
        snapshot["trial"] = prediction["trial"] = args.trial
        entry = save_snapshot(out_dir, args.date, snapshot, prediction)
        print(json.dumps({**entry, "predicted": prediction.get("predicted"),
                          "pool": prediction.get("pool")}, ensure_ascii=False))
        return 0 if prediction["status"] in ("OK", "SKIP_CLOSED") else 1
    if args.command == "truth":
        with httpx.Client(headers=headers, follow_redirects=True) as client:
            post = fetch_post(client, args.url)
        truth = build_truth(args.date, args.posted, args.pick, post)
        path = args.out_dir / f"{args.date:%Y%m%d}" / "truth.json"
        digest = write_once(path, truth)
        append_index(args.out_dir, {"date": args.date.isoformat(), "truth_sha256": digest,
                                    "written_at": truth["entered_at"]})
        print(json.dumps({"path": str(path), "sha256": digest}, ensure_ascii=False))
        return 0
    print(report(args.out_dir))
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""C2 수집기 — 승인 문서 §7.

문서: docs/superpowers/specs/2026-11-25-c2-close-buy-catalyst-rs-hypothesis.md

규칙은 scripts/c2_rule.py(문서 부록 A와 바이트 단위로 같다)가 정한다.
이 파일은 입력을 모으고 기록만 한다.
KIS·운영 트리·주문 경로를 쓰지 않는다. 소스는 네이버 분봉·시세, KIND 오늘의 공시, KRX OPEN API다.

하위 명령 (시각은 KST, 기본 날짜는 오늘)
  decide  [--date D]           D 15:20:00~15:25:00 결정 스냅샷
                               (15:19에 띄우면 15:20:03까지 기다린다)
  capture [--date D]           D 장 마감 뒤: D 랭크 1~5와 직전 결정일 랭크 1의 D 분봉 전부 저장.
                               이어서 지난 날짜 분봉이 KRX 공식 거래량과 다르면 다시 받는다
  nxt     --slot 0830|0849     직전 결정일 랭크 1의 NXT 프리마켓 스냅샷 (08:30:00 / 08:49:30)
  settle  [--date D]           KRX 공식 값이 게시된 결정일들을 정산 (D를 주면 그날만)
  report                       결정·정산 표와 판정 표본 상태
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
import time as _time
import traceback
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from datetime import time as wall_time
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import c2_rule as rule  # noqa: E402
from scripts.close_buy_echo import append_index, write_once  # noqa: E402
from src.market_calendar import is_late_open  # noqa: E402

KST = timezone(timedelta(hours=9))
OUTPUT = ROOT / "data" / "c2"
RULE_FILE = Path(rule.__file__)
COLLECTOR_VERSION = "c2-collect-3"

KIND_URL = "https://kind.krx.co.kr/disclosure/todaydisclosure.do"
STOCK_MINUTE_URL = "https://api.stock.naver.com/chart/domestic/item/{code}/minute"
INDEX_MINUTE_URL = "https://api.stock.naver.com/chart/domestic/index/{index}/minute"
STOCK_DAY_URL = "https://api.stock.naver.com/chart/domestic/item/{code}/day"
QUOTE_URL = "https://polling.finance.naver.com/api/realtime/domestic/stock/{code}"
BASIC_URL = "https://m.stock.naver.com/api/stock/{code}/basic"
SESSION_PROBE = "005930"  # 장 상태(OPEN/CLOSE)를 볼 대표 종목
UA = {"User-Agent": "Mozilla/5.0"}
TIMEOUT = 5.0

# 15:19 봉이 네이버에 다 올라온 뒤. 12/03 E1: 15:20:04에는 종목 18/20개가 15:18 봉까지만 있었고
# KOSPI 15:19 봉도 덜 찬 값이었다(c2-collect-1 결함, 설계 문서 §6).
# 결정 기록 마감 15:25:00 안에서 늦춘다.
START = wall_time(15, 22, 0)
EARLIEST = wall_time(15, 10, 0)  # 이보다 일찍 띄우면 거부(실수 방지)
FETCH_STOP = wall_time(15, 24, 0)  # 이 뒤에는 후보를 더 받지 않는다(결정 기록 마감 15:25:00 여유)
KIND_PAGE_SIZE = 100
KIND_MAX_PAGES = 20
NXT_SLOTS = {"0830": wall_time(8, 30, 0), "0849": wall_time(8, 49, 30)}
MAX_WAIT_SEC = 900
# 지난 분봉을 다시 받아 볼 기간(달력일).
# 12/10에 5거래일 전은 나왔고, 12/02에 8거래일 전은 빈 응답이었다.
REPAIR_DAYS = 14

# KIND 종목 표시 → C2 시장조치 플래그. 무해 표시는 무시한다.
# 대응표에 없는 표시가 붙으면 그 종목은 미수집(None)으로 둔다.
FLAG_OF_ICON = {
    "관리종목": "ADMIN",
    "투자주의환기종목": "CAUTION_ENV",
    "투자경고종목": "WARNING",
    "투자위험종목": "RISK",
    "단기과열종목": "OVERHEAT",
    "정리매매": "LIQUIDATION",
    "정리매매종목": "LIQUIDATION",
    "매매거래정지": "HALTED",
    "거래정지": "HALTED",
}
BENIGN_ICONS = {
    "유가증권",
    "코스닥",
    "코넥스",
    "기타",
    "KOSPI200",
    "KRX300",
    "V100",
    "KOSDAQ150",
    "KTOP30",
    "저PBR",
    "투자주의종목",
    "시총·주가미달상폐",
    "해당보고서 이후에 정정된 보고서 있음",
}
MARKET_OF = {"유가증권": "KOSPI", "코스닥": "KOSDAQ", "코넥스": "KONEX"}


# ── 순수 함수 ─────────────────────────────────────────────────────────────


def tick_size(price: int) -> int:
    for limit, tick in (
        (2_000, 1),
        (5_000, 5),
        (20_000, 10),
        (50_000, 50),
        (200_000, 100),
        (500_000, 500),
    ):
        if price < limit:
            return tick
    return 1_000


def price_limits(base: int) -> tuple[int, int]:
    """기준가 → (상한가, 하한가). 폭 = 기준가×30%를 기준가 호가단위로 절사.
    KRX 11/17~12/01 일별 자료로 상한가 163건·하한가 10건 일치.
    신규상장 첫날만 다르다(c2 수집기 설계 §3)."""
    tb = tick_size(base)
    width = (base * 3 // 10) // tb * tb
    up = base + width
    up -= up % tick_size(up)
    lo = base - width
    rem = lo % tick_size(lo)
    if rem:
        lo += tick_size(lo) - rem
    return up, lo


def parse_kind_page(text: str) -> tuple[int | None, list[dict[str, Any]]]:
    """KIND 오늘의 공시 한 쪽 → (전체 건수, 행). 행: time, id, company5, market, title, icons."""
    m = re.search(r"전체\s*<em>([\d,]+)</em>\s*건", text)
    total = int(m.group(1).replace(",", "")) if m else None
    rows = []
    for tr in re.findall(r'<tr id="parkman"[^>]*>(.*?)</tr>', text, re.S):
        t = re.search(r'class="first txc">\s*(\d\d:\d\d)', tr)
        a = re.search(r"openDisclsViewer\('(\d+)'", tr)
        c = re.search(r"companysummary_open\('(\w+)'\)", tr)
        title = re.search(r"openDisclsViewer\('\d+','[^']*'\)\" title='([^']*)'", tr)
        icons = re.findall(r"class='vmiddle legend' alt='([^']+)'", tr)
        market = next((i for i in icons if i in MARKET_OF or i == "기타"), None)
        rows.append(
            {
                "time": t.group(1) if t else None,
                "id": a.group(1) if a else None,
                "company5": c.group(1) if c else None,
                "market": market,
                "title": html.unescape(title.group(1)) if title else None,
                "icons": icons,
            }
        )
    return total, rows


def kind_disclosures(rows: list[dict[str, Any]], d0: date) -> list[dict[str, Any]]:
    """KIND 행 → 규칙 입력. 분 단위 시각은 HH:MM:59+09:00(보수적 상한, 문서 §3.2)."""
    out = []
    for r in rows:
        ok_time = isinstance(r.get("time"), str) and re.fullmatch(r"\d\d:\d\d", r["time"])
        out.append(
            {
                "ticker": ticker_of(r.get("company5")),
                "title": r.get("title"),
                "published_at": f"{d0.isoformat()}T{r['time']}:59+09:00" if ok_time else None,
                "source": "KIND",
                "id": r.get("id"),
                "market": MARKET_OF.get(r.get("market") or ""),
            }
        )
    return out


def ticker_of(company5: Any) -> str | None:
    """KIND 회사코드(5자리) → 보통주 종목코드(끝자리 0)."""
    if not isinstance(company5, str) or not re.fullmatch(r"[0-9A-Z]{5}", company5):
        return None
    return company5 + "0"


def flags_of(icons: list[str], trade_stop: str | None) -> list[str] | None:
    flags = set()
    for icon in icons:
        if icon in FLAG_OF_ICON:
            flags.add(FLAG_OF_ICON[icon])
        elif icon not in BENIGN_ICONS:
            return None  # 처음 보는 표시 → 미수집으로 둔다(문서 §7)
    if trade_stop is None:
        return None
    if trade_stop != "TRADING":
        flags.add("HALTED")
    return sorted(flags)


def _label(bar: dict[str, Any]) -> str:
    return str(bar.get("localDateTime", ""))[8:12]


def bar_metrics(bars: list[dict[str, Any]]) -> dict[str, Any]:
    """네이버 1분봉(라벨 = 분의 시작) → p1450·p1520·창/하루 거래대금. 값은 문자열(정확한 십진)."""
    reg = sorted((b for b in bars if "0900" <= _label(b) <= "1519"), key=_label)

    def last_close(upto: str) -> str | None:
        got = [b for b in reg if _label(b) <= upto]
        return None if not got else str(Decimal(str(got[-1]["currentPrice"])))

    def value(lo: str, hi: str) -> str | None:
        if not reg:
            return None
        total = sum(
            Decimal(str(b["accumulatedTradingVolume"])) * Decimal(str(b["currentPrice"]))
            for b in reg
            if lo <= _label(b) <= hi
        )
        return str(total)

    return {
        "p1450": last_close("1449"),
        "p1520": last_close("1519"),
        "window_value": value("1450", "1519"),
        "day_value": value("0900", "1519"),
        "last_label": _label(reg[-1]) if reg else None,
        "bars": len(reg),
    }


def index_metrics(bars: list[dict[str, Any]]) -> dict[str, Any]:
    m = bar_metrics(bars)
    labels = {_label(b) for b in bars}
    window = {
        f"{h:02d}{mm:02d}"
        for h in (14, 15)
        for mm in range(60)
        if "1450" <= f"{h:02d}{mm:02d}" <= "1519"
    }
    return {
        "p1450": m["p1450"],
        "p1520": m["p1520"],
        "window_complete": window <= labels,
        "last_label": m["last_label"],
    }


def base_price(quote: dict[str, Any]) -> int | None:
    """네이버 실시간 시세 → 기준가(= 현재가 − 전일대비, 부호는 compareToPreviousPrice.code)."""
    try:
        close = int(str(quote["closePriceRaw"]))
        change = int(str(quote["compareToPreviousClosePriceRaw"]))
        code = str((quote.get("compareToPreviousPrice") or {}).get("code"))
    except (KeyError, ValueError, TypeError):
        return None
    sign = {"1": 1, "2": 1, "3": 0, "4": -1, "5": -1}.get(code)
    if sign is None:
        return None
    return close - sign * abs(change)


def stock_kind(code: str, name: str | None, end_type: str | None) -> str | None:
    if end_type is None or name is None:
        return None
    if end_type != "stock" or not code.endswith("0"):
        return "OTHER"  # ETF·ETN·우선주 등
    if "스팩" in name or name.endswith("리츠") or "인프라" in name:
        return "OTHER"
    return "COMMON"


def listed_sessions(day_bars: list[dict[str, Any]], d0: date) -> int | None:
    if not isinstance(day_bars, list):
        return None
    key = d0.strftime("%Y%m%d")
    return sum(1 for b in day_bars if str(b.get("localDate", "")) < key)


def bars_complete(bars: list[dict[str, Any]], official_volume: Any) -> bool:
    """문서 §3.3 (B): 그날 KRX 단독 분봉 전부의 거래량 합 = KRX 공식 총거래량."""
    try:
        official = int(str(official_volume))
    except (TypeError, ValueError):
        return False
    return bool(bars) and sum(int(b["accumulatedTradingVolume"]) for b in bars) == official


def settle_input(
    stock: dict[str, Any],
    krx_d0: dict[str, Any] | None,
    bars_d0: list | None,
    d1_day: str | None,
    krx_d1: dict[str, Any] | None,
    bars_d1: list | None,
) -> dict:
    """결정 행의 종목 입력 + 정산 값 → c2_rule.settle_ticker 입력."""
    s = dict(stock)
    s.update(close=None, close_source=None, close_auction_volume=None, auction_volume_source=None)
    if krx_d0:
        s.update(close=krx_d0.get("TDD_CLSPRC"), close_source="KRX_OFFICIAL")
        if bars_d0 is not None and bars_complete(bars_d0, krx_d0.get("ACC_TRDVOL")):
            auction = [b for b in bars_d0 if _label(b) == "1530"]
            s.update(
                close_auction_volume=int(auction[0]["accumulatedTradingVolume"]) if auction else 0,
                auction_volume_source="KRX_ONLY_BARS_PROVEN",
            )
    d1: dict[str, Any] = {}
    if krx_d1:
        close1, chg1 = int(krx_d1["TDD_CLSPRC"]), int(krx_d1["CMPPREVDD_PRC"])
        base = close1 - chg1
        lower = price_limits(base)[1]
        opn = int(krx_d1["TDD_OPNPRC"] or 0)
        halted = opn == 0 or int(krx_d1["ACC_TRDVOL"] or 0) == 0
        d1 = {
            "date": d1_day,
            "open": opn or None,
            "open_source": "KRX_OFFICIAL",
            "base": base,
            "base_source": "KRX_OFFICIAL",
            "lower_limit": lower,
            "halted": halted,
            "open_auction_volume": None,
            "open_auction_volume_source": None,
            "delayed_exit": None,
        }
        proven = bars_d1 is not None and bars_complete(bars_d1, krx_d1.get("ACC_TRDVOL"))
        if proven and bars_d1 is not None:
            first = [b for b in bars_d1 if _label(b) == "0900"]
            d1.update(
                open_auction_volume=int(first[0]["accumulatedTradingVolume"]) if first else 0,
                open_auction_volume_source="BAR_0900_UPPER_BOUND",
            )
            for b in sorted(bars_d1, key=_label):
                if not ("0901" <= _label(b) <= "1530"):
                    continue
                low, vol = int(b["lowPrice"]), int(b["accumulatedTradingVolume"])
                if not halted and low > lower and vol * low >= rule.MIN_FILL_VALUE:
                    d1["delayed_exit"] = {
                        "date": d1_day,
                        "price": low,
                        "bar_value": vol * low,
                        "bar": _label(b),
                        "source": "KRX_ONLY_BARS_PROVEN",
                    }
                    break
    s["d1"] = d1 or None
    return s


def recheck(
    day: dict[str, Any],
    stock_bars: dict[str, list[dict[str, Any]]],
    index_bars: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    """입력 검증(문서 §3.1 INPUT_CHECK_ONLY).

    장 마감 뒤 받은 완전한 분봉으로 같은 규칙을 다시 돌린다.
    결정은 바꾸지 않는다. 스냅샷 값과 다른 종목·지수와 다시 돌린 결과만 남긴다."""
    new = json.loads(json.dumps(day))
    diffs: dict[str, Any] = {}
    keys = ("p1450", "p1520", "window_value", "day_value")
    for code, bars in stock_bars.items():
        s = new["stocks"].get(code)
        if not isinstance(s, dict):
            continue
        m = bar_metrics(bars)
        got = {k: m[k] for k in keys}
        before = {k: s.get(k) for k in keys}
        if got != before:
            diffs[code] = {
                "snapshot": before,
                "final": got,
                "last_bar": [s.get("last_bar"), m["last_label"]],
            }
        s.update(got)
    for name, bars in index_bars.items():
        m = index_metrics(bars)
        got = {"p1450": m["p1450"], "p1520": m["p1520"]}
        if got != (new.get("index") or {}).get(name):
            diffs[f"index:{name}"] = {"snapshot": (day.get("index") or {}).get(name), "final": got}
        new.setdefault("index", {})[name] = got
    d = rule.screen(new)
    return {"diffs": diffs, "status": d["status"], "pick": d["pick"], "ranked": d["ranked"]}


def nxt_summary(quote: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(quote, dict):
        return {"status": "NXT_MISSING"}
    info = quote.get("overMarketPriceInfo")
    if not isinstance(info, dict):
        return {"status": "NXT_NOT_LISTED"}

    def raw(key: str) -> int | None:
        v = info.get(key)
        try:
            return int(str(v).replace(",", "")) if v not in (None, "") else None
        except ValueError:
            return None

    return {
        "status": "OK",
        "session": info.get("tradingSessionType"),
        "price": raw("overPrice"),
        "open": raw("openPrice"),
        "high": raw("highPrice"),
        "low": raw("lowPrice"),
        "volume": raw("accumulatedTradingVolumeRaw"),
        "value": raw("accumulatedTradingValueRaw"),
        "traded_at": info.get("localTradedAt"),
    }


# ── 저장 ──────────────────────────────────────────────────────────────────


def day_dir(day: str) -> Path:
    return OUTPUT / day


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def save_raw(directory: Path, name: str, payload: Any) -> str | None:
    path = directory / "raw" / name
    if path.exists():
        return None
    return write_once(path, payload)


def rule_digest() -> str:
    return hashlib.sha256(RULE_FILE.read_bytes()).hexdigest()[:12]


def decisions(out: Path) -> list[tuple[str, dict[str, Any]]]:
    got = []
    for p in sorted(out.glob("[0-9]" * 8 + "/decision.json")):
        d = read_json(p)
        if isinstance(d, dict):
            got.append((p.parent.name, d))
    return got


def previous_pick(out: Path, before: str) -> tuple[str, str] | None:
    """before보다 앞선 가장 최근 결정일과 그날 랭크 1(PICKED일 때만)."""
    prior = [(day, d) for day, d in decisions(out) if day < before]
    if not prior:
        return None
    day, d = prior[-1]
    pick = (d.get("decision") or {}).get("pick")
    return (day, pick) if (d.get("decision") or {}).get("status") == "PICKED" and pick else None


# ── 수집 ──────────────────────────────────────────────────────────────────


class Collector:
    def __init__(
        self,
        client: httpx.Client,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] = _time.sleep,
    ) -> None:
        self.client = client
        self.clock = clock or (lambda: datetime.now(KST))
        self.sleep = sleep
        self.log: list[dict[str, Any]] = []
        self.raw: dict[str, Any] = {}

    def _get(self, name: str, url: str, **kw: Any) -> Any:
        t0 = self.clock()
        entry: dict[str, Any] = {"name": name, "url": url, "started_at": t0.isoformat()}
        try:
            r = self.client.request(kw.pop("method", "GET"), url, headers=UA, timeout=TIMEOUT, **kw)
            entry["status"] = r.status_code
            r.raise_for_status()
            body = r.text if name.startswith("kind") else r.json()
        except (httpx.HTTPError, ValueError) as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"[:200]
            body = None
        entry["finished_at"] = self.clock().isoformat()
        self.log.append(entry)
        if body is not None:
            self.raw[name] = body
        return body

    def _wait_until(self, at: datetime) -> None:
        delay = (at - self.clock()).total_seconds()
        if delay > MAX_WAIT_SEC:
            raise RuntimeError(f"too early: {delay:.0f}s before {at.time()}")
        if delay > 0:
            self.sleep(delay)

    def _kind_page(
        self, name: str, d0: date, page: int
    ) -> tuple[int | None, list[dict[str, Any]]] | None:
        text = self._get(
            name,
            KIND_URL,
            method="POST",
            data={
                "method": "searchTodayDisclosureSub",
                "currentPageSize": str(KIND_PAGE_SIZE),
                "pageIndex": str(page),
                "orderMode": "0",
                "orderStat": "D",
                "forward": "todaydisclosure_sub",
                "chose": "S",
                "todayFlag": "N",
                "selDate": d0.isoformat(),
            },
        )
        return None if text is None else parse_kind_page(text)

    def kind(self, d0: date) -> tuple[dict[str, Any], str]:
        """전 쪽을 받고, 끝에 1쪽을 다시 받는다.
        목록이 최신순이라 그사이 새 공시는 밀려 중복될 뿐 빠지지 않는다.
        완전 = 받은 서로 다른 공시번호 수 == 마지막에 본 "전체 N건"(문서 §3.2)."""
        rows: dict[str, dict[str, Any]] = {}
        total, failed = None, False
        for page in range(1, KIND_MAX_PAGES + 1):
            got = self._kind_page(f"kind_p{page}", d0, page)
            if got is None:
                failed = True
                break
            total = got[0] if got[0] is not None else total
            for r in got[1]:
                if r["id"]:
                    rows.setdefault(r["id"], r)
            if not got[1] or (total is not None and len(rows) >= total):
                break
        final = None if failed else self._kind_page("kind_p1_final", d0, 1)
        if final is not None:
            total = final[0] if final[0] is not None else total
            for r in final[1]:
                if r["id"]:
                    rows.setdefault(r["id"], r)
        complete = final is not None and total is not None and len(rows) == total
        return {
            "complete": complete,
            "total": total,
            "rows": list(rows.values()),
        }, self.clock().isoformat()

    def session(self, d0: date) -> str | None:
        if is_late_open(d0.strftime("%Y%m%d")):
            return "LATE_OPEN"
        if d0.weekday() >= 5:
            return "HOLIDAY"
        q = self._get("session_probe", QUOTE_URL.format(code=SESSION_PROBE))
        data = (q or {}).get("datas") or [{}]
        status = data[0].get("marketStatus") if data else None
        if status == "OPEN":
            return "REGULAR"
        if status == "CLOSE":
            return "HOLIDAY"
        return None

    def decide(self, d0: date) -> dict[str, Any]:
        if self.clock() < datetime.combine(d0, EARLIEST, KST):
            raise RuntimeError(f"too early: start after {EARLIEST} (waits until {START})")
        self._wait_until(datetime.combine(d0, START, KST))
        ymd = d0.strftime("%Y%m%d")
        session = self.session(d0)
        day: dict[str, Any] = {"date": ymd, "session": session, "stocks": {}, "external": []}
        snap: dict[str, Any] = {}
        if session != "REGULAR":
            return self._finish(d0, day, snap, extra={"note": "special session"})

        kind, kind_at = self.kind(d0)
        disclosures = kind_disclosures(kind["rows"], d0)
        day["disclosure_list"] = {
            "complete": kind["complete"],
            "total": kind["total"],
            "rows": [{k: v for k, v in d.items() if k != "market"} for d in disclosures],
        }
        snap["disclosures"] = {
            "source": "KIND",
            "available_at": kind_at,
            "total": kind["total"],
            "rows": len(kind["rows"]),
        }

        index, index_ok = {}, True
        index_last: dict[str, str | None] = {}
        for name in ("KOSPI", "KOSDAQ"):
            bars = self._get(
                f"index_{name}",
                INDEX_MINUTE_URL.format(index=name),
                params={"startDateTime": f"{ymd}1440", "endDateTime": f"{ymd}1520"},
            )
            m = index_metrics(bars if isinstance(bars, list) else [])
            index[name] = {"p1450": m["p1450"], "p1520": m["p1520"]}
            index_ok &= m["window_complete"]
            index_last[name] = m["last_label"]
        day["index"] = index
        day["market_halt"] = False if index_ok else None
        snap["index"] = {
            "source": "NAVER_INDEX_MINUTE",
            "available_at": self.clock().isoformat(),
            "last_labels": index_last,
        }

        icons: dict[str, list[str]] = {}
        markets: dict[str, str | None] = {}
        cands = []
        for d, r in zip(disclosures, kind["rows"]):
            if d["ticker"] and rule.eligible_disclosure(d, d0) is None:
                icons.setdefault(d["ticker"], []).extend(r["icons"])
                markets[d["ticker"]] = d["market"]
                if d["ticker"] not in cands:
                    cands.append(d["ticker"])
        bars_at = flags_at = daily_at = kind_at
        skipped = []
        for code in cands:
            market = markets.get(code)
            if market not in ("KOSPI", "KOSDAQ"):
                day["stocks"][code] = {"market": market or "OTHER", "kind": "OTHER", "flags": []}
                continue
            if self.clock() >= datetime.combine(d0, FETCH_STOP, KST):
                skipped.append(code)  # 받지 못한 후보 → 규칙이 판단 불가로 본다
                continue
            bars = self._get(
                f"bars_{code}",
                STOCK_MINUTE_URL.format(code=code),
                params={"startDateTime": f"{ymd}0900", "endDateTime": f"{ymd}1520"},
            )
            bars_at = self.clock().isoformat()
            quote_body = self._get(f"quote_{code}", QUOTE_URL.format(code=code))
            quote = ((quote_body or {}).get("datas") or [None])[0] if quote_body else None
            basic = self._get(f"basic_{code}", BASIC_URL.format(code=code))
            days = self._get(
                f"day_{code}",
                STOCK_DAY_URL.format(code=code),
                params={
                    "startDateTime": (d0 - timedelta(days=70)).strftime("%Y%m%d"),
                    "endDateTime": ymd,
                },
            )
            daily_at = flags_at = self.clock().isoformat()
            m = bar_metrics(bars) if isinstance(bars, list) else {}
            base = base_price(quote) if isinstance(quote, dict) else None
            trade_stop = (
                ((quote or {}).get("tradeStopType") or {}).get("name")
                if isinstance(quote, dict)
                else None
            )
            day["stocks"][code] = {
                "market": market,
                "kind": stock_kind(
                    code, (basic or {}).get("stockName"), (basic or {}).get("stockEndType")
                )
                if isinstance(basic, dict)
                else None,
                "flags": flags_of(icons.get(code, []), trade_stop),
                "listed_sessions": listed_sessions(days, d0) if isinstance(days, list) else None,
                "prev_close": base,
                "upper_limit": price_limits(base)[0] if base else None,
                "p1450": m.get("p1450"),
                "p1520": m.get("p1520"),
                "day_value": m.get("day_value"),
                "window_value": m.get("window_value"),
                "last_bar": m.get("last_label"),
                "icons": sorted(set(icons.get(code, []))),
            }
        snap["bars"] = {"source": "NAVER_MINUTE", "available_at": bars_at}
        snap["flags"] = {"source": "KIND_ICONS+NAVER_TRADESTOP", "available_at": flags_at}
        snap["daily"] = {"source": "NAVER_QUOTE_BASIC_DAY", "available_at": daily_at}
        return self._finish(d0, day, snap, extra={"skipped_after_fetch_stop": skipped})

    def _finish(
        self, d0: date, day: dict[str, Any], snap: dict[str, Any], extra: dict[str, Any]
    ) -> dict[str, Any]:
        snap["decision_recorded_at"] = self.clock().isoformat()
        day["snapshot"] = snap
        decision = rule.screen(day)
        return {
            "collector": COLLECTOR_VERSION,
            "rule_sha256_12": rule_digest(),
            "day": day,
            "decision": decision,
            "requests": self.log,
            **extra,
            "raw_sha256": {
                k: hashlib.sha256(
                    json.dumps(v, ensure_ascii=False, sort_keys=True).encode()
                ).hexdigest()[:16]
                for k, v in self.raw.items()
            },
        }

    def bars_full(self, code: str, ymd: str) -> Any:
        return self._get(
            f"bars_full_{code}_{ymd}",
            STOCK_MINUTE_URL.format(code=code),
            params={"startDateTime": f"{ymd}0800", "endDateTime": f"{ymd}2000"},
        )

    def nxt(self, code: str, slot: str, d1: date) -> dict[str, Any]:
        self._wait_until(datetime.combine(d1, NXT_SLOTS[slot], KST))
        body = self._get(f"nxt_{slot}_{code}", QUOTE_URL.format(code=code))
        quote = ((body or {}).get("datas") or [None])[0] if body else None
        return {
            "code": code,
            "slot": slot,
            "taken_at": self.clock().isoformat(),
            "summary": nxt_summary(quote),
            "requests": self.log,
        }


# ── KRX 공식 값 ───────────────────────────────────────────────────────────


def krx_rows(client: httpx.Client, ymd: str) -> list[dict[str, Any]] | None:
    """data/c2/krx/<날짜>.json 캐시(비어 있지 않을 때만 저장). KRX 자료는 git에 넣지 않는다."""
    cache = OUTPUT / "krx" / f"{ymd}.json"
    if cache.exists():
        return read_json(cache)
    from scripts.krx_daily_fetch import BASE_URL, load_key

    key = load_key()
    if not key:
        return None
    rows: list[dict[str, Any]] = []
    for kind in ("stk_bydd_trd", "ksq_bydd_trd"):
        r = client.get(
            f"{BASE_URL}/{kind}", params={"basDd": ymd}, headers={"AUTH_KEY": key}, timeout=60
        )
        r.raise_for_status()
        rows += r.json().get("OutBlock_1") or []
    if rows:
        write_once(cache, rows)
        return rows
    return None


def next_trading_day(client: httpx.Client, ymd: str, limit: int = 10) -> tuple[str, dict] | None:
    d = datetime.strptime(ymd, "%Y%m%d").date()
    for _ in range(limit):
        d += timedelta(days=1)
        if d.weekday() >= 5 or d > datetime.now(KST).date():
            continue
        rows = krx_rows(client, d.strftime("%Y%m%d"))
        if rows:
            return d.strftime("%Y%m%d"), {r["ISU_CD"]: r for r in rows}
    return None


# ── 명령 ──────────────────────────────────────────────────────────────────


def cmd_decide(client: httpx.Client, d0: date, out: Path) -> int:
    c = Collector(client)
    result = c.decide(d0)
    ymd = d0.strftime("%Y%m%d")
    digest = write_once(out / ymd / "decision.json", result)
    for name, body in c.raw.items():
        save_raw(out / ymd, f"{name}.{'html' if name.startswith('kind') else 'json'}", body)
    dec = result["decision"]
    append_index(
        out,
        {
            "day": ymd,
            "file": "decision.json",
            "sha256": digest,
            "status": dec["status"],
            "pick": dec["pick"],
            "sample": dec["sample"],
            "recorded_at": result["day"]["snapshot"]["decision_recorded_at"],
        },
    )
    print(
        json.dumps(
            {k: dec[k] for k in ("date", "status", "pick", "ranked", "sample", "sample_problems")},
            ensure_ascii=False,
        )
    )
    return 0


def wanted_codes(out: Path, ymd: str) -> list[str]:
    """그날 분봉 전부가 필요한 종목: 그날 랭크 1~5와 직전 결정일 랭크 1."""
    mine = read_json(out / ymd / "decision.json")
    codes: list[str] = []
    if isinstance(mine, dict):
        codes += (mine.get("decision") or {}).get("ranked") or []
    prev = previous_pick(out, ymd)
    if prev:
        codes.append(prev[1])
    return list(dict.fromkeys(codes))


def cmd_capture(client: httpx.Client, d0: date, out: Path) -> int:
    ymd = d0.strftime("%Y%m%d")
    mine = read_json(out / ymd / "decision.json")
    c = Collector(client)
    if isinstance(mine, dict) and not (out / ymd / "verify.json").exists():
        verify_day(c, out, ymd, mine)
    for code in wanted_codes(out, ymd):
        name = f"bars_full_{code}_{ymd}"
        if (out / ymd / "raw" / f"{name}.json").exists():
            continue
        body = c.bars_full(code, ymd)
        if isinstance(body, list) and body:
            save_raw(out / ymd, f"{name}.json", body)
            print(name, len(body), "bars")
        else:
            print(name, "FAILED", file=sys.stderr)
    repair_bars(c, client, out, d0)
    return 0


def repair_bars(c: Collector, client: httpx.Client, out: Path, today: date) -> None:
    """지난 결정일 분봉의 거래량 합이 KRX 공식 값과 다르거나 파일이 없으면 다시 받는다.

    18:20에는 시간외 봉(~19:59)이 덜 나와 완전성 증명이 깨진다
    (docs/C2_EVENING_CAPTURE_FOLLOWUP_20261210.md).
    다시 받은 봉이 공식 값과 정확히 같을 때만 바꾸고, 원래 파일은 .partial.json으로 남긴다."""
    first = (today - timedelta(days=REPAIR_DAYS)).strftime("%Y%m%d")
    last = today.strftime("%Y%m%d")
    for ymd, rec in decisions(out):
        if not (first <= ymd < last) or (rec.get("day") or {}).get("session") != "REGULAR":
            continue
        codes = wanted_codes(out, ymd)
        if not codes:
            continue
        try:
            rows = krx_rows(client, ymd)
        except httpx.HTTPError as exc:
            print("repair", ymd, "KRX error", type(exc).__name__, file=sys.stderr)
            continue
        official = {r["ISU_CD"]: r.get("ACC_TRDVOL") for r in rows or []}
        for code in codes:
            path = out / ymd / "raw" / f"bars_full_{code}_{ymd}.json"
            old = read_json(path)
            if code not in official or bars_complete(old or [], official[code]):
                continue
            body = c.bars_full(code, ymd)
            if not isinstance(body, list) or not bars_complete(body, official[code]):
                print("repair", path.name, "NOT PROVEN", file=sys.stderr)
                continue
            replaced = replace_raw(path, body)
            append_index(
                out,
                {
                    "day": ymd,
                    "file": f"raw/{path.name}",
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "replaced_sha256": replaced,
                    "collector": COLLECTOR_VERSION,
                    "recorded_at": c.clock().isoformat(),
                },
            )
            print("repair", path.name, len(old or []), "->", len(body), "bars")


def replace_raw(path: Path, payload: Any) -> str | None:
    """원래 파일을 .partial.json으로 남기고 바꾼다. 원래 파일의 SHA-256(없었으면 None)."""
    if not path.exists():
        write_once(path, payload)
        return None
    before = path.read_bytes()
    keep = path.with_name(f"{path.stem}.partial.json")
    if not keep.exists():
        keep.write_bytes(before)
    fresh = path.with_name(f"{path.stem}.new")
    fresh.unlink(missing_ok=True)
    write_once(fresh, payload)
    os.replace(fresh, path)
    return hashlib.sha256(before).hexdigest()


def verify_day(c: Collector, out: Path, ymd: str, rec: dict[str, Any]) -> None:
    """결정일 저녁: 후보 종목과 지수의 09:00 ~ 15:19 분봉을 다시 받아 스냅샷과 대조한다.

    결정은 그대로 둔다.
    지수 분봉은 당일만 나오므로 그날 안에 돌아야 지수까지 대조된다."""
    day = rec.get("day") or {}
    if day.get("session") != "REGULAR":
        return
    stock_bars, index_bars = {}, {}
    for code, s in (day.get("stocks") or {}).items():
        if s.get("market") not in ("KOSPI", "KOSDAQ"):
            continue
        body = c._get(
            f"verify_bars_{code}",
            STOCK_MINUTE_URL.format(code=code),
            params={"startDateTime": f"{ymd}0900", "endDateTime": f"{ymd}1520"},
        )
        if isinstance(body, list):
            stock_bars[code] = body
    for name in ("KOSPI", "KOSDAQ"):
        body = c._get(
            f"verify_index_{name}",
            INDEX_MINUTE_URL.format(index=name),
            params={"startDateTime": f"{ymd}1440", "endDateTime": f"{ymd}1520"},
        )
        if isinstance(body, list) and body:
            index_bars[name] = body
    result = recheck(day, stock_bars, index_bars)
    dec = rec.get("decision") or {}
    result.update(
        verified_at=c.clock().isoformat(),
        decided=[dec.get("status"), dec.get("pick")],
        same_pick=result["pick"] == dec.get("pick"),
        index_checked=sorted(index_bars),
    )
    write_once(out / ymd / "verify.json", result)
    print(
        "verify",
        ymd,
        "same pick" if result["same_pick"] else "PICK DIFFERS",
        len(result["diffs"]),
        "diffs",
    )


def annotate(out: Path, ymd: str, sample: str, reason: str) -> Path:
    """사용자 결정으로 그날 표본 취급을 덧붙인다.

    문서 §11 (4): 수집기 결함이 표본에 영향을 준 날을 표시한다.
    결정 파일은 그대로 두고 annotation.json을 한 번만 쓴다. report가 이 값을 쓴다."""
    path = out / ymd / "annotation.json"
    write_once(
        path,
        {"sample_override": sample, "reason": reason, "recorded_at": datetime.now(KST).isoformat()},
    )
    return path


def cmd_nxt(client: httpx.Client, d1: date, slot: str, out: Path) -> int:
    ymd = d1.strftime("%Y%m%d")
    prev = previous_pick(out, ymd)
    if not prev:
        print("no previous PICKED decision")
        return 0
    c = Collector(client)
    snap = c.nxt(prev[1], slot, d1)
    path = out / prev[0] / "nxt" / f"{ymd}_{slot}.json"
    if not path.exists():
        write_once(path, snap)
    if snap["requests"] and snap["requests"][-1].get("status") == 200:
        save_raw(
            out / prev[0], f"nxt_{ymd}_{slot}_{prev[1]}.json", c.raw.get(f"nxt_{slot}_{prev[1]}")
        )
    print(json.dumps(snap["summary"], ensure_ascii=False))
    return 0


def settle_day(client: httpx.Client, out: Path, ymd: str) -> dict[str, Any] | None:
    rec = read_json(out / ymd / "decision.json")
    if not isinstance(rec, dict):
        return None
    dec = rec.get("decision") or {}
    if dec.get("status") != "PICKED":
        return {"status": dec.get("status")}
    pick = dec["pick"]
    krx0 = krx_rows(client, ymd)
    row0 = {r["ISU_CD"]: r for r in krx0}.get(pick) if krx0 else None
    bars0 = read_json(out / ymd / "raw" / f"bars_full_{pick}_{ymd}.json")
    nxt = next_trading_day(client, ymd)
    d1_day, row1, bars1 = None, None, None
    if nxt:
        d1_day, table = nxt
        row1 = table.get(pick)
        bars1 = read_json(out / d1_day / "raw" / f"bars_full_{pick}_{d1_day}.json")
    s = settle_input(rec["day"]["stocks"][pick], row0, bars0, d1_day, row1, bars1)
    result = rule.settle_ticker(s)
    # 진입 뒤 경과 거래일: 그 뒤 정규장 결정 기록이 있는 날 수.
    # 수집기가 빠진 날은 세지 않아 기한이 늦게 온다(보수).
    later = sum(
        1
        for day, d in decisions(out)
        if day > ymd and (d.get("day") or {}).get("session") == "REGULAR"
    )
    result.update(
        ticker=pick,
        d1=d1_day,
        settled_at=datetime.now(KST).isoformat(),
        sessions_since_entry=later,
        inputs={
            "close": s.get("close"),
            "auction_volume": s.get("close_auction_volume"),
            "auction_source": s.get("auction_volume_source"),
            "d1": s.get("d1"),
        },
    )
    nxt_rows = {
        p.stem.split("_")[1]: read_json(p) for p in sorted((out / ymd / "nxt").glob("*.json"))
    }
    if nxt_rows and result.get("status") == "SETTLED":
        entry = result["entry"]
        result["nxt"] = {}
        for slot, snap in nxt_rows.items():
            sm = (snap or {}).get("summary") or {}
            px = {"price": sm.get("price"), "open": sm.get("open")}
            result["nxt"][slot] = {
                "status": sm.get("status"),
                "value": sm.get("value"),
                "thin": bool(sm.get("value") is not None and sm["value"] < rule.MIN_FILL_VALUE),
                **{f"gross_{k}_pct": round((v / entry - 1) * 100, 4) for k, v in px.items() if v},
            }
    return result


def cmd_settle(client: httpx.Client, out: Path, only: str | None) -> int:
    days = [only] if only else [d for d, _ in decisions(out)]
    for ymd in days:
        try:
            result = settle_day(client, out, ymd)
        except httpx.HTTPError as exc:
            print(ymd, "KRX error", exc, file=sys.stderr)
            continue
        if result is None:
            continue
        path = out / ymd / "settlement.json"
        path.write_bytes((json.dumps(result, ensure_ascii=False, indent=1) + "\n").encode())
        print(
            ymd,
            result.get("status"),
            result.get("reason") or result.get("exit_kind") or "",
            result.get("net_pct", ""),
        )
    return 0


def report(out: Path) -> str:
    lines = [
        "| 날짜 | 결정 | 표본 | 랭크 1 | 정산 | net % | 시가 확인 | NXT 0849 gross % |",
        "|---|---|---|---|---|---:|---|---:|",
    ]
    rows: list[dict[str, Any]] = []
    for ymd, rec in decisions(out):
        dec = dict(rec.get("decision") or {})
        note = read_json(out / ymd / "annotation.json") or {}
        if note.get("sample_override"):
            dec["sample"] = f"{note['sample_override']}*"
        st = read_json(out / ymd / "settlement.json") or {}
        lines.append(
            f"| {ymd} | {dec.get('status')} | {dec.get('sample')} | {dec.get('pick') or ''} | "
            f"{st.get('status', '')} {st.get('reason') or st.get('exit_kind') or ''} | "
            f"{st.get('net_pct', '')} | {st.get('open_volume_source') or ''} | "
            f"{((st.get('nxt') or {}).get('0849') or {}).get('gross_price_pct', '')} |"
        )
        if dec.get("sample") == "PRIMARY" and dec.get("status") == "PICKED" and st:
            rows.append(st)
    sv = rule.sample_values(rows, 50) if rows else {"status": "NO_SAMPLES"}
    lines.append("")
    lines.append("`*` = annotation.json으로 표본 취급을 바꾼 날(사용자 결정)")
    lines.append(
        f"주 표본 PICKED {len(rows)}건 | 표본 상태: {json.dumps(sv, ensure_ascii=False)[:300]}"
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--out", type=Path, default=OUTPUT)
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("decide", "capture", "settle"):
        p = sub.add_parser(name)
        p.add_argument("--date", help="YYYYMMDD (기본: 오늘)")
    p = sub.add_parser("nxt")
    p.add_argument("--slot", choices=sorted(NXT_SLOTS), required=True)
    p.add_argument("--date", help="YYYYMMDD (기본: 오늘)")
    sub.add_parser("report")
    p = sub.add_parser("annotate", help="그날 표본 취급을 덧붙인다(사용자 결정만)")
    p.add_argument("--date", required=True)
    p.add_argument("--sample", choices=["EXCLUDED", "INPUT_CHECK_ONLY"], required=True)
    p.add_argument("--reason", required=True)
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    today = datetime.now(KST).date()
    d = datetime.strptime(args.date, "%Y%m%d").date() if getattr(args, "date", None) else today
    started = datetime.now(KST).isoformat()
    code, error = 1, None
    # 작업 스케줄러(pythonw)에는 stderr가 없어 경고 줄이 사라진다. 실행 기록에 함께 남긴다.
    tee = _StderrTee(sys.stderr)
    sys.stderr = tee  # type: ignore[assignment]
    try:
        with httpx.Client() as client:
            if args.cmd == "decide":
                code = cmd_decide(client, d, args.out)
            elif args.cmd == "capture":
                code = cmd_capture(client, d, args.out)
            elif args.cmd == "nxt":
                code = cmd_nxt(client, d, args.slot, args.out)
            elif args.cmd == "settle":
                code = cmd_settle(client, args.out, args.date)
            elif args.cmd == "annotate":
                print(annotate(args.out, args.date, args.sample, args.reason))
                code = 0
            else:
                print(report(args.out))
                code = 0
    except Exception:
        error = traceback.format_exc()[-2000:]
        raise
    finally:
        sys.stderr = tee.target
        # 작업 스케줄러(pythonw)에서는 콘솔이 없으므로 실행마다 한 줄을 남긴다.
        if args.cmd != "report":
            append_run(
                args.out,
                {
                    "cmd": args.cmd,
                    "date": d.strftime("%Y%m%d"),
                    "slot": getattr(args, "slot", None),
                    "started_at": started,
                    "finished_at": datetime.now(KST).isoformat(),
                    "exit": code,
                    "error": error,
                    "stderr": tee.text()[-4000:] or None,
                },
            )
    return code


class _StderrTee:
    """stderr에 쓴 글을 모으고, 원래 stderr가 있으면(콘솔 실행) 그대로 내보낸다."""

    def __init__(self, target: Any) -> None:
        self.target = target
        self._parts: list[str] = []

    def write(self, s: str) -> int:
        self._parts.append(s)
        if self.target is not None:
            self.target.write(s)
        return len(s)

    def flush(self) -> None:
        if self.target is not None:
            self.target.flush()

    def text(self) -> str:
        return "".join(self._parts)


def append_run(out: Path, entry: dict[str, Any]) -> None:
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "runs.jsonl", "ab") as handle:
        handle.write((json.dumps(entry, ensure_ascii=False) + "\n").encode())


if __name__ == "__main__":
    raise SystemExit(main())

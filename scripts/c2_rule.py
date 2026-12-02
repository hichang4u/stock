"""C2 규칙 — 순수 함수(주문·네트워크·파일 쓰기 없음). 입력 dict만 보고 실행 시각은 보지 않는다."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from fractions import Fraction

KST_OFFSET = timedelta(hours=9)
KST = timezone(KST_OFFSET)
INPUT_CUTOFF = time(15, 20, 0)       # 입력 기준 시각: 이때까지 공개·체결된 것만 쓴다
DECISION_DEADLINE = time(15, 25, 0)  # 스냅샷·결정 기록 마감 (종가 단일가 15:20~15:30 안)
AUCTION_END = time(15, 30, 0)
# 입력 묶음별 available_at 허용 하한. daily(전일 종가·상한가·상장일)는 당일 0시 이후면 된다.
INPUT_MIN_AVAIL = {"disclosures": INPUT_CUTOFF, "bars": INPUT_CUTOFF, "index": INPUT_CUTOFF,
                   "flags": INPUT_CUTOFF, "daily": time(0, 0, 0)}
SESSIONS = {"REGULAR", "LATE_OPEN", "SHORT", "HOLIDAY"}

MIN_PRICE = 1_000
MIN_DAY_VALUE = 5_000_000_000        # 09:00~15:19 봉 Σ(거래량×봉 종가) ≥ 50억원
MIN_WINDOW_VALUE = 500_000_000       # 14:50~15:19 봉 Σ(거래량×봉 종가) ≥ 5억원
MIN_LISTED_SESSIONS = 20
NOTIONAL = 10_000_000                # 가정 주문 금액 1,000만원
MIN_FILL_VALUE = 20 * NOTIONAL       # 가정 주문 ≤ 해당 단일가(또는 봉) 체결대금의 5%
COST_ASSUMPTION_PCT = 0.25           # 설정한 왕복 비용 가정(%p). 실제 원가를 덮는다는 단정이 아니다
COST_GRID = (0.18, 0.25, 0.35)
SLIP_GRID = (0.0, 0.10, 0.20)
UNRESOLVED_LIMIT_SESSIONS = 20       # 진입 뒤 이 거래일 수가 지나도 미해결이면 −100%로 넣는다

OFFICIAL_PRICE_SOURCES = {"KRX_OFFICIAL"}                          # KRX 정규장 공식 가격
CERTIFIED_VOLUME_SOURCES = {"KRX_OFFICIAL_AUCTION", "KRX_ONLY_BARS_PROVEN"}
DELAYED_EXIT_SOURCES = {"KRX_ONLY_BARS_PROVEN"}
# 시가 단일가만의 체결량은 출처가 없다. 09:00 봉(단일가 + 그 분의 연속 매매)은 상한값이다(§3.6, 2026-12-02).
OPEN_CHECK_SOURCES = CERTIFIED_VOLUME_SOURCES | {"BAR_0900_UPPER_BOUND"}

WHITELIST = (
    "단일판매ㆍ공급계약체결", "단일판매·공급계약체결", "단일판매공급계약체결",
    "영업(잠정)실적", "매출액또는손익구조",
    "자기주식취득결정", "자기주식취득신탁계약체결결정", "주식소각결정",
    "무상증자결정",
    "유형자산취득결정", "타법인주식및출자증권취득결정", "신규시설투자",
    "특허권취득", "기술도입ㆍ이전ㆍ제휴계약체결", "기술이전계약",
    "투자판단관련주요경영사항",
)
AMEND_PREFIXES = ("[기재정정]", "[첨부정정]", "[첨부추가]", "[변경등록]", "[정정]")
EXCLUDED_FLAGS = {"ADMIN", "CAUTION_ENV", "WARNING", "RISK", "OVERHEAT", "HALTED", "LIQUIDATION"}
INDEX_OF = {"KOSPI": "KOSPI", "KOSDAQ": "KOSDAQ"}
DECIDED = {"PICKED", "NO_TRADE_NO_PASS", "NO_TRADE_NO_CATALYST"}


# ---------- 값 검증 ----------
def parse_kst(ts) -> datetime | None:
    """ISO 8601 + 오프셋 +09:00만 받는다. 오프셋 없는 값·다른 오프셋·형식 오류는 None."""
    if not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() != KST_OFFSET:
        return None
    return dt


def parse_day(s) -> date | None:
    if not (isinstance(s, str) and len(s) == 8 and s.isdigit()):
        return None
    try:
        return datetime.strptime(s, "%Y%m%d").date()
    except ValueError:
        return None


def num(v, allow_zero: bool = False) -> Fraction | None:
    """가격·거래대금을 정확한 유리수로. bool·None·음수·형식 오류는 None."""
    if v is None or isinstance(v, bool):
        return None
    try:
        f = Fraction(Decimal(str(v)))
    except (InvalidOperation, ValueError):
        return None
    if f < 0 or (f == 0 and not allow_zero):
        return None
    return f


def _at(d0: date, t: time) -> datetime:
    return datetime.combine(d0, t, KST)


def _pct(f: Fraction) -> float:
    return float(f * 100)


# ---------- 결정 (D-0 15:20 입력) ----------
def snapshot_problems(day: dict, d0: date) -> list[str]:
    """주 표본 자격: 입력 묶음마다 source와 available_at, 마감 안의 결정 기록."""
    snap = day.get("snapshot")
    if not isinstance(snap, dict):
        return ["NO_SNAPSHOT"]
    probs, avail = [], []
    for kind, lo in INPUT_MIN_AVAIL.items():
        m = snap.get(kind)
        if not isinstance(m, dict) or not m.get("source"):
            probs.append(f"{kind}:NO_SOURCE")
            continue
        t = parse_kst(m.get("available_at"))
        if t is None:
            probs.append(f"{kind}:BAD_AVAILABLE_AT")
        elif not (_at(d0, lo) <= t <= _at(d0, DECISION_DEADLINE)):
            probs.append(f"{kind}:OUTSIDE_WINDOW")
        else:
            avail.append(t)
    rec = parse_kst(snap.get("decision_recorded_at"))
    if rec is None:
        probs.append("NO_DECISION_RECORD")
    elif rec > _at(d0, DECISION_DEADLINE) or rec < _at(d0, INPUT_CUTOFF) or (avail and rec < max(avail)):
        probs.append("DECISION_RECORD_OUTSIDE_WINDOW")
    return probs


def eligible_disclosure(d: dict, d0: date) -> str | None:
    """None이면 재료로 인정. KIND 분 단위 시각은 수집기가 HH:MM:59로 넣는다."""
    if d.get("source") != "KIND" or not d.get("id"):
        return "SOURCE_UNVERIFIABLE"
    pub = parse_kst(d.get("published_at"))
    if pub is None:
        return "BAD_TIMESTAMP"
    if pub.date() != d0:
        return "NOT_SAME_DAY"
    if pub > _at(d0, INPUT_CUTOFF):
        return "AFTER_CUTOFF"
    title = d.get("title") or ""
    if title.startswith(AMEND_PREFIXES):
        return "AMENDMENT"
    t = title.replace(" ", "")
    if not any(k.replace(" ", "") in t for k in WHITELIST):
        return "NOT_WHITELISTED"
    return None


def _ret(a: Fraction, b: Fraction) -> Fraction:
    return b / a - 1


def evaluate(s: dict | None, idx: dict) -> tuple[str, str | None, Fraction | None]:
    """('PASS'|'FAIL'|'UNDETERMINED', 사유, RS). 확정 탈락이 하나라도 있으면 FAIL,
    탈락은 없는데 판단 못 한 조건이 있으면 UNDETERMINED."""
    if not isinstance(s, dict):
        return "UNDETERMINED", "DATA_MISSING", None
    g = {k: num(s.get(k)) for k in ("prev_close", "upper_limit", "p1450", "p1520",
                                     "day_value", "window_value")}
    listed = s.get("listed_sessions")
    listed = listed if isinstance(listed, int) and not isinstance(listed, bool) else None
    flags = s.get("flags")  # None/키 없음 = 미수집, [] = 수집했고 없음
    ix = idx.get(INDEX_OF.get(s.get("market"), ""), {}) if isinstance(idx, dict) else {}
    i1450, i1520 = num(ix.get("p1450")), num(ix.get("p1520"))
    rs = None
    if None not in (g["p1450"], g["p1520"], i1450, i1520):
        rs = _ret(g["p1450"], g["p1520"]) - _ret(i1450, i1520)

    def common():
        if s.get("market") is None or s.get("kind") is None:
            return None
        return s["market"] in INDEX_OF and s["kind"] == "COMMON"

    def flag_ok():
        if not isinstance(flags, list):
            return None
        return not (EXCLUDED_FLAGS & set(flags))

    def both(a, b):
        if a is False or b is False:
            return False
        return None if (a is None or b is None) else True

    p = g["p1520"]
    conds = [
        ("NOT_COMMON_KOSPI_KOSDAQ", "DATA_MISSING", common()),
        ("FLAGGED", "FLAGS_NOT_COLLECTED", flag_ok()),
        ("NEW_LISTING", "DATA_MISSING", None if listed is None else listed >= MIN_LISTED_SESSIONS),
        ("PRICE", "DATA_MISSING", None if p is None else p >= MIN_PRICE),
        ("LIQUIDITY", "DATA_MISSING", both(
            None if g["day_value"] is None else g["day_value"] >= MIN_DAY_VALUE,
            None if g["window_value"] is None else g["window_value"] >= MIN_WINDOW_VALUE)),
        ("UPPER_LIMIT_1520", "DATA_MISSING",
         None if None in (p, g["upper_limit"]) else p < g["upper_limit"]),
        ("NOT_UP_ON_DAY", "DATA_MISSING", None if None in (p, g["prev_close"]) else p > g["prev_close"]),
        ("RS_NOT_POSITIVE", "DATA_MISSING", None if rs is None else rs > 0),
    ]
    for fail_reason, _, ok in conds:
        if ok is False:
            return "FAIL", fail_reason, rs
    for _, unknown_reason, ok in conds:
        if ok is None:
            return "UNDETERMINED", unknown_reason, rs
    return "PASS", None, rs


def screen(day: dict) -> dict:
    out: dict = {"date": day.get("date"), "status": None, "pick": None, "ranked": [],
                 "candidates": {}, "disclosures": {}, "sample": "EXCLUDED", "sample_problems": []}
    d0 = parse_day(day.get("date"))
    session = day.get("session")
    if d0 is None or session not in SESSIONS:
        out["status"] = "INVALID_INPUT"
        return out
    if session != "REGULAR":
        out["status"] = "SKIP_SPECIAL_SESSION"
        return out
    halt = day.get("market_halt")
    if halt is True:
        out["status"] = "SKIP_MARKET_HALT"
        return out
    out["sample_problems"] = snapshot_problems(day, d0)
    dl = day.get("disclosure_list")
    if halt is not False or not isinstance(dl, dict) or dl.get("complete") is not True \
            or not isinstance(dl.get("rows"), list):
        out["status"] = "INPUT_MISSING"
        return out
    cands: set[str] = set()
    for i, d in enumerate(dl["rows"]):
        why = eligible_disclosure(d, d0)
        out["disclosures"][str(d.get("id") or f"row{i}")] = why or "OK"
        if why is None and d.get("ticker"):
            cands.add(d["ticker"])
    if not cands:
        out["status"] = "NO_TRADE_NO_CATALYST"
    else:
        passed, undetermined = [], False
        for tk in sorted(cands):
            s = (day.get("stocks") or {}).get(tk)
            state, why, rs = evaluate(s, day.get("index"))
            out["candidates"][tk] = {"state": state, "reason": why,
                                     "rs_pp_display": None if rs is None else round(_pct(rs), 4)}
            undetermined |= state == "UNDETERMINED"
            if state == "PASS":
                passed.append((rs, num(s["window_value"]), tk))
        # 순위: 정확한 유리수 RS 내림차순 → 창 거래대금 내림차순 → 종목코드 오름차순
        passed.sort(key=lambda r: (-r[0], -r[1], r[2]))
        out["ranked"] = [r[2] for r in passed[:5]]
        if undetermined:
            out["status"] = "INDETERMINATE"     # 판단 못 한 후보가 1위를 이겼을 수 있다
        elif passed:
            out["status"], out["pick"] = "PICKED", passed[0][2]
        else:
            out["status"] = "NO_TRADE_NO_PASS"
    if out["status"] in DECIDED:
        out["sample"] = "INPUT_CHECK_ONLY" if out["sample_problems"] else "PRIMARY"
    return out


# ---------- 체결과 청산 (D-0 종가 단일가 → D+1) ----------
def settle_ticker(s: dict | None) -> dict:
    if not isinstance(s, dict):
        return {"status": "PENDING_CLOSE", "reason": "NO_DATA"}
    close = num(s.get("close")) if s.get("close_source") in OFFICIAL_PRICE_SOURCES else None
    upper = num(s.get("upper_limit"))
    if close is None or upper is None:
        return {"status": "PENDING_CLOSE"}
    av = num(s.get("close_auction_volume"), allow_zero=True) \
        if s.get("auction_volume_source") in CERTIFIED_VOLUME_SOURCES else None
    if av is None:
        return {"status": "PENDING_AUCTION_DATA"}           # 미확인 ≠ 0
    if close >= upper:
        return {"status": "UNFILLED", "reason": "UPPER_LIMIT_CLOSE"}
    if av * close < MIN_FILL_VALUE:
        return {"status": "UNFILLED", "reason": "AUCTION_TOO_SMALL"}
    d1 = s.get("d1") if isinstance(s.get("d1"), dict) else {}
    base = num(d1.get("base")) if d1.get("base_source") in OFFICIAL_PRICE_SOURCES else None
    if base is None:
        return {"status": "PENDING_BASE", "filled": True}
    if base != close:
        return {"status": "EXCLUDED_BASE_ADJUSTED", "filled": True}
    lower, halted = num(d1.get("lower_limit")), d1.get("halted")
    if lower is None or not isinstance(halted, bool):
        return {"status": "PENDING_EXIT", "reason": "EXIT_STATE_UNKNOWN", "filled": True}
    opn = num(d1.get("open")) if d1.get("open_source") in OFFICIAL_PRICE_SOURCES else None
    oav = num(d1.get("open_auction_volume"), allow_zero=True) \
        if d1.get("open_auction_volume_source") in OPEN_CHECK_SOURCES else None
    exit_px, kind = None, None
    if not halted and opn is not None and opn > lower and oav is not None and oav * opn >= MIN_FILL_VALUE:
        exit_px, kind = opn, "OPEN"
    else:
        de = d1.get("delayed_exit") if isinstance(d1.get("delayed_exit"), dict) else None
        if de and de.get("source") in DELAYED_EXIT_SOURCES and parse_day(de.get("date")):
            px, val = num(de.get("price")), num(de.get("bar_value"))
            if px is not None and val is not None and val >= MIN_FILL_VALUE:
                exit_px, kind = px, "DELAYED"
        if exit_px is None:
            if halted:
                why, st = "HALTED", "HELD_UNRESOLVED"
            elif opn is None:
                why, st = "OPEN_DATA_MISSING", "PENDING_EXIT"
            elif opn <= lower:
                why, st = "LIMIT_DOWN_OPEN", "HELD_UNRESOLVED"
            elif oav is None:
                why, st = "OPEN_AUCTION_VOLUME_MISSING", "PENDING_EXIT"
            else:
                why, st = "OPEN_AUCTION_TOO_SMALL", "HELD_UNRESOLVED"
            return {"status": st, "reason": why, "filled": True}
    gross = _pct(_ret(close, exit_px))
    return {"status": "SETTLED", "filled": True, "exit_kind": kind,
            "open_volume_source": d1.get("open_auction_volume_source") if kind == "OPEN" else None,
            "entry": float(close), "exit": float(exit_px),
            "gross_pct": round(gross, 4), "net_pct": round(gross - COST_ASSUMPTION_PCT, 4),
            "grid": {f"c{c}_s{sl}": round(gross - c - sl, 4) for c in COST_GRID for sl in SLIP_GRID}}


def settle(day: dict, decision: dict) -> dict:
    if decision.get("status") != "PICKED":
        return {"status": decision.get("status")}
    r = settle_ticker((day.get("stocks") or {}).get(decision["pick"]))
    r["ticker"] = decision["pick"]
    return r


UNRESOLVED_HOLD = {"PENDING_BASE", "PENDING_EXIT", "HELD_UNRESOLVED"}
PRE_FILL_PENDING = {"PENDING_CLOSE", "PENDING_AUCTION_DATA"}


def sample_values(rows: list[dict], n: int) -> dict:
    """주 표본(PRIMARY·PICKED) 정산 행을 시간순으로 받아 처음 n건의 net 값을 낸다.
    미해결은 조용히 빼지 않는다: 기한 전이면 판정 보류, 기한이 지난 보유는 −100%로 넣는다."""
    vals, counts = [], {"excluded_base_adjusted": 0, "unfilled": 0, "forced_minus_100": 0,
                        "pre_fill_unresolved": 0}
    for r in rows:
        st, age = r.get("status"), r.get("sessions_since_entry", 0)
        if st == "SETTLED":
            vals.append(r["net_pct"])
        elif st in UNRESOLVED_HOLD:
            if age < UNRESOLVED_LIMIT_SESSIONS:
                return {"status": "DEFERRED_UNRESOLVED", "at": r.get("ticker"), "values": vals, **counts}
            vals.append(-100.0)
            counts["forced_minus_100"] += 1
        elif st in PRE_FILL_PENDING:
            if age < UNRESOLVED_LIMIT_SESSIONS:
                return {"status": "DEFERRED_UNRESOLVED", "at": r.get("ticker"), "values": vals, **counts}
            counts["pre_fill_unresolved"] += 1
        elif st == "EXCLUDED_BASE_ADJUSTED":
            counts["excluded_base_adjusted"] += 1
        elif st == "UNFILLED":
            counts["unfilled"] += 1
        if len(vals) == n:
            return {"status": "READY", "values": vals, **counts}
    return {"status": "NOT_YET", "values": vals, **counts}


# ---------- 외부 추천 ----------
def external(day: dict) -> list[dict]:
    """시간 등급은 주문 기회만 뜻한다. 가상 체결·청산은 C2와 같은 settle_ticker 기준이다."""
    d0, rows = parse_day(day.get("date")), []
    for e in day.get("external") or []:
        sent = parse_kst(e.get("sent_at"))
        if d0 is None or sent is None or sent.date() != d0:
            tier = "UNVERIFIED"
        elif sent <= _at(d0, INPUT_CUTOFF):
            tier = "SAME_TIME"
        elif sent < _at(d0, AUCTION_END):
            tier = "IN_AUCTION"
        else:
            tier = "AFTER_CLOSE"
        hyp = settle_ticker((day.get("stocks") or {}).get(e.get("ticker")))
        rows.append({"ticker": e.get("ticker"), "tier": tier,
                     "order_opportunity": tier in ("SAME_TIME", "IN_AUCTION"),
                     "hypothetical": hyp["status"], "net_pct": hyp.get("net_pct"),
                     "paired_comparable": tier in ("SAME_TIME", "IN_AUCTION") and hyp["status"] == "SETTLED"})
    return rows

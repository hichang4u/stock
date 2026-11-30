"""E1 수집기(scripts/close_buy_echo.py) 시험. 네트워크는 MockTransport로 막는다."""

import json
from datetime import date, datetime
from pathlib import Path

import httpx
import pytest

import scripts.close_buy_echo as echo
from scripts.close_buy_echo import (
    KST,
    Collector,
    Row,
    build_truth,
    evaluate_day,
    finalize,
    parse_pick,
    parse_rank_rows,
    report,
    risers,
    rows_from_krx,
    universe,
    verdict,
    window,
    write_once,
)

DAY = date(2026, 12, 1)


def rank_item(code, value, change, price=10000, kind="stock", name=None, stop="TRADING"):
    return {"itemCode": code, "stockName": name or f"N{code}", "stockEndType": kind,
            "fluctuationsRatio": f"{change:.2f}", "accumulatedTradingValueRaw": str(int(value)),
            "closePriceRaw": str(price), "tradeStopType": {"name": stop}}


def row(code, value, change, price=100.0):
    return Row(code=code, name=code, kind="stock", change_pct=change, value=value,
               price=price, halted=False)


# ── 규칙 ──────────────────────────────────────────────────────────────────


def test_parse_rank_rows_reads_raw_strings_and_rejects_bad_rows():
    rows = parse_rank_rows({"stocks": [rank_item("036930", 282577000000, 6.25, 166700)]})
    assert rows == [Row("036930", "N036930", "stock", 6.25, 282577000000.0, 166700.0, False)]
    with pytest.raises(ValueError, match="itemCode"):
        parse_rank_rows({"stocks": [rank_item("bad", 1, 1)]})
    bad = rank_item("036930", 1, 1)
    bad["fluctuationsRatio"] = True
    with pytest.raises(ValueError, match="boolean"):
        parse_rank_rows({"stocks": [bad]})
    with pytest.raises(ValueError, match="without stocks"):
        parse_rank_rows({"stocks": None})


def test_universe_keeps_common_stocks_only():
    rows = parse_rank_rows({"stocks": [
        rank_item("005930", 9, 1), rank_item("005935", 8, 1),         # 우선주
        rank_item("069500", 7, 1, kind="etf"),                        # ETF
        rank_item("000660", 6, 1, stop="HALT"),                       # 거래정지
        rank_item("0009K0", 5, 1), rank_item("005930", 4, 1),         # 영숫자 코드 · 중복
    ]})
    assert [r.code for r in universe(rows)] == ["005930", "0009K0"]


def test_risers_cut_top30_by_value_then_change_threshold():
    rows = [row(f"{i:05d}0", value=1000 - i, change=2.0 if i % 2 else 1.99) for i in range(40)]
    picked = risers(rows)
    assert all(r.change_pct >= 2.0 for r in picked)
    assert len(picked) == 15 and picked[-1].code == "000290"  # 30위 안에서만


def test_finalize_filters_near_high_ranks_by_change_times_value_and_stars_value_leader():
    cands = [row("A00000", 100, 10.0, price=94), row("B00000", 300, 2.0, price=100),
             row("C00000", 200, 5.0, price=93.9), row("D00000", 150, 4.0, price=100),
             row("E00000", 120, 5.0, price=100)]
    highs = {"A00000": 100, "B00000": 100, "C00000": 100, "D00000": 100, "E00000": 100}
    out = finalize(cands, highs)
    assert out["pool"] == ["A00000", "B00000", "D00000", "E00000"]   # C는 0.939
    # 등락률×거래대금: A 1000, B·D·E 모두 600(동률 → 거래대금 큰 순: B 300, D 150, E 120)
    assert out["predicted"] == ["A00000", "B00000", "D00000"]
    assert out["r1"] == ["B00000", "D00000", "E00000"]
    assert out["star"] == "B00000"                                   # 예측 중 거래대금 1위
    with pytest.raises(ValueError, match="missing high"):
        finalize(cands, {"A00000": 100})


def test_evaluate_day_and_verdict_thresholds():
    pred = {"pool": ["A", "B", "C", "D", "E", "F"], "predicted": ["A", "B", "C"], "star": "A"}
    day = evaluate_day(pred, ["A", "D", "Z"], "A")
    assert (day["hit"], day["in_pool"], day["random_expected"]) == (1, 2, 1.0)
    assert day["excess"] == 0 and day["pool_recall"] == pytest.approx(2 / 3)
    assert day["star_hit"] is True
    assert evaluate_day(pred, ["A"], None)["star_hit"] is None

    good = {"hit": 2, "excess": 1.0, "pool_recall": 1.0}
    assert verdict([good] * 19)["status"] == "PENDING"
    assert verdict([good] * 20)["status"] == "PARTIAL"
    weak = {"hit": 1, "excess": 0.4, "pool_recall": 1.0}
    assert verdict([weak] * 20)["status"] == "NOT_REPRODUCED"
    assert verdict([])["status"] == "PENDING"


# ── 시각·저장 ─────────────────────────────────────────────────────────────


def test_window_shifts_one_hour_on_late_open_days(monkeypatch):
    start, end = window(DAY)
    assert (start.time().isoformat(), end.time().isoformat()) == ("14:54:30", "14:56:00")
    monkeypatch.setattr(echo, "is_late_open", lambda d: True)
    start, end = window(DAY)
    assert (start.time().isoformat(), end.time().isoformat()) == ("15:54:30", "15:56:00")


def test_write_once_refuses_overwrite_and_returns_digest(tmp_path):
    import hashlib
    path = tmp_path / "x" / "prediction.json"
    digest = write_once(path, {"a": 1})
    assert digest == hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(FileExistsError):
        write_once(path, {"a": 2})
    assert json.loads(path.read_text(encoding="utf-8")) == {"a": 1}
    assert [p.name for p in path.parent.iterdir()] == ["prediction.json"]


# ── 수집 ──────────────────────────────────────────────────────────────────


class Clock:
    def __init__(self, at: str):
        self.now = datetime.fromisoformat(f"2026-12-01T{at}+09:00")
        self.slept: list[float] = []

    def __call__(self):
        return self.now

    def sleep(self, sec):
        self.slept.append(sec)
        self.now = self.now + __import__("datetime").timedelta(seconds=sec)


def transport(market_status="OPEN", fail_quote=None):
    pages = {
        "KOSPI": [rank_item("009150", 9e11, 11.0, 915000), rank_item("005935", 8e11, 9.0)],
        "KOSDAQ": [rank_item("263860", 2.3e11, 16.7, 47800), rank_item("042510", 9e10, 13.1, 21350),
                   rank_item("036930", 2.8e11, 1.5, 166700)],
    }
    highs = {"009150": 920000, "263860": 49550, "042510": 22250}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "priceTop" in url:
            market = url.split("priceTop/")[1].split("?")[0]
            return httpx.Response(200, json={"marketStatus": market_status,
                                             "stocks": pages[market]})
        code = url.rsplit("/", 1)[1]
        if code == fail_quote:
            return httpx.Response(500)
        return httpx.Response(200, json={"datas": [{"highPriceRaw": str(highs[code])}]})
    return httpx.MockTransport(handler)


def test_collect_waits_for_window_and_predicts():
    clock = Clock("14:53:00")
    with httpx.Client(transport=transport()) as client:
        snap, pred = Collector(client, clock=clock, sleep=clock.sleep).collect(DAY)
    assert clock.slept == [90.0]
    assert pred["status"] == "OK"
    assert pred["pool"] == ["009150", "263860", "042510"]            # 036930은 +1.5%
    assert pred["predicted"] == ["009150", "263860", "042510"]
    assert pred["star"] == "009150"
    assert set(snap["quotes"]) == {"009150", "263860", "042510"}
    assert all(r.get("status") == 200 for r in snap["requests"])


def test_collect_marks_late_closed_and_source_errors():
    clock = Clock("14:56:05")
    with httpx.Client(transport=transport()) as client:
        _, pred = Collector(client, clock=clock, sleep=clock.sleep).collect(DAY)
    assert pred["status"] == "LATE" and pred["predicted"]

    clock = Clock("14:55:00")
    with httpx.Client(transport=transport(market_status="CLOSE")) as client:
        _, pred = Collector(client, clock=clock, sleep=clock.sleep).collect(DAY)
    assert pred["status"] == "SKIP_CLOSED" and "predicted" not in pred

    clock = Clock("14:55:00")
    with httpx.Client(transport=transport(fail_quote="263860")) as client:
        snap, pred = Collector(client, clock=clock, sleep=clock.sleep).collect(DAY)
    assert pred["status"] == "SOURCE_ERROR" and "263860" in snap["error"]

    clock = Clock("14:30:00")
    with httpx.Client(transport=transport()) as client:
        with pytest.raises(RuntimeError, match="too early"):
            Collector(client, clock=clock, sleep=clock.sleep).collect(DAY)


# ── 정답·평가표 ───────────────────────────────────────────────────────────


def test_truth_checks_title_date_and_duplicates():
    picks = [parse_pick("263860:지니언스:1"), parse_pick("042510:라온시큐어:1"),
             parse_pick("009150:삼성전기:3")]
    post = {"title": "11.30 종가매수 후보 - 생활관 게시판"}
    truth = build_truth(date(2026, 11, 30), "14:58", picks, post)
    assert truth["star"] == "009150"
    with pytest.raises(ValueError, match="12.01"):
        build_truth(DAY, "14:58", picks, post)
    with pytest.raises(ValueError, match="duplicate"):
        build_truth(date(2026, 11, 30), "14:58", picks[:1] * 2, post)
    import argparse
    with pytest.raises(argparse.ArgumentTypeError):
        parse_pick("263860:지니언스")


def test_report_scores_only_ok_days_with_truth(tmp_path):
    def put(day, pred, truth=None):
        write_once(tmp_path / day / "prediction.json", pred)
        if truth:
            write_once(tmp_path / day / "truth.json", truth)
    put("20261201", {"status": "OK", "pool": ["A", "B", "C", "D"], "predicted": ["A", "B", "C"],
                     "star": "A"},
        {"picks": [{"code": "A"}, {"code": "D"}, {"code": "Z"}], "star": "A"})
    put("20261202", {"status": "SOURCE_ERROR"})
    put("20261203", {"status": "OK", "pool": ["A"], "predicted": ["A"], "star": "A"})
    text = report(tmp_path)
    assert "| 20261201 | 4 | A,B,C | A,D,Z | 1 | 2 | 1.50 | 적중 |" in text
    assert "20261203" not in text.split("상태별")[0]
    assert "'SOURCE_ERROR': 1" in text.replace('"', "'")
    assert '"status": "PENDING"' in text


# ── 설계 표본 회귀(KRX 종가 기준, 로컬 자료가 있을 때만) ──────────────────

DESIGN = Path(__file__).resolve().parents[1] / "data" / "close_buy_echo" / "krx_design"
DESIGN_PICKS = {
    "20261119": ["009150", "352820", "277810"],
    "20261123": ["319400", "030530", "007660"],
    "20261124": ["277810", "108490", "006400"],
    "20261126": ["042510", "053800", "257720"],
    "20261127": ["036930", "403870", "277810"],
}


@pytest.mark.skipif(not DESIGN.exists(), reason="KRX 설계 표본 자료 없음(git 비추적)")
def test_design_sample_pool_contains_twelve_of_fifteen():
    in_pool = {}
    for day, picks in DESIGN_PICKS.items():
        raw = [r for m in ("stk", "ksq")
               for r in json.loads((DESIGN / f"{m}_{day}.json").read_text(encoding="utf-8"))]
        rows, highs = rows_from_krx(raw)
        chosen = risers(rows)
        out = finalize(chosen, {r.code: highs[r.code] for r in chosen})
        in_pool[day] = len(set(out["pool"]) & set(picks))
    assert in_pool == {"20261119": 3, "20261123": 2, "20261124": 3, "20261126": 1, "20261127": 3}
    assert sum(in_pool.values()) == 12


def test_kst_is_plus_nine():
    assert KST.utcoffset(None).total_seconds() == 9 * 3600

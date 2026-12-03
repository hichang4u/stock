"""C2 수집기(scripts/c2_collect.py) 시험. 네트워크는 MockTransport로 막는다."""

import re
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from scripts import c2_collect as cc
from scripts import c2_rule as rule

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "docs/superpowers/specs/2026-11-25-c2-close-buy-catalyst-rs-hypothesis.md"
D0 = date(2026, 12, 3)


def test_rule_module_is_byte_identical_to_approved_spec():
    text = SPEC.read_text(encoding="utf-8")
    block = re.search(r"<!-- code:c2_rule -->\n```python\n(.*?)\n```\n", text, re.S).group(1)
    assert (ROOT / "scripts/c2_rule.py").read_text(encoding="utf-8") == block + "\n"


# ── 순수 함수 ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "base, up, lo",
    [
        (47_800, 62_100, 33_500),
        (2_090, 2_715, 1_465),
        (3_650, 4_745, 2_555),
        (1_260_000, 1_638_000, 882_000),
        (1_553, 2_015, 1_088),
    ],
)
def test_price_limits_follow_base_tick_width(base, up, lo):
    assert cc.price_limits(base) == (up, lo)


def kind_row(t, acpt, company5, market_alt, title, extra_icons=()):
    icons = "".join(
        f"<img src='/x.gif' class='vmiddle legend' alt='{a}'/>" for a in (market_alt, *extra_icons)
    )
    return (
        f'<tr id="parkman" > <td class="first txc">{t}</td> <td>{icons} '
        f'<a id="companysum" href="#companysum" '
        f"onclick=\"companysummary_open('{company5}'); return false;\" "
        f"title='N'> N</a> </td> <td><a href=\"#viewer\" onclick=\"openDisclsViewer('{acpt}','')\" "
        f"title='{title}'>{title}</a></td> <td>N</td> </tr>"
    )


def kind_page(rows, total):
    return (
        f"<table>{''.join(rows)}</table><div class=\"info type-00\"> 전체 <em>{total:,}</em>건 : "
        f"<strong>1</strong>/1 </div>"
    )


def test_parse_kind_page_and_disclosures():
    page = kind_page(
        [
            kind_row(
                "15:19",
                "20261203000100",
                "21759",
                "유가증권",
                "단일판매ㆍ공급계약체결",
                ("KOSPI200",),
            ),
            kind_row(
                "15:20", "20261203000101", "10116", "코스닥", "자기주식취득결정", ("관리종목",)
            ),
            kind_row("09:00", "20261203000102", "40381", "코넥스", "무상증자결정"),
        ],
        1_234,
    )
    total, rows = cc.parse_kind_page(page)
    assert total == 1_234 and [r["id"][-3:] for r in rows] == ["100", "101", "102"]
    assert rows[0]["market"] == "유가증권" and rows[1]["icons"] == ["코스닥", "관리종목"]
    ds = cc.kind_disclosures(rows, D0)
    assert ds[0]["ticker"] == "217590" and ds[0]["published_at"] == "2026-12-03T15:19:59+09:00"
    assert [rule.eligible_disclosure(d, D0) for d in ds] == [None, "AFTER_CUTOFF", None]
    assert ds[2]["market"] == "KONEX"


def test_flags_map_icons_and_refuse_unknown():
    assert cc.flags_of(["유가증권", "KOSPI200", "투자주의종목"], "TRADING") == []
    assert cc.flags_of(["코스닥", "관리종목", "투자경고종목"], "TRADING") == ["ADMIN", "WARNING"]
    assert cc.flags_of(["코스닥"], "SUSPENDED") == ["HALTED"]
    assert cc.flags_of(["코스닥", "처음보는표시"], "TRADING") is None
    assert cc.flags_of(["코스닥"], None) is None


def bar(hhmm, close, vol, day="20261203", low=None):
    return {
        "localDateTime": f"{day}{hhmm}00",
        "currentPrice": float(close),
        "openPrice": float(close),
        "highPrice": float(close),
        "lowPrice": float(low or close),
        "accumulatedTradingVolume": vol,
    }


def test_bar_metrics_use_minute_start_labels_and_carry_last_bar():
    bars = [
        bar("0900", 100, 10),
        bar("1449", 110, 1),
        bar("1450", 111, 2),
        bar("1518", 120, 3),
        bar("1530", 130, 50),
    ]
    m = cc.bar_metrics(bars)
    assert (m["p1450"], m["p1520"], m["last_label"]) == ("110.0", "120.0", "1518")
    assert m["window_value"] == str(111 * 2 + 120 * 3) + ".0"
    assert m["day_value"] == str(100 * 10 + 110 + 111 * 2 + 120 * 3) + ".0"
    full = [
        bar(f"{h:02d}{mm:02d}", 1, 1)
        for h in (14, 15)
        for mm in range(60)
        if "1440" <= f"{h:02d}{mm:02d}" <= "1519"
    ]
    assert cc.index_metrics(full)["window_complete"] is True
    assert (
        cc.index_metrics([b for b in full if b["localDateTime"][8:12] != "1500"])["window_complete"]
        is False
    )


def test_base_price_kind_and_sessions():
    q = {
        "closePriceRaw": "1291000",
        "compareToPreviousClosePriceRaw": "31000",
        "compareToPreviousPrice": {"code": "2"},
    }
    assert cc.base_price(q) == 1_260_000
    assert cc.base_price({**q, "compareToPreviousPrice": {"code": "5"}}) == 1_322_000
    assert cc.base_price({**q, "compareToPreviousPrice": {"code": "9"}}) is None
    assert cc.stock_kind("000660", "SK하이닉스", "stock") == "COMMON"
    assert cc.stock_kind("005935", "삼성전자우", "stock") == "OTHER"
    assert cc.stock_kind("123450", "어떤스팩1호", "stock") == "OTHER"
    assert cc.stock_kind("069500", "KODEX 200", "etf") == "OTHER"
    assert cc.stock_kind("000660", None, "stock") is None
    days = [{"localDate": f"202611{d:02d}"} for d in range(1, 31)] + [{"localDate": "20261203"}]
    assert cc.listed_sessions(days, D0) == 30


# ── 정산 입력 ─────────────────────────────────────────────────────────────


def stock_in():
    return {
        "market": "KOSPI",
        "kind": "COMMON",
        "flags": [],
        "listed_sessions": 40,
        "prev_close": 9_900,
        "upper_limit": 12_870,
        "p1450": "10000",
        "p1520": "10200",
        "day_value": "8000000000",
        "window_value": "800000000",
    }


def test_settle_input_proves_bars_and_uses_0900_upper_bound():
    d0 = [
        bar("0900", 10_000, 1_000),
        bar("1519", 10_200, 500),
        bar("1530", 10_200, 30_000),
        bar("1600", 10_200, 100),
    ]
    d1 = [bar("0900", 10_400, 25_000, day="20261204"), bar("0901", 10_300, 100, day="20261204")]
    krx0 = {"TDD_CLSPRC": "10200", "ACC_TRDVOL": "31600"}
    krx1 = {
        "TDD_CLSPRC": "10300",
        "CMPPREVDD_PRC": "100",
        "TDD_OPNPRC": "10400",
        "ACC_TRDVOL": "25100",
    }
    s = cc.settle_input(stock_in(), krx0, d0, "20261204", krx1, d1)
    assert (s["close_auction_volume"], s["auction_volume_source"]) == (
        30_000,
        "KRX_ONLY_BARS_PROVEN",
    )
    assert (
        s["d1"]["open_auction_volume_source"] == "BAR_0900_UPPER_BOUND"
        and s["d1"]["base"] == 10_200
    )
    out = rule.settle_ticker(s)
    assert (out["status"], out["exit_kind"], out["open_volume_source"]) == (
        "SETTLED",
        "OPEN",
        "BAR_0900_UPPER_BOUND",
    )
    # 분봉 합이 공식 거래량과 다르면 증명 실패 → 보류
    s = cc.settle_input(stock_in(), {**krx0, "ACC_TRDVOL": "99999"}, d0, "20261204", krx1, d1)
    assert rule.settle_ticker(s)["status"] == "PENDING_AUCTION_DATA"


def test_settle_input_limit_down_open_uses_first_tradable_bar():
    d0 = [bar("1530", 10_200, 30_000)]
    lower = cc.price_limits(10_200)[1]
    d1 = [
        bar("0900", lower, 50_000, day="20261204"),
        bar("0901", lower, 100, day="20261204"),
        bar("0905", lower + 100, 40_000, day="20261204", low=lower + 50),
    ]
    krx0 = {"TDD_CLSPRC": "10200", "ACC_TRDVOL": "30000"}
    krx1 = {
        "TDD_CLSPRC": str(lower),
        "CMPPREVDD_PRC": str(lower - 10_200),
        "TDD_OPNPRC": str(lower),
        "ACC_TRDVOL": "90100",
    }
    s = cc.settle_input(stock_in(), krx0, d0, "20261204", krx1, d1)
    out = rule.settle_ticker(s)
    assert (out["status"], out["exit_kind"], out["exit"]) == (
        "SETTLED",
        "DELAYED",
        float(lower + 50),
    )


def test_nxt_summary():
    assert cc.nxt_summary(None) == {"status": "NXT_MISSING"}
    assert cc.nxt_summary({"closePrice": "1"}) == {"status": "NXT_NOT_LISTED"}
    got = cc.nxt_summary(
        {
            "overMarketPriceInfo": {
                "tradingSessionType": "PRE_MARKET",
                "overPrice": "1,291,000",
                "openPrice": "1,283,000",
                "accumulatedTradingValueRaw": "500",
            }
        }
    )
    assert (got["session"], got["price"], got["open"], got["value"]) == (
        "PRE_MARKET",
        1_291_000,
        1_283_000,
        500,
    )


# ── 결정 수집 ─────────────────────────────────────────────────────────────


class Clock:
    def __init__(self, at: str):
        self.now = datetime.fromisoformat(f"2026-12-03T{at}+09:00")
        self.slept: list[float] = []

    def __call__(self):
        self.now += timedelta(milliseconds=5)
        return self.now

    def sleep(self, sec):
        self.slept.append(sec)
        self.now += timedelta(seconds=sec)


def index_bars(p1450, p1520):
    labels = [
        f"{h:02d}{mm:02d}"
        for h in (14, 15)
        for mm in range(60)
        if "1440" <= f"{h:02d}{mm:02d}" <= "1519"
    ]
    return [bar(lb, p1450 if lb <= "1449" else p1520, 1) for lb in labels]


def transport(kind_html, market_status="OPEN"):
    stock_bars = {
        "217590": [
            bar("0900", 10_000, 600_000),
            bar("1449", 10_000, 1_000),
            bar("1450", 10_100, 60_000),
            bar("1519", 10_300, 30_000),
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "kind.krx.co.kr" in url:
            return httpx.Response(200, text=kind_html)
        if "/index/KOSPI/" in url:
            return httpx.Response(200, json=index_bars(2500, 2505))
        if "/index/KOSDAQ/" in url:
            return httpx.Response(200, json=index_bars(800, 798))
        found = re.search(r"/(\d{6})(?:/|$)", url)
        code = found.group(1) if found else ""
        if "polling.finance" in url:
            return httpx.Response(
                200,
                json={
                    "datas": [
                        {
                            "marketStatus": market_status,
                            "closePriceRaw": "10300",
                            "compareToPreviousClosePriceRaw": "400",
                            "compareToPreviousPrice": {"code": "2"},
                            "tradeStopType": {"name": "TRADING"},
                        }
                    ]
                },
            )
        if "/basic" in url:
            return httpx.Response(200, json={"stockName": "티엠씨", "stockEndType": "stock"})
        if "/day" in url:
            return httpx.Response(
                200,
                json=[{"localDate": f"2026{m:02d}{d:02d}"} for m in (10, 11) for d in range(1, 29)],
            )
        if "/minute" in url:
            return httpx.Response(200, json=stock_bars.get(code, []))
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def test_decide_waits_for_1520_and_picks():
    page = kind_page(
        [
            kind_row("10:12", "20261203000100", "21759", "유가증권", "단일판매ㆍ공급계약체결"),
            kind_row("15:21", "20261203000101", "10116", "코스닥", "자기주식취득결정"),
        ],
        2,
    )
    clock = Clock("15:19:00")
    with httpx.Client(transport=transport(page)) as client:
        result = cc.Collector(client, clock=clock, sleep=clock.sleep).decide(D0)
    assert clock.slept and abs(clock.slept[0] - 180) < 1  # 15:19:00 → 15:22:00
    dec = result["decision"]
    assert (dec["status"], dec["pick"], dec["sample"], dec["sample_problems"]) == (
        "PICKED",
        "217590",
        "PRIMARY",
        [],
    )
    s = result["day"]["stocks"]["217590"]
    assert (s["prev_close"], s["upper_limit"], s["flags"], s["kind"]) == (
        9_900,
        12_870,
        [],
        "COMMON",
    )
    assert result["day"]["disclosure_list"]["complete"] is True
    assert result["rule_sha256_12"] == cc.rule_digest()


def test_decide_incomplete_kind_list_is_input_missing_and_holiday_skips():
    page = kind_page(
        [kind_row("10:12", "20261203000100", "21759", "유가증권", "단일판매ㆍ공급계약체결")], 5
    )
    clock = Clock("15:20:10")
    with httpx.Client(transport=transport(page)) as client:
        dec = cc.Collector(client, clock=clock, sleep=clock.sleep).decide(D0)["decision"]
    assert dec["status"] == "INPUT_MISSING"
    clock = Clock("15:20:10")
    with httpx.Client(transport=transport(page, market_status="CLOSE")) as client:
        dec = cc.Collector(client, clock=clock, sleep=clock.sleep).decide(D0)["decision"]
    assert dec["status"] == "SKIP_SPECIAL_SESSION"
    clock = Clock("14:00:00")
    with httpx.Client(transport=transport(page)) as client:
        with pytest.raises(RuntimeError, match="too early"):
            cc.Collector(client, clock=clock, sleep=clock.sleep).decide(D0)


def test_recheck_reports_changed_bars_without_touching_decision():
    page = kind_page(
        [kind_row("10:12", "20261203000100", "21759", "유가증권", "단일판매ㆍ공급계약체결")], 1
    )
    clock = Clock("15:21:00")
    with httpx.Client(transport=transport(page)) as client:
        rec = cc.Collector(client, clock=clock, sleep=clock.sleep).decide(D0)
    late = [
        bar("0900", 10_000, 600_000),
        bar("1449", 10_000, 1_000),
        bar("1450", 10_100, 60_000),
        bar("1519", 9_900, 30_000),
    ]
    got = cc.recheck(rec["day"], {"217590": late}, {})
    assert got["diffs"]["217590"]["final"]["p1520"] == "9900.0"
    assert (got["status"], got["pick"]) == ("NO_TRADE_NO_PASS", None)  # 15:19 봉 하락 → 탈락
    assert rec["decision"]["pick"] == "217590"  # 원래 결정은 그대로
    same = cc.recheck(rec["day"], {}, {})
    assert same["diffs"] == {} and same["pick"] == "217590"


def test_annotation_overrides_sample_in_report(tmp_path):
    from scripts.close_buy_echo import write_once

    write_once(
        tmp_path / "20261203" / "decision.json",
        {
            "day": {"session": "REGULAR"},
            "decision": {"status": "PICKED", "pick": "A", "sample": "PRIMARY"},
        },
    )
    write_once(tmp_path / "20261203" / "settlement.json", {"status": "SETTLED", "net_pct": 1.0})
    assert "| 20261203 | PICKED | PRIMARY |" in cc.report(tmp_path)
    cc.annotate(tmp_path, "20261203", "EXCLUDED", "collector defect")
    text = cc.report(tmp_path)
    assert "| 20261203 | PICKED | EXCLUDED* |" in text and "주 표본 PICKED 0건" in text
    with pytest.raises(FileExistsError):
        cc.annotate(tmp_path, "20261203", "EXCLUDED", "again")

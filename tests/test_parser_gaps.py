"""Offline coverage for per-account import quality and return inputs."""
from unittest.mock import MagicMock, patch

import pytest

from parser import parse_ibkr_auto, parse_ibkr_csv, parse_ibkr_pdf

NAV = '"ClientAccountID",ReportDate,Cash,Stock,Options,Total\n'
OPTION_NAV = NAV + 'U1,20261124,10100,0,-100,10000\n'
CASH_NAV = NAV + 'U1,20261124,10000,0,0,10000\n'
POSITION = ('"ClientAccountID",AssetClass,UnderlyingSymbol,Quantity,MarkPrice,'
            'PositionValue,CostBasisMoney,Strike,Put/Call,Expiry,Multiplier\n'
            'U1,OPT,ABC,-2,0.5,-100,-100,100,P,20270115,100\n')
SOF = '"ClientAccountID",ActivityCode,ReportDate,Date,Amount,Balance\n'
END = NAV + 'U1,20260101,10,100,0,110\n'
PNL = ('"ClientAccountID",FromDate,ToDate,StartingValue,EndingValue,TWR\n'
       'U1,20250101,20260101,100,110,10\n')
CHANGE = ('"ClientAccountID",FromDate,ToDate,StartingCash,EndingCash,TimeWeightedReturn\n'
          'U1,20250101,20260101,10,10,25\n')


def parse(rows):
    return parse_ibkr_auto(rows)["accounts"]["U1"]


def test_positions_are_checked_for_each_account_and_asset_class():
    data = parse_ibkr_auto(OPTION_NAV
                           + "U2,20261124,100,0,-20,80\n"
                           + "U3,20261124,100,0,0,100\n"
                           + "U4,20261124,100,50,-100,50\n"
                           + POSITION + "U4,OPT,ABC,-2,0.5,-100,-100,100,P,20270115,100\n")
    quality = {k: a["data_quality"] for k, a in data["accounts"].items()}
    assert {k: q["positions_status"] for k, q in quality.items()} == {
        "U1": "complete", "U2": "missing", "U3": "empty", "U4": "partial",
    }
    assert {k for k, q in quality.items() if q["positions_complete"]} == {"U1", "U3"}


@pytest.mark.parametrize("old,new", [
    (",P,", ",,"), (",-2,", ",NaN,"), (",100,P", ",bad,P"), (",20270115,", ",20270231,"),
    (",0.5,", ",,"), (",OPT,", ",,"),
])
def test_bad_contract_cannot_be_masked_by_a_valid_one(old, new):
    broken = POSITION.splitlines(keepends=True)[1].replace(old, new)
    q = parse(OPTION_NAV + POSITION + broken)["data_quality"]
    assert not q["positions_complete"]
    assert q["positions_status"] == "partial"


def test_missing_and_invalid_nav_do_not_prove_empty_holdings():
    for rows in ('"ClientAccountID",TradeDate,TradePrice\nU1,20260101,5\n',
                 CASH_NAV.replace(",10000\n", ",nan\n"),
                 CASH_NAV.replace("20261124", "20260000")):
        q = parse(rows)["data_quality"]
        assert not q["nav_present"] and not q["positions_complete"]


def test_coverage_tracks_newest_nav_even_if_the_rows_are_reversed():
    rows = CASH_NAV + "U1,20261123,10100,0,-100,10000\n"
    assert parse(rows)["data_quality"]["positions_status"] == "empty"


def test_missing_flow_section_differs_from_zero_external_flow_per_account():
    data = parse_ibkr_auto(CASH_NAV + 'U2,20261124,100,0,0,100\n'
                           + SOF + 'U1,DIV,20261121,20261121,30,10000\n')
    a, b = (data["accounts"][k] for k in ("U1", "U2"))
    assert a["cash_flows"] == b["cash_flows"] == []
    assert a["data_quality"]["flows_complete"] is True
    assert b["data_quality"]["flows_complete"] is False
    assert parse(CASH_NAV + SOF)["data_quality"]["flows_complete"] is False


def test_ledger_with_malformed_wire_is_incomplete():
    good = CASH_NAV + SOF + 'U1,WITH,20261121,20261121,-3000,7000\n'
    assert parse(good)["data_quality"]["flows_complete"]
    assert not parse(good + 'U1,WITH,20261122,20261122,?,6000\n')["data_quality"]["flows_complete"]
    assert not parse(good + 'U1,DEP,?,?,100,7100\n')["data_quality"]["flows_complete"]


def test_opening_nav_and_twr_win_over_cash_in_either_section_order():
    a = parse(END + PNL + CHANGE)
    assert a == parse(CHANGE + END + PNL)
    assert a["nav"]["money_multiplier"]["annualized"] == pytest.approx(0.1)
    assert a["nav"]["twr_available"] and a["nav"]["twr"] == 0.1


def test_zero_twr_is_not_missing_and_other_periods_cannot_fill_it():
    zero = PNL.replace(",110,10\n", ",110,0\n")
    absent = PNL.replace(",110,10\n", ",110,\n")
    for rows in (zero + CHANGE, CHANGE + zero):
        nav = parse(END + rows)["nav"]
        assert nav["twr_available"] and nav["twr"] == 0.0
    assert not parse(END + absent + CHANGE.replace("20250101", "20250501"))["nav"]["twr_available"]
    assert parse(END + absent + CHANGE)["nav"]["twr"] == 0.25


def test_opening_zero_and_unknown_are_different_from_starting_cash():
    deposit = SOF + 'U1,DEP,20250101,20250101,100,100\n'
    nav = parse(END + PNL.replace(",100,110,", ",0,110,") + CHANGE + deposit)["nav"]
    assert nav["money_multiplier"]["gross_in"] == 100
    assert parse(END + CHANGE)["nav"]["money_multiplier"] is None
    with_prior = END + 'U1,20241231,10,90,0,100\n' + CHANGE
    assert parse(with_prior)["nav"]["money_multiplier"]["annualized"] == pytest.approx(0.1)


def test_activity_has_explicit_twr_and_position_quality():
    text = ("Net Asset Value,Header,Asset Class,Current Total\n"
            "Net Asset Value,Data,Cash,100\nNet Asset Value,Data,Total,100\n"
            "Net Asset Value,Header,Time Weighted Rate of Return\nNet Asset Value,Data,0%\n")
    a = parse_ibkr_csv(text)
    assert a["nav"]["twr_available"] and a["nav"]["twr"] == 0
    assert a["data_quality"]["positions_status"] == "empty"
    assert not a["data_quality"]["flows_complete"]
    assert not parse_ibkr_csv(text.replace("Cash", "Stock"))["data_quality"]["positions_complete"]
    assert not parse_ibkr_csv("")["data_quality"]["nav_present"]


def test_grouped_pdf_amounts_survive_table_to_csv_roundtrip():
    page = MagicMock()
    page.extract_tables.return_value = [
        [["Asset Class", "Current Total"], ["Total", "123,456.78"],
         ["Stock", "124,456.78"], ["Cash", "(1,000.00)"]],
        [["Asset Category", "Symbol", "Quantity", "Cost Basis", "Value", "Unrealized P/L"],
         ["Stocks", "ABC", "1,000", "125,456.78", "124,456.78", "-1,000.00"]],
    ]
    with patch("parser.ibkr_pdf.pdfplumber.open") as pdf:
        pdf.return_value.__enter__.return_value.pages = [page]
        result = parse_ibkr_pdf(b"synthetic")
    assert result["nav"]["total"] == 123456.78
    assert result["nav"]["cash"] == -1000.0
    assert result["stocks"][0]["quantity"] == 1000
    assert result["stocks"][0]["unrealized_pl"] == -1000.0
    assert result["data_quality"]["positions_complete"]


@pytest.mark.parametrize("raw,expected", [("100", "100"), ("100.00", "100"), ("100.50", "100.5")])
def test_synthetic_contract_description_keeps_integer_zeros(raw, expected):
    a = parse(OPTION_NAV + POSITION.replace(",100,P,", f",{raw},P,"))
    assert a["options"][0]["symbol"] == f"ABC 15JAN27 {expected} P"


def test_blank_unused_buckets_are_allowed_only_when_nav_reconciles():
    a = parse(NAV + "U1,20261124,10000, , ,10000\n")
    assert a["data_quality"]["positions_status"] == "empty"
    assert not parse(NAV + "U1,20261124,10000,,,9900\n")["data_quality"]["nav_present"]
    assert not parse(NAV + "U1,20261124,10000,?,0,10000\n")["data_quality"]["nav_present"]
    b = parse(NAV + "U1,20261124,10100,,-100,10000\n" + POSITION + "U1,BOND,,,,,,,,,\n")
    assert b["data_quality"]["positions_complete"]


def test_opening_cash_needs_matching_nav_evidence_in_a_newly_funded_account():
    rows = CHANGE.replace(",10,10,", ",1,10,") + SOF + "U1,DEP,20250201,20250201,100,101\n"
    initial = "U1,20250101,1,0,0,1\n"
    a = parse(END + initial + rows)
    assert a["nav"]["money_multiplier"]["gross_in"] == 101
    b = parse(END + "U1,20250101,1,100,0,101\n" + rows)
    assert b["nav"]["money_multiplier"] is None

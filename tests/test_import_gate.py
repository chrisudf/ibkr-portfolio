"""Exercise the real Flask endpoints. All writes go to isolated synthetic accounts."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import app as service
from parser import notify, parse_ibkr_auto
from parser.snapshots import load_snapshots

A = "U1230011"
B = "U1239911"
NAV = '"ClientAccountID",ReportDate,Cash,Stock,Options,Total\n'
HELD = NAV + f"{A},20261124,10100,0,-100,10000\n"
POS = ('"ClientAccountID",AssetClass,UnderlyingSymbol,Quantity,MarkPrice,'
       'PositionValue,CostBasisMoney,Strike,Put/Call,Expiry,Multiplier\n'
       f'{A},OPT,ABC,-2,0.5,-100,-100,100,P,20270115,100\n')
FULL = HELD + POS
CASH = NAV + f"{A},20261125,10000,0,0,10000\n"
SOF = ('"ClientAccountID",ActivityCode,ReportDate,Date,Amount,Balance\n'
       f'{A},DEP,20261123,20261123,5000,10000\n')


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "UPLOAD_DIR", tmp_path)
    for name, value in vars(service).items():
        if name.endswith(("_FILE", "_CACHE")) and hasattr(value, "name"):
            monkeypatch.setattr(service, name, tmp_path / value.name)
    monkeypatch.setattr(service, "_refresh_state", service._refresh_state.copy())
    return service.app.test_client()


def upload(client, body):
    return client.post("/api/upload", data={"file": (io.BytesIO(body.encode()), "test.csv")})


def test_missing_positions_cannot_replace_account_clear_mail_or_taint_history(client, tmp_path):
    assert upload(client, FULL).status_code == 200
    old = {p: p.read_bytes() for p in tmp_path.iterdir()}
    alerts, status = service._risk_alerts_payload()
    assert status == 200
    _, state = notify.plan(None, alerts)
    assert len(state["keys"]) == 3
    for body in (HELD, HELD.replace("20261124", "20261125"), FULL.replace(",P,", ",,")):
        response = upload(client, body)
        assert response.status_code == 409 and "持仓" in response.json["reasons"][A]
        assert {p: p.read_bytes() for p in tmp_path.iterdir()} == old
        assert notify.plan(state, service._risk_alerts_payload()[0]) == (None, state)
    assert upload(client, CASH).status_code == 200
    _, updated = notify.plan(state, service._risk_alerts_payload()[0])
    assert not updated["keys"] and sorted(updated["pending_cleared"]) == sorted(state["keys"])


def test_older_and_undated_import_cannot_roll_back_but_correction_is_allowed(client, tmp_path):
    assert upload(client, FULL).status_code == 200
    for body in (FULL.replace("20261124", "20261123"), FULL.replace("20261124", ""),
                 '"ClientAccountID",TradeDate,TradePrice\n' + A + ',20261123,20\n'):
        assert upload(client, body).status_code == 409
    assert upload(client, FULL.replace("ABC", "DEF")).status_code == 200
    saved = client.get("/api/portfolio").json["accounts"][A]
    assert saved["options"][0]["underlying"] == "DEF"
    assert [s["date"] for s in load_snapshots(tmp_path, A)] == ["2026-11-24"]


def test_late_flex_result_and_mixed_query_status(client, monkeypatch, tmp_path):
    assert upload(client, FULL).status_code == 200
    late = FULL.replace("20261124", "20261123")
    monkeypatch.setattr(service, "fetch_one", lambda *a, **kw: late + CASH.replace(A, B))
    result, status = service._refresh_work([SimpleNamespace(tag="demo")], "auto")
    assert status == 200 and result["ok"]
    entry = result["results"][0]
    assert entry["accounts"] == [B] and entry["skipped"] == [A]
    assert "2026-11-24" in entry["error"]
    assert not service._read_sync_state()["ok"]
    assert load_snapshots(tmp_path, A)[-1]["date"] == "2026-11-24"
    assert load_snapshots(tmp_path, B)[-1]["date"] == "2026-11-25"


def test_resumed_flex_validates_before_writing(client, monkeypatch, tmp_path):
    assert upload(client, FULL).status_code == 200
    kept = {"demo": {"ref": "123", "requested_at": "2026-11-24T00:00:00+00:00"}}
    monkeypatch.setattr(service, "_live_pending", lambda _: kept)
    monkeypatch.setattr(service, "poll_statement", lambda *a, **kw: HELD)
    result, _ = service._refresh_work([SimpleNamespace(tag="demo")], "resume")
    assert not result["ok"] and "持仓" in result["results"][0]["error"]
    assert service._load_all_accounts()[A]["options"][0]["quantity"] == -2


def test_future_date_is_refused_so_it_cannot_block_later_syncs(client):
    assert upload(client, FULL.replace("20261124", "20991124")).status_code == 409
    assert upload(client, FULL).status_code == 200


def test_enter_in_the_pdf_dialog_confirms_instead_of_cancelling(client):
    form = client.get("/").get_data(as_text=True).split('id="pdf-review"')[1].split("</form>")[0]
    submits = [b for b in form.split("<button")[1:] if 'type="button"' not in b]
    assert len(submits) == 1 and 'value="save"' in submits[0]


def test_concurrent_uploads_keep_newest(client, tmp_path):
    def save(day):
        return service._save_accounts(parse_ibkr_auto(FULL.replace("20261124", f"202611{day}")))
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(save, [23, 26, 19, 24, 28, 27, 25, 22]))
    assert service._load_all_accounts()[A]["nav_history"][-1]["date"] == "2026-11-28"
    assert load_snapshots(tmp_path, A)[-1]["date"] == "2026-11-28"


def test_same_day_cannot_drop_verified_ledger_but_positions_can_advance(client):
    assert upload(client, FULL + SOF).status_code == 200
    assert upload(client, FULL).status_code == 409
    assert service._load_all_accounts()[A]["cash_flows"][0]["amount"] == 5000
    assert upload(client, CASH).status_code == 200
    acct = client.get("/api/risk/alerts").json["accounts"][0]
    assert "flows" in acct["unassessed"] and "线内" not in acct["brief"]


def test_activity_uses_actual_period_not_upload_date(client):
    assert upload(client, FULL).status_code == 200
    activity = ('Statement,Header,Field Name,Field Value\n'
                'Statement,Data,Period,"January 1, 2026 - November 23, 2026"\n'
                'Account Information,Header,Field Name,Field Value\n'
                f'Account Information,Data,Account,{A}\n'
                'Net Asset Value,Header,Asset Class,Current Total\n'
                'Net Asset Value,Data,Cash,500\nNet Asset Value,Data,Total,500\n')
    assert upload(client, activity).status_code == 409
    assert upload(client, activity.replace("November 23", "November 25")).status_code == 200


def test_account_with_corrupt_file_is_not_replaced_and_others_still_load(client, tmp_path):
    path = tmp_path / f"{A}.json"
    path.write_text("broken")
    response = upload(client, FULL + CASH.replace(A, B))
    assert response.status_code == 200
    assert response.json["accounts"] == [B] and response.json["skipped"] == [A]
    assert path.read_text() == "broken"


def test_scopes_stay_private_and_same_mask_alerts_survive(client):
    assert upload(client, FULL + FULL.replace(A, B)).status_code == 200
    public = client.get("/api/risk/alerts").json
    assert len(public["accounts"]) == 2
    assert all(k not in json.dumps(public) for k in ("_scope", A, B))
    mail_payload = service._risk_alerts_payload()[0]
    assert len(notify.flatten(mail_payload)) == 6


def test_pdf_review_is_read_only_until_account_and_date_are_known(client, tmp_path):
    page = MagicMock()
    page.extract_tables.return_value = [
        [["Asset Class", "Current Total"], ["Cash", "123,456.78"], ["Total", "123,456.78"]]]
    def send(**fields):
        return client.post("/api/upload", data={"file": (io.BytesIO(b"demo"), "sample.pdf"), **fields})
    with patch("parser.ibkr_pdf.pdfplumber.open") as pdf:
        pdf.return_value.__enter__.return_value.pages = [page]
        preview = send()
        assert preview.status_code == 422 and preview.json["preview"]["nav"] == 123456.78
        assert send(account=A, as_of="2026-13-01").status_code == 400
        assert list(tmp_path.iterdir()) == []
        assert send(account=A, as_of="2026-11-24").status_code == 200
        assert send(account=A, as_of="2026-11-23").status_code == 409
    assert service._load_all_accounts()[A]["nav"]["total"] == 123456.78
    assert not (tmp_path / "default.json").exists()


def test_pdf_real_extraction_and_account_confirmation(client):
    """Minimal in-memory PDF, with a ruled NAV table and a thousands separator."""
    stream = b"""0.5 w
50 760 280 90 re S
50 790 m 330 790 l 50 820 m 330 820 l 190 760 m 190 850 l S
BT /F1 12 Tf 58 830 Td (Asset Class) Tj 140 0 Td (Current Total) Tj
-140 -30 Td (Cash) Tj 140 0 Td (123,456.78) Tj
-140 -30 Td (Total) Tj 140 0 Td (123,456.78) Tj ET
"""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 900] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    pdf = io.BytesIO()
    pdf.write(b"%PDF-1.4\n")
    offsets = []
    for i, content in enumerate(objects, 1):
        offsets.append(pdf.tell())
        pdf.write(b"%d 0 obj\n" % i + content + b"\nendobj\n")
    xref = pdf.tell()
    pdf.write(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets:
        pdf.write(b"%010d 00000 n \n" % offset)
    pdf.write(b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n" % xref + b"%%EOF\n")
    pdf.seek(0)
    response = client.post("/api/upload", data={
        "file": (pdf, "sample.pdf"), "account": A, "as_of": "2026-11-24",
    })
    assert response.status_code == 200, response.json
    assert service._load_all_accounts()[A]["nav"]["total"] == 123456.78

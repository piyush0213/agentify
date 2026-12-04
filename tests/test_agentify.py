import os, sys, json, threading, time, socket, pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


@pytest.fixture()
def af(tmp_path, monkeypatch):
    port = _free_port()
    monkeypatch.setenv("SK_DB", str(tmp_path / "sk.db"))
    monkeypatch.setenv("SK_URL", f"http://127.0.0.1:{port}")
    import importlib
    import legacy_app.app as legacy
    importlib.reload(legacy)
    legacy.seed(legacy.DB)
    from werkzeug.serving import make_server
    srv = make_server("127.0.0.1", port, legacy.app); t = threading.Thread(target=srv.serve_forever, daemon=True); t.start()
    from agentify.core import Agentify
    a = Agentify.load(ROOT / "manifests" / "shopkeeper.yaml", state_dir=tmp_path / "state")
    yield a
    srv.shutdown()


def test_read_tools_translate_legacy_formats(af):
    inv = af.run("list_inventory")["data"]
    brk = next(i for i in inv if i["sku"] == "BRK-PAD-01")
    assert brk == {"sku": "BRK-PAD-01", "name": "Brake Pad Set (2W)", "qty_on_hand": 4, "reorder_level": 20,
                   "price_inr": 349.0, "warehouse": 1, "needs_reorder": True}
    orders = af.run("list_orders", {"customer_id": "C001"})["data"]
    assert orders[0]["status"] == "SHIPPED" and orders[0]["date"] == "2026-12-01"


def test_phone_is_redacted_and_headroom_computed(af):
    c = af.run("get_customer", {"customer_id": "C002"})["data"]
    assert c["phone"] == "98XXXXXX78"
    assert c["credit_headroom_inr"] == 500.0


def test_legacy_errors_become_actionable(af):
    r = af.run("get_item", {"sku": "NOPE"})
    assert r["ok"] is False and r["code"] == "ERR 21" and "list_inventory" in r["hint"]


def test_argument_validation(af):
    assert af.run("create_order", {"customer_id": "C001", "sku": "TYR-9017", "qty": 0})["code"] == "BAD_ARGS"
    assert af.run("get_item", {"sku": "X", "evil": 1})["code"] == "BAD_ARGS"


def test_write_needs_preview_then_confirm_and_is_idempotent(af):
    p = af.run("create_order", {"customer_id": "C003", "sku": "OIL-20W40-1L", "qty": 5})
    assert p["status"] == "PREVIEW" and "Rs 2,075.00" in p["summary"]
    # nothing written yet
    assert af.run("get_item", {"sku": "OIL-20W40-1L"})["data"]["qty_on_hand"] == 55
    done = af.run("create_order", {"customer_id": "C003", "sku": "OIL-20W40-1L", "qty": 5, "confirm_token": p["confirm_token"]})
    assert done["status"] == "DONE" and done["data"]["order_id"] > 0
    assert af.run("get_item", {"sku": "OIL-20W40-1L"})["data"]["qty_on_hand"] == 50
    # token is single-use
    again = af.run("create_order", {"customer_id": "C003", "sku": "OIL-20W40-1L", "qty": 5, "confirm_token": p["confirm_token"]})
    assert again["code"] == "BAD_TOKEN"


def test_token_bound_to_exact_args(af):
    p = af.run("create_order", {"customer_id": "C003", "sku": "OIL-20W40-1L", "qty": 1})
    r = af.run("create_order", {"customer_id": "C003", "sku": "OIL-20W40-1L", "qty": 50, "confirm_token": p["confirm_token"]})
    assert r["code"] == "BAD_TOKEN"


def test_precheck_blocks_credit_limit_before_touching_legacy(af):
    r = af.run("create_order", {"customer_id": "C002", "sku": "TYR-9017", "qty": 1})
    assert r["code"] == "PRECHECK_FAILED" and "headroom" in r["problems"][0]


def test_destructive_needs_human_approval(af):
    p = af.run("cancel_order", {"order_id": 2})
    assert p["status"] == "NEEDS_HUMAN_APPROVAL"
    r = af.run("cancel_order", {"order_id": 2, "confirm_token": p["confirm_token"]})
    assert r["code"] == "AWAITING_APPROVAL"
    af.approve(p["action_id"])
    r = af.run("cancel_order", {"order_id": 2, "confirm_token": p["confirm_token"]})
    assert r["status"] == "DONE"
    assert af.run("list_orders", {"customer_id": "C002"})["data"][0]["status"] == "CANCELLED"


def test_session_expiry_is_handled_transparently(af):
    af.run("list_inventory")
    af.http.cookies.clear()
    assert af.run("list_inventory")["ok"] is True


def test_audit_log_records_every_call(af):
    af.run("list_inventory"); af.run("get_item", {"sku": "NOPE"})
    lines = [json.loads(l) for l in (af.state_dir / "audit.jsonl").read_text().splitlines()]
    assert [l["status"] for l in lines][-2:] == ["OK", "ERR 21"]


def test_scanner_drafts_manifest(af):
    from agentify.scan import scan
    m = scan(af.app["base_url"], "admin", "admin123")
    risks = {t["request"]["path"] + ":" + t["risk"] for t in m["tools"]}
    assert m["app"]["auth"]["path"] == "/cgi/login.cgi"
    assert "/cgi/ord.asp:destructive" in risks and "/cgi/ord.asp:write" in risks
    inv = next(t for t in m["tools"] if t["request"]["path"] == "/cgi/inv.php")
    assert inv["response"]["format"] == "pipe_rows"


def test_safe_eval_rejects_code():
    from agentify.core import safe_eval
    with pytest.raises(ValueError):
        safe_eval("__import__('os').system('echo hi')", {})

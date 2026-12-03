"""Walk the whole demo through its HTTP API and check every step. Run before presenting:

    python demo/selftest.py

Exits non-zero (and says which step) if anything in the walkthrough no longer works.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("DEMO_DELAY", "0")
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi.testclient import TestClient  # noqa: E402

import run_demo  # noqa: E402

EMAIL = "maria.sales@example.com"


def main() -> None:
    with TestClient(run_demo.app) as c:
        def item(cid):
            return next((i for i in c.get("/review/queue").json()["items"] if i["case_id"] == cid), None)

        def open_types(cid):
            it = item(cid)
            return sorted(cp["type"] + (":" + cp["key"] if cp.get("key") else "") for cp in (it or {}).get("checkpoints", []))

        def resolve(cid, ctype, decision, key=None):
            cp = next(cp for cp in item(cid)["checkpoints"] if cp["type"] == ctype and (key is None or cp.get("key") == key))
            r = c.post(f"/cases/{cid}/checkpoints/{cp['id']}/resolve", json={"decision": decision})
            assert r.status_code == 200, f"{ctype}: {r.status_code} {r.text}"

        def expect(cid, *types):
            got = open_types(cid)
            assert got == sorted(types), f"case {cid}: expected {sorted(types)}, found {got}"
            print(f"  ok  {cid}: waiting on {', '.join(got) or 'nothing (case finished)'}")

        def check_pdf(cid, customer):
            import io

            from pypdf import PdfReader

            r = c.get(f"/demo/agreement/{cid}.pdf")
            assert r.status_code == 200 and r.headers["content-type"] == "application/pdf", r.text[:200]
            assert "attachment" in r.headers["content-disposition"] and r.content.startswith(b"%PDF")
            text = " ".join(pg.extract_text() for pg in PdfReader(io.BytesIO(r.content)).pages)
            for needle in (customer, "Renewal Agreement", "Bill-to", "Business Standard", "Signatures"):
                assert needle in text, f"{cid}: {needle!r} missing from the PDF"
            print(f"  ok  {cid}: agreement draft PDF downloads ({len(r.content)} bytes) and reads back")

        assert c.get("/review/whoami").json() == {"email": run_demo.ANALYST, "verified": True}
        page = c.get("/review").text
        assert "DEMO" in page and "Analyst review queue" in page

        print("Northwind Traders (the full walkthrough):")
        expect(run_demo.HERO, "baseline_conflicts", "pricing_confirm")
        resolve("2001", "baseline_conflicts", {"baseline": {"contract_end": "2026-12-31", "partner_margin": 10.0}})
        resolve("2001", "pricing_confirm", {
            "confirmed": True, "confirmed_with": EMAIL, "method": "chat",
            "skus": [{"sku_id": "GWS-BS", "sku_name": "Business Standard", "quantity": 500, "discounts": [20, 25]},
                     {"sku_id": "GWS-BP", "sku_name": "Business Plus", "quantity": 50, "discounts": [15, 15]}]})
        expect("2001", "entity_choice")
        resolve("2001", "entity_choice", {"candidate_index": 0})
        expect("2001", "skyvine_pricing")
        resolve("2001", "skyvine_pricing", {"approval_ref": "SV-3391", "skus": [
            {"sku_id": "GWS-BS", "sku_name": "Business Standard", "quantity": 500, "list_price": 14.4,
             "year_discounts": [20, 25]},
            {"sku_id": "GWS-BP", "sku_name": "Business Plus", "quantity": 50, "list_price": 21.6,
             "year_discounts": [15, 15]}]})
        expect("2001", "quote_review")
        it = item("2001")
        payload = next(cp["payload"] for cp in it["checkpoints"] if cp["type"] == "quote_review")
        assert len(it["quote"]["lines"]) == 2 and payload["issues"], "expected two lines and a validation finding"
        resolve("2001", "quote_review", {"action": "approve", "acknowledged_issues": True,
                                         "approval_reason": payload["approval_reason"]})
        expect("2001", "agreement_review:parties_needed")
        resolve("2001", "agreement_review", {
            "bill_to": {"legal_entity_id": "LE-100", "billing_account_id": "BA-9"},
            "ship_to": {"legal_entity_id": "LE-100"}, "signer_id": "C-1"}, key="parties_needed")
        expect("2001", "agreement_review:drafted")
        resolve("2001", "agreement_review", {"action": "confirm", "confirmed": True,
                                             "confirmed_with": EMAIL, "method": "email"}, key="drafted")
        expect("2001", "close_out")
        resolve("2001", "close_out", {"post_method": "manual", "vector_case_closed": True})
        expect("2001")
        assert run_demo.STATES["2001"].stage == "done"
        assert run_demo.OUTBOX == [], "a shadow case must send nothing"

        print("Contoso Ltd (document the reader was unsure about):")
        r = c.post("/cases/2002/documents/review", json={
            "doc_id": "renewal_order.pdf", "corrections": {"seats": 1250}, "confirmed": ["end_date"]})
        assert r.status_code == 200 and r.json()["remaining_doubtful"] == [], r.text
        print("  ok  2002: both doubtful fields reviewed")

        assert c.get("/demo/reset", follow_redirects=False).status_code in (302, 307)
        assert open_types("2001") == ["baseline_conflicts", "pricing_confirm"] and run_demo.OUTBOX == []
        print("  ok  reset puts the demo back to the start")

        print("Chat assistant script (follows /demo/next exactly as the chat panel does):")
        assert "dchat" in c.get("/review").text, "chat panel missing from the review page"
        steps = {s["id"]: s for s in c.get("/demo/steps").json()["steps"]}
        ran = []
        for group, case, final in (("main", "2001", "done"), ("contoso", "2002", "done"),
                                   ("adventure", "2003", "done"), ("fabrikam", "2004", "done")):
            while (sid := c.get(f"/demo/next/{group}").json()["step"]):
                s = steps[sid]
                if s.get("kind") == "event":
                    r = c.post(f"/demo/event/{s['case']}/{s['event']}")
                elif s.get("kind") == "doc":
                    r = c.post(f"/cases/{s['case']}/documents/review", json=s["decision"])
                else:
                    cp = next(x for x in item(s["case"])["checkpoints"]
                              if x["type"] == s["type"] and (not s.get("key") or x.get("key") == s["key"]))
                    if s.get("key") == "drafted":
                        check_pdf(s["case"], s["customer"])
                    decision = dict(s["decision"])
                    if decision.get("approval_reason") == "@proposed":
                        decision["approval_reason"] = cp["payload"]["approval_reason"]
                    r = c.post(f"/cases/{s['case']}/checkpoints/{cp['id']}/resolve", json={"decision": decision})
                assert r.status_code == 200, f"step {sid} ({s['title']}): {r.status_code} {r.text}"
                assert sid not in ran, f"step {sid} did not move the case on"
                ran.append(sid)
            assert str(run_demo.STATES[case].stage) == final and item(case) is None, (
                f"{group}: stopped at {run_demo.STATES[case].stage}, open: {open_types(case)}")
            print(f"  ok  {group}: {sum(1 for x in ran if steps[x]['group'] == group)} steps, case finished")
        sent = [o for o in run_demo.OUTBOX if o["to"] == "Vector"]
        assert sorted(o["quote_id"] for o in sent) == ["Q-6602", "Q-7714"], run_demo.OUTBOX
        posted = [o for o in run_demo.OUTBOX if o["to"] == "Google Chat" and o["space"] == "spaces/FABRIKAM"]
        assert len(posted) == 1 and "Licences are live" in posted[0]["text"], run_demo.OUTBOX
        print(f"  ok  outbox: {len(sent)} quotes submitted to the fake Vector, {len(posted)} Chat posts for Fabrikam")
        assert sorted(ran) == sorted(steps), f"steps never reached: {sorted(set(steps) - set(ran))}"
        c.get("/demo/reset")
    print("\nDemo self-test passed.")


if __name__ == "__main__":
    main()

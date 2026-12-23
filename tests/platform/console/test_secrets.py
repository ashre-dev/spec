"""Secrets rule (console-ux §12.1, ASHRE-SEC-004): no admin key, access token, order token, PSP secret or
``Authorization`` value in any console API response or SSE frame — checked over every endpoint."""

from __future__ import annotations

import re

from ashre.console.redaction import hint, mask_reference, scrub, scrub_text
from ashre.stack import PSP_ADMIN_KEY, VENDOR_ADMIN_KEY

from .conftest import place_order
from .fake_agent import ACCESS_TOKEN, ORDER_TOKEN

ACCESS_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_\-])at_[A-Za-z0-9_\-]{40,}")


async def test_no_endpoint_ever_returns_a_secret(stack, api, agent, console):
    placed, _ = await place_order(stack, console, "voltline-components", "VLT-PB-20000-PD45")
    oid = placed.order.order_id
    sid = (await api.post("/api/sessions", json={"intent": "power bank", "ships_to": "FI", "query_budget": "0.50"})).json()["session_id"]
    await agent.wait_state(sid, "awaiting_approval")
    offer = agent.session(sid).offers[0].offer_id
    await api.post(f"/api/sessions/{sid}/decision", json={"approve": True, "offer_id": offer})
    await agent.wait(sid)
    ship = await api.post(f"/api/merchants/voltline-components/orders/{oid}/status", json={"status": "packed"})
    assert ship.status_code == 200
    responses = [ship]
    for path in ("/api/config", "/api/sessions", f"/api/sessions/{sid}", f"/api/sessions/{sid}/events", "/api/orders",
                 f"/api/orders/{oid}", "/api/registry/vendors", "/api/merchants",
                 "/api/merchants/voltline-components/stats", "/api/merchants/voltline-components/orders",
                 f"/api/merchants/voltline-components/orders/{oid}", "/api/merchants/voltline-components/products",
                 "/api/merchants/voltline-components/changes?since=600", "/api/merchants/nobody/stats",
                 "/api/sessions/ses_nope"):
        responses.append(await api.get(path))
    responses.append(await api.post(f"/api/orders/{oid}/refresh"))
    tokens = {ORDER_TOKEN, ACCESS_TOKEN, placed.order_token, VENDOR_ADMIN_KEY, PSP_ADMIN_KEY,
              *stack.psp_secrets.values()}
    tokens |= {console.state.order_book.order_token(r.order_id) for r in console.state.order_book.list()}
    for resp in responses:
        for token in tokens:
            assert token not in resp.text, (resp.request.url, token[:6])
        assert not ACCESS_TOKEN_RE.search(resp.text), resp.request.url
        assert "Bearer " + "Q" not in resp.text and "x-admin-key" not in resp.text.lower()


def test_scrub_masks_tokens_headers_references_and_known_secrets():
    raw = {
        "access_token": ACCESS_TOKEN, "order_token": ORDER_TOKEN, "headers": {"Authorization": f"Bearer {ACCESS_TOKEN}"},
        "payment_reference": "pi_5f0c2b9e4d1a7c3e8b6a3f2a", "nested": [{"note": f"token {ACCESS_TOKEN} here"}],
        "text": '{"payment_reference": "pi_aaaaaaaaaaaaaaaaaaaa3f2a"}', "admin": "my-admin-key-123",
    }
    out = scrub(raw, mask_references=True, secrets={"my-admin-key-123"})
    flat = repr(out)
    assert ACCESS_TOKEN not in flat and ORDER_TOKEN not in flat and "my-admin-key-123" not in flat
    assert out["access_token"] == "at_…9fQx" and out["headers"]["Authorization"] == "[redacted]"
    assert out["payment_reference"] == "pi_…3f2a" and "pi_…3f2a" in out["text"]
    assert scrub({"payment_reference": "pi_5f0c2b9e4d1a7c3e8b6a3f2a"})["payment_reference"].startswith("pi_5f0c")  # orders keep it
    assert hint("short") == "…" and mask_reference("pi_…3f2a") == "pi_…3f2a"
    assert scrub_text("Bearer abcdefghijklmnop") == "Bearer [redacted]"
    sig = "x-at_" + "A" * 50  # a base64url signature that happens to contain "at_" is left alone
    assert scrub_text(sig) == sig

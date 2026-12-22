"""ashre-pay-sim (M3): accounts, state machine, idempotency, scoped visibility, control auth."""

from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from ashre.protocol.errors import AshreError
from ashre.protocol.models import PaymentIntentCreate
from ashre.psp import create_psp_app
from ashre.psp.store import PspStore

BASE = "http://psp.test"
ACCT = {"X-Psp-Account": "acct_kestrel"}
ADMIN = {"X-Psp-Admin": "psp-admin-dev"}


def intent_body(**overrides):
    body = {"amount_minor": 1800, "currency": "EUR", "destination": "acct_kestrel", "method": "card",
            "payer_id": "buyer-1", "metadata": {"purpose": "order", "vendor_id": "kestrel-outdoor", "quote_id": "qt_1"}}
    body.update(overrides)
    return body


@pytest.fixture
async def psp(clock):
    app = create_psp_app(clock=clock)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as http:
        for acct in ("acct_kestrel", "acct_voltline"):
            r = await http.post("/v1/accounts", json={"account_id": acct, "display_name": acct.title()}, headers=ADMIN)
            assert r.status_code == 200
        yield http
    app.state.store.close()


async def create(http, confirm=None, **overrides):
    params = {} if confirm is None else {"confirm": str(confirm).lower()}
    r = await http.post("/v1/payment_intents", json=intent_body(**overrides), params=params)
    assert r.status_code == 200, r.text
    return r.json()


async def act(http, intent_id, action):
    """Call a transition with the credentials it needs (admin for settle, account scope for refund)."""
    headers = {"settle": ADMIN, "refund": ACCT}.get(action, {})
    return await http.post(f"/v1/payment_intents/{intent_id}/{action}", headers=headers)


def assert_error(r, status, code):
    assert r.status_code == status, r.text
    body = r.json()
    assert set(body) == {"error"}
    assert body["error"]["code"] == code
    assert isinstance(body["error"]["message"], str) and isinstance(body["error"]["details"], dict)


# ---------------------------------------------------------------- accounts & health


async def test_healthz(psp):
    r = await psp.get("/healthz")
    assert r.json()["status"] == "ok" and r.json()["service"] == "ashre-pay-sim"


async def test_account_upsert_is_idempotent_and_listed(psp):
    again = await psp.post("/v1/accounts", json={"account_id": "acct_kestrel"}, headers=ADMIN)
    assert again.json() == {"account_id": "acct_kestrel", "display_name": "Acct_Kestrel"}
    renamed = await psp.post("/v1/accounts", json={"account_id": "acct_kestrel", "display_name": "Kestrel Outdoor"},
                             headers=ADMIN)
    assert renamed.json()["display_name"] == "Kestrel Outdoor"
    listed = (await psp.get("/v1/accounts")).json()["data"]
    assert [a["account_id"] for a in listed] == ["acct_kestrel", "acct_voltline"]


async def test_account_upsert_requires_admin_key(psp):
    for headers in ({}, {"X-Psp-Admin": "wrong"}, ACCT):
        assert_error(await psp.post("/v1/accounts", json={"account_id": "acct_evil"}, headers=headers),
                     401, "unauthorized")
    assert "acct_evil" not in str((await psp.get("/v1/accounts")).json())


async def test_account_create_validates_body(psp):
    assert_error(await psp.post("/v1/accounts", json={"account_id": "x"}, headers=ADMIN), 400, "invalid_request")
    assert_error(await psp.post("/v1/accounts", json={"account_id": "acct/../x"}, headers=ADMIN),
                 400, "invalid_request")


def test_empty_admin_key_is_refused():
    with pytest.raises(ValueError):
        create_psp_app(admin_key="")


# ---------------------------------------------------------------- state machine


async def test_create_defaults_to_requires_confirmation(psp, clock):
    pi = await create(psp)
    assert pi["status"] == "requires_confirmation"
    assert pi["id"].startswith("pi_") and len(pi["id"]) == 3 + 24
    assert pi["created_at"] == pi["updated_at"] == "2027-01-15T10:00:00.000Z"
    assert pi["failure_reason"] is None


async def test_confirm_card_succeeds_and_updates_timestamp(psp, clock):
    pi = await create(psp)
    clock.advance(5)
    r = await act(psp, pi["id"], "confirm")
    assert r.json()["status"] == "succeeded"
    assert r.json()["updated_at"] == "2027-01-15T10:00:05.000Z" and r.json()["created_at"] == pi["created_at"]


async def test_create_with_confirm_true_settles_card_and_upi_immediately(psp):
    assert (await create(psp, confirm=True))["status"] == "succeeded"
    assert (await create(psp, confirm=True, method="upi"))["status"] == "succeeded"


async def test_bank_transfer_processes_until_settled(psp):
    pi = await create(psp, confirm=True, method="bank_transfer")
    assert pi["status"] == "processing"
    r = await act(psp, pi["id"], "settle")
    assert r.status_code == 200 and r.json()["status"] == "succeeded"


async def test_decline_payer_fails_with_card_declined(psp):
    pi = await create(psp, confirm=True, payer_id="buyer-decline")
    assert pi["status"] == "failed" and pi["failure_reason"] == "card_declined"


async def test_refund_only_from_succeeded(psp):
    pi = await create(psp, confirm=True)
    r = await act(psp, pi["id"], "refund")
    assert r.json()["status"] == "refunded"
    assert_error(await act(psp, pi["id"], "refund"), 409, "conflict")


@pytest.mark.parametrize("setup,action", [
    ({"confirm": False}, "settle"),                                    # requires_confirmation
    ({"confirm": False}, "refund"),
    ({"confirm": True}, "settle"),                                     # succeeded
    ({"confirm": True}, "confirm"),
    ({"confirm": True, "method": "bank_transfer"}, "refund"),          # processing
    ({"confirm": True, "method": "bank_transfer"}, "confirm"),
    ({"confirm": True, "payer_id": "buyer-decline"}, "settle"),        # failed
    ({"confirm": True, "payer_id": "buyer-decline"}, "refund"),
    ({"confirm": True, "payer_id": "buyer-decline"}, "confirm"),
])
async def test_invalid_transitions_are_409_and_leave_state_unchanged(psp, setup, action):
    setup = dict(setup)
    pi = await create(psp, confirm=setup.pop("confirm"), **setup)
    r = await act(psp, pi["id"], action)
    assert_error(r, 409, "conflict")
    assert r.json()["error"]["details"]["status"] == pi["status"]
    after = await psp.get(f"/v1/payment_intents/{pi['id']}", headers=ACCT)
    assert after.json()["status"] == pi["status"]


async def test_transitions_on_unknown_intent_are_404(psp):
    for action in ("confirm", "settle", "refund"):
        assert_error(await act(psp, "pi_unknown", action), 404, "not_found")


# ---------------------------------------------------------------- control authentication (R0-10)


async def test_settle_requires_admin_key(psp):
    pi = await create(psp, confirm=True, method="bank_transfer")
    for headers in ({}, {"X-Psp-Admin": "guess"}, ACCT, {"X-Psp-Payer": "buyer-1"}):
        r = await psp.post(f"/v1/payment_intents/{pi['id']}/settle", headers=headers)
        assert_error(r, 401, "unauthorized")
    assert (await psp.get(f"/v1/payment_intents/{pi['id']}", headers=ACCT)).json()["status"] == "processing"


async def test_settle_with_custom_admin_key(clock):
    app = create_psp_app(clock=clock, admin_key="s3cret")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as http:
        assert (await http.post("/v1/accounts", json={"account_id": "acct_kestrel"}, headers=ADMIN)).status_code == 401
        await http.post("/v1/accounts", json={"account_id": "acct_kestrel"}, headers={"X-Psp-Admin": "s3cret"})
        pi = await create(http, confirm=True, method="bank_transfer")
        r = await http.post(f"/v1/payment_intents/{pi['id']}/settle", headers={"X-Psp-Admin": "s3cret"})
        assert r.json()["status"] == "succeeded"
    app.state.store.close()


@pytest.mark.parametrize("headers", [
    {},
    {"X-Psp-Account": "acct_voltline"},
    {"X-Psp-Payer": "buyer-1"},       # the payer cannot refund itself
    {"X-Psp-Admin": "wrong-key"},
])
async def test_refund_requires_destination_account_scope(psp, headers):
    pi = await create(psp, confirm=True)
    r = await psp.post(f"/v1/payment_intents/{pi['id']}/refund", headers=headers)
    assert_error(r, 404, "not_found")
    assert (await psp.get(f"/v1/payment_intents/{pi['id']}", headers=ACCT)).json()["status"] == "succeeded"


async def test_admin_can_refund_any_intent(psp):
    pi = await create(psp, confirm=True)
    r = await psp.post(f"/v1/payment_intents/{pi['id']}/refund", headers=ADMIN)
    assert r.json()["status"] == "refunded"


# ---------------------------------------------------------------- idempotency (per payer, R0-24)


async def test_idempotency_key_returns_same_intent(psp):
    r1 = await psp.post("/v1/payment_intents", json=intent_body(idempotency_key="idem-1"), params={"confirm": "true"})
    r2 = await psp.post("/v1/payment_intents", json=intent_body(idempotency_key="idem-1"), params={"confirm": "true"})
    assert r1.json()["id"] == r2.json()["id"] and r2.json()["status"] == "succeeded"
    assert "idempotent-replayed" not in r1.headers and r2.headers["idempotent-replayed"] == "true"
    listed = (await psp.get("/v1/payment_intents", headers=ACCT)).json()["data"]
    assert len(listed) == 1


async def test_idempotency_key_reused_with_different_parameters_is_conflict(psp):
    first = await create(psp, confirm=True, idempotency_key="idem-2")
    for change in ({"amount_minor": 1900}, {"destination": "acct_voltline"}, {"method": "upi"},
                   {"metadata": {"purpose": "access", "vendor_id": "kestrel-outdoor"}}):
        r = await psp.post("/v1/payment_intents", json=intent_body(idempotency_key="idem-2", **change))
        assert_error(r, 409, "idempotency_conflict")
        assert first["id"] not in r.text  # the stored intent is not revealed


async def test_idempotency_keys_are_scoped_per_payer(psp):
    alice = await create(psp, confirm=True, idempotency_key="idem-shared")
    mallory = await create(psp, confirm=True, payer_id="mallory", amount_minor=1, idempotency_key="idem-shared")
    assert mallory["id"] != alice["id"] and mallory["payer_id"] == "mallory"
    assert "buyer-1" not in str(mallory)


async def test_distinct_idempotency_keys_create_distinct_intents(psp):
    a = await create(psp, idempotency_key="idem-a")
    b = await create(psp, idempotency_key="idem-b")
    assert a["id"] != b["id"]


# ---------------------------------------------------------------- validation & minor units


async def test_unknown_destination_is_rejected(psp):
    r = await psp.post("/v1/payment_intents", json=intent_body(destination="acct_nobody"))
    assert_error(r, 400, "invalid_request")
    assert r.json()["error"]["details"]["destination"] == "acct_nobody"


async def test_amounts_are_integer_minor_units(psp):
    pi = await create(psp, amount_minor=5)  # €0.05 access fee
    assert pi["amount_minor"] == 5 and isinstance(pi["amount_minor"], int)
    assert pi["currency"] == "EUR"
    assert (await create(psp, currency="eur"))["currency"] == "EUR"


@pytest.mark.parametrize("bad", [
    {"amount_minor": 0}, {"amount_minor": -100}, {"amount_minor": 12.5}, {"currency": "SEK"},
    {"method": "crypto"}, {"payer_id": ""}, {"unexpected": "field"}, {"metadata": {"n": 1}},
])
async def test_invalid_create_bodies_are_400(psp, bad):
    assert_error(await psp.post("/v1/payment_intents", json=intent_body(**bad)), 400, "invalid_request")


async def test_malformed_json_is_400(psp):
    r = await psp.post("/v1/payment_intents", content=b"{nope", headers={"content-type": "application/json"})
    assert_error(r, 400, "invalid_request")


# ---------------------------------------------------------------- scoped visibility


async def test_destination_account_can_read_its_intent(psp):
    pi = await create(psp, confirm=True)
    r = await psp.get(f"/v1/payment_intents/{pi['id']}", headers=ACCT)
    assert r.status_code == 200 and r.json() == pi


async def test_payer_can_read_own_intent(psp):
    pi = await create(psp, confirm=True)
    r = await psp.get(f"/v1/payment_intents/{pi['id']}", headers={"X-Psp-Payer": "buyer-1"})
    assert r.status_code == 200 and r.json()["id"] == pi["id"]


@pytest.mark.parametrize("headers", [
    {},
    {"X-Psp-Account": "acct_voltline"},
    {"X-Psp-Payer": "buyer-2"},
    {"X-Psp-Account": "acct_voltline", "X-Psp-Payer": "buyer-2"},
])
async def test_other_scopes_get_404_indistinguishable_from_unknown(psp, headers):
    pi = await create(psp, confirm=True)
    other = await psp.get(f"/v1/payment_intents/{pi['id']}", headers=headers)
    unknown = await psp.get("/v1/payment_intents/pi_000000000000000000000000", headers=headers)
    assert_error(other, 404, "not_found")
    assert_error(unknown, 404, "not_found")
    assert set(other.json()["error"]) == set(unknown.json()["error"])
    assert "acct_kestrel" not in other.text and "buyer-1" not in other.text


async def test_list_requires_matching_account_scope(psp):
    await create(psp, confirm=True)
    await create(psp, confirm=True, destination="acct_voltline")
    assert_error(await psp.get("/v1/payment_intents", params={"destination": "acct_kestrel"}), 403, "access_denied")
    assert_error(await psp.get("/v1/payment_intents", params={"destination": "acct_kestrel"},
                               headers={"X-Psp-Account": "acct_voltline"}), 403, "access_denied")
    own = (await psp.get("/v1/payment_intents", params={"destination": "acct_kestrel"}, headers=ACCT)).json()["data"]
    assert [i["destination"] for i in own] == ["acct_kestrel"]


async def test_list_filters_by_status_newest_first(psp):
    a = await create(psp, confirm=True)
    b = await create(psp, confirm=True, method="bank_transfer")
    c = await create(psp, confirm=True)
    ids = [i["id"] for i in (await psp.get("/v1/payment_intents", headers=ACCT)).json()["data"]]
    assert ids == [c["id"], b["id"], a["id"]]
    processing = (await psp.get("/v1/payment_intents", params={"status": "processing"}, headers=ACCT)).json()["data"]
    assert [i["id"] for i in processing] == [b["id"]]


# ---------------------------------------------------------------- persistence


async def test_state_persists_in_sqlite_file(tmp_path, clock):
    db = str(tmp_path / "var" / "psp.db")
    app = create_psp_app(db, clock=clock)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as http:
        await http.post("/v1/accounts", json={"account_id": "acct_kestrel"}, headers=ADMIN)
        pi = await create(http, confirm=True, method="bank_transfer", idempotency_key="idem-persist")
    app.state.store.close()

    reopened = create_psp_app(db, clock=clock)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=reopened), base_url=BASE) as http:
        assert (await http.get(f"/v1/payment_intents/{pi['id']}", headers=ACCT)).json()["status"] == "processing"
        assert (await act(http, pi["id"], "settle")).json()["status"] == "succeeded"
        replay = await create(http, confirm=True, method="bank_transfer", idempotency_key="idem-persist")
        assert replay["id"] == pi["id"] and replay["status"] == "succeeded"
    reopened.state.store.close()


# ---------------------------------------------------------------- concurrency (store level, real threads)


def test_concurrent_creates_with_same_idempotency_key_yield_one_intent(clock):
    store = PspStore(clock=clock)
    store.upsert_account("acct_kestrel")
    req = PaymentIntentCreate(**intent_body(idempotency_key="idem-race"))
    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(lambda _: store.create_intent(req, confirm=True), range(64)))
    assert len({intent.id for intent, _ in results}) == 1
    assert sum(1 for _, replayed in results if not replayed) == 1
    assert len(store.list_intents("acct_kestrel")) == 1
    store.close()


def test_concurrent_refunds_refund_exactly_once(clock):
    store = PspStore(clock=clock)
    store.upsert_account("acct_kestrel")
    intent, _ = store.create_intent(PaymentIntentCreate(**intent_body()), confirm=True)

    def attempt(_):
        try:
            return store.refund(intent.id, account_id="acct_kestrel").status
        except AshreError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=16) as pool:
        outcomes = list(pool.map(attempt, range(32)))
    assert outcomes.count("refunded") == 1 and outcomes.count("conflict") == 31
    store.close()

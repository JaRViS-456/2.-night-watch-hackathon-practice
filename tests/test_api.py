import asyncio
from copy import deepcopy
import json
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from night_watch.main import create_app


FIXTURE = json.loads((Path(__file__).parents[1] / "spec" / "Night_Watch_Night_0.json").read_text(encoding="utf-8"))
DELIVERIES = {row["event"]["seq"]: row for row in FIXTURE["deliveries"]}
ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def event(seq):
    return deepcopy(DELIVERIES[seq]["event"])


def test_health_and_validation(tmp_path):
    with TestClient(create_app(str(tmp_path / "bank.sqlite3"))) as client:
        response = client.get("/health")
        assert (response.status_code, response.json()) == (200, {"status": "ok"})
        for body in ('{', '[]', 'null', '{"a":NaN}'):
            response = client.post("/decide", content=body)
            assert (response.status_code, response.json()) == (400, {"error": "MALFORMED_JSON"})
        cases = [({**event(2), "type": None}, "MISSING_FIELD"),
                 ({**event(2), "type": "PING"}, "UNKNOWN_TYPE"),
                 (event(2), "UNKNOWN_SESSION")]
        for payload, code in cases:
            response = client.post("/decide", json=payload)
            assert (response.status_code, response.json()) == (400, {"error": code})
        assert client.post("/decide", json=event(1)).json() == ACK
        illegal = event(6)
        for amount, code in ((None, "MISSING_FIELD"), (False, "INVALID_FIELD"),
                             ("15", "INVALID_FIELD"), (0, "INVALID_FIELD")):
            illegal["amount"] = amount
            assert client.post("/decide", json=illegal).json() == {"error": code}
        illegal["amount"] = 1
        illegal["account_id"] = "A-unknown"
        assert client.post("/decide", json=illegal).json() == {"error": "UNKNOWN_ACCOUNT"}
        duplicate_time = {**event(2), "ts": event(1)["ts"]}
        response = client.post("/decide", json=duplicate_time)
        assert (response.status_code, response.json()) == (400, {"error": "INVALID_FIELD"})
        assert client.post("/decide", json=event(2)).json() == ACK


def test_night_zero_and_restart_replay(tmp_path):
    path = str(tmp_path / "bank.sqlite3")

    async def run():
        app = create_app(path)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                async def assert_delivery(seq):
                    response = await client.post("/decide", json=event(seq))
                    expected = DELIVERIES[seq]
                    assert response.status_code == expected["status"]
                    assert response.json() == expected["body"]

                await assert_delivery(1)
                await assert_delivery(2)
                high, low = FIXTURE["waves"][0]["order"]
                buffered = asyncio.create_task(assert_delivery(high))
                await asyncio.sleep(0.02)
                assert not buffered.done()
                await assert_delivery(low)
                await buffered
                for seq in (5, 6, 7):
                    await assert_delivery(seq)

    asyncio.run(run())
    with TestClient(create_app(path)) as client:
        assert client.post("/decide", json=event(6)).json() == DELIVERIES[6]["body"]
        bad = event(6)
        bad["amount"] += 1
        response = client.post("/decide", json=bad)
        assert (response.status_code, response.json()) == (409, {"error": "PAYLOAD_MISMATCH"})


def test_gap_expires_and_late_event_is_stale(tmp_path):
    start = event(1)
    start["config"]["gap_timeout_ms"] = 40
    with TestClient(create_app(str(tmp_path / "bank.sqlite3"))) as client:
        assert client.post("/decide", json=start).json() == ACK
        assert client.post("/decide", json=event(3)).json() == ACK
        response = client.post("/decide", json=event(2))
        assert (response.status_code, response.json()) == (409, {"error": "STALE_SEQ"})

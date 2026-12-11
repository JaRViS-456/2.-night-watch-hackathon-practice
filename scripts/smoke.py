"""Replay Night 0 against a running service using a fresh session."""

import argparse
import asyncio
import json
from pathlib import Path
from time import perf_counter
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4


def request_json(url: str, event: dict | None = None) -> tuple[int, object]:
    headers = {"Accept": "application/json"}
    data = None
    if event is not None:
        data = json.dumps(event).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=headers)
    try:
        response = urlopen(request, timeout=8)
    except HTTPError as error:
        response = error
    with response:
        return response.status, json.load(response)


async def replay(base_url: str, session_id: str, replay_only: bool) -> None:
    path = Path(__file__).resolve().parents[1] / "spec" / "Night_Watch_Night_0.json"
    night = json.loads(path.read_text(encoding="utf-8"))
    deliveries = {row["event"]["seq"]: row for row in night["deliveries"]}
    base_url = base_url.rstrip("/")
    health = await asyncio.to_thread(request_json, f"{base_url}/health")
    assert health == (200, {"status": "ok"}), health

    async def send(seq: int) -> None:
        row = deliveries[seq]
        event = {**row["event"], "session_id": session_id}
        started = perf_counter()
        status, actual = await asyncio.to_thread(request_json, f"{base_url}/decide", event)
        duration = perf_counter() - started
        assert duration < 8, f"Seq {seq} took {duration:.2f}s"
        assert status == row["status"], f"Seq {seq}: {status} {actual}"
        assert isinstance(actual, dict), (seq, actual)
        expected = row["body"]
        explanation = actual.pop("explanation", None)
        if "explanation" in expected:
            assert isinstance(explanation, str) and explanation, f"Seq {seq}: no explanation"
        assert actual == {key: value for key, value in expected.items() if key != "explanation"}, (seq, actual)

    if not replay_only:
        completed_blocks = set()
        for seq, row in deliveries.items():
            if row["wave"] == "seq":
                await send(seq)
                continue
            block = row["block"]
            if block in completed_blocks:
                continue
            tasks = []
            for member in night["waves"][block]["order"]:
                tasks.append(asyncio.create_task(send(member)))
                await asyncio.sleep(0.02)
            await asyncio.gather(*tasks)
            completed_blocks.add(block)
    await send(6)
    print(f"Health and Night 0 {'stored retry' if replay_only else 'delivery and retry'} passed for {session_id}.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_url")
    parser.add_argument("--session", default=f"smoke-{uuid4().hex}")
    parser.add_argument("--replay-only", action="store_true")
    args = parser.parse_args()
    asyncio.run(replay(args.base_url, args.session, args.replay_only))

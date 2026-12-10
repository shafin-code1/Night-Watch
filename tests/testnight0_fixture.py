import copy
import uuid
from concurrent.futures import ThreadPoolExecutor


def test_night_0_replay_exact_match(client, night_0_data):
    """
    Replays Night_Watch_Night_0.json using a fresh session_id to verify the engine
    does not hardcode S-014 and properly handles out-of-order waves (seq 4 before seq 3)
    and mid-night RULES_UPDATE.
    """
    fresh_sid = f"S-TEST-N0-{uuid.uuid4().hex[:8]}"
    deliveries = copy.deepcopy(night_0_data["deliveries"])
    for d in deliveries:
        d["event"]["session_id"] = fresh_sid

    idx = 0
    while idx < len(deliveries):
        d = deliveries[idx]
        if d.get("wave") == "ooo":
            # Collect contiguous out-of-order block and dispatch concurrently
            block_id = d.get("block", 0)
            ooo_batch = []
            while (
                idx < len(deliveries)
                and deliveries[idx].get("wave") == "ooo"
                and deliveries[idx].get("block", 0) == block_id
            ):
                ooo_batch.append(deliveries[idx])
                idx += 1

            with ThreadPoolExecutor(max_workers=len(ooo_batch)) as pool:
                futures = [
                    pool.submit(client.post_json, "/decide", item["event"])
                    for item in ooo_batch
                ]
                responses = [f.result() for f in futures]

            for item, resp in zip(ooo_batch, responses):
                _assert_delivery_matches(item, resp)
        else:
            resp = client.post_json("/decide", d["event"])
            _assert_delivery_matches(d, resp)
            idx += 1


def _assert_delivery_matches(delivery: dict, resp) -> None:
    expected_status = delivery["status"]
    expected_body = delivery["body"]
    seq = delivery["event"]["seq"]

    assert resp.status_code == expected_status, (
        f"seq={seq} status mismatch: got {resp.status_code} ({resp.text}), "
        f"expected {expected_status}"
    )
    actual = resp.json()

    assert actual["decision"] == expected_body["decision"], f"seq={seq} decision mismatch"
    assert actual["reason_codes"] == expected_body["reason_codes"], f"seq={seq} reason_codes mismatch"
    assert actual["matched_rules"] == expected_body["matched_rules"], f"seq={seq} matched_rules mismatch"
    assert actual["actions"] == expected_body["actions"], f"seq={seq} actions mismatch"

    if "balance_after" in expected_body:
        assert actual.get("balance_after") == expected_body["balance_after"], (
            f"seq={seq} balance_after mismatch"
        )

    if "facts" in expected_body:
        assert actual.get("facts") == expected_body["facts"], (
            f"seq={seq} facts mismatch: got {actual.get('facts')}, expected {expected_body['facts']}"
        )

    if "explanation" in expected_body:
        assert isinstance(actual.get("explanation"), str) and len(actual["explanation"]) > 0, (
            f"seq={seq} missing or empty explanation"
        )
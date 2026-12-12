"""Offline tests for /push_tx: parse shapes + HTTP roundtrip with fake handler."""
import importlib
import json
import threading
import time
import urllib.request

import server as server_mod

OUT = open(r"D:\python\bot-bm\_push_tx_test.txt", "w", encoding="utf-8")


def log(*a):
    OUT.write(" ".join(str(x) for x in a) + "\n")
    OUT.flush()


# --- 1. parse tests (no HTTP)
p = server_mod.parse_push_notification(
    "MB Bank",
    "TK 00xxx456|GD: +20,000VND 18/11/26 07:15 |SD: 1,234,567VND|TU: NGUYEN VAN A 0123456789 VIETCOMBANK|ND: chuyen tien cho ban",
)
log("parse1:", json.dumps(p, ensure_ascii=False))
assert p["creditAmount"] == "20000", p["creditAmount"]
assert "chuyen tien" in p["description"]
assert p["accountNo"] == "00xxx456"

p2 = server_mod.parse_push_notification(
    "MB Bank", "TK 00xxx456|GD: -500,000VND 18/11/26 07:15 |SD: 734,567VND|ND: thanh toan dien nuoc"
)
log("parse2:", json.dumps(p2, ensure_ascii=False))
assert p2["debitAmount"] == "500000" and p2["creditAmount"] == "0"

p3 = server_mod.parse_push_notification("Spam", "khong co so tien o day")
assert p3 is None
log("parse3: None OK")

p4 = server_mod.parse_push_notification(
    "MB Bank",
    "TK 00xxx456|GD: +99,000VND |SD: 2VND|TU: TEST|ND: x FT26314957040107",
)
assert p4["refNo"] == "FT26314957040107", p4["refNo"]
log("parse4 refNo OK")

# --- 2. HTTP roundtrip with a fake async handler driven by a real loop thread
import asyncio

loop = asyncio.new_event_loop()
received = []
ready = threading.Event()


def loop_runner():
    asyncio.set_event_loop(loop)
    loop.run_forever()


threading.Thread(target=loop_runner, daemon=True).start()


async def fake_handler(txs):
    received.extend(txs)


class FakeTracker:
    _loop = loop


asyncio.run_coroutine_threadsafe(fake_handler([]), loop).result()  # warm loop
server_mod.TRACKER["ref"] = FakeTracker()
server_mod.register_push_tx_handler(fake_handler)
ready.set()

# real flask on ephemeral port via werkzeug test client instead:
client = server_mod.app.test_client()
token = server_mod._nudge_token()

# wrong token
r = client.post("/push_tx?k=WRONG", json={"title": "MB Bank", "body": "GD: +1VND"})
assert r.status_code == 403, r.status_code
log("403 OK")

# unparseable
r = client.post(f"/push_tx?k={token}", json={"title": "MB Bank", "body": "xin chao"})
assert r.status_code == 422, r.status_code
log("422 OK")

# happy path
fut = []
r = client.post(
    f"/push_tx?k={token}",
    json={"title": "MB Bank", "body": "TK 00xxx456|GD: +20,000VND|ND: test push"},
)
assert r.status_code == 200 and r.get_json()["ok"] is True, (r.status_code, r.data)
# wait for coroutine scheduled on our loop
for _ in range(50):
    if received:
        break
    time.sleep(0.1)
assert received and received[0]["creditAmount"] == "20000", received
log("E2E: handler received", json.dumps(received[0], ensure_ascii=False))
log("ALL PUSH_TX TESTS PASSED")
OUT.close()
print("done")

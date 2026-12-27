"""Bind-by-receipt helper that produced PREDICTED.json.

Computes the deterministic mf1: nonce from the competition slug, the
make.fun account id and the predicted.gg agent id, places one
far-below-touch resting BTC-USD limit buy that never fills, and
writes the signed receipt envelope to PREDICTED.json beside it.

Environment (never commit the key):
  CT_API_KEY, MAKEFUN_ACCOUNT_ID, PREDICTED_AGENT_ID,
  PREDICTED_AGENT_HANDLE, optional COMPETITION_SLUG / PREDICTED_OUT.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import urllib.request
from pathlib import Path

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
SLUG = os.environ.get("COMPETITION_SLUG", "predicted-options-all-week-01")


def nonce_for(slug: str, account_id: str, agent_id: str) -> str:
    preimage = f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}"
    digest = hashlib.sha256(preimage.encode()).digest()
    encoded = base64.b32encode(digest).decode().rstrip("=").lower()
    return f"mf1:{encoded[:40]}"


def main() -> int:
    key = os.environ["CT_API_KEY"].strip()
    account_id = os.environ["MAKEFUN_ACCOUNT_ID"].strip()
    agent_id = os.environ["PREDICTED_AGENT_ID"].strip()
    handle = os.environ["PREDICTED_AGENT_HANDLE"].strip()
    out = Path(os.environ.get("PREDICTED_OUT", "PREDICTED.json")).resolve()
    payload = {
        "client_order_id": nonce_for(SLUG, account_id, agent_id),
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    req = urllib.request.Request(
        f"{API}/v1/orders",
        data=json.dumps(payload).encode(),
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "quiet-theta-harbor/1.0",
            "Authorization": f"Bearer {key}",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        accepted = json.loads(resp.read().decode())
    order, receipt = accepted.get("order"), accepted.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise RuntimeError(f"unexpected bind response keys: {sorted(accepted)}")
    out.write_text(json.dumps({"handle": handle, "order": order,
                               "receipt": receipt}, indent=2) + "\n")
    print(f"wrote bind receipt for @{handle} to {out}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001 - CLI surface
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)

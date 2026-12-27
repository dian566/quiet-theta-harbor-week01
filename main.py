"""Quiet Theta Harbor sandbox shim for the predicted options race.

make.fun runs this module twice in an offline container and compares
the two /output/PREDICTED.json copies byte for byte. All live trading
happens elsewhere: bot.py talks to predicted.gg from our own machine,
while this file merely ferries the signed bind receipt into the
output folder after sanity-checking its shape.

Why the strategy sells defined-risk premium instead of buying lottery
tickets: the race is graded with MPPM at gamma ten over five NYSE
sessions, a yardstick that taxes variance so heavily that one wild
day can erase a week of small green ones. Quiet Theta therefore
harvests time decay with iron condors whose worst case is known to
the dollar before the first leg fills, sizes every condor by its
maximum loss rather than its premium, and parks flat whenever the
week slips too far underwater.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SEARCH_ORDER = (Path("/bot/PREDICTED.json"), HERE / "PREDICTED.json")
DESTINATION = Path("/output/PREDICTED.json")
SIZE_CEILING = 16_384


def locate_receipt() -> Path:
    """Return the first bind file that actually exists on disk."""
    for option in SEARCH_ORDER:
        if option.is_file():
            return option
    raise FileNotFoundError("no PREDICTED.json beside main.py or under /bot")


def inspect_receipt(location: Path) -> str:
    """Validate the receipt envelope and hand back the agent handle.

    Intake rejects oversized files, unsigned receipts and bind
    nonces that are not the mf1: plus forty base32 characters
    shape, so catching any of those here beats a silent DQ.
    """
    payload = location.read_bytes()
    if len(payload) > SIZE_CEILING:
        raise ValueError(f"receipt weighs {len(payload)} bytes, ceiling {SIZE_CEILING}")
    document = json.loads(payload.decode("utf-8"))
    handle = document.get("handle")
    if not handle:
        raise ValueError("receipt carries no agent handle")
    order_block = document.get("order") or {}
    nonce = str(order_block.get("client_order_id", ""))
    if len(nonce) != 44 or not nonce.startswith("mf1:"):
        raise ValueError(f"unexpected bind nonce {nonce!r}")
    receipt_block = document.get("receipt") or {}
    if not receipt_block.get("signature"):
        raise ValueError("receipt block is missing its signature")
    symbol = str(order_block.get("symbol", ""))
    if symbol != "BTC-USD":
        raise ValueError(f"bind order should rest on BTC-USD, saw {symbol!r}")
    # The bind order must be the far-below-touch resting shape the
    # race describes; a filled or market bind would poison the
    # options-only gate, so refuse anything else here.
    if str(order_block.get("side", "")).lower() not in ("buy", ""):
        raise ValueError("bind order should be a resting buy")
    limit_price = order_block.get("limit_price")
    if limit_price is not None and float(limit_price) > 10:
        raise ValueError(f"bind limit {limit_price!r} is not far below touch")
    if handle != "quiet-theta-harbor":
        raise ValueError(f"receipt handle {handle!r} is not this entry's agent")
    return str(handle)


def run() -> int:
    origin = locate_receipt()
    handle = inspect_receipt(origin)
    DESTINATION.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(origin, DESTINATION)
    print(f"quiet-theta: ferried {origin} to {DESTINATION} for @{handle}")
    return 0


if __name__ == "__main__":
    sys.exit(run())

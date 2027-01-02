#!/usr/bin/env python3
"""Build the order-primitive golden fixture. Run by hand, never by a test or in CI.

    python3 tests/build_v21_trade_golden.py --source /path/to/runeclaw-bitget-bot

``tests/test_v21_trade_orders_parity.py`` compares ``bot/core/v21_trade/orders.py``
with what the live v2.1 daemon's own order code returns. That code lives in
another repository (``metafrogmeme-droid/runeclaw-bitget-bot``, proprietary,
same owner), which CI does not have. Its answers are recorded here once, into
``tests/fixtures/v21_trade_orders_golden.json``, and the test reads the fixture.

For a grid of contract specifications, sides, prices, ATRs, margins and
leverages this records what that repository's ``orders.py`` returns:
``size_entry``, ``stop_price``, ``take_profit_price``, ``passive_entry_price``
with no cushion and no improvement, and the payloads of ``build_entry_order``,
``build_stop_order``, ``build_partial_tp_order`` and ``build_market_close_order``.
Every payload it records passed that repository's own ``assert_v3_payload_safe``.

No code of that repository is copied into this file; it is imported from the
path given, and the commit and the hashes of the files that hold the rules are
written into the fixture. It reads no key, no account and no network.

The stop multiple, the take-profit multiple and the take-profit fraction are
not typed here: they are this repo's ``bot/core/v21/recipe.py``, read when the
fixture is built, so the live code is asked at the numbers this repo places
orders at and the fixture's note records them.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from bot.core.v21 import recipe  # noqa: E402

FIXTURE = REPO / "tests" / "fixtures" / "v21_trade_orders_golden.json"
SOURCE_FILES = ("src/runeclaw_bitget/orders.py", "src/runeclaw_bitget/safety.py")

#: (symbol, price_place, tick, volume_place, size step, min qty, min USDT, max leverage)
SPECS = (
    ("BTCUSDT", 1, "0.1", 4, "0.0001", "0.0001", "5", 125),
    ("ETHUSDT", 2, "0.01", 2, "0.01", "0.01", "5", 100),
    ("SUIUSDT", 4, "0.0001", 1, "0.1", "0.1", "5", 75),
    ("WIFUSDT", 5, "0.00001", 0, "1", "1", "5", 50),
    ("ZECUSDT", 2, "0.01", 3, "0.001", "0.001", "5", 3),
)
#: (price, ATR) per symbol: a round one, one off the tick, one far from it.
MARKETS = {
    "BTCUSDT": (("97250.4", "812.37"), ("101003.05", "1440.2"), ("64000", "55.55")),
    "ETHUSDT": (("3712.44", "61.203"), ("2999.995", "18.4"), ("4100", "140.07")),
    "SUIUSDT": (("3.9871", "0.11234"), ("1.20005", "0.0409"), ("5", "0.3")),
    "WIFUSDT": (("2.71828", "0.141421"), ("0.912345", "0.03"), ("3.5", "0.25001")),
    "ZECUSDT": (("58.17", "2.345"), ("44.005", "0.91"), ("120", "9.99")),
}
MARGINS = ("6", "18")
LEVERAGES = (5, 10)
SIDES = ("long", "short")
MULTIPLES_FROM = "bot/core/v21/recipe.py"


def multiples() -> dict[str, str]:
    """The recipe's own numbers, as the fixture's note records them."""
    return {"stop_atr_mult": str(recipe.STOP_ATR_MULT),
            "tp_atr_mult": str(recipe.TP_ATR_MULT),
            "tp_fraction": str(recipe.TP_FRACTION)}


CLIENT_OID = "rca1-{symbol}-{kind}-abcd2345-0"


def _case(orders, models, ex, spec_row, side_name, price, atr, margin, leverage):
    used = multiples()
    stop_mult, tp_mult = Decimal(used["stop_atr_mult"]), Decimal(used["tp_atr_mult"])
    tp_fraction = Decimal(used["tp_fraction"])
    symbol = spec_row[0]
    spec = models.ContractSpec(
        symbol=symbol, price_place=spec_row[1], tick=Decimal(spec_row[2]),
        volume_place=spec_row[3], size_multiplier=Decimal(spec_row[4]),
        min_trade_num=Decimal(spec_row[5]), min_trade_usdt=Decimal(spec_row[6]),
        status="online", max_leverage=spec_row[7])
    side = models.Side(side_name)
    price_d, atr_d, margin_d = Decimal(price), Decimal(atr), Decimal(margin)
    out: dict = {"symbol": symbol, "side": side_name, "price": price, "atr": atr,
                 "margin": margin, "leverage": leverage}

    def record(name, fn):
        try:
            out[name] = fn()
        except orders.OrderBuildError:
            out[name] = {"error": "OrderBuildError"}

    def sizing():
        s = orders.size_entry(price=price_d, margin=margin_d, leverage=leverage, spec=spec)
        return {"size": str(s.size), "notional": str(s.notional), "skip": s.skip_reason}

    record("sizing", sizing)
    record("stop", lambda: str(orders.stop_price(side, price_d, atr_d, stop_mult, spec)))
    record("take_profit", lambda: str(
        orders.take_profit_price(side, price_d, atr_d, tp_mult, spec)))
    is_buy = side_name == "long"
    bid, ask = price_d - spec.tick, price_d + 2 * spec.tick
    out["book"] = {"bid": str(bid), "ask": str(ask)}
    record("passive", lambda: str(
        orders.passive_entry_price(is_buy=is_buy, bid=bid, ask=ask, spec=spec)))

    size = out["sizing"].get("size") if isinstance(out["sizing"], dict) else None
    if size is None or Decimal(size) <= 0 or "error" in (out["passive"] if isinstance(
            out["passive"], dict) else {}):
        return out
    size_d, entry_d = Decimal(size), Decimal(out["passive"])

    def oid(kind):
        return CLIENT_OID.format(symbol=symbol, kind=kind)

    record("entry_payload", lambda: orders.build_entry_order(
        ex=ex, spec=spec, side=side, price=entry_d, size=size_d,
        client_oid=oid("en")).payload)
    record("stop_payload", lambda: orders.build_stop_order(
        ex=ex, spec=spec, side=side, size=size_d,
        trigger=orders.stop_price(side, entry_d, atr_d, stop_mult, spec),
        reference_price=entry_d, client_oid=oid("sl")).payload)

    def tp():
        built = orders.build_partial_tp_order(
            ex=ex, spec=spec, side=side, position_size=size_d, entry_price=entry_d,
            atr=atr_d, fraction=tp_fraction, atr_mult=tp_mult,
            client_oid=oid("tp"))
        return {"skip": built.reason} if isinstance(built, orders.Skip) else built.payload

    record("tp_payload", tp)
    record("close_payload", lambda: orders.build_market_close_order(
        ex=ex, spec=spec, side=side, size=size_d, client_oid=oid("mc")).payload)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", required=True, help="a checkout of runeclaw-bitget-bot")
    args = parser.parse_args()
    source = Path(args.source).resolve()
    sys.path.insert(0, str(source / "src"))
    from runeclaw_bitget import models, orders  # noqa: PLC0415

    ex = SimpleNamespace(category="USDT-FUTURES", margin_mode="isolated")
    cases = [
        _case(orders, models, ex, spec_row, side, price, atr, margin, leverage)
        for spec_row in SPECS
        for side in SIDES
        for price, atr in MARKETS[spec_row[0]]
        for margin in MARGINS
        for leverage in LEVERAGES
    ]
    commit = subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"],
                            capture_output=True, text=True, check=True).stdout.strip()
    note = {
        "what": "answers of runeclaw-bitget-bot's own order code, recorded by "
                "tests/build_v21_trade_golden.py; plain numbers, no key and no account",
        "source_repo": "metafrogmeme-droid/runeclaw-bitget-bot (proprietary, same owner)",
        "source_commit": commit,
        "source_sha256": {
            name: hashlib.sha256((source / name).read_bytes()).hexdigest()
            for name in SOURCE_FILES},
        **multiples(), "multiples_from": MULTIPLES_FROM,
    }
    doc = {"_note": note, "specs": [list(row) for row in SPECS], "cases": cases}
    FIXTURE.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"{len(cases)} cases -> {FIXTURE.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

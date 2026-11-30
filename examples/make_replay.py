"""Write a small deterministic, wholly synthetic NOTOUCH capture to stdout. No network."""

import json
import sys
from decimal import Decimal

START = 1800000000


def records():
    def row(kind, delta, data):
        return {"kind": kind, "at": START + delta, "data": data}

    def quote(t, offset, **extra):
        return row(
            "quote",
            t,
            {
                "symbol": "R_10",
                "tenor": "10s",
                "offset": offset,
                "id": f"{int(100 * t):032x}",
                "stake": "1",
                "ask": "1",
                "payout": "1.9",
                "currency": "USD",
                "spot_time": START + int(t),
                "spot": "100.10",
                "propensity": 0.2,
                **extra,
            },
        )

    yield row(
        "market",
        0,
        {
            "symbol": "R_10",
            "pip": ".01",
            "contracts": [
                {
                    "contract_type": "NOTOUCH",
                    "min_contract_duration": "1s",
                    "max_contract_duration": "3m",
                    "available_barriers": ["+0.02", "-0.02", "+0.20", "-0.20"],
                },
                {
                    "contract_type": "NOTOUCH",
                    "min_contract_duration": "2t",
                    "max_contract_duration": "6t",
                    "available_barriers": ["+0.02", "-0.02"],
                },
            ],
        },
    )
    for i in range(488):
        yield row(
            "tick",
            i,
            {
                "symbol": "R_10",
                "epoch": START + i,
                "price": str(Decimal(100) + Decimal(i % 10) * Decimal(".02")),
            },
        )
        if i == 70:
            yield quote(70.1, "+0.20")
        if i == 119:
            yield quote(119.5, "+0.02")
            yield quote(119.6, "+0.20")
            yield quote(
                119.7, "-0.02", state="provider_rejected", reason="ContractBuyValidationError"
            )
        if i == 120:
            yield row("tick", 120.2, {"symbol": "R_10", "epoch": START + 120, "price": "100.13"})
            base = {"symbol": "R_10", "epoch": START + 120, "offset": "+0.20", "tenor": "10s"}
            for agent, p in [(1, 0.8), (2, 0.2)]:
                yield row("vote", 120.4, dict(base, agent=agent, p=p))
            yield row("decision", 120.5, dict(base, verdict="skip", reason="synthetic_control"))
            yield quote(120.8, "-0.20", ask="3")
        if i == 299:
            yield row("advance", 299.9, {})


if __name__ == "__main__":
    for record in records():
        print(json.dumps(record, separators=(",", ":")), file=sys.stdout)

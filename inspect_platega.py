"""Diagnostic helper: print what Platega's API returns for given transaction ids.

    python inspect_platega.py <transaction-id> [<transaction-id> ...]
"""
import asyncio
import json
import sys

from payments.providers.platega import PlategaClient

FIELDS = ("id", "transactionId", "status", "paymentDetails", "amount",
          "comission", "comissionType", "currency", "payload")


async def main(ids: list[str]) -> None:
    client = PlategaClient()
    for transaction_id in ids:
        print(f"\n--- {transaction_id} ---")
        try:
            data = await client.get_transaction(transaction_id)
            print(json.dumps({k: data.get(k) for k in FIELDS}, ensure_ascii=False, indent=2))
        except Exception as exc:
            print(type(exc).__name__, exc)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    asyncio.run(main(sys.argv[1:]))

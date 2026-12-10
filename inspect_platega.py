
import asyncio
import json

from payments.providers.platega import PlategaClient

IDS = [
    "470baf10-2f48-4334-b773-63ed24790136",
    "1d4e59c2-d83e-4037-96c1-587c0b4ed124",
]

async def main():
    client = PlategaClient()

    for transaction_id in IDS:
        print(f"\n--- {transaction_id} ---")
        try:
            data = await client.get_transaction(transaction_id)

            # Выводим только поля, нужные для диагностики.
            result = {
                "id": data.get("id"),
                "transactionId": data.get("transactionId"),
                "status": data.get("status"),
                "paymentDetails": data.get("paymentDetails"),
                "amount": data.get("amount"),
                "comission": data.get("comission"),
                "comissionType": data.get("comissionType"),
                "currency": data.get("currency"),
                "payload": data.get("payload"),
            }
            print(json.dumps(result, ensure_ascii=False, indent=2))
        except Exception as e:
            print(type(e).__name__, str(e))

asyncio.run(main())

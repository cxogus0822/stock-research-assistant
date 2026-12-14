import asyncio

from backend.app.broker_runtime import BrokerBusy, broker_session
from backend.app.config import Settings
from backend.app.toss import TossClient


async def run(*, runtime=None):
    async with broker_session(
        Settings(), runtime=runtime, client_factory=TossClient, priority="background",
    ) as client:
        for item in await client.accounts():
            print("accountSeq:", item["accountSeq"], "accountType:", item.get("accountType", ""))


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except BrokerBusy:
        raise SystemExit("Stop the trading engine before using this credential tool.") from None

"""Register a local Open DART key after a read-only connection check."""

import asyncio
import getpass
import logging
import sys
import warnings
from datetime import datetime, timedelta
from pathlib import Path

from backend.app.discord_commands import write_private_json
from backend.app.korean_disclosures import KST, DartClient

CONFIG_PATH = Path(__file__).resolve().parents[1] / "data/opendart/credentials.json"


async def register(key, *, path=CONFIG_PATH, transport=None):
    client = DartClient(key, transport=transport)
    try:
        end = datetime.now(KST).date() - timedelta(days=1)
        await client.read("list.json", {
            "bgn_de": (end - timedelta(days=6)).strftime("%Y%m%d"),
            "end_de": end.strftime("%Y%m%d"),
            "corp_cls": "Y", "page_no": 1, "page_count": 1,
        })
        if path.parent.is_symlink() or path.is_symlink():
            raise ValueError("PRIVATE_PATH_REQUIRED")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.parent.chmod(0o700)
        write_private_json(path, {
            "api_key": key,
            "connection_checked_at": datetime.now(KST).isoformat(),
        })
    finally:
        await client.close()


def main():
    logging.disable(logging.CRITICAL)
    if not sys.stdin.isatty():
        print("라즈베리파이 터미널에서 직접 실행해주세요.")
        return 1
    print("Open DART 연결 확인 · 실거래 및 발송 예약 설정은 변경하지 않습니다.")
    print("키는 화면에 표시되지 않습니다. 붙여넣은 뒤 Enter를 누르세요.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            key = getpass.getpass("Open DART 인증키: ").strip()
        asyncio.run(register(key))
    except (KeyboardInterrupt, EOFError):
        print("\n등록을 취소했습니다.")
        return 1
    except Exception:
        print("등록하지 못했습니다. 인증키·인터넷 연결·DART 이용 상태를 확인해주세요.")
        return 1
    print("Open DART 연결 확인 및 인증키 저장 완료.")
    print("공시·재무 데이터 수집에 사용할 준비가 됐습니다.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

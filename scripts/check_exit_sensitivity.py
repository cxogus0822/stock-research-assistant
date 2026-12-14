"""Compare exit approximations on already-seen data; never a forward test."""

import json
from pathlib import Path

from backend.app.backtest import load_csv
from backend.app.domain import utcnow
from backend.app.forward_validation import costs, digest, hashes, immutable_json
from backend.app.sourced_strategies import STRATEGIES, prepare, read_daily, read_intraday, replay, sessions


def main():
    project = Path(__file__).resolve().parents[1]
    raw = (project / "data/asset-comparison/combined.csv").read_bytes()
    minutes = load_csv(raw.decode("utf-8"), "toss_rest")
    now = utcnow()
    result = dict(
        label="기존 관찰 기간 체결 방식 민감도 · 새로운 기간 검증 아님",
        rows=[],
        source_sha256=digest(raw),
        code_hashes=hashes(project),
        created_at=now.isoformat(),
    )
    inputs = {}
    for symbol in ("SOXL", "TQQQ"):
        for interval in ("5m", "1d"):
            path = project / "data/sourced-study" / f"{symbol}-{interval}.json"
            inputs[path.name] = digest(path.read_bytes())
        daily, div = read_daily(
            json.loads((project / "data/sourced-study" / f"{symbol}-1d.json").read_text())
        )
        good, _ = sessions(
            read_intraday(
                json.loads((project / "data/sourced-study" / f"{symbol}-5m.json").read_text()), symbol, 5
            ),
            5,
        )
        _, seed = prepare([d for d in good if d[0] < "2026-08-24"], daily, div, 5)
        one, _ = sessions([b for b in minutes if b.symbol == symbol], 1)
        rows, _ = prepare(one, daily, div, 1, seed=seed)
        for key, meta in STRATEGIES.items():
            entry = dict(symbol=symbol, strategy=key, label=meta["label"])
            for mode in ("close", "intrabar"):
                r = replay(rows, costs(), key, exit_mode=mode)
                entry[mode] = {
                    k: r[k]
                    for k in ("return_pct", "max_drawdown_pct", "trade_count", "fees", "open_quantity")
                }
            result["rows"].append(entry)
            print(json.dumps(entry, ensure_ascii=False))
    result["input_hashes"] = inputs
    path = (
        project
        / "data/research-forward/diagnostics"
        / (now.strftime("%Y%m%dT%H%M%S%fZ") + "-exit-sensitivity.json")
    )
    immutable_json(path, result)
    text = "# 손절 체결 방식 점검\n\n2026-08-24~2026-09-21 저장된 1분 자료. 이미 관찰한 자료이며 앞으로 기간 검증이 아닙니다. 최초 위험 기준·자금·수수료는 동일하고 손절·목표 체결 근사만 비교했습니다.\n\n| 종목·전략 | 종가 판단 | 장중 접촉 | 장중 접촉 최대 낙폭 |\n|---|---:|---:|---:|\n"
    for row in result["rows"]:
        text += f"| {row['symbol']} · {row['label']} | {row['close']['return_pct']:+.3f}% | {row['intrabar']['return_pct']:+.3f}% | {row['intrabar']['max_drawdown_pct']:.3f}% |\n"
    text += "\n장중 접촉은 손절가 또는 갭 시가에 비용을 더한 모의 체결입니다. 같은 봉에서 손절과 목표 모두 접촉하면 시가에서 먼저 확인된 조건을 우선하고 그 외 순서 불명은 손절을 우선합니다. 실제 체결 보장·호가 대기열 재현이 아니며 이 표의 높은 수익을 보고 사전등록 후보를 변경하지 않았습니다. 원본과 코드 해시는 별도 진단 기록에 보관했습니다.\n"
    (project.parent / "exit-sensitivity-ko.md").write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()

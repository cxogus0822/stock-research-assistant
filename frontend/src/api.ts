import { useEffect, useRef, useState } from "react";
import type { State } from "./types";
export async function get<T>(path: string): Promise<T> {
  const r = await fetch("/api/" + path);
  if (!r.ok) throw Error("서버 연결을 확인하세요");
  return r.json() as Promise<T>;
}
export async function post<T>(path: string, body: unknown): Promise<T> {
  const r = await fetch("/api/" + path, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Terminal-Client": "local",
    },
    body: JSON.stringify(body),
  });
  const v = await r.json();
  if (!r.ok)
    throw Error(
      typeof v.detail === "string" ? v.detail : JSON.stringify(v.detail),
    );
  return v as T;
}
export function useTerminal() {
  const [state, setState] = useState<State | null>(null),
    [connected, setConnected] = useState(false);
  const last = useRef(0);
  useEffect(() => {
    let ws: WebSocket | undefined,
      timer: ReturnType<typeof setTimeout> | undefined,
      disposed = false,
      attempt = 0;
    const open = () => {
      ws = new WebSocket(
        `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`,
      );
      ws.onmessage = (e) => {
        last.current = Date.now();
        setState(JSON.parse(e.data) as State);
        setConnected(true);
        attempt = 0;
      };
      ws.onclose = () => {
        setConnected(false);
        if (!disposed)
          timer = setTimeout(open, Math.min(15000, 1000 * 2 ** attempt++));
      };
      ws.onerror = () => ws?.close();
    };
    open();
    const watchdog = setInterval(() => {
      if (Date.now() - last.current > 5000) setConnected(false);
    }, 1000);
    return () => {
      disposed = true;
      clearTimeout(timer);
      clearInterval(watchdog);
      ws?.close();
    };
  }, []);
  return { state, connected };
}
export const money = (n: number | null | undefined, signed = false) =>
  n == null
    ? "—"
    : `${signed && n > 0 ? "+" : n < 0 ? "−" : ""}$${Math.abs(n).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
export const number = (n: number | null | undefined, d = 2) =>
  n == null
    ? "—"
    : n.toLocaleString("en-US", {
        minimumFractionDigits: d,
        maximumFractionDigits: d,
      });
export const clock = (t: string) =>
  new Date(t).toLocaleTimeString("en-US", {
    timeZone: "America/New_York",
    hour12: false,
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
export const strategies: Record<string, string> = {
  directional: "호가·시장 흐름 방향 모델 · 모의 전용",
  opening_range: "장 초반 가격 돌파",
  vwap_breakout: "거래량 가중평균가 돌파",
  vwap_reversion: "거래량 가중평균가 회귀",
  momentum: "단기 상승 탄력",
  volume_breakout: "거래량 급증 돌파",
  volatility_breakout: "변동성 돌파",
  trend_following: "추세 추종",
  multifactor: "복합 조건 전략",
};

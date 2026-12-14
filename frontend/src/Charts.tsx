import { useEffect, useMemo, useRef } from "react";
import * as echarts from "echarts/core";
import {
  LineChart,
  BarChart as EBarChart,
  CandlestickChart,
} from "echarts/charts";
import {
  GridComponent,
  TooltipComponent,
  DataZoomComponent,
  MarkLineComponent,
  MarkPointComponent,
} from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";
import type { EChartsOption } from "echarts";
import type { Bar, Curve, Fill, State } from "./types";
import { ko, explain } from "./ko";
import { strategies } from "./api";
import { clock } from "./api";

echarts.use([
  LineChart,
  EBarChart,
  CandlestickChart,
  GridComponent,
  TooltipComponent,
  DataZoomComponent,
  MarkLineComponent,
  MarkPointComponent,
  CanvasRenderer,
]);

function Chart({
  option,
  height = 350,
}: {
  option: EChartsOption;
  height?: number;
}) {
  const ref = useRef<HTMLDivElement>(null),
    chart = useRef<echarts.ECharts | null>(null);
  useEffect(() => {
    if (!ref.current) return;
    chart.current = echarts.init(ref.current, undefined, {
      renderer: "canvas",
    });
    const observer = new ResizeObserver(() => chart.current?.resize());
    observer.observe(ref.current);
    return () => {
      observer.disconnect();
      chart.current?.dispose();
    };
  }, []);
  useEffect(() => {
    chart.current?.setOption(option, { notMerge: true });
  }, [option]);
  return (
    <div
      className="chart"
      ref={ref}
      style={{ height }}
      role="img"
      aria-label="가격 및 거래량 차트"
    />
  );
}
const base: EChartsOption = {
  backgroundColor: "transparent",
  animation: false,
  textStyle: {
    fontFamily: "Malgun Gothic, Segoe UI, sans-serif",
    color: "#6b7684",
    fontSize: 12,
  },
  tooltip: {
    trigger: "axis",
    backgroundColor: "#ffffff",
    borderColor: "#e5e8eb",
    textStyle: { color: "#333d4b" },
    axisPointer: { type: "cross" },
  },
  grid: { left: 56, right: 24, top: 24, bottom: 34 },
};
function rollup(bars: Bar[], tf: number): Bar[] {
  if (tf === 1) return bars;
  const map = new Map<number, Bar[]>();
  bars.forEach((b) => {
    const t = Math.ceil(new Date(b.time).getTime() / (tf * 60000)) * tf * 60000;
    map.set(t, [...(map.get(t) || []), b]);
  });
  return [...map]
    .filter(([, v]) => v.length === tf)
    .map(([k, v]) => ({
      ...v[0],
      time: new Date(k).toISOString(),
      high: Math.max(...v.map((b) => b.high)),
      low: Math.min(...v.map((b) => b.low)),
      close: v[v.length - 1].close,
      volume: v.reduce((a, b) => a + b.volume, 0),
    }));
}
export function TradingChart({ state, tf }: { state: State; tf: number }) {
  const option = useMemo(() => {
    const bars = rollup(state.bars, tf),
      times = bars.map((b) => b.time),
      vwap: number[] = [],
      ema9: number[] = [],
      ema20: number[] = [];
    let volume = 0,
      total = 0,
      day = "";
    bars.forEach((b, i) => {
      const d = new Date(b.time).toLocaleDateString("en-CA", {
        timeZone: "America/New_York",
      });
      if (d !== day) {
        volume = 0;
        total = 0;
        day = d;
      }
      volume += b.volume;
      total += ((b.high + b.low + b.close) / 3) * b.volume;
      vwap.push(volume ? total / volume : b.close);
      ema9.push(i ? ema9[i - 1] + 0.2 * (b.close - ema9[i - 1]) : b.close);
      ema20.push(
        i ? ema20[i - 1] + (2 / 21) * (b.close - ema20[i - 1]) : b.close,
      );
    });
    const overlays: {
      name: string;
      yAxis: number;
      lineStyle: { color: string; type: "dashed" };
    }[] = [];
    const f = state.signal?.indicators || {};
    const add = (name: string, value: unknown, color: string) => {
      if (typeof value === "number")
        overlays.push({
          name,
          yAxis: value,
          lineStyle: { color, type: "dashed" },
        });
    };
    add("장초반 고가", f.orb_high, "#5d7faa");
    add("장초반 저가", f.orb_low, "#5d7faa");
    add("전일 고가", f.previous_high, "#6e6283");
    add("전일 저가", f.previous_low, "#6e6283");
    if (state.position.quantity) {
      add("평균 매수가", state.position.average_price, "#e6c66e");
      add(
        "손절 기준",
        state.position.average_price * (1 - state.config.stop_loss_pct),
        "#eb6f7d",
      );
      add(
        "목표가",
        state.position.average_price * (1 + state.config.take_profit_pct),
        "#45caab",
      );
    }
    const marker = (f: Fill) => {
      const d = f.decision;
      const escape = (v: string) =>
        v.replace(
          /[&<>"']/g,
          (c) =>
            ({
              "&": "&amp;",
              "<": "&lt;",
              ">": "&gt;",
              '"': "&quot;",
              "'": "&#39;",
            })[c]!,
        );
      const detail = d
        ? `<br/>관찰 모델의 매수 방향 점수 ${d.buy_score == null ? "—" : (d.buy_score * 100).toFixed(1) + "%"} · ${escape(ko(d.regime))}<br/>${["QQQ", "SMH", "NVDA"].map((s) => `${s} ${d.context[s]?.momentum?.toFixed(2) ?? "—"}%`).join(" · ")}<br/>추정 CVD ${d.micro?.estimated_cvd ?? "—"} · 거래량 ${d.context.SOXL?.volume ?? "—"}<br/>${d.reasons.map(escape).join("<br/>")}`
        : "";
      const t =
        Math.ceil(new Date(f.time).getTime() / (tf * 60000)) * tf * 60000;
      return {
        name: ko(f.side),
        coord: [
          times.find((x) => new Date(x).getTime() === t) || f.time,
          f.price,
        ],
        value: ko(f.side),
        symbol: f.side === "BUY" ? "triangle" : "pin",
        symbolSize: 25,
        itemStyle: { color: f.side === "BUY" ? "#6be2bb" : "#ef8891" },
        label: {
          show: true,
          formatter: ko(f.side),
          fontSize: 11,
          color: "#10171a",
        },
        tooltip: {
          formatter: `${ko(f.side)} ${f.quantity}주 · ${f.price.toFixed(4)}달러<br/>${escape(strategies[f.strategy] || f.strategy)}<br/>${f.reason.map(explain).map(escape).join("<br/>")}${detail}`,
        },
      };
    };
    return {
      ...base,
      grid: [
        { left: 60, right: 70, top: 18, height: "69%" },
        { left: 60, right: 70, top: "79%", height: "12%" },
      ],
      axisPointer: { link: [{ xAxisIndex: "all" }] },
      xAxis: [
        {
          type: "category",
          data: times,
          boundaryGap: true,
          axisLine: { lineStyle: { color: "#d1d6db" } },
          axisLabel: { show: false },
          axisTick: { show: false },
        },
        {
          type: "category",
          gridIndex: 1,
          data: times,
          axisLabel: {
            formatter: (s: string) => clock(s).slice(0, 5),
            color: "#6b7684",
          },
          axisLine: { lineStyle: { color: "#d1d6db" } },
        },
      ],
      yAxis: [
        {
          scale: true,
          position: "right",
          splitLine: { lineStyle: { color: "#f2f4f6" } },
          axisLabel: {
            formatter: (v: number) => v.toFixed(2),
            color: "#6b7684",
          },
        },
        {
          gridIndex: 1,
          splitNumber: 1,
          axisLabel: { show: false },
          splitLine: { show: false },
        },
      ],
      dataZoom: [
        {
          type: "inside",
          xAxisIndex: [0, 1],
          start: Math.max(0, 100 - (120 / Math.max(1, bars.length)) * 100),
          end: 100,
        },
      ],
      series: [
        {
          name: "SOXL",
          type: "candlestick",
          data: bars.map((b) => [b.open, b.close, b.low, b.high]),
          itemStyle: {
            color: "#168064",
            color0: "#d83c4b",
            borderColor: "#168064",
            borderColor0: "#d83c4b",
          },
          markPoint: { data: state.fills.slice(-30).map(marker) },
          markLine: {
            silent: true,
            symbol: ["none", "none"],
            label: { color: "#6b7684", fontSize: 11, formatter: "{b}" },
            data: overlays,
          },
        },
        {
          name: "VWAP",
          type: "line",
          data: vwap,
          showSymbol: false,
          lineStyle: { width: 1.5, color: "#ab7a13" },
        },
        {
          name: "EMA 9",
          type: "line",
          data: ema9,
          showSymbol: false,
          lineStyle: { width: 1, color: "#3182f6" },
        },
        {
          name: "EMA 20",
          type: "line",
          data: ema20,
          showSymbol: false,
          lineStyle: { width: 1, color: "#9466bf" },
        },
        {
          name: "거래량",
          type: "bar",
          xAxisIndex: 1,
          yAxisIndex: 1,
          data: bars.map((b) => ({
            value: b.volume,
            itemStyle: { color: b.close >= b.open ? "#b8dfd4" : "#f1bac3" },
          })),
        },
      ],
    } as EChartsOption;
  }, [
    state.bars,
    state.fills,
    state.position,
    state.signal,
    tf,
    state.config.stop_loss_pct,
    state.config.take_profit_pct,
  ]);
  return <Chart option={option} height={390} />;
}
export function EquityChart({ curve }: { curve: Curve[] }) {
  return (
    <Chart
      height={280}
      option={{
        ...base,
        xAxis: {
          type: "category",
          data: curve.map((x) => x.time),
          axisLabel: { formatter: (s: string) => s.slice(5, 10) },
        },
        yAxis: {
          type: "value",
          scale: true,
          splitLine: { lineStyle: { color: "#edf0f3" } },
        },
        series: [
          {
            name: "평가자산",
            type: "line",
            data: curve.map((x) => x.equity),
            showSymbol: false,
            lineStyle: { color: "#3182f6", width: 2 },
            areaStyle: {
              color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
                { offset: 0, color: "#3182f633" },
                { offset: 1, color: "#3182f600" },
              ]),
            },
          },
        ],
      }}
    />
  );
}
export function BarChart({
  data,
}: {
  data: { label: string; value: number }[];
}) {
  return (
    <Chart
      height={220}
      option={{
        ...base,
        xAxis: { type: "category", data: data.map((d) => d.label) },
        yAxis: {
          type: "value",
          splitLine: { lineStyle: { color: "#edf0f3" } },
        },
        series: [
          {
            type: "bar",
            data: data.map((d) => ({
              value: d.value,
              itemStyle: { color: d.value >= 0 ? "#168064" : "#d83c4b" },
            })),
            barMaxWidth: 26,
          },
        ],
      }}
    />
  );
}

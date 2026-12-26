import { useEffect, useMemo, useRef, useState } from "react";

export type Series = { name: string; color: string; points: { t: number; v: number }[] };

const H = 260;
const PAD = { top: 12, right: 12, bottom: 22, left: 52 };

const money = (v: number) => v.toLocaleString(undefined, { maximumFractionDigits: Math.abs(v) >= 1000 ? 0 : 2 });

/** Line chart on one shared value axis, with a crosshair and tooltip. */
export default function LineChart({ series, withTime = false, showLegend = false }: { series: Series[]; withTime?: boolean; showLegend?: boolean }) {
  const box = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(600);
  const [hover, setHover] = useState<number | null>(null);

  useEffect(() => {
    if (!box.current) return;
    const ro = new ResizeObserver(([e]) => setWidth(Math.max(280, e.contentRect.width)));
    ro.observe(box.current);
    return () => ro.disconnect();
  }, []);

  const shown = series.filter((s) => s.points.length > 0);
  const scale = useMemo(() => {
    const all = shown.flatMap((s) => s.points);
    if (all.length === 0) return null;
    let t0 = Infinity, t1 = -Infinity, v0 = Infinity, v1 = -Infinity;
    for (const p of all) {
      t0 = Math.min(t0, p.t); t1 = Math.max(t1, p.t);
      v0 = Math.min(v0, p.v); v1 = Math.max(v1, p.v);
    }
    if (t1 === t0) t1 = t0 + 1;
    const padV = (v1 - v0 || Math.abs(v1) || 1) * 0.06;
    v0 -= padV; v1 += padV;
    const x = (t: number) => PAD.left + ((t - t0) / (t1 - t0)) * (width - PAD.left - PAD.right);
    const y = (v: number) => PAD.top + (1 - (v - v0) / (v1 - v0)) * (H - PAD.top - PAD.bottom);
    return { t0, t1, v0, v1, x, y };
  }, [shown, width]);

  if (!scale) return <p className="muted">No data yet.</p>;
  const { t0, t1, v0, v1, x, y } = scale;
  const fmtDate = (t: number) =>
    new Date(t).toLocaleString(undefined, withTime
      ? { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }
      : { year: "numeric", month: "short", day: "numeric" });
  const yTicks = [0, 1, 2, 3, 4].map((i) => v0 + ((v1 - v0) * i) / 4);
  const xTicks = [0, 1, 2, 3].map((i) => t0 + ((t1 - t0) * i) / 3);

  const xLabels = xTicks.map((t) =>
    new Date(t).toLocaleDateString(undefined, withTime ? { month: "short", day: "numeric" } : { year: "numeric", month: "short" }));

  const nearest = (s: Series, t: number) =>
    s.points.reduce((best, p) => (Math.abs(p.t - t) < Math.abs(best.t - t) ? p : best), s.points[0]);
  const hoverT = hover === null ? null : nearest(shown[0], hover).t;

  return (
    <div>
      {(shown.length > 1 || showLegend) && (
        <div className="legend">
          {shown.map((s) => (
            <span key={s.name}><i style={{ background: s.color }} />{s.name}</span>
          ))}
        </div>
      )}
      <div
        className="chart"
        ref={box}
        onMouseLeave={() => setHover(null)}
        onMouseMove={(e) => {
          const r = e.currentTarget.getBoundingClientRect();
          const frac = (e.clientX - r.left - PAD.left) / (width - PAD.left - PAD.right);
          setHover(t0 + Math.min(1, Math.max(0, frac)) * (t1 - t0));
        }}
      >
        <svg height={H} viewBox={`0 0 ${width} ${H}`} role="img" aria-label={shown.map((s) => s.name).join(" and ") + " over time"}>
          {yTicks.map((v) => (
            <g key={v}>
              <line x1={PAD.left} x2={width - PAD.right} y1={y(v)} y2={y(v)} stroke="var(--grid)" />
              <text x={PAD.left - 8} y={y(v) + 4} textAnchor="end">{money(v)}</text>
            </g>
          ))}
          {xTicks.map((t, i) => (
            <text key={t} x={x(t)} y={H - 6} textAnchor={i === 0 ? "start" : i === 3 ? "end" : "middle"}>
              {xLabels[i] === xLabels[i - 1] ? "" : xLabels[i]}
            </text>
          ))}
          {shown.map((s) => (
            <path
              key={s.name}
              d={s.points.map((p, i) => `${i ? "L" : "M"}${x(p.t).toFixed(1)},${y(p.v).toFixed(1)}`).join("")}
              fill="none" stroke={s.color} strokeWidth={2} strokeLinejoin="round"
            />
          ))}
          {hoverT !== null && (
            <g>
              <line x1={x(hoverT)} x2={x(hoverT)} y1={PAD.top} y2={H - PAD.bottom} stroke="var(--text-secondary)" strokeDasharray="3 3" />
              {shown.map((s) => {
                const p = nearest(s, hoverT);
                return <circle key={s.name} cx={x(p.t)} cy={y(p.v)} r={4} fill={s.color} stroke="var(--surface-1)" strokeWidth={2} />;
              })}
            </g>
          )}
        </svg>
        {hoverT !== null && (
          <div className="tooltip" style={x(hoverT) > width / 2 ? { right: width - x(hoverT) + 10 } : { left: x(hoverT) + 10 }}>
            <div className="muted">{fmtDate(hoverT)}</div>
            {shown.map((s) => (
              <div key={s.name}><i style={{ background: s.color }} />{s.name}: <b>{money(nearest(s, hoverT).v)}</b></div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

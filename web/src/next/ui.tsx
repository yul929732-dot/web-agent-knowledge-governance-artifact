import { useCallback, useRef, type ReactNode, type RefObject } from "react";

export const cn = (...parts: Array<string | false | null | undefined>) =>
  parts.filter(Boolean).join(" ");

/**
 * 磁吸悬停（参考 Bencho magnet-select）：指针在元素内时，内容朝指针方向微位移 ≤2px。
 * 离开后归位，配合 button:active 的按压缩放形成完整手感。
 */
export function useMagnet(max = 2): {
  ref: RefObject<HTMLButtonElement | null>;
  onMouseMove: (e: React.MouseEvent) => void;
  onMouseLeave: () => void;
} {
  const ref = useRef<HTMLButtonElement>(null);
  const onMouseMove = useCallback(
    (e: React.MouseEvent) => {
      const node = ref.current;
      if (!node) return;
      const r = node.getBoundingClientRect();
      const x = ((e.clientX - r.left) / r.width - 0.5) * 2 * max;
      const y = ((e.clientY - r.top) / r.height - 0.5) * 2 * max;
      node.style.transform = `translate(${x.toFixed(2)}px, ${y.toFixed(2)}px)`;
    },
    [max],
  );
  const onMouseLeave = useCallback(() => {
    if (ref.current) ref.current.style.transform = "";
  }, []);
  return { ref, onMouseMove, onMouseLeave };
}

/** 带磁吸悬停的按钮（Bencho magnet-select 手感），用在导航与列表行上。 */
export function MagnetButton({
  className,
  style,
  children,
  ...rest
}: React.ButtonHTMLAttributes<HTMLButtonElement>) {
  const { ref, onMouseMove, onMouseLeave } = useMagnet(1.6);
  return (
    <button
      ref={ref}
      onMouseMove={onMouseMove}
      onMouseLeave={onMouseLeave}
      className={cn("heat", className)}
      style={{ willChange: "transform", ...style }}
      {...rest}
    >
      {children}
    </button>
  );
}

export function Rule({
  soft = false,
  className,
}: {
  soft?: boolean;
  className?: string;
}) {
  return (
    <div
      aria-hidden
      className={cn("h-px w-full", className)}
      style={{ background: soft ? "var(--app-line-soft)" : "var(--app-line)" }}
    />
  );
}

/** 三态标记：已记录 / 未知 / 不适用。形状不同，不只靠颜色。 */
export function Mark({
  state,
  size = 9,
}: {
  state: "recorded" | "unknown" | "na";
  size?: number;
}) {
  const color =
    state === "recorded"
      ? "var(--app-ok)"
      : state === "na"
        ? "var(--app-faint)"
        : "var(--app-unknown)";
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 10 10"
      aria-hidden
      style={{ display: "block", flex: "none" }}
    >
      {state === "recorded" && <circle cx="5" cy="5" r="3" fill={color} />}
      {state === "unknown" && (
        <circle
          cx="5"
          cy="5"
          r="3.2"
          fill="none"
          stroke={color}
          strokeWidth="1.1"
        />
      )}
      {state === "na" && (
        <line x1="2" y1="5" x2="8" y2="5" stroke={color} strokeWidth="1.1" />
      )}
    </svg>
  );
}

export function Stat({
  label,
  value,
  tone = "text",
  hint,
}: {
  label: string;
  value: ReactNode;
  tone?: "text" | "dim" | "unknown" | "accent" | "ok" | "bad" | "warn";
  hint?: string;
}) {
  const color = `var(--app-${tone})`;
  return (
    <div className="flex min-w-0 flex-col gap-1">
      <span className="label">{label}</span>
      <span
        className="num truncate text-[17px] leading-none font-medium"
        style={{ color }}
        title={typeof value === "string" ? value : hint}
      >
        {value}
      </span>
      {hint ? (
        <span
          className="truncate text-[10px]"
          style={{ color: "var(--app-faint)" }}
        >
          {hint}
        </span>
      ) : null}
    </div>
  );
}

export function Empty({
  title,
  body,
  hint,
}: {
  title: string;
  body: string;
  hint?: string;
}) {
  return (
    <div className="flex flex-col items-start gap-2 py-10">
      <span className="text-[15px]" style={{ color: "var(--app-text)" }}>
        {title}
      </span>
      <p className="prose text-[12px]">{body}</p>
      {hint ? (
        <span className="num text-[10px]" style={{ color: "var(--app-faint)" }}>
          {hint}
        </span>
      ) : null}
    </div>
  );
}

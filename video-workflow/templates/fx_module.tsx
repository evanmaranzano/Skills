// 动效层模块：注入 index_v3 生成 index_v4。全部 useCurrentFrame 驱动、确定性。
// 用法：把本文件内容插入 index_v3.tsx 的 `const BrandOutro` 之前，
// 然后在各 SceneShell 内、UIClip/UIComposite 之后加对应动效组件；Main 顶部加全局层。

// 1) 四角聚焦框：从大到小收拢到中央区域，橙色描边呼吸（模拟"镜头对准"）
const FocusFrame: React.FC<{ delay?: number; color?: string }> = ({
  delay = 0,
  color = MOLI,
}) => {
  const f = useCurrentFrame();
  const enter = seg(f, delay, delay + 22);
  const scale = interpolate(enter, [0, 1], [1.16, 1]);
  const breathe = 1 + Math.sin((f - delay) * 0.09) * 0.004;
  const op = enter * (0.75 + Math.sin((f - delay) * 0.06) * 0.12);
  const corner = (side: "tl" | "tr" | "bl" | "br"): React.CSSProperties => ({
    position: "absolute",
    width: 46,
    height: 46,
    borderColor: color,
    borderStyle: "solid",
    borderWidth: 0,
    ...(side === "tl"
      ? {
          top: 0,
          left: 0,
          borderTopWidth: 5,
          borderLeftWidth: 5,
          borderRadius: "12px 0 0 0",
        }
      : {}),
    ...(side === "tr"
      ? {
          top: 0,
          right: 0,
          borderTopWidth: 5,
          borderRightWidth: 5,
          borderRadius: "0 12px 0 0",
        }
      : {}),
    ...(side === "bl"
      ? {
          bottom: 0,
          left: 0,
          borderBottomWidth: 5,
          borderLeftWidth: 5,
          borderRadius: "0 0 0 12px",
        }
      : {}),
    ...(side === "br"
      ? {
          bottom: 0,
          right: 0,
          borderBottomWidth: 5,
          borderRightWidth: 5,
          borderRadius: "0 0 12px 0",
        }
      : {}),
  });
  return (
    <AbsoluteFill
      style={{
        pointerEvents: "none",
        opacity: op,
        transform: `scale(${scale * breathe})`,
        justifyContent: "center",
        alignItems: "center",
      }}
    >
      <div style={{ position: "relative", width: "86%", height: "74%" }}>
        <div style={corner("tl")} />
        <div style={corner("tr")} />
        <div style={corner("bl")} />
        <div style={corner("br")} />
      </div>
    </AbsoluteFill>
  );
};

// 2) 点击脉冲：在指定位置扩散 3 圈橙色光环
const PulseRing: React.FC<{ x: number; y: number; delay?: number }> = ({
  x,
  y,
  delay = 0,
}) => {
  const f = useCurrentFrame();
  const t = (f - delay) % 54;
  if (f < delay) return null;
  return (
    <div
      style={{
        position: "absolute",
        left: x,
        top: y,
        width: 0,
        height: 0,
        pointerEvents: "none",
      }}
    >
      {[0, 18, 36].map((off) => {
        const p = ((t - off + 54) % 54) / 54;
        const r = 8 + p * 76;
        const op = Math.max(0, 0.75 * (1 - p));
        return (
          <div
            key={off}
            style={{
              position: "absolute",
              left: -r,
              top: -r,
              width: r * 2,
              height: r * 2,
              borderRadius: "50%",
              border: `3px solid ${MOLI}`,
              opacity: op,
              boxShadow: `0 0 22px ${MOLI}66`,
            }}
          />
        );
      })}
    </div>
  );
};

// 3) 结果镜聚光：柔和橙色内阴影边框呼吸 + 扫描线
const ResultGlow: React.FC<{ delay?: number }> = ({ delay = 0 }) => {
  const f = useCurrentFrame();
  const op = seg(f, delay, delay + 20) * (0.5 + Math.sin(f * 0.05) * 0.18);
  const scanY = interpolate(f % 150, [0, 150], [10, 90], {
    extrapolateRight: "clamp",
  });
  return (
    <AbsoluteFill style={{ pointerEvents: "none", opacity: op }}>
      <div
        style={{
          position: "absolute",
          inset: "8% 3%",
          borderRadius: 18,
          boxShadow: `inset 0 0 0 3px ${MOLI}, inset 0 0 90px ${MOLI}22`,
        }}
      />
      <div
        style={{
          position: "absolute",
          left: "6%",
          right: "6%",
          top: `${scanY}%`,
          height: 3,
          background: `linear-gradient(90deg, transparent, ${MOLI}, transparent)`,
          opacity: 0.5,
        }}
      />
    </AbsoluteFill>
  );
};

// 4) 大字逐字弹入 + 橙色下划线扫过
const BigWordFx: React.FC<{ text: string; delay?: number }> = ({
  text,
  delay = 5,
}) => {
  const f = useCurrentFrame();
  const chars = [...text];
  const lineP = seg(f, delay + 12, delay + 34);
  return (
    <div
      style={{
        position: "absolute",
        top: 62,
        left: 0,
        width: "100%",
        textAlign: "center",
        fontFamily: FONT_SANS,
      }}
    >
      <div style={{ display: "inline-flex", gap: 6 }}>
        {chars.map((c, i) => {
          const cf = f - delay - i * 2.2;
          const p = seg(cf, 0, 10);
          const pop = 1 + Math.sin(Math.min(1, p) * Math.PI) * 0.16;
          return (
            <span
              key={i}
              style={{
                display: "inline-block",
                fontSize: 64,
                fontWeight: 800,
                color: INK,
                opacity: p,
                transform: `translateY(${(1 - p) * 26}px) scale(${pop})`,
              }}
            >
              {c}
            </span>
          );
        })}
      </div>
      <div
        style={{
          width: `${lineP * 128}px`,
          height: 6,
          margin: "10px auto 0",
          borderRadius: 4,
          background: `linear-gradient(90deg, transparent, ${MOLI}, transparent)`,
        }}
      />
    </div>
  );
};

// 5) 背景浮动光点（缓慢，低对比，不抢 UI）
const FloatDots: React.FC = () => {
  const f = useCurrentFrame();
  const dots = [
    [12, 22],
    [82, 16],
    [92, 70],
    [8, 82],
    [50, 92],
  ];
  return (
    <AbsoluteFill style={{ pointerEvents: "none", overflow: "hidden" }}>
      {dots.map(([x, y], i) => {
        const dy = Math.sin(f * 0.012 + i * 1.7) * 18;
        const dx = Math.cos(f * 0.009 + i * 2.1) * 12;
        return (
          <div
            key={i}
            style={{
              position: "absolute",
              left: `${x}%`,
              top: `${y}%`,
              width: 8 + (i % 3) * 4,
              height: 8 + (i % 3) * 4,
              borderRadius: "50%",
              background: MOLI,
              opacity: 0.07,
              transform: `translate(${dx}px, ${dy}px)`,
            }}
          />
        );
      })}
    </AbsoluteFill>
  );
};

// 6) 全片顶部流光进度条（放在 Main 最外层，DURATION 为总帧）
const FlowProgress: React.FC<{ total: number }> = ({ total }) => {
  const f = useCurrentFrame();
  const p = f / total;
  return (
    <div
      style={{
        position: "absolute",
        top: 0,
        left: 0,
        width: "100%",
        height: 5,
        background: "rgba(245,130,11,.10)",
        zIndex: 50,
      }}
    >
      <div
        style={{
          width: `${p * 100}%`,
          height: "100%",
          background: `linear-gradient(90deg, ${MOLI}, #FFB35C)`,
          boxShadow: `0 0 12px ${MOLI}`,
        }}
      />
    </div>
  );
};

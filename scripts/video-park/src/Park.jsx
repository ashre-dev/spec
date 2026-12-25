// "Hand it to your assistant": a shopper in a park finds a sweater, is not ready to buy, and hands the wish to
// their AI assistant instead of saving it for later. The assistant keeps checking real, checked shops through
// ASHRE; when the shop lowers its price, ASHRE passes the change on and the assistant asks before buying.
// Shop, product, prices and the list of shops come from src/story.json (recorded by build_story.py).
import { AbsoluteFill, Easing, interpolate, spring, useCurrentFrame } from "remotion";
import { loadFont } from "@remotion/google-fonts/Inter";
import story from "./story.json";

const { fontFamily } = loadFont("normal", { weights: ["400", "500", "600", "700", "800"], subsets: ["latin"] });

const FPS = 30;
const S = (s) => Math.round(s * FPS);
// scene windows, in seconds
const T = {
  park: [0, 5.6], shop: [5.6, 11.6], choice: [11.6, 18.4], voice: [18.4, 26.4], away: [26.4, 30.4],
  work: [30.4, 41.6], notify: [41.6, 47.6], done: [47.6, 53.2], end: [53.2, 60],
};
export const TOTAL = S(60);

const C = {
  ink: "#171512", ink2: "#4A4540", inkLo: "#6E645C", ash: "#A89D93", ashL: "#CFC7BC", ashD: "#6E645C",
  bone: "#F0EBE3", boneMid: "#C2B9B0", paper: "#F7F5F1", paper2: "#ECE5DB", cream: "#ECE8E2",
  red: "#E84040", redHi: "#F25A5A", berry: "#8A2A2A", mint: "#3DD68C", green: "#2F7A4F",
};
const CL = { extrapolateLeft: "clamp", extrapolateRight: "clamp" };
const easeOut = Easing.bezier(0.22, 1, 0.36, 1);
const easeIO = Easing.bezier(0.65, 0, 0.35, 1);
const lin = (t, a, b, x, y, e = easeOut) => interpolate(t, [a, b], [x, y], { ...CL, easing: e });
const win = (t, a, b, len = 0.4) => Math.min(lin(t, a, a + len, 0, 1), lin(t, b - len, b, 1, 0));
const at = (scene, s = 0) => T[scene][0] + s;
const euro = (p) => "€" + String(p).replace(/\.00$/, "");
const P = story.product;

// ---------- little drawings -------------------------------------------------------------------------
const Mark = ({ size = 40, ash = C.ash }) => (
  <svg width={size} height={size} viewBox="0 0 32 32">
    <path d="M5.5 28 L16 4.5 L26.5 28" fill="none" stroke={ash} strokeWidth="4.4" strokeLinecap="round" strokeLinejoin="round" />
    <circle cx="16" cy="20.2" r="3.7" fill={C.red} />
  </svg>
);
const Spark = ({ size = 28, color = C.red }) => (
  <svg width={size} height={size} viewBox="0 0 24 24">
    <path fill={color} d="M12 2 C12.6 7.4 16.6 11.4 22 12 C16.6 12.6 12.6 16.6 12 22 C11.4 16.6 7.4 12.6 2 12 C7.4 11.4 11.4 7.4 12 2 Z" />
  </svg>
);
const Check = ({ size = 22, color = C.green, w = 3.2 }) => (
  <svg width={size} height={size} viewBox="0 0 24 24">
    <path d="M5 12.5 L10 17.5 L19.5 7" fill="none" stroke={color} strokeWidth={w} strokeLinecap="round" strokeLinejoin="round" />
  </svg>
);
const Sweater = ({ size = 200 }) => (
  <svg width={size} height={size} viewBox="0 0 200 200">
    <path d="M70 28 L40 40 Q24 46 20 64 L8 150 L36 156 L52 86 V178 H148 V86 L164 156 L192 150 L180 64 Q176 46 160 40 L130 28 C126 42 115 50 100 50 C85 50 74 42 70 28 Z" fill={C.red} />
    <path d="M9 140 L37 146 M191 140 L163 146" stroke={C.berry} strokeWidth="6" opacity=".55" />
    <path d="M70 28 C74 42 85 50 100 50 C115 50 126 42 130 28" fill="none" stroke={C.berry} strokeWidth="7" />
    <path d="M55 70 Q100 100 145 70" fill="none" stroke={C.paper} strokeWidth="5" />
    <path d="M60 86 Q100 114 140 86" fill="none" stroke={C.paper} strokeWidth="5" strokeDasharray="3 11" strokeLinecap="round" />
    <path d="M52 166 H148" stroke={C.berry} strokeWidth="6" opacity=".55" />
  </svg>
);
const ShareIcon = ({ size = 30, color = C.ink }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke={color} strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <path d="M12 3 V15" /><path d="M7.5 7.5 L12 3 L16.5 7.5" /><path d="M5 11 V20 H19 V11" />
  </svg>
);
const Store = ({ size = 40 }) => (
  <svg width={size} height={size} viewBox="0 0 40 40">
    <path d="M5 13 L8.5 5 H31.5 L35 13 Z" fill={C.red} opacity=".85" />
    <rect x="7" y="13" width="26" height="21" rx="1.5" fill="none" stroke={C.ash} strokeWidth="2.4" />
    <rect x="17" y="22" width="6.5" height="12" fill={C.ash} />
  </svg>
);

// the finger: where it is, and a ripple when it taps
const Finger = ({ t, path, taps = [] }) => {
  // path: [[time, x, y], ...] in stage pixels
  if (t < path[0][0] - 0.3 || t > path[path.length - 1][0] + 0.6) return null;
  let x = path[0][1], y = path[0][2];
  for (let i = 1; i < path.length; i++) {
    const [t0, x0, y0] = path[i - 1], [t1, x1, y1] = path[i];
    if (t >= t0 && t <= t1) { const k = lin(t, t0, t1, 0, 1, easeIO); x = x0 + (x1 - x0) * k; y = y0 + (y1 - y0) * k; }
    if (t > t1) { x = x1; y = y1; }
  }
  const op = Math.min(lin(t, path[0][0] - 0.3, path[0][0], 0, 1), lin(t, path[path.length - 1][0] + 0.2, path[path.length - 1][0] + 0.6, 1, 0));
  const press = taps.some((a) => t >= a && t < a + 0.25);
  return (
    <>
      {taps.map((a, i) => (t >= a && t < a + 0.7) ? (
        <div key={i} style={{ position: "absolute", left: x, top: y, width: 10, height: 10, borderRadius: "50%",
          border: "4px solid rgba(255,255,255,.9)", transform: `translate(-50%,-50%) scale(${1 + lin(t, a, a + 0.7, 0, 9)})`,
          opacity: lin(t, a, a + 0.7, 0.9, 0) }} />
      ) : null)}
      <div style={{ position: "absolute", left: x, top: y, width: 54, height: 54, borderRadius: "50%", opacity: op,
        background: "rgba(255,255,255,.55)", border: "3px solid rgba(255,255,255,.95)", boxShadow: "0 8px 24px rgba(0,0,0,.25)",
        transform: `translate(-50%,-50%) scale(${press ? 0.82 : 1})` }} />
    </>
  );
};

// caption, word by word; *word* is drawn in red
const Caption = ({ t, a, b, text, side = false, dark = false }) => {
  const op = win(t, a, b, 0.45);
  if (op <= 0) return null;
  const words = text.split(" ");
  const box = side
    ? { left: 980, right: 110, top: 0, bottom: 0, alignItems: "center", fontSize: 74, lineHeight: 1.06, textAlign: "left" }
    : { left: 140, right: 140, bottom: 78, justifyContent: "center", fontSize: 56, lineHeight: 1.14, textAlign: "center" };
  return (
    <div style={{ position: "absolute", display: "flex", ...box, opacity: op, color: dark ? C.bone : C.ink,
      fontWeight: 800, letterSpacing: "-0.035em", fontFamily }}>
      <div>
        {words.map((w, i) => {
          const k = lin(t, a + i * 0.055, a + i * 0.055 + 0.55, 0, 1);
          const red = w.startsWith("*");
          return (
            <span key={i} style={{ display: "inline-block", marginRight: "0.24em", opacity: k, transform: `translateY(${(1 - k) * 26}px)`,
              color: red ? C.red : undefined }}>{w.replace(/\*/g, "")}</span>
          );
        })}
      </div>
    </div>
  );
};

// ---------- the park --------------------------------------------------------------------------------
const Tree = ({ x, y, s = 1, t, phase = 0 }) => {
  const sway = Math.sin(t * 1.1 + phase) * 1.6;
  return (
    <g transform={`translate(${x} ${y}) scale(${s}) rotate(${sway})`}>
      <rect x="-12" y="-10" width="24" height="230" rx="10" fill={C.ashD} />
      <circle cx="0" cy="-90" r="110" fill="#B9AFA4" />
      <circle cx="-80" cy="-30" r="80" fill="#AEA398" />
      <circle cx="78" cy="-36" r="86" fill="#C4BBB0" />
      <circle cx="10" cy="-170" r="72" fill="#C9C0B5" />
    </g>
  );
};

const Person = ({ t, x = 0, sitting = true, phone = true, walk = 0 }) => {
  if (sitting) {
    const scroll = Math.sin(t * 5) * 1.5;
    return (
      <g transform={`translate(${x} 0)`}>
        <rect x="984" y="602" width="116" height="42" rx="21" fill="#3A3530" />
        <rect x="1068" y="618" width="38" height="112" rx="17" fill="#3A3530" />
        <ellipse cx="1098" cy="734" rx="30" ry="12" fill={C.ink} />
        <rect x="956" y="500" width="92" height="128" rx="34" fill={C.ink2} />
        <rect x="964" y="496" width="74" height="18" rx="9" fill={C.red} />
        <path d={`M1012 532 Q1046 ${566 + scroll} 1060 ${556 + scroll}`} stroke={C.ink2} strokeWidth="26" strokeLinecap="round" fill="none" />
        {phone && (
          <g transform={`translate(1050 ${528 + scroll}) rotate(-12)`}>
            <rect width="34" height="58" rx="7" fill={C.ink} />
            <rect x="3" y="4" width="28" height="50" rx="5" fill={C.paper} />
            <rect x="7" y="10" width="20" height="14" rx="3" fill={C.red} opacity=".85" />
          </g>
        )}
        <circle cx="1004" cy="462" r="40" fill="#D9BFA6" />
        <path d="M966 458 C962 420 1000 404 1030 420 C1046 430 1048 446 1040 452 C1020 440 990 440 978 470 Z" fill="#3A322C" />
      </g>
    );
  }
  const k = Math.sin(walk * 9);
  return (
    <g transform={`translate(${x} ${Math.abs(k) * -6})`}>
      <g transform={`rotate(${k * 18} 1004 640)`}><rect x="990" y="636" width="30" height="128" rx="14" fill="#3A3530" /></g>
      <g transform={`rotate(${-k * 18} 1004 640)`}><rect x="990" y="636" width="30" height="128" rx="14" fill="#332E2A" /></g>
      <rect x="958" y="510" width="92" height="140" rx="34" fill={C.ink2} />
      <rect x="966" y="506" width="74" height="18" rx="9" fill={C.red} />
      <g transform={`rotate(${-k * 14} 1004 530)`}><rect x="992" y="526" width="24" height="104" rx="12" fill="#3F3A35" /></g>
      <circle cx="1004" cy="470" r="40" fill="#D9BFA6" />
      <path d="M966 466 C962 428 1000 412 1030 428 C1046 438 1048 454 1040 460 C1020 448 990 448 978 478 Z" fill="#3A322C" />
    </g>
  );
};

const ParkArt = ({ t, sunY = 230, personX = 0, sitting = true, phone = true, walk = 0, dusk = 0 }) => (
  <svg width="1920" height="1080" viewBox="0 0 1920 1080" style={{ position: "absolute", inset: 0 }}>
    <defs>
      <radialGradient id="sunglow"><stop offset="0" stopColor={C.red} stopOpacity=".45" /><stop offset="1" stopColor={C.red} stopOpacity="0" /></radialGradient>
    </defs>
    <circle cx="1560" cy={sunY} r="200" fill="url(#sunglow)" />
    <circle cx="1560" cy={sunY} r="70" fill={C.red} />
    {[0, 1, 2].map((i) => {
      const bx = ((t * 60 + i * 260) % 2300) - 200, by = 200 + i * 46 + Math.sin(t * 2 + i) * 8;
      return <path key={i} d={`M${bx} ${by} q12 -12 24 0 q12 -12 24 0`} fill="none" stroke={C.inkLo} strokeWidth="3.5" strokeLinecap="round" />;
    })}
    <path d="M0 690 C 420 640 1480 668 1920 630 L1920 1080 L0 1080 Z" fill="#D8D1C6" />
    <path d="M0 860 C 520 800 1260 830 1920 780 L1920 1080 L0 1080 Z" fill="#CFC7BC" />
    <path d="M620 1080 C 760 900 1080 820 1420 770 L1560 776 C 1240 830 980 930 900 1080 Z" fill="#E4DED5" />
    <Tree x={290} y={600} s={1.2} t={t} />
    <Tree x={1580} y={560} s={1.05} t={t} phase={1.3} />
    <Tree x={1830} y={640} s={0.8} t={t} phase={2.1} />
    <ellipse cx="520" cy="700" rx="120" ry="44" fill="#BDB3A8" />
    {/* bench */}
    <rect x="820" y="570" width="380" height="16" rx="6" fill={C.ashD} />
    <rect x="820" y="598" width="380" height="16" rx="6" fill={C.ashD} />
    <rect x="808" y="640" width="404" height="20" rx="7" fill="#5C534C" />
    <rect x="840" y="656" width="16" height="90" rx="4" fill="#4E4640" />
    <rect x="1164" y="656" width="16" height="90" rx="4" fill="#4E4640" />
    <Person t={t} x={personX} sitting={sitting} phone={phone} walk={walk} />
    <rect width="1920" height="1080" fill="#0F0E0C" opacity={dusk * 0.88} />
  </svg>
);

// ---------- the phone -------------------------------------------------------------------------------
const PX = 380, PY = 60, PW = 480, PH = 960, SX = PX + 14, SY = PY + 14; // screen origin on the stage
const Phone = ({ children, dark = false, style }) => (
  <div style={{ position: "absolute", left: PX, top: PY, width: PW, height: PH, borderRadius: 74, background: "#0B0A09", padding: 14,
    boxShadow: "0 70px 140px rgba(23,21,18,.38)", ...style }}>
    <div style={{ position: "relative", width: "100%", height: "100%", borderRadius: 60, overflow: "hidden",
      background: dark ? "#1D1A17" : C.paper, fontFamily, color: dark ? C.bone : C.ink }}>
      <div style={{ position: "absolute", top: 16, left: "50%", width: 128, height: 36, marginLeft: -64, borderRadius: 20, background: "#0B0A09", zIndex: 20 }} />
      {children}
    </div>
  </div>
);
const abs = (left, top, extra = {}) => ({ position: "absolute", left, top, ...extra });

const ShopScreen = ({ t }) => {
  const savedOpen = win(t, at("choice", 1.1), at("choice", 3.3), 0.35);
  const sheet = lin(t, at("choice", 4.0), at("choice", 4.5), 0, 1);
  const hiSave = t >= at("choice", 0.6) && t < at("choice", 3.3);
  return (
    <>
      <div style={abs(24, 68, { display: "flex", alignItems: "center", gap: 12, width: 404 })}>
        <div style={{ width: 44, height: 44, borderRadius: "50%", background: C.berry, color: "#fff", fontWeight: 800, fontSize: 22, display: "grid", placeItems: "center" }}>K</div>
        <div style={{ fontWeight: 800, fontSize: 24, letterSpacing: "-0.02em" }}>{story.shop.name}</div>
        <div style={{ marginLeft: "auto" }}><ShareIcon size={32} /></div>
      </div>
      <div style={abs(24, 136, { width: 404, height: 330, borderRadius: 28, background: C.paper2, display: "grid", placeItems: "center" })}>
        <Sweater size={250} />
      </div>
      <div style={abs(24, 490, { fontSize: 28, fontWeight: 700, letterSpacing: "-0.02em" })}>{P.name}</div>
      <div style={abs(24, 532, { fontSize: 36, fontWeight: 800 })}>{"€" + P.price_before}</div>
      <div style={abs(24, 596, { display: "flex", gap: 10 })}>
        {["S", "M", "L"].map((s) => (
          <div key={s} style={{ width: 58, height: 46, borderRadius: 12, display: "grid", placeItems: "center", fontWeight: 700, fontSize: 18,
            border: `2px solid ${s === P.size ? C.ink : "#D8D0C5"}`, color: s === "L" ? "#B9AFA4" : C.ink }}>{s}</div>
        ))}
      </div>
      <div style={abs(24, 686, { width: 404, height: 72, borderRadius: 18, background: C.berry, color: "#fff", display: "grid", placeItems: "center", fontWeight: 800, fontSize: 22 })}>Add to cart</div>
      <div style={abs(24, 774, { width: 404, height: 72, borderRadius: 18, border: `2px solid ${hiSave ? C.ink : "#CFC6BA"}`, display: "flex",
        alignItems: "center", justifyContent: "center", gap: 10, fontWeight: 700, fontSize: 21, background: hiSave ? "#fff" : "transparent" })}>
        <svg width="22" height="22" viewBox="0 0 24 24"><path d="M12 20 C5 15 3 11.5 3 8.5 C3 6 5 4 7.5 4 C9.4 4 11 5.2 12 6.8 C13 5.2 14.6 4 16.5 4 C19 4 21 6 21 8.5 C21 11.5 19 15 12 20 Z" fill="none" stroke={C.ink} strokeWidth="2" /></svg>
        Save for later
      </div>
      {/* "saved for later" — where good ideas go to be forgotten */}
      {savedOpen > 0 && (
        <div style={abs(0, 0, { width: 452, height: 932, background: `rgba(23,21,18,${0.45 * savedOpen})` })}>
          <div style={abs(0, 932 - 560 * savedOpen, { width: 452, height: 560, background: "#EFEAE3", borderRadius: "34px 34px 0 0", padding: "30px 26px" })}>
            <div style={{ fontWeight: 800, fontSize: 26 }}>Saved for later</div>
            <div style={{ color: C.inkLo, fontSize: 17, marginTop: 4 }}>…and quietly forgotten</div>
            {["Rain jacket · saved in spring", "Trail shoes · saved last summer", "Wool scarf · saved last winter", "Backpack · saved ages ago"].map((r, i) => (
              <div key={r} style={{ marginTop: i ? 12 : 22, height: 66, borderRadius: 14, background: "#E3DDD4", display: "flex", alignItems: "center",
                padding: "0 18px", color: "#9A9088", fontSize: 18, fontWeight: 600, filter: "grayscale(1)", opacity: 0.85 - i * 0.12 }}>{r}</div>
            ))}
          </div>
        </div>
      )}
      {/* the share sheet */}
      {sheet > 0 && (
        <div style={abs(0, 0, { width: 452, height: 932, background: `rgba(23,21,18,${0.4 * sheet})` })}>
          <div style={abs(0, 932 - 330 * sheet, { width: 452, height: 330, background: "#FFFFFF", borderRadius: "34px 34px 0 0", padding: "26px 0" })}>
            <div style={{ textAlign: "center", fontWeight: 700, fontSize: 20, color: C.inkLo }}>Share</div>
            <div style={abs(0, 82, { width: 452, display: "flex", justifyContent: "space-around" })}>
              {[["Messages", "#CFC7BC"], ["Assistant", C.ink], ["Mail", "#CFC7BC"], ["Notes", "#CFC7BC"]].map(([name, bg], i) => {
                const hl = i === 1 && t >= at("choice", 4.9);
                return (
                  <div key={name} style={{ display: "flex", flexDirection: "column", alignItems: "center", gap: 10, width: 100 }}>
                    <div style={{ width: 78, height: 78, borderRadius: 22, background: bg, display: "grid", placeItems: "center",
                      boxShadow: hl ? `0 0 0 5px ${C.red}` : "none", transform: `scale(${hl ? 1.08 : 1})` }}>
                      {i === 1 ? <Spark size={40} /> : <div style={{ width: 34, height: 24, borderRadius: 6, background: "#fff", opacity: 0.8 }} />}
                    </div>
                    <div style={{ fontSize: 17, fontWeight: i === 1 ? 800 : 500, color: i === 1 ? C.ink : C.inkLo }}>{name}</div>
                  </div>
                );
              })}
            </div>
          </div>
        </div>
      )}
    </>
  );
};

const WishCard = ({ t, start, matched = -1, scale = 1, style }) => {
  const k = spring({ frame: S(t - start), fps: FPS, config: { damping: 13, stiffness: 120, mass: 0.9 } });
  const m = matched >= 0 ? spring({ frame: S(t - matched), fps: FPS, config: { damping: 12, stiffness: 140 } }) : 0;
  const rows = [story.wish.what, `Under €${story.wish.budget}`, `Before ${story.wish.by}`, "Ask me before buying"];
  return (
    <div style={{ width: 400, borderRadius: 26, background: C.paper, color: C.ink, padding: "20px 22px 22px", fontFamily,
      boxShadow: "0 24px 60px rgba(0,0,0,.28)", transform: `scale(${scale * (0.6 + 0.4 * k)})`, opacity: Math.min(1, k * 1.4),
      transformOrigin: "50% 50%", position: "relative", ...style }}>
      <div style={{ position: "absolute", top: -10, right: 28, width: 22, height: 22, borderRadius: "50%", background: C.red, boxShadow: "0 3px 8px rgba(0,0,0,.3)" }} />
      <div style={{ display: "flex", alignItems: "center", gap: 14 }}>
        <div style={{ width: 64, height: 64, borderRadius: 16, background: C.paper2, display: "grid", placeItems: "center" }}><Sweater size={50} /></div>
        <div>
          <div style={{ fontSize: 14, fontWeight: 800, letterSpacing: "0.14em", color: C.red }}>MY WISH</div>
          <div style={{ fontSize: 24, fontWeight: 800, letterSpacing: "-0.02em" }}>{rows[0]}</div>
        </div>
      </div>
      {rows.slice(1).map((r) => (
        <div key={r} style={{ display: "flex", alignItems: "center", gap: 10, marginTop: 12, fontSize: 19, fontWeight: 600, color: C.ink2 }}>
          <Check size={20} color={C.inkLo} w={2.6} />{r}
        </div>
      ))}
      {m > 0 && (
        <div style={{ position: "absolute", right: -18, bottom: -22, transform: `rotate(-8deg) scale(${m})`, background: C.mint, color: C.ink,
          fontWeight: 800, fontSize: 22, padding: "10px 18px", borderRadius: 14, boxShadow: "0 12px 30px rgba(0,0,0,.35)", display: "flex", gap: 8, alignItems: "center" }}>
          <Check size={22} color={C.ink} w={3.4} />Match · {euro(P.price_after)}
        </div>
      )}
    </div>
  );
};

const VoiceScreen = ({ t }) => {
  const a = at("voice");
  const said = story.wish.said;
  const n = Math.round(said.length * lin(t, a + 0.9, a + 4.9, 0, 1, (x) => x));
  const listening = t >= a + 0.6 && t < a + 5.1;
  const reply = lin(t, a + 5.4, a + 5.8, 0, 1);
  const bubble = (who, child, op = 1) => (
    <div style={{ alignSelf: who === "me" ? "flex-end" : "flex-start", maxWidth: 360, padding: "14px 18px", borderRadius: 22, fontSize: 20, lineHeight: 1.38,
      background: who === "me" ? "#3B201D" : "#2A2622", border: who === "me" ? "1.5px solid rgba(232,64,64,.5)" : "none",
      borderBottomRightRadius: who === "me" ? 6 : 22, borderBottomLeftRadius: who === "me" ? 22 : 6, opacity: op }}>{child}</div>
  );
  return (
    <>
      <div style={abs(26, 70, { display: "flex", alignItems: "center", gap: 10, fontWeight: 800, fontSize: 24 })}><Spark size={26} />Assistant</div>
      <div style={abs(20, 130, { width: 412, display: "flex", flexDirection: "column", gap: 14 })}>
        <div style={{ alignSelf: "flex-end", width: 330, borderRadius: 20, background: C.paper, color: C.ink, padding: 12, display: "flex", gap: 12, alignItems: "center" }}>
          <div style={{ width: 70, height: 70, borderRadius: 14, background: C.paper2, display: "grid", placeItems: "center" }}><Sweater size={56} /></div>
          <div><div style={{ fontWeight: 800, fontSize: 18 }}>{P.name}</div><div style={{ fontSize: 15, color: C.inkLo }}>{story.shop.name} · {"€" + P.price_before}</div></div>
        </div>
        {n > 0 && bubble("me", said.slice(0, n))}
        {reply > 0 && bubble("ai", "Got it. I'll keep looking, and I'll ask you before I buy anything.", reply)}
      </div>
      <div style={abs(26, 566)}><WishCard t={t} start={a + 6.3} scale={1} /></div>
      {/* microphone bar */}
      <div style={abs(20, 846, { width: 412, height: 66, borderRadius: 33, background: "#2A2622", display: "flex", alignItems: "center", gap: 14, padding: "0 18px", opacity: lin(t, a + 5.6, a + 6.1, 1, 0) })}>
        <div style={{ width: 40, height: 40, borderRadius: "50%", background: listening ? C.red : "#4A4540", display: "grid", placeItems: "center" }}>
          <svg width="20" height="20" viewBox="0 0 24 24" fill="#fff"><rect x="9" y="3" width="6" height="12" rx="3" /><path d="M6 11 a6 6 0 0 0 12 0" stroke="#fff" strokeWidth="2" fill="none" /><path d="M12 17 V21" stroke="#fff" strokeWidth="2" /></svg>
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: 5, height: 40 }}>
          {Array.from({ length: 26 }).map((_, i) => (
            <div key={i} style={{ width: 5, borderRadius: 3, background: listening ? C.redHi : "#5C534C",
              height: listening ? 8 + Math.abs(Math.sin(t * 9 + i * 0.7)) * 28 * (0.5 + 0.5 * Math.sin(i * 1.7)) : 6 }} />
          ))}
        </div>
      </div>
    </>
  );
};

const NotifyScreen = ({ t }) => {
  const a = at("notify");
  const k = spring({ frame: S(t - (a + 0.7)), fps: FPS, config: { damping: 14, stiffness: 120 } });
  const yes = t >= a + 4.7 && t < a + 5.0;
  return (
    <>
      <div style={abs(0, 0, { width: 452, height: 932, background: "linear-gradient(170deg, #D8D1C6 0%, #BFB5AA 55%, #8E837A 100%)" })} />
      <div style={abs(0, 0, { width: 452, height: 932 })}>
        <div style={{ position: "absolute", left: 300, top: 640, width: 150, height: 150, borderRadius: "50%", background: C.red, opacity: 0.85 }} />
      </div>
      <div style={abs(0, 110, { width: 452, textAlign: "center", color: C.paper, fontWeight: 700, fontSize: 26 })}>Thursday</div>
      <div style={abs(0, 140, { width: 452, textAlign: "center", color: C.paper, fontWeight: 800, fontSize: 58, letterSpacing: "-0.04em" })}>Good morning</div>
      <div style={abs(16, 300 - (1 - k) * 260, { width: 420, borderRadius: 30, background: "rgba(247,245,241,.97)", padding: "20px 22px 22px",
        boxShadow: "0 30px 60px rgba(0,0,0,.3)", opacity: Math.min(1, k * 1.5) })}>
        <div style={{ display: "flex", alignItems: "center", gap: 10, fontSize: 16, color: C.inkLo, fontWeight: 600 }}>
          <div style={{ width: 30, height: 30, borderRadius: 9, background: C.ink, display: "grid", placeItems: "center" }}><Spark size={18} /></div>
          Assistant<span style={{ marginLeft: "auto" }}>now</span>
        </div>
        <div style={{ marginTop: 12, fontWeight: 800, fontSize: 24, letterSpacing: "-0.02em" }}>Found your sweater!</div>
        <div style={{ marginTop: 6, fontSize: 19, lineHeight: 1.42, color: C.ink2 }}>
          {P.name}, <b style={{ color: C.berry }}>{euro(P.price_after)}</b> at {story.shop.name} (was {euro(P.price_before)}). In stock in {P.size}, arrives before your trip. Buy it?
        </div>
        <div style={{ display: "flex", gap: 12, marginTop: 18 }}>
          <div style={{ flex: 1, height: 56, borderRadius: 16, background: "#E6E0D8", display: "grid", placeItems: "center", fontWeight: 700, fontSize: 19 }}>Not now</div>
          <div style={{ flex: 1, height: 56, borderRadius: 16, background: C.red, color: "#fff", display: "grid", placeItems: "center", fontWeight: 800, fontSize: 19,
            transform: `scale(${yes ? 0.95 : 1})` }}>Yes, buy</div>
        </div>
      </div>
    </>
  );
};

const CheckoutScreen = ({ t }) => {
  const a = at("done");
  const paid = t >= a + 1.9;
  const ok = spring({ frame: S(t - (a + 2.0)), fps: FPS, config: { damping: 12, stiffness: 120 } });
  return (
    <>
      <div style={abs(24, 70, { display: "flex", alignItems: "center", gap: 12 })}>
        <div style={{ width: 44, height: 44, borderRadius: "50%", background: C.berry, color: "#fff", fontWeight: 800, fontSize: 22, display: "grid", placeItems: "center" }}>K</div>
        <div><div style={{ fontWeight: 800, fontSize: 22 }}>{story.shop.name}</div><div style={{ fontSize: 15, color: C.inkLo }}>Checkout</div></div>
      </div>
      <div style={abs(24, 150, { width: 404, borderRadius: 22, background: "#fff", padding: 16, display: "flex", gap: 14, alignItems: "center", border: "1.5px solid #E6DDD1" })}>
        <div style={{ width: 86, height: 86, borderRadius: 16, background: C.paper2, display: "grid", placeItems: "center" }}><Sweater size={70} /></div>
        <div style={{ flex: 1 }}><div style={{ fontWeight: 800, fontSize: 20 }}>{P.name}</div><div style={{ fontSize: 16, color: C.inkLo }}>Size {P.size}</div></div>
        <div style={{ fontWeight: 800, fontSize: 22 }}>{"€" + P.price_after}</div>
      </div>
      {[["Delivery", "before your trip"], ["Total", "€" + P.price_after]].map(([k, v], i) => (
        <div key={k} style={abs(30, 300 + i * 52, { width: 392, display: "flex", justifyContent: "space-between", fontSize: i ? 24 : 19, fontWeight: i ? 800 : 500, color: i ? C.ink : C.ink2 })}>
          <span>{k}</span><span>{v}</span>
        </div>
      ))}
      <div style={abs(24, 760, { width: 404, height: 78, borderRadius: 20, background: paid ? C.green : C.ink, color: "#fff", display: "grid", placeItems: "center", fontWeight: 800, fontSize: 23 })}>
        {paid ? "Paid" : "Pay " + euro(P.price_after)}
      </div>
      {ok > 0.01 && (
        <div style={abs(0, 0, { width: 452, height: 932, background: `rgba(247,245,241,${Math.min(0.97, ok)})`, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center" })}>
          <div style={{ width: 150, height: 150, borderRadius: "50%", background: C.green, display: "grid", placeItems: "center", transform: `scale(${ok})` }}><Check size={84} color="#fff" w={3} /></div>
          <div style={{ marginTop: 30, fontSize: 42, fontWeight: 800, letterSpacing: "-0.03em", opacity: ok }}>Ordered</div>
          <div style={{ marginTop: 8, fontSize: 20, color: C.inkLo, opacity: ok, textAlign: "center", padding: "0 40px" }}>{story.shop.name} will ship your sweater.</div>
        </div>
      )}
    </>
  );
};

// ---------- the night shift: the assistant at work ----------------------------------------------------
const Work = ({ t }) => {
  const a = at("work");
  const nights = ["Monday night", "Tuesday night", "Wednesday night"];
  const ni = t < a + 3.4 ? 0 : t < a + 6.8 ? 1 : 2;
  const nk = lin(t, a + [0, 3.4, 6.8][ni], a + [0, 3.4, 6.8][ni] + 0.5, 0, 1);
  const flipped = t >= a + 7.6;
  const shops = story.shops;
  const mi = shops.findIndex((s) => s.match);
  const DX = 1290, DY = 268, rowY = (i) => DY + 118 + i * 86 + 36;
  const orb = [960, 476];
  const appear = (d) => lin(t, a + d, a + d + 0.6, 0, 1);
  // a pulse travelling from p to q during [s, s + dur]
  const pulse = (p, q, s, dur, color) => {
    if (t < a + s || t > a + s + dur) return null;
    const k = lin(t, a + s, a + s + dur, 0, 1, easeIO);
    return <circle cx={p[0] + (q[0] - p[0]) * k} cy={p[1] + (q[1] - p[1]) * k} r="11" fill={color} />;
  };
  const dirL = (i) => [DX, rowY(i)];
  return (
    <>
      {/* stars */}
      <svg width="1920" height="1080" style={{ position: "absolute", inset: 0 }}>
        {Array.from({ length: 60 }).map((_, i) => {
          const x = (i * 337) % 1920, y = (i * 211) % 560 + 20, tw = 0.25 + 0.35 * Math.abs(Math.sin(t * 1.3 + i));
          return <circle key={i} cx={x} cy={y} r={i % 7 === 0 ? 2.4 : 1.4} fill={C.bone} opacity={tw} />;
        })}
        <circle cx="1700" cy="150" r="46" fill={C.bone} opacity=".85" />
        <circle cx="1720" cy="138" r="44" fill="#141210" />
        {/* links */}
        <line x1="610" y1="470" x2={orb[0] - 80} y2={orb[1]} stroke={C.ash} strokeWidth="3" strokeDasharray="9 10" opacity={appear(0.6) * 0.8} strokeDashoffset={-t * 40} />
        {shops.map((s, i) => (
          <line key={i} x1={orb[0] + 80} y1={orb[1]} x2={DX - 6} y2={rowY(i)} stroke={s.match && flipped ? C.red : C.ash} strokeWidth="3" strokeDasharray="9 10"
            opacity={appear(1.0) * (s.match && flipped ? 1 : 0.55)} strokeDashoffset={-t * 40} />
        ))}
        {[1.2, 4.6, 8.0].flatMap((s, n) => shops.map((_, i) => <g key={`${n}-${i}`}>{pulse([orb[0] + 80, orb[1]], dirL(i), s, 0.9, C.bone)}</g>))}
        {pulse(dirL(mi), [orb[0] + 80, orb[1]], 8.3, 1.0, C.red)}
        {pulse([orb[0] - 80, orb[1]], [610, 470], 9.3, 0.7, C.red)}
      </svg>
      {/* night label */}
      <div style={{ position: "absolute", top: 104, left: 0, right: 0, display: "flex", justifyContent: "center", fontFamily }}>
        <div style={{ padding: "12px 26px", borderRadius: 999, background: "rgba(240,235,227,.08)", border: "1px solid rgba(240,235,227,.18)", color: C.bone,
          fontWeight: 700, fontSize: 28, opacity: nk, transform: `translateY(${(1 - nk) * 10}px)` }}>{nights[ni]}</div>
      </div>
      {/* the wish, the assistant, the directory */}
      <div style={{ position: "absolute", left: 170, top: 330 }}><WishCard t={t} start={a + 0.2} matched={a + 9.9} scale={1.05} /></div>
      <div style={{ position: "absolute", left: orb[0] - 80, top: orb[1] - 80, width: 160, height: 160, opacity: appear(0.3) }}>
        {[0, 1, 2].map((i) => {
          const k = ((t * 0.6 + i / 3) % 1);
          return <div key={i} style={{ position: "absolute", inset: 0, borderRadius: "50%", border: `2px solid ${C.red}`, transform: `scale(${1 + k * 1.2})`, opacity: (1 - k) * 0.5 }} />;
        })}
        <div style={{ position: "absolute", inset: 0, borderRadius: "50%", background: "radial-gradient(circle at 35% 30%, #2E2925, #171512)", border: "2px solid rgba(232,64,64,.6)",
          display: "grid", placeItems: "center", boxShadow: "0 0 60px rgba(232,64,64,.35)" }}><Spark size={70} /></div>
        <div style={{ position: "absolute", top: 176, left: -60, right: -60, textAlign: "center", color: C.boneMid, fontFamily, fontWeight: 700, fontSize: 22 }}>Your assistant</div>
      </div>
      <div style={{ position: "absolute", left: DX, top: DY, width: 470, borderRadius: 26, background: "#0F0E0C", border: "1.5px solid rgba(232,64,64,.45)", fontFamily,
        boxShadow: "0 30px 80px rgba(0,0,0,.5)", opacity: appear(0.7), transform: `translateY(${(1 - appear(0.7)) * 20}px)` }}>
        <div style={{ display: "flex", alignItems: "center", gap: 14, padding: "22px 24px", borderBottom: "1px solid rgba(240,235,227,.12)" }}>
          <Mark size={44} />
          <div><div style={{ color: C.bone, fontWeight: 800, fontSize: 26 }}>ASH<span style={{ color: C.red }}>RE</span></div>
            <div style={{ color: C.boneMid, fontSize: 16 }}>Checked shops that deliver to Finland</div></div>
        </div>
        <div style={{ padding: "14px 16px 18px", display: "flex", flexDirection: "column", gap: 14 }}>
          {shops.map((s) => {
            const hl = s.match && flipped;
            return (
              <div key={s.name} style={{ height: 72, borderRadius: 16, background: "#211E1B", border: `1.5px solid ${hl ? C.red : "rgba(240,235,227,.12)"}`,
                display: "flex", alignItems: "center", gap: 12, padding: "0 14px", boxShadow: hl ? "0 0 0 5px rgba(232,64,64,.18)" : "none" }}>
                <Store size={36} />
                <div style={{ flex: 1, color: C.bone, fontWeight: 700, fontSize: 19 }}>{s.name}</div>
                {s.match ? (
                  <div style={{ display: "flex", alignItems: "baseline", gap: 8, background: hl ? C.red : "rgba(240,235,227,.1)", color: hl ? "#fff" : C.bone,
                    padding: "6px 12px", borderRadius: 10, fontWeight: 800, fontSize: 19 }}>
                    {flipped && <s style={{ fontSize: 14, opacity: 0.75, fontWeight: 600 }}>{euro(P.price_before)}</s>}
                    {flipped ? euro(P.price_after) : euro(P.price_before)}
                  </div>
                ) : (
                  <div style={{ display: "flex", alignItems: "center", gap: 6, color: C.mint, fontWeight: 700, fontSize: 15 }}><Check size={16} color={C.mint} />checked</div>
                )}
              </div>
            );
          })}
        </div>
      </div>
    </>
  );
};

// ---------- the film --------------------------------------------------------------------------------
export const Park = () => {
  const f = useCurrentFrame();
  const t = f / FPS;
  const night = t < at("away", 1) ? 0 : t < at("away", 3.6) ? lin(t, at("away", 1), at("away", 3.6), 0, 1, easeIO)
    : t < at("notify") ? 1 : lin(t, at("notify"), at("notify", 0.9), 1, 0, easeIO);
  const inScene = (s) => t >= T[s][0] && t < T[s][1];

  // park: the camera dives into the phone at the end of the first scene, and pulls back out for "away"
  const dive = lin(t, at("park", 3.9), at("park", 5.6), 0, 1, Easing.bezier(0.55, 0, 0.6, 1));
  const out = lin(t, at("away"), at("away", 1.0), 1, 0, easeIO);
  const parkOp = inScene("park") ? lin(t, at("park", 5.2), at("park", 5.6), 1, 0) : inScene("away") ? lin(t, at("away"), at("away", 0.4), 0, 1) : 0;
  const zoom = inScene("park") ? 1 + dive * 6 : 1 + out * 5;
  const walk = Math.max(0, t - at("away", 1.2));
  const phoneScenes = ["shop", "choice", "voice", "notify", "done"];
  const phoneOn = phoneScenes.some(inScene);
  const phoneIn = inScene("shop") ? lin(t, at("shop") - 0.2, at("shop", 0.5), 0, 1) : inScene("notify") ? lin(t, at("notify", 0.3), at("notify", 0.9), 0, 1) : 1;
  const phoneOut = inScene("voice") ? lin(t, at("voice", 7.6), T.voice[1], 1, 0) : inScene("done") ? lin(t, at("done", 4.9), T.done[1], 1, 0) : 1;
  const voiceIn = lin(t, at("voice"), at("voice", 0.45), 0, 1);

  const fg = night > 0.5 ? C.bone : C.ink;
  return (
    <AbsoluteFill style={{ fontFamily, background: C.cream, overflow: "hidden" }}>
      {/* day and night */}
      <AbsoluteFill style={{ background: "radial-gradient(ellipse at 70% 20%, #F4F1EC 0%, #E6E1D9 55%, #DCD5CB 100%)" }} />
      <AbsoluteFill style={{ background: "radial-gradient(ellipse at 50% 30%, #1E1B18 0%, #141210 60%, #0D0C0A 100%)", opacity: night }} />
      {phoneOn && (
        <div style={{ position: "absolute", left: PX - 260, top: 120, width: 1000, height: 1000, borderRadius: "50%",
          background: "radial-gradient(circle, rgba(232,64,64,.20) 0%, rgba(232,64,64,0) 65%)" }} />
      )}

      {/* the park */}
      {parkOp > 0 && (
        <AbsoluteFill style={{ opacity: parkOp, transform: `scale(${zoom})`, transformOrigin: "1067px 557px" }}>
          <ParkArt t={t} sunY={inScene("away") ? lin(t, at("away", 1), at("away", 3.8), 230, 820, easeIO) : 230}
            personX={inScene("away") ? lin(t, at("away", 1.2), at("away", 4.0), 0, 1100, (x) => x) : 0}
            sitting={!inScene("away") || t < at("away", 1.2)} phone={!inScene("away") || t < at("away", 0.8)} walk={walk}
            dusk={inScene("away") ? night : 0} />
        </AbsoluteFill>
      )}

      {/* the phone */}
      {phoneOn && (
        <div style={{ position: "absolute", inset: 0, opacity: phoneIn * phoneOut, transform: `scale(${0.92 + 0.08 * phoneIn}) translateY(${(1 - phoneIn) * 40}px)`, transformOrigin: "620px 540px" }}>
          {(inScene("shop") || inScene("choice")) && <Phone><ShopScreen t={t} /></Phone>}
          {inScene("voice") && <Phone dark><div style={{ position: "absolute", inset: 0, opacity: voiceIn }}><VoiceScreen t={t} /></div></Phone>}
          {inScene("notify") && <Phone><NotifyScreen t={t} /></Phone>}
          {inScene("done") && <Phone><CheckoutScreen t={t} /></Phone>}
        </div>
      )}
      {inScene("work") && <Work t={t} />}

      {/* fingers */}
      {inScene("choice") && (
        <Finger t={t} taps={[at("choice", 1.0), at("choice", 3.8), at("choice", 5.5)]}
          path={[[at("choice", 0.3), SX + 300, SY + 960], [at("choice", 0.9), SX + 226, SY + 810], [at("choice", 3.0), SX + 226, SY + 810],
                 [at("choice", 3.7), SX + 404, SY + 92], [at("choice", 4.6), SX + 404, SY + 92], [at("choice", 5.4), SX + 170, SY + 723]]} />
      )}
      {inScene("notify") && (
        <Finger t={t} taps={[at("notify", 4.7)]} path={[[at("notify", 3.4), SX + 380, SY + 760], [at("notify", 4.6), SX + 322, SY + 524]]} />
      )}
      {inScene("done") && (
        <Finger t={t} taps={[at("done", 1.6)]} path={[[at("done", 0.6), SX + 330, SY + 900], [at("done", 1.5), SX + 226, SY + 798]]} />
      )}

      {/* captions */}
      <Caption t={t} a={0.5} b={T.park[1] - 0.5} text="Sunday afternoon. A park bench. Scrolling." />
      <Caption side t={t} a={at("shop", 0.6)} b={T.shop[1]} text="You find a sweater you love. *But* *not* *today.*" />
      <Caption side t={t} a={at("choice", 0.3)} b={at("choice", 3.4)} text="You could save it for later… and forget it." />
      <Caption side t={t} a={at("choice", 3.6)} b={T.choice[1]} text="Or hand it to your *assistant.*" />
      <Caption side t={t} a={at("voice", 0.5)} b={at("voice", 5.6)} text="Say what you want, your budget and your deadline." />
      <Caption side t={t} a={at("voice", 5.8)} b={T.voice[1] - 0.2} text="It becomes a wish that *keeps* *working.*" />
      <Caption t={t} a={at("away", 0.6)} b={T.away[1]} text="Then get on with your life." dark={night > 0.5} />
      <Caption t={t} a={at("work", 0.6)} b={at("work", 5.6)} dark text="Every night, your assistant checks real, *checked* *shops* in ASHRE." />
      <Caption t={t} a={at("work", 5.9)} b={T.work[1] - 0.1} dark text="When a shop lowers its price, ASHRE *passes* *it* *on.*" />
      <Caption side t={t} a={at("notify", 1.0)} b={T.notify[1]} text="It found a match. And it *asks* before buying." />
      <Caption side t={t} a={at("done", 0.5)} b={T.done[1] - 0.2} text="You say yes, and pay in the shop's *own* *checkout.*" />

      {/* corner labels */}
      {t < T.end[0] && (
        <>
          <div style={{ position: "absolute", left: 64, top: 44, display: "flex", alignItems: "center", gap: 12, color: fg, fontWeight: 800, fontSize: 30, letterSpacing: "-0.02em" }}>
            <Mark size={36} ash={night > 0.5 ? C.ash : C.inkLo} />ASH<span style={{ color: C.red, marginLeft: -12 }}>RE</span>
          </div>
          <div style={{ position: "absolute", right: 64, top: 52, color: night > 0.5 ? C.boneMid : C.inkLo, fontSize: 20, fontWeight: 500 }}>Demo · fictional shop</div>
        </>
      )}

      {/* the end */}
      {t >= T.end[0] && (
        <AbsoluteFill style={{ background: C.cream, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", textAlign: "center",
          opacity: lin(t, T.end[0], T.end[0] + 0.6, 0, 1) }}>
          <div style={{ transform: `scale(${spring({ frame: f - S(T.end[0] + 0.2), fps: FPS, config: { damping: 12 } })})` }}><Mark size={150} ash={C.inkLo} /></div>
          <div style={{ marginTop: 40, fontSize: 112, fontWeight: 800, letterSpacing: "-0.05em", lineHeight: 1.0, color: C.ink, maxWidth: 1500 }}>
            Don't save it for later.<br />Hand it over<span style={{ color: C.red }}>.</span>
          </div>
          <div style={{ marginTop: 34, fontSize: 38, color: C.ink2, fontWeight: 500, opacity: lin(t, T.end[0] + 1.0, T.end[0] + 1.6, 0, 1) }}>
            ASHRE is where AI assistants find real, checked shops.
          </div>
          <div style={{ marginTop: 48, fontSize: 22, color: C.inkLo, opacity: lin(t, T.end[0] + 1.6, T.end[0] + 2.2, 0, 1) }}>
            ashre.dev · Demo with a fictional shop · The hosted service is not public yet
          </div>
        </AbsoluteFill>
      )}
    </AbsoluteFill>
  );
};

'use client';

import { useEffect, useRef } from 'react';
import { easeOutCubic, ORB, ORB_PALETTE, particleCount, rng, type OrbTone, type RGB } from '@/lib/healthAge';

type Props = {
  /** Box size in CSS px (the hero is 300, the collapsed header 108). The glow bleeds past it. */
  size: number;
  tone: OrbTone;
  /** No value (building, no birth date): fewer, dimmer particles. */
  dim?: boolean;
  /** False pauses the loop on the last frame (the compact orb while the header is not collapsed). */
  active?: boolean;
  /** One settled frame, never a loop (the Home tile). */
  still?: boolean;
  /** Start settled instead of gathering in (the compact orb). */
  gather?: boolean;
  className?: string;
  children?: React.ReactNode;
};

const css = (c: RGB, a: number) => `rgba(${Math.round(c[0])},${Math.round(c[1])},${Math.round(c[2])},${Math.round(a * 1000) / 1000})`;
const mix = (a: RGB, b: RGB, t: number): RGB => [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t];

/** A small pre-tinted glow: drawn with drawImage, so a frame needs no gradients or shadow blur. */
function sprite(color: RGB, soft: boolean): HTMLCanvasElement {
  const c = document.createElement('canvas');
  c.width = c.height = soft ? 48 : 24;
  const g = c.getContext('2d')!;
  const r = c.width / 2;
  const grad = g.createRadialGradient(r, r, 0, r, r, r);
  const stops: [number, number][] = soft ? [[0, 0.55], [0.45, 0.3], [0.8, 0.08], [1, 0]] : [[0, 1], [0.22, 0.95], [0.45, 0.32], [1, 0]];
  for (const [at, a] of stops) grad.addColorStop(at, css(color, a));
  g.fillStyle = grad;
  g.fillRect(0, 0, c.width, c.height);
  return c;
}

/**
 * The Health Age orb: a sphere of glowing particles on a 2D canvas. Particles sit on a slowly turning, tilted shell
 * (projected, so they crowd and brighten toward the rim) with a dimmer swarm inside, over a soft inner glow and a
 * rim halo; they gather in on mount, orbit, breathe and twinkle. Coloured by `tone`. The loop pauses when the tab is
 * hidden, the orb is off screen, `active` is false, or after ORB.idleSeconds; reduced motion draws one settled frame.
 */
export default function HealthAgeOrb({ size, tone, dim = false, active = true, still = false, gather = true, className, children }: Props) {
  const boxRef = useRef<HTMLDivElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const activeRef = useRef(active);
  const syncRef = useRef<() => void>(() => {});

  useEffect(() => {
    const canvas = canvasRef.current;
    const box = boxRef.current;
    const ctx = canvas?.getContext('2d');
    if (!canvas || !box || !ctx) return;

    const palette = ORB_PALETTE[tone];
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    const dpr = Math.min(window.devicePixelRatio || 1, ORB.maxDpr);
    const W = size * (1 + 2 * ORB.pad);
    const cx = W / 2;
    const cy = W / 2;
    const R = (size / 2) * ORB.radius;
    canvas.width = canvas.height = Math.round(W * dpr);
    const k = Math.max(0.6, Math.min(1.2, size / 300)); // particle scale with the orb
    const light = dim ? 0.6 : 1;

    // Static glow, built once: inner wash, the bright rim band and the outer halo.
    const glow = document.createElement('canvas');
    glow.width = glow.height = canvas.width;
    const gg = glow.getContext('2d')!;
    gg.scale(dpr, dpr);
    const reach = R * 1.55;
    const g = gg.createRadialGradient(cx, cy, 0, cx, cy, reach);
    const edge = R / reach;
    const stops: [number, number][] = [
      [0, 0.1], [edge * 0.45, 0.05], [edge * 0.72, 0.07], [edge * 0.9, 0.17], [edge * 0.985, 0.3],
      [edge * 1.04, 0.16], [edge * 1.2, 0.05], [1, 0],
    ];
    for (const [at, a] of stops) g.addColorStop(Math.min(1, at), css(palette.base, a * light));
    gg.fillStyle = g;
    gg.fillRect(0, 0, W, W);

    const sprites = [palette.base, palette.alt, mix(palette.base, palette.hot, 0.75)].map(c => [sprite(c, false), sprite(c, true)]);

    // Particles: sphere coordinates, size, brightness, twinkle and a scattered start for the gather-in.
    const n = particleCount(size, dim);
    const rand = rng(tone === 'younger' ? 7 : tone === 'older' ? 11 : 13);
    const P = {
      lon: new Float32Array(n), sinLat: new Float32Array(n), cosLat: new Float32Array(n), r: new Float32Array(n),
      w: new Float32Array(n), rad: new Float32Array(n), alpha: new Float32Array(n), tw: new Float32Array(n),
      twAmp: new Float32Array(n), ph: new Float32Array(n), hue: new Uint8Array(n), soft: new Uint8Array(n),
      sx: new Float32Array(n), sy: new Float32Array(n), delay: new Float32Array(n),
    };
    for (let i = 0; i < n; i++) {
      const shell = rand() < ORB.shellShare;
      const lat = Math.asin(2 * rand() - 1); // uniform on the sphere
      P.lon[i] = rand() * Math.PI * 2;
      P.sinLat[i] = Math.sin(lat);
      P.cosLat[i] = Math.cos(lat);
      P.r[i] = shell ? 0.93 + 0.07 * rand() : 0.25 + 0.65 * Math.sqrt(rand());
      P.w[i] = ORB.spin * (0.75 + 0.5 * rand()) * (rand() < 0.12 ? -0.6 : 1);
      const kind = rand();
      P.soft[i] = kind > 0.95 ? 1 : 0;
      P.rad[i] = (P.soft[i] ? 2.4 + 2.2 * rand() : kind < 0.62 ? 0.45 + 0.45 * rand() : 0.9 + 0.8 * rand()) * k;
      P.alpha[i] = (P.soft[i] ? 0.18 + 0.2 * rand() : 0.45 + 0.55 * rand()) * (shell ? 1 : 0.55) * light;
      P.hue[i] = kind > 0.9 ? 2 : rand() < 0.3 ? 1 : 0;
      P.tw[i] = 0.7 + 2.2 * rand();
      P.twAmp[i] = rand() < 0.35 ? 0.8 : 0.3;
      P.ph[i] = rand() * Math.PI * 2;
      const a = rand() * Math.PI * 2;
      const d = R * (0.2 + 1.5 * Math.sqrt(rand()));
      P.sx[i] = cx + d * Math.cos(a);
      P.sy[i] = cy + d * Math.sin(a);
      P.delay[i] = rand() * ORB.entry.maxDelay;
    }
    const ct = Math.cos(ORB.tilt);
    const st = Math.sin(ORB.tilt);
    const fly = ORB.entry.duration - ORB.entry.maxDelay;
    const settled = ORB.entry.duration + 0.1;

    function draw(t: number) {
      const c = ctx!;
      c.setTransform(dpr, 0, 0, dpr, 0, 0);
      c.globalCompositeOperation = 'source-over';
      c.clearRect(0, 0, W, W);
      const charge = 0.35 + 0.65 * easeOutCubic(t / ORB.entry.duration);
      c.globalAlpha = charge * (0.9 + 0.1 * Math.sin(t * 0.6));
      c.drawImage(glow, 0, 0, W, W);
      c.globalCompositeOperation = 'lighter';
      const breath = R * (1 + ORB.breathe.amp * Math.sin(t * ORB.breathe.speed));
      for (let i = 0; i < n; i++) {
        const e = easeOutCubic((t - P.delay[i]) / fly);
        if (e <= 0) continue;
        const phi = P.lon[i] + P.w[i] * t;
        const r = P.r[i];
        const X = r * P.cosLat[i] * Math.cos(phi);
        const Y = r * P.sinLat[i];
        const Z = r * P.cosLat[i] * Math.sin(phi);
        const Y2 = Y * ct - Z * st;
        const Z2 = Y * st + Z * ct;
        const hx = cx + X * breath;
        const hy = cy + Y2 * breath;
        const x = P.sx[i] + (hx - P.sx[i]) * e;
        const y = P.sy[i] + (hy - P.sy[i]) * e;
        const depth = (Z2 + 1) / 2; // 1 nearest the viewer
        const rim = X * X + Y2 * Y2; // projected radius², brighter toward the edge
        const twinkle = 1 - P.twAmp[i] * (0.5 - 0.5 * Math.sin(P.ph[i] + t * P.tw[i]));
        c.globalAlpha = Math.min(1, P.alpha[i] * twinkle * (0.35 + 0.65 * depth) * (0.45 + 0.55 * rim) * e);
        const s = P.rad[i] * (P.soft[i] ? 2 : 2.8) * (0.75 + 0.5 * depth);
        c.drawImage(sprites[P.hue[i]][P.soft[i]], x - s / 2, y - s / 2, s, s);
      }
      c.globalAlpha = 1;
    }

    if (reduced || still) {
      draw(settled);
      return;
    }

    let raf = 0;
    let running = false;
    let last = 0;
    let t = gather ? 0 : settled;
    let woke = t;
    let onScreen = false;
    const tick = (now: number) => {
      const dt = Math.min(0.05, (now - last) / 1000);
      last = now;
      t += dt;
      draw(t);
      if (t - woke > ORB.idleSeconds) { stop(); return; }
      raf = requestAnimationFrame(tick);
    };
    function start() {
      if (running) return;
      running = true;
      woke = t;
      last = performance.now();
      raf = requestAnimationFrame(tick);
    }
    function stop() {
      running = false;
      cancelAnimationFrame(raf);
    }
    const sync = () => (onScreen && !document.hidden && activeRef.current ? start() : stop());
    syncRef.current = sync;
    draw(t); // a first frame before the loop starts, so the orb is never blank
    const io = new IntersectionObserver(([entry]) => { onScreen = entry.isIntersecting; sync(); });
    io.observe(box);
    document.addEventListener('visibilitychange', sync);
    const wake = () => { woke = t; sync(); };
    box.addEventListener('pointerenter', wake);
    box.addEventListener('pointerdown', wake);
    return () => {
      stop();
      syncRef.current = () => {};
      io.disconnect();
      document.removeEventListener('visibilitychange', sync);
      box.removeEventListener('pointerenter', wake);
      box.removeEventListener('pointerdown', wake);
    };
  }, [size, tone, dim, still, gather]);

  useEffect(() => {
    activeRef.current = active;
    syncRef.current();
  }, [active]);

  const over = size * ORB.pad;
  return <div ref={boxRef} className={className} style={{ position: 'relative', width: size, height: size, flexShrink: 0, display: 'grid', placeItems: 'center' }}>
    <canvas ref={canvasRef} aria-hidden="true"
      style={{ position: 'absolute', left: -over, top: -over, width: size + 2 * over, height: size + 2 * over, pointerEvents: 'none' }} />
    {children != null && <div style={{ position: 'relative', display: 'flex', flexDirection: 'column', alignItems: 'center', textAlign: 'center' }}>{children}</div>}
  </div>;
}

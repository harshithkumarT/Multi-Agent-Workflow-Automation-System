"use client";

import { useEffect, useRef } from "react";

const NODES = 28;
const FRAME_MS = 1000 / 30;
const TAU = Math.PI * 2;

interface NetworkNode {
  /** Resting place, as a fraction of the area. */
  x: number;
  y: number;
  phase: number;
  /** 0 (far, faint) to 1 (near). */
  depth: number;
  links: number[];
}

/** The same network on every visit: a low-discrepancy scatter, each node tied to its neighbours. */
const NETWORK: NetworkNode[] = (() => {
  const nodes = Array.from({ length: NODES }, (_, i) => ({
    x: -0.05 + 1.1 * (((i + 1) * 0.7549) % 1), // reaches past both edges
    y: 0.2 + 0.8 * ((0.5 + (i + 1) * 0.5698) % 1),
    phase: (i * 2.4) % TAU,
    depth: ((i * 7) % 10) / 9,
    links: [] as number[],
  }));
  nodes.forEach((node, i) => {
    node.links = nodes
      .map((other, j) => ({
        j,
        // Height counts double, so the lines run mostly across the page.
        distance: Math.hypot(other.x - node.x, (other.y - node.y) * 2),
      }))
      .filter(({ j }) => j !== i)
      .sort((a, b) => a.distance - b.distance)
      .slice(0, 4)
      .map(({ j }) => j)
      .filter((j) => j > i || !nodes[j].links.includes(i));
  });
  return nodes;
})();

function draw(context: CanvasRenderingContext2D, width: number, height: number, seconds: number) {
  context.clearRect(0, 0, width, height);
  const at = (node: NetworkNode) => ({
    x: node.x * width + Math.sin(seconds * 0.16 + node.phase) * 16,
    y: node.y * height + Math.cos(seconds * 0.12 + node.phase * 1.7) * 12,
  });

  context.lineWidth = 1;
  for (const node of NETWORK) {
    const from = at(node);
    for (const link of node.links) {
      const to = at(NETWORK[link]);
      const bend = (to.x - from.x) / 2;
      context.strokeStyle = `rgba(70, 150, 155, ${0.09 + 0.13 * node.depth * node.y})`;
      context.beginPath();
      context.moveTo(from.x, from.y);
      context.bezierCurveTo(from.x + bend, from.y - 36, to.x - bend, to.y + 36, to.x, to.y);
      context.stroke();
    }
  }

  for (const node of NETWORK) {
    const { x, y } = at(node);
    const pulse = 0.8 + 0.2 * Math.sin(seconds * 0.5 + node.phase);
    const strength = (0.16 + 0.26 * node.depth) * pulse;
    const radius = 6 + 4 * node.depth;
    const halo = context.createRadialGradient(x, y, 0, x, y, radius * 3.5);
    halo.addColorStop(0, `rgba(45, 130, 140, ${strength * 0.6})`);
    halo.addColorStop(1, "rgba(45, 130, 140, 0)");
    context.fillStyle = halo;
    context.fillRect(x - radius * 4, y - radius * 4, radius * 8, radius * 8);
    context.fillStyle = `rgba(58, 140, 150, ${strength})`;
    context.beginPath();
    context.ellipse(x, y, radius * 0.8, radius, 0, 0, TAU);
    context.fill();
  }
}

/** A decorative network that drifts slowly; still under reduced motion, stopped when unseen. */
export default function NetworkBackground() {
  const ref = useRef<HTMLCanvasElement>(null);

  useEffect(() => {
    const canvas = ref.current;
    const context = canvas?.getContext("2d");
    if (!canvas || !context) return;

    const reduced = window.matchMedia("(prefers-reduced-motion: reduce)");
    let frame = 0;
    let last = 0;
    let elapsed = 0; // stops with the animation, so it resumes where it was
    let onScreen = true;

    const paint = () => draw(context, canvas.clientWidth, canvas.clientHeight, elapsed / 1000);

    const tick = (now: number) => {
      frame = requestAnimationFrame(tick);
      if (now - last < FRAME_MS) return;
      elapsed += Math.min(now - last, 100);
      last = now;
      paint();
    };
    const update = () => {
      cancelAnimationFrame(frame);
      frame = 0;
      if (reduced.matches) paint();
      else if (onScreen && !document.hidden) frame = requestAnimationFrame(tick);
    };

    const resize = new ResizeObserver(() => {
      const ratio = Math.min(window.devicePixelRatio, 2);
      canvas.width = Math.round(canvas.clientWidth * ratio);
      canvas.height = Math.round(canvas.clientHeight * ratio);
      context.setTransform(ratio, 0, 0, ratio, 0, 0);
      paint();
    });
    const visibility = new IntersectionObserver(([entry]) => {
      onScreen = entry.isIntersecting;
      update();
    });

    resize.observe(canvas);
    visibility.observe(canvas);
    reduced.addEventListener("change", update);
    document.addEventListener("visibilitychange", update);
    update();
    return () => {
      cancelAnimationFrame(frame);
      resize.disconnect();
      visibility.disconnect();
      reduced.removeEventListener("change", update);
      document.removeEventListener("visibilitychange", update);
    };
  }, []);

  return <canvas ref={ref} aria-hidden="true" className="absolute inset-0 size-full" />;
}

import type { Metadata } from "next";
import Link from "next/link";
import NetworkBackground from "@/components/home/NetworkBackground";

export const metadata: Metadata = {
  title: "AgentFlow · Agents do the work. You approve every send.",
};

const FEATURES = [
  {
    title: "Plans and researches",
    text: "One agent breaks your request into steps. Another searches the web, and a reviewer checks the findings before anything is drafted.",
  },
  {
    title: "Waits for your approval",
    text: "Read the full draft, then approve it, ask for changes or reject it. The email goes only to the address you gave.",
  },
  {
    title: "Shows its work",
    text: "Follow every step live as it happens, and see the tokens used and the cost of each task.",
  },
];

// Signed-in visitors never see this page: proxy.ts sends them to /tasks.
export default function HomePage() {
  return (
    <div className="flex flex-1 flex-col bg-(--home)">
      <header className="flex min-h-18 items-center justify-between gap-4 bg-(--home-bar) px-5 sm:px-8">
        <Link href="/" className="inline-flex min-h-10 items-center text-xl font-bold tracking-tight text-white">
          AgentFlow
        </Link>
        <nav aria-label="Main" className="flex items-center gap-1 sm:gap-4">
          <Link href="/login" className="btn font-semibold text-white hover:text-accent">
            Sign in
          </Link>
          <Link href="/register" className="btn btn-light">
            Get started
          </Link>
        </nav>
      </header>

      <section className="relative isolate flex min-h-[min(46rem,calc(100dvh-4.5rem))] flex-col items-center justify-center overflow-hidden px-5 py-24 text-center">
        <div className="absolute inset-0 -z-10">
          <NetworkBackground />
        </div>
        <h1 className="text-[clamp(2.75rem,1rem+5vw,6.75rem)] leading-[1.08] font-extrabold tracking-[-0.035em] text-balance text-white">
          <span className="rise block">Agents do the work.</span>
          <span className="rise block text-accent [--i:1]">You approve every send.</span>
        </h1>
        <p className="rise mt-8 max-w-[56rem] text-[clamp(1.125rem,1rem+0.6vw,1.625rem)] leading-relaxed text-balance text-[#d5d9dc] [--i:2]">
          Describe a task in plain words. Agents plan it, research it, review the findings and draft
          the email. You watch each step live, and nothing is sent until you approve it.
        </p>
      </section>

      <section aria-label="What it does" className="border-t border-white/10 px-5 py-20 sm:px-8">
        <ul className="mx-auto grid max-w-[72rem] gap-10 md:grid-cols-3 md:gap-14">
          {FEATURES.map((feature) => (
            <li key={feature.title}>
              <h2 className="text-lg font-semibold text-white">{feature.title}</h2>
              <p className="mt-2 text-muted">{feature.text}</p>
            </li>
          ))}
        </ul>
        <div className="mt-20 text-center">
          <h2 className="text-3xl font-bold tracking-tight text-balance text-white">
            Give the agents their first task.
          </h2>
          <Link href="/register" className="btn btn-light mt-7 min-h-12 px-6 text-base">
            Get started
          </Link>
        </div>
      </section>

      <footer className="mt-auto flex flex-wrap justify-between gap-x-6 gap-y-1 border-t border-white/10 px-5 py-6 text-sm text-muted sm:px-8">
        <p>AgentFlow</p>
        <p>Multi-agent workflow automation</p>
      </footer>
    </div>
  );
}

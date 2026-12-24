import Link from "next/link";

export default function AuthLayout({ children }: LayoutProps<"/">) {
  return (
    <div className="mx-auto w-full max-w-[34rem] px-5 pt-[clamp(2rem,7vh,5rem)] pb-16">
      <p className="rise text-center">
        <Link
          href="/"
          className="text-[clamp(2.75rem,2rem+3.5vw,3.75rem)] leading-tight font-bold tracking-tight text-[#cfcfcf]"
        >
          AgentFlow
        </Link>
      </p>
      <div className="mt-5">{children}</div>
    </div>
  );
}

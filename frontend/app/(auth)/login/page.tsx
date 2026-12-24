import type { Metadata } from "next";
import AuthForm from "@/components/auth/AuthForm";
import { AuthSwap } from "@/components/auth/AuthUi";

export const metadata: Metadata = { title: "Sign in · AgentFlow" };

export default function LoginPage() {
  return (
    <AuthSwap>
      <AuthForm mode="login" />
    </AuthSwap>
  );
}

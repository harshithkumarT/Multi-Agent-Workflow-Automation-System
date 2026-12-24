import type { Metadata } from "next";
import AuthForm from "@/components/auth/AuthForm";
import { AuthSwap } from "@/components/auth/AuthUi";

export const metadata: Metadata = { title: "Create account · AgentFlow" };

export default function RegisterPage() {
  return (
    <AuthSwap>
      <AuthForm mode="register" />
    </AuthSwap>
  );
}

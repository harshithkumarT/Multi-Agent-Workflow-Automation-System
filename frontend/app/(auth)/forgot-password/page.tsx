import type { Metadata } from "next";
import { AuthSwap } from "@/components/auth/AuthUi";
import ForgotPasswordForm from "@/components/auth/ForgotPasswordForm";

export const metadata: Metadata = { title: "Reset your password · AgentFlow" };

export default function ForgotPasswordPage() {
  return (
    <AuthSwap>
      <ForgotPasswordForm />
    </AuthSwap>
  );
}

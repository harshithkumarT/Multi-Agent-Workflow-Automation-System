import type { Metadata } from "next";
import { AuthSwap } from "@/components/auth/AuthUi";
import ResetPasswordForm from "@/components/auth/ResetPasswordForm";

export const metadata: Metadata = {
  title: "Choose a new password · AgentFlow",
  // The token arrives in the URL; never pass it on.
  referrer: "no-referrer",
};

export default function ResetPasswordPage() {
  return (
    <AuthSwap>
      <ResetPasswordForm />
    </AuthSwap>
  );
}

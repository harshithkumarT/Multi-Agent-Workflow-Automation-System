import type { Metadata } from "next";
import ChangePasswordForm from "@/components/auth/ChangePasswordForm";

export const metadata: Metadata = { title: "Account · AgentFlow" };

export default function AccountPage() {
  return (
    <div className="page">
      <h1 className="title">Account</h1>
      <h2 id="change-password" className="mt-10 text-lg font-semibold tracking-tight">
        Change password
      </h2>
      <ChangePasswordForm />
    </div>
  );
}

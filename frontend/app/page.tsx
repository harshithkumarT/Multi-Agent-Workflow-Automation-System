"use client";

import { useEffect, useState } from "react";

interface HealthResponse {
  status: string;
  message: string;
}

export default function Home() {
  const [backendStatus, setBackendStatus] =
    useState<HealthResponse | null>(null);

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    // Call the FastAPI backend when the page loads
    async function checkBackend() {
      try {
        const apiUrl = process.env.NEXT_PUBLIC_API_URL;

        const response = await fetch(`${apiUrl}/health`);

        if (!response.ok) {
          throw new Error("Backend request failed");
        }

        const data: HealthResponse = await response.json();

        setBackendStatus(data);
      } catch (err) {
        setError(
          err instanceof Error ? err.message : "Something went wrong"
        );
      } finally {
        setLoading(false);
      }
    }

    checkBackend();
  }, []);

  return (
    <main className="min-h-screen flex flex-col items-center justify-center gap-4">
      <h1 className="text-3xl font-bold">
        Multi-Agent Workflow Automation System
      </h1>

      <h2 className="text-xl font-semibold">
        Backend Connection Status
      </h2>

      {loading && <p>Connecting to backend...</p>}

      {error && (
        <p className="text-red-500">
          Connection failed: {error}
        </p>
      )}

      {backendStatus && (
        <div className="rounded-lg border p-5 text-center">
          <p className="text-green-600 font-bold">
            {backendStatus.status.toUpperCase()}
          </p>

          <p>{backendStatus.message}</p>
        </div>
      )}
    </main>
  );
}
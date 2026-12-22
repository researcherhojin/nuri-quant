"use client";

import { useState } from "react";
import { Card, CardContent } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { LOGIN } from "@/lib/strings";

export default function LoginPage() {
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    setLoading(true);
    setError("");

    try {
      const res = await fetch("/api/auth", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password }),
      });

      if (res.ok) {
        // 문서를 새로 연다. 로그인 전에 사이드바가 prefetch 한 "/" 는 "/login" 리다이렉트로
        // 클라이언트 캐시에 남아 있어, router.replace("/") 는 요청 없이 이 화면에 머문다.
        window.location.replace("/");
      } else if (res.status === 429) {
        setError(LOGIN.ERROR_RATE_LIMITED);
      } else if (res.status === 401) {
        setError(LOGIN.ERROR_INVALID_PASSWORD);
      } else {
        setError(LOGIN.ERROR_FAILED);
      }
    } catch {
      setError(LOGIN.ERROR_NETWORK);
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="min-h-screen flex items-center justify-center bg-background">
      <Card className="bg-card border-border w-full max-w-sm">
        <CardContent className="pt-8 pb-6">
          <div className="text-center mb-6">
            <h1 className="text-xl font-bold text-emerald-400">Nuri-Quant</h1>
            <p className="text-xs text-muted-foreground mt-1">{LOGIN.SUBTITLE}</p>
          </div>
          <form onSubmit={handleSubmit} className="space-y-4">
            <input
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder={LOGIN.PASSWORD_PLACEHOLDER}
              autoFocus
              className="w-full px-3 py-2 bg-muted border border-input rounded-lg text-sm
                         text-foreground placeholder-zinc-500 focus:outline-none focus:border-zinc-500"
            />
            {error && <p className="text-xs text-red-400 break-keep">{error}</p>}
            <Button
              type="submit"
              disabled={loading || !password}
              className="w-full bg-emerald-600 hover:bg-emerald-700"
            >
              {loading ? LOGIN.SUBMITTING : LOGIN.SUBMIT}
            </Button>
          </form>
        </CardContent>
      </Card>
    </div>
  );
}

"use client";

import { useEffect, useState } from "react";
import { usePathname } from "next/navigation";

interface StreamData {
  timestamp?: number;
  regime?: string;
  confidence?: number;
  vix?: number;
  fear_greed?: number;
  macro_score?: number;
  open_positions?: number;
}

/**
 * SSE 스트림 훅 — /api/stream에서 30초마다 상태 수신.
 *
 * URL 은 반드시 상대 경로. API_BASE 를 앞에 붙이면 브라우저가 그 주소를 직접
 * 때리는데, API_BASE 는 NEXT_PUBLIC_API_URL 이 빌드 시점에 인라인된 서버 기준
 * 주소(localhost / 사설 IP)라 브라우저에서는 자기 자신을 가리켜 연결이 죽는다.
 * 상대 경로여야 next.config rewrites 프록시를 탄다.
 * Test: src/__tests__/lib/client-absolute-url-guard.test.ts
 *
 * /login 에서는 연결하지 않는다. 인증 전 요청은 401 을 받고, EventSource 는 401 뒤에
 * 재연결하지 않는다. 세션이 만료돼 /login 으로 돌아오면 연결을 닫고 값을 비운다.
 * effect 의존성은 pathname 이 아니라 onLogin 이다 — 일반 화면 이동에는 연결을 유지한다.
 * Test: src/__tests__/lib/use-stream.test.ts
 */
export function useStream(): StreamData | null {
  const [data, setData] = useState<StreamData | null>(null);
  const onLogin = usePathname() === "/login";

  useEffect(() => {
    if (onLogin) return;

    const es = new EventSource("/api/stream");

    es.onmessage = (event) => {
      try {
        setData(JSON.parse(event.data));
      } catch {
        // 파싱 실패 무시
      }
    };

    es.onerror = () => {
      // 자동 재연결 (EventSource 기본 동작)
    };

    return () => {
      es.close();
      setData(null);
    };
  }, [onLogin]);

  return data;
}

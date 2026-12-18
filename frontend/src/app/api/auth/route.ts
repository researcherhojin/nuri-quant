import { NextResponse } from "next/server";
import {
  AUTH_TOKEN_MAX_AGE_SECONDS,
  createAuthToken,
  isHttpsRequest,
  timingSafeEqual,
} from "@/lib/auth-token";
import { isPlainObject, isString, type JsonValue } from "@/lib/types";

const RATE_LIMIT_MAX_ATTEMPTS = 5;

const RATE_LIMIT_WINDOW_MS = 15 * 60 * 1000;

// 한도는 프로세스 전역이다. route handler 는 검증 가능한 접속 주소를 받지 못하므로
// 요청 값을 키로 쓰지 않는다.
// 한도에 걸린 시도는 기록하지 않아 길이가 RATE_LIMIT_MAX_ATTEMPTS 를 넘지 않는다.
let recentAttempts: number[] = [];

function isRateLimited(now: number): boolean {
  const cutoff = now - RATE_LIMIT_WINDOW_MS;
  recentAttempts = recentAttempts.filter((ts) => ts > cutoff);

  if (recentAttempts.length >= RATE_LIMIT_MAX_ATTEMPTS) return true;

  recentAttempts.push(now);

  return false;
}

export async function POST(request: Request) {
  if (isRateLimited(Date.now())) {
    return NextResponse.json({ error: "Too many login attempts" }, { status: 429 });
  }

  let body: JsonValue;

  try {
    body = await request.json();
  } catch {
    return NextResponse.json({ error: "Invalid request body" }, { status: 400 });
  }

  if (!isPlainObject(body) || !isString(body.password)) {
    return NextResponse.json({ error: "Invalid request body" }, { status: 400 });
  }

  const { password } = body;
  const expected = process.env.DASHBOARD_PASSWORD;

  if (!expected) {
    return NextResponse.json({ error: "Auth not configured" }, { status: 401 });
  }

  // Constant-time password comparison to avoid leaking timing.
  if (!timingSafeEqual(password, expected)) {
    return NextResponse.json({ error: "Invalid password" }, { status: 401 });
  }

  // 발급 시각을 서명한 토큰을 저장한다. 만료는 proxy 가 같은 기간으로 다시 검사한다.
  const token = await createAuthToken(expected);
  const response = NextResponse.json({ ok: true });
  response.cookies.set("nuri-auth", token, {
    httpOnly: true,
    secure: isHttpsRequest(request),
    sameSite: "strict",
    maxAge: AUTH_TOKEN_MAX_AGE_SECONDS,
    path: "/",
  });

  return response;
}

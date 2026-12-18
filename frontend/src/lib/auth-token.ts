/**
 * 대시보드 로그인 쿠키 — 발급 시각을 서명한 토큰과 상수 시간 비교.
 *
 * 형식: `v2.<발급 시각, epoch ms 13자리>.<HMAC-SHA256, hex 64자리>`
 *
 * - 만료: 서버가 발급 시각을 검사한다. 브라우저 maxAge 와 같은 상수를 쓰며 자동 연장은 없다.
 * - 서명 키: PBKDF2(DASHBOARD_PASSWORD, salt = 고정 라벨 + AUTH_SECRET). 둘 중 하나만 바뀌어도
 *   이전 쿠키가 모두 무효가 된다.
 * - 느린 유도를 쓰는 이유: 비밀번호를 빠른 해시에 바로 넣으면 유출된 쿠키로 비밀번호를 싸게
 *   추측할 수 있다 (CodeQL js/insufficient-password-hash).
 * - AUTH_SECRET 이 있으면 쿠키만으로는 추측을 검증할 수 없다. 없으면 검증할 수 있고, PBKDF2 는
 *   그 비용을 올릴 뿐이라 약한 비밀번호를 지켜 주지 못한다.
 */

/** 로그인 유지 기간 7일 — 쿠키 maxAge 와 서버 만료 검사가 함께 쓴다. */
export const AUTH_TOKEN_MAX_AGE_SECONDS = 60 * 60 * 24 * 7;

/**
 * 로그인 쿠키에 Secure 를 붙일지 — 요청이 https 로 들어왔는지로 정한다.
 *
 * 브라우저는 localhost 가 아닌 http 주소에서 받은 Secure 쿠키를 버린다. 그래서 NODE_ENV 로
 * 정하면 plain http 로 띄운 production 서버에서 로그인이 유지되지 않는다 (#2221).
 * TLS 를 끝내는 proxy 뒤라면 첫 번째 `X-Forwarded-Proto` 값을 본다. 이 헤더는 요청한 쪽만
 * 조작할 수 있어서, 위조해도 자기 쿠키의 Secure 만 바뀐다.
 */
export function isHttpsRequest(request: Request): boolean {
  const forwarded = request.headers.get("x-forwarded-proto")?.split(",")[0]?.trim().toLowerCase();

  return forwarded === "https" || new URL(request.url).protocol === "https:";
}

// OWASP Password Storage Cheat Sheet 의 PBKDF2-HMAC-SHA256 권장값.
const PBKDF2_ITERATIONS = 600_000;

// 자릿수를 고정해 서명 입력의 표현이 하나뿐이고, 긴 값은 서명 계산 전에 걸러진다.
const TOKEN_PATTERN = /^v2\.(\d{13})\.([0-9a-f]{64})$/;

const encoder = new TextEncoder();

interface CachedKey {
  password: string;
  secret: string;
  key: Promise<CryptoKey>;
}

// 키 유도는 일부러 느리므로 요청마다 하지 않고 프로세스에서 한 번만 한다.
let cachedKey: CachedKey | undefined;

async function deriveSigningKey(password: string, secret: string): Promise<CryptoKey> {
  const material = await crypto.subtle.importKey("raw", encoder.encode(password), "PBKDF2", false, [
    "deriveKey",
  ]);

  return crypto.subtle.deriveKey(
    {
      name: "PBKDF2",
      hash: "SHA-256",
      salt: encoder.encode(`nuri-auth-key:v2:${secret}`),
      iterations: PBKDF2_ITERATIONS,
    },
    material,
    { name: "HMAC", hash: "SHA-256", length: 256 },
    false,
    ["sign"],
  );
}

function getSigningKey(password: string): Promise<CryptoKey> {
  const secret = process.env.AUTH_SECRET || "";

  if (cachedKey?.password !== password || cachedKey.secret !== secret) {
    cachedKey = { password, secret, key: deriveSigningKey(password, secret) };
  }

  return cachedKey.key;
}

async function sign(issuedAt: string, password: string): Promise<string> {
  const signature = await crypto.subtle.sign(
    "HMAC",
    await getSigningKey(password),
    encoder.encode(`v2.${issuedAt}`),
  );

  return Array.from(new Uint8Array(signature))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

/** 현재 시각으로 로그인 토큰을 발급한다. */
export async function createAuthToken(password: string): Promise<string> {
  const issuedAt = String(Date.now());

  return `v2.${issuedAt}.${await sign(issuedAt, password)}`;
}

/** 형식·서명·나이를 모두 검사한다. 형식이 틀리거나 발급 시각이 미래인 값도 예외 없이 false 다. */
export async function verifyAuthToken(token: string, password: string): Promise<boolean> {
  const match = TOKEN_PATTERN.exec(token);

  if (!match) return false;

  const [, issuedAt, signature] = match;

  if (!timingSafeEqual(signature, await sign(issuedAt, password))) return false;

  const age = Date.now() - Number(issuedAt);

  return age >= 0 && age < AUTH_TOKEN_MAX_AGE_SECONDS * 1000;
}

/**
 * Constant-time string equality. Compares byte-by-byte with fixed timing
 * to prevent timing attacks. Returns false on length mismatch.
 */
export function timingSafeEqual(a: string, b: string): boolean {
  const ab = encoder.encode(a);
  const bb = encoder.encode(b);

  if (ab.length !== bb.length) return false;
  let result = 0;

  for (let i = 0; i < ab.length; i++) {
    result |= ab[i] ^ bb[i];
  }

  return result === 0;
}

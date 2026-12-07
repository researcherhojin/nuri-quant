#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════
# Nuri-Quant Pre-Deploy Check
# 배포 전 필수 검증: config, DB, API, 의존성
# ═══════════════════════════════════════════════════════
set -euo pipefail

# Source shared helpers (colors, PYTHON, REPO_ROOT cd, pass/fail/warn counters).
# shellcheck source=scripts/_common.sh
# (sourced via $(dirname "$0")/../_common.sh — moved to subdir)
source "$(dirname "$0")/../_common.sh"

banner "Nuri-Quant Pre-Deploy Check"
echo ""

# ── 1. Config 파일 검증 ──
# `if … then … else …` 대신 `A && B || C`는 B의 exit code가 0이 아니면 C도 실행됨 (SC2015). 여기서는
# `pass`/`fail`이 항상 0을 반환하므로 실제 버그는 없지만 가독성 + shellcheck 친화적으로 if문으로 교체.
echo "📋 Config files..."
for cfg in config/portfolio.yaml config/alerts.yaml config/rules.yaml; do
    if [ -f "$cfg" ]; then pass "$(basename "$cfg")"; else fail "$(basename "$cfg") missing"; fi
done
if [ -f .env ] || [ -f .env.local ]; then pass ".env exists"; else warn ".env not found (using defaults)"; fi

# ── 2. Python 환경 ──
echo ""
echo "🐍 Python environment..."
if [ -f "$PYTHON" ]; then
    pass "venv exists ($PYTHON)"
else
    fail "venv not found (run: make setup)"
fi

if $PYTHON -c "import nuri.core.db" 2>/dev/null; then
    pass "nuri package importable"
else
    fail "nuri package import failed"
fi

if $PYTHON -c "import talib" 2>/dev/null; then
    pass "TA-Lib available"
else
    warn "TA-Lib not installed (pandas fallback will be used)"
fi

# ── 3. DB 검증 ──
echo ""
echo "💾 Database..."
DB_PATH="data/portfolio.db"
if [ -f "$DB_PATH" ]; then
    pass "portfolio.db exists"
    TABLE_COUNT=$($PYTHON -c "
from nuri.core.db import get_connection
conn = get_connection()
tables = conn.execute(\"SELECT COUNT(*) FROM sqlite_master WHERE type='table'\").fetchone()[0]
conn.close()
print(tables)
" 2>/dev/null || echo "0")
    if [ "$TABLE_COUNT" -ge 10 ]; then
        pass "DB has $TABLE_COUNT tables"
    else
        warn "DB has only $TABLE_COUNT tables (expected 10+)"
    fi
else
    fail "portfolio.db not found (run: make setup)"
fi

# ── 4. Gate 상태 ──
echo ""
echo "🚦 Pipeline gates..."
GATE_OUTPUT=$($PYTHON -m nuri.trading.engine.gate 2>&1 || true)
READY_COUNT=$(echo "$GATE_OUTPUT" | grep -c "READY" || true)
BLOCKED_COUNT=$(echo "$GATE_OUTPUT" | grep -c "BLOCKED" || true)
if [ "$BLOCKED_COUNT" -gt 0 ]; then
    warn "$READY_COUNT gates READY, $BLOCKED_COUNT BLOCKED"
else
    pass "All gates READY ($READY_COUNT phases)"
fi

# ── 5. Frontend 빌드 ──
echo ""
echo "🖥️  Frontend..."
if [ -f frontend/package.json ]; then
    if [ -d frontend/node_modules ]; then
        pass "node_modules installed"
    else
        warn "node_modules missing (run: cd frontend && npm ci)"
    fi
    if cd frontend && npx tsc --noEmit 2>/dev/null; then
        pass "TypeScript check passed"
    else
        warn "TypeScript errors found"
    fi
    cd ..
else
    fail "frontend/package.json not found"
fi

# ── 6. 디스크 용량 ──
echo ""
echo "💿 Disk space..."
AVAIL_MB=$(df -m . | tail -1 | awk '{print $4}')
if [ "$AVAIL_MB" -gt 1000 ]; then
    pass "Disk: ${AVAIL_MB}MB available"
else
    fail "Disk: only ${AVAIL_MB}MB available (need >1GB)"
fi

# ── 7. 스케줄러 프로세스 ──
echo ""
echo "⏰ Scheduler process..."
if pgrep -f "nuri.scheduler" >/dev/null 2>&1; then
    SCHED_PID=$(pgrep -f "nuri.scheduler" | head -1)
    pass "Scheduler running (PID: $SCHED_PID)"
else
    warn "Scheduler not running (start: python -m nuri.scheduler)"
fi

# ── 8. API 응답 ──
echo ""
echo "🌐 API health..."
_API_PORT="${API_PORT:-8001}"
_API_CODE=$(curl -s -o /dev/null -w "%{http_code}" "http://localhost:${_API_PORT}/api/health" 2>/dev/null || true)
if [ "$_API_CODE" = "200" ]; then
    pass "API responding (port ${_API_PORT})"
else
    warn "API not responding (start: make api)"
fi

# ── 9. 포트 충돌 ──
echo ""
echo "🔌 Port availability..."
for PORT in 8001 3000; do
    if lsof -i ":$PORT" -sTCP:LISTEN -t >/dev/null 2>&1; then
        PID=$(lsof -i ":$PORT" -sTCP:LISTEN -t 2>/dev/null | head -1)
        warn "Port $PORT in use (PID: $PID)"
    else
        pass "Port $PORT available"
    fi
done

# ── 결과 ──
echo ""
summary

if [ "$FAIL" -gt 0 ]; then
    echo -e "  ${RED}❌ Deploy BLOCKED — fix failures above${NC}"
    exit 1
else
    echo -e "  ${GREEN}✅ Deploy OK${NC}"
    exit 0
fi

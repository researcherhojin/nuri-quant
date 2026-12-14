"""프로세스 진입점 공통 로그 위생 설정 (#2190).

httpx 는 요청마다 INFO 로 `HTTP Request: <METHOD> <전체 URL>` 을 남긴다. 웹훅처럼
URL 경로에 자격 증명이 들어가는 요청이 있으므로, root 를 INFO 로 두는 장기 실행
프로세스(scheduler · API · Discord bot)에서는 이 줄이 로그 파일에 남지 않게 한다.
WARNING 이상(실제 연결 실패 등)은 그대로 보인다.
"""

from __future__ import annotations

import logging

# 요청 URL 을 INFO/DEBUG 로 기록하는 HTTP 클라이언트 로거
HTTP_CLIENT_LOGGERS = ("httpx", "httpcore")


def quiet_http_client_loggers() -> None:
    """HTTP 클라이언트 로거를 WARNING 으로 올려 요청 URL 이 INFO 로그에 남지 않게 한다."""
    for name in HTTP_CLIENT_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)

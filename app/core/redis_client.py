import hmac
import secrets
from contextlib import contextmanager
from typing import Generator

import redis
from redis import asyncio as aioredis

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger("app.redis")

_async_redis: aioredis.Redis | None = None
_sync_redis: redis.Redis | None = None


def get_async_redis() -> aioredis.Redis:
    global _async_redis
    if _async_redis is None:
        _async_redis = aioredis.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=3,
            socket_timeout=3,
        )
    return _async_redis


def get_sync_redis() -> redis.Redis:
    global _sync_redis
    if _sync_redis is None:
        _sync_redis = redis.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=3,
            socket_timeout=3,
        )
    return _sync_redis


async def close_async_redis() -> None:
    global _async_redis
    if _async_redis is not None:
        await _async_redis.aclose()
        _async_redis = None


async def check_redis_health() -> bool:
    try:
        return bool(await get_async_redis().ping())
    except Exception:
        return False


# --- JWT Blacklist (instant logout / force-logout) ---
async def blacklist_token(jti: str, ttl_seconds: int) -> None:
    if ttl_seconds <= 0:
        return
    try:
        await get_async_redis().setex(f"auth:blacklist:{jti}", ttl_seconds, "1")
    except Exception as exc:
        logger.warning(f"Redis blacklist write failed (DB token_version remains active): {exc}")


def blacklist_token_sync(jti: str, ttl_seconds: int) -> None:
    if ttl_seconds <= 0:
        return
    try:
        get_sync_redis().setex(f"auth:blacklist:{jti}", ttl_seconds, "1")
    except Exception as exc:
        logger.warning(f"Redis sync blacklist write failed: {exc}")


async def is_token_blacklisted(jti: str) -> bool:
    try:
        return bool(await get_async_redis().exists(f"auth:blacklist:{jti}"))
    except Exception as exc:
        logger.warning(f"Redis blacklist read unavailable; falling back to token_version: {exc}")
        return False


# --- Hashed Single-Use OTP Storage (Borrower Loan_ID / Reset Flows) ---
async def store_otp_hash(scope: str, identifier: str, otp_hash: str, ttl_seconds: int | None = None) -> None:
    ttl = ttl_seconds or settings.OTP_EXPIRE_SECONDS
    client = get_async_redis()
    pipe = client.pipeline()
    pipe.setex(f"otp:{scope}:{identifier}:hash", ttl, otp_hash)
    pipe.setex(f"otp:{scope}:{identifier}:attempts", ttl, "0")
    await pipe.execute()


async def verify_and_consume_otp_hash(
    scope: str,
    identifier: str,
    candidate_hash: str,
    max_attempts: int = 5,
) -> bool:
    client = get_async_redis()
    hash_key = f"otp:{scope}:{identifier}:hash"
    attempts_key = f"otp:{scope}:{identifier}:attempts"

    stored = await client.get(hash_key)
    if not stored:
        return False

    attempts = await client.incr(attempts_key)
    if attempts > max_attempts:
        await client.delete(hash_key, attempts_key)
        return False

    if hmac.compare_digest(stored, candidate_hash):
        await client.delete(hash_key, attempts_key)
        return True
    return False


# --- Rate Limiter ---
async def check_rate_limit(key: str, max_requests: int, window_seconds: int) -> tuple[bool, int, int]:
    """Returns (allowed, remaining, retry_after_seconds)."""
    redis_key = f"rl:{key}"
    try:
        client = get_async_redis()
        current = await client.incr(redis_key)
        if current == 1:
            await client.expire(redis_key, window_seconds)
        ttl = await client.ttl(redis_key)
        allowed = current <= max_requests
        remaining = max(0, max_requests - current)
        return allowed, remaining, max(0, ttl)
    except Exception as exc:
        logger.warning(f"Redis rate-limit check bypassed due to connection error: {exc}")
        return True, max_requests, 0


# --- Distributed Lock (for Celery idempotent batch tasks) ---
@contextmanager
def sync_distributed_lock(lock_name: str, ttl_seconds: int = 300) -> Generator[bool, None, None]:
    client = get_sync_redis()
    key = f"lock:{lock_name}"
    token = secrets.token_hex(16)
    acquired = bool(client.set(key, token, nx=True, ex=ttl_seconds))
    try:
        yield acquired
    finally:
        if acquired:
            release_script = """
            if redis.call("get", KEYS[1]) == ARGV[1] then
                return redis.call("del", KEYS[1])
            else
                return 0
            end
            """
            try:
                client.eval(release_script, 1, key, token)
            except Exception:
                pass
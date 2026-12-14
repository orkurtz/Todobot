"""Tiny TTL key/value store for short-lived agent state (pending actions, list choices, working set).

Uses Redis when the app has a reachable client, otherwise an in-memory dict with explicit expiry
(state is lost on restart - acceptable with a single worker).
"""
import json
import time

_mem = {}  # key -> (expires_at, json string)


def _redis():
    try:
        from .. import app as app_module
        return getattr(app_module, "redis_client", None)
    except Exception:
        return None


def put(key: str, value, ttl: int):
    raw = json.dumps(value, ensure_ascii=False)
    r = _redis()
    if r is not None:
        try:
            r.setex(key, ttl, raw)
            return
        except Exception as e:
            print(f"⚠️ state_store redis put failed, using memory: {e}")
    _mem[key] = (time.time() + ttl, raw)


def get(key: str):
    r = _redis()
    if r is not None:
        try:
            raw = r.get(key)
            if raw is not None:
                return json.loads(raw.decode() if isinstance(raw, bytes) else raw)
        except Exception as e:
            print(f"⚠️ state_store redis get failed, using memory: {e}")
    item = _mem.get(key)
    if not item:
        return None
    if item[0] <= time.time():
        _mem.pop(key, None)
        return None
    return json.loads(item[1])


def delete(key: str):
    _mem.pop(key, None)
    r = _redis()
    if r is not None:
        try:
            r.delete(key)
        except Exception:
            pass

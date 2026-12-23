"""Secure cache manager with integrity validation."""
import hashlib
import json
import math
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


class CacheManager:
    """Secure cache manager with fingerprint validation."""

    VERSION = "2.0.0"

    def __init__(self, cache_dir: Path):
        """Initialize cache manager."""
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

        # Set directory permissions to 0700 (owner only)
        os.chmod(self.cache_dir, 0o700)

    def _validate_key(self, key: str) -> None:
        """Validate cache key to prevent path traversal."""
        if not key:
            raise ValueError("Cache key cannot be empty")

        # Allow only alphanumeric, underscore, hyphen, and dot
        import re
        if not re.match(r'^[a-zA-Z0-9_.-]+$', key):
            raise ValueError(
                f"Invalid cache key: {key}. "
                f"Only alphanumeric characters, underscores, hyphens, and dots are allowed."
            )

        # Prevent path traversal
        if '..' in key or '/' in key or '\\' in key:
            raise ValueError(f"Invalid cache key: {key}. Path traversal not allowed.")

    def write(self, key: str, data: Any, ttl: int = 86400, context: Any = None) -> None:
        """Write data to cache with TTL, fingerprint, and the context it was built from."""
        self._validate_key(key)

        cache_entry = {
            "version": self.VERSION,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "expires_at": time.time() + ttl,
            "data": data
        }

        if context is not None:
            cache_entry["context"] = context

        # Calculate fingerprint
        data_str = json.dumps(data, sort_keys=True)
        fingerprint = hashlib.sha256(data_str.encode()).hexdigest()
        cache_entry["fingerprint"] = fingerprint

        # Write to file
        cache_file = self.cache_dir / f"{key}.json"
        with open(cache_file, 'w') as f:
            json.dump(cache_entry, f, indent=2)

        # Set file permissions to 0600 (owner read/write only)
        os.chmod(cache_file, 0o600)

    def read(self, key: str, context: Any = None, min_remaining: float = 0,
             max_remaining: Optional[float] = None) -> Optional[Any]:
        """Read data from cache with validation.

        If context is given, an entry written with another context is a miss.
        So is an entry that doesn't have more than min_remaining seconds left,
        or has more than max_remaining, which means the clock was set back.
        All of these keep the entry, so readers that don't pass them still get it.
        """
        self._validate_key(key)

        cache_file = self.cache_dir / f"{key}.json"

        if not cache_file.exists():
            return None

        try:
            with open(cache_file, 'r') as f:
                cache_entry = json.load(f)

            # Check expiration. JSON allows NaN and Infinity, which would never expire.
            expires_at = cache_entry["expires_at"]
            if not math.isfinite(expires_at):
                raise ValueError("expires_at is not finite")
            remaining = expires_at - time.time()
            if remaining <= 0:
                # Expired - delete and return None
                cache_file.unlink(missing_ok=True)
                return None

            # Validate fingerprint
            data = cache_entry["data"]
            data_str = json.dumps(data, sort_keys=True)
            expected_fingerprint = hashlib.sha256(data_str.encode()).hexdigest()

            if cache_entry["fingerprint"] != expected_fingerprint:
                # Tampered - delete and return None
                cache_file.unlink(missing_ok=True)
                return None

            if context is not None and cache_entry.get("context") != context:
                return None

            if remaining <= min_remaining:
                return None

            if max_remaining is not None and remaining > max_remaining:
                return None

            return data

        except (ValueError, TypeError, KeyError, OverflowError, OSError):
            # Corrupted cache - delete and return None
            cache_file.unlink(missing_ok=True)
            return None

    def clear(self, key: Optional[str] = None) -> None:
        """Clear cache entry or all entries."""
        if key:
            self._validate_key(key)
            cache_file = self.cache_dir / f"{key}.json"
            if cache_file.exists():
                cache_file.unlink(missing_ok=True)
        else:
            # Clear all cache files
            for cache_file in self.cache_dir.glob("*.json"):
                cache_file.unlink(missing_ok=True)

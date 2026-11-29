"""A small thread-safe LRU cache bounded by WEIGHT (e.g. the number of tables or documents an entry holds), not by entry count.

The retrieval caches hold per-index structures whose size grows with the schema: a 12-table company and a 10,000-table company
must not count the same. Least-recently-used entries are evicted until the total weight fits; an entry heavier than the whole budget
is not cached at all. An optional on_evict callback releases side tables keyed by the evicted value."""
from __future__ import annotations

import threading
from collections import OrderedDict


class WeightedLRU:
    def __init__(self, max_weight: int, on_evict=None):
        self.max_weight = max(1, int(max_weight))
        self.on_evict = on_evict
        self._d: OrderedDict = OrderedDict()
        self._w = 0
        self._lock = threading.Lock()
        self.hits = self.misses = self.evictions = 0

    def get(self, key, default=None):
        with self._lock:
            if key in self._d:
                self._d.move_to_end(key)
                self.hits += 1
                return self._d[key][0]
            self.misses += 1
            return default

    def __contains__(self, key) -> bool:
        with self._lock:
            return key in self._d

    def put(self, key, value, weight: int = 1) -> None:
        weight = max(1, int(weight))
        evicted = []
        with self._lock:
            if key in self._d:
                self._w -= self._d.pop(key)[1]
            if weight > self.max_weight:
                return
            self._d[key] = (value, weight)
            self._w += weight
            while self._w > self.max_weight and self._d:
                k, (v, w) = self._d.popitem(last=False)
                self._w -= w
                self.evictions += 1
                evicted.append(v)
        if self.on_evict:
            for v in evicted:
                try:
                    self.on_evict(v)
                except Exception:  # noqa: BLE001 - eviction callbacks are best effort
                    pass

    def __len__(self) -> int:
        with self._lock:
            return len(self._d)

    def clear(self) -> None:
        with self._lock:
            vals = [v for v, _w in self._d.values()]
            self._d.clear()
            self._w = 0
        if self.on_evict:
            for v in vals:
                try:
                    self.on_evict(v)
                except Exception:  # noqa: BLE001
                    pass

    def stats(self) -> dict:
        with self._lock:
            return {"entries": len(self._d), "weight": self._w, "max_weight": self.max_weight, "hits": self.hits,
                    "misses": self.misses, "evictions": self.evictions}

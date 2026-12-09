"""Fixed-capacity LRU cache -- the reference implementation.

The dict's insertion order is the recency order (least recent first).
"""


class LRUCache:
    def __init__(self, capacity):
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self.capacity = capacity
        self._data = {}

    def get(self, key):
        """Value for key (refreshing its recency), or None on a miss."""
        if key not in self._data:
            return None
        value = self._data.pop(key)
        self._data[key] = value
        return value

    def put(self, key, value):
        """Insert or update key as most recent; returns the evicted key or None."""
        if key in self._data:
            del self._data[key]
        self._data[key] = value
        if len(self._data) > self.capacity:
            oldest = next(iter(self._data))
            del self._data[oldest]
            return oldest
        return None

    def delete(self, key):
        if key in self._data:
            del self._data[key]
            return True
        return False

    def resize(self, capacity):
        """Change capacity, evicting least-recent keys; returns them in eviction order."""
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self.capacity = capacity
        evicted = []
        while len(self._data) > capacity:
            oldest = next(iter(self._data))
            del self._data[oldest]
            evicted.append(oldest)
        return evicted

    def keys(self):
        return list(self._data)

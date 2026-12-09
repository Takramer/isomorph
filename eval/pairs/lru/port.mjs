// Fixed-capacity LRU cache -- a faithful JS port of ref.py.
// Map iteration order is insertion order, used as recency (least recent first).

export class LRUCache {
  constructor(capacity) {
    if (capacity < 1) throw new RangeError("capacity must be >= 1");
    this.capacity = capacity;
    this.map = new Map();
  }

  get(key) {
    if (!this.map.has(key)) return null;
    const value = this.map.get(key);
    this.map.delete(key);
    this.map.set(key, value);
    return value;
  }

  put(key, value) {
    if (this.map.has(key)) this.map.delete(key);
    this.map.set(key, value);
    if (this.map.size > this.capacity) {
      const oldest = this.map.keys().next().value;
      this.map.delete(oldest);
      return oldest;
    }
    return null;
  }

  delete(key) {
    return this.map.delete(key);
  }

  resize(capacity) {
    if (capacity < 1) throw new RangeError("capacity must be >= 1");
    this.capacity = capacity;
    const evicted = [];
    while (this.map.size > capacity) {
      const oldest = this.map.keys().next().value;
      this.map.delete(oldest);
      evicted.push(oldest);
    }
    return evicted;
  }

  keys() {
    return [...this.map.keys()];
  }
}

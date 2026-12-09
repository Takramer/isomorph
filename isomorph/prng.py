"""Deterministic PRNG. splitmix64, implemented here so results never depend
on the Python version's `random` module algorithms. Every case gets its own
stream: seed = sha256(run_seed | pair | stream | index), so case N is the
same no matter the budget, and runs are resumable.
"""

from __future__ import annotations

import hashlib
import struct

MASK = (1 << 64) - 1


def derive(*parts: object) -> int:
    h = hashlib.sha256("|".join(str(p) for p in parts).encode()).digest()
    return int.from_bytes(h[:8], "big")


class Rng:
    __slots__ = ("state",)

    def __init__(self, seed: int):
        self.state = seed & MASK

    @classmethod
    def for_case(cls, seed: object, pair: str, stream: str, index: int) -> "Rng":
        return cls(derive(seed, pair, stream, index))

    def next64(self) -> int:
        self.state = (self.state + 0x9E3779B97F4A7C15) & MASK
        z = self.state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & MASK
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & MASK
        return z ^ (z >> 31)

    def random(self) -> float:
        return (self.next64() >> 11) * (1.0 / (1 << 53))

    def below(self, n: int) -> int:
        """Uniform int in [0, n) without modulo bias."""
        if n <= 0:
            raise ValueError("below(n) needs n > 0")
        if n == 1:
            return 0
        bits = n.bit_length()
        while True:
            r = 0
            got = 0
            while got < bits:
                r = (r << 64) | self.next64()
                got += 64
            r >>= got - bits
            if r < n:
                return r

    def randint(self, lo: int, hi: int) -> int:
        return lo + self.below(hi - lo + 1)

    def choice(self, seq):
        return seq[self.below(len(seq))]

    def chance(self, p: float) -> bool:
        return self.random() < p

    def uniform(self, lo: float, hi: float) -> float:
        return lo + (hi - lo) * self.random()

    def float_bits(self) -> float:
        """Any finite double, uniform over bit patterns (hits subnormals)."""
        while True:
            x = struct.unpack("<d", struct.pack("<Q", self.next64()))[0]
            if x == x and x not in (float("inf"), float("-inf")):
                return x


def splitmix_vectors(seed: int = 1234567, n: int = 3) -> list[int]:
    """Known-answer vectors for selftest."""
    r = Rng(seed)
    return [r.next64() for _ in range(n)]

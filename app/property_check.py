"""Minimal deterministic property runner (Quality Guard P0-4 equivalent).

Seeded generators with bounded shrinking: a failing property reports a
minimal counterexample and its seed, so regressions reproduce without a
heavyweight property library. Budgets are fixed per run; no randomness
escapes the seed.
"""
from __future__ import annotations

import random


class PropertyFailure(AssertionError):
    def __init__(self, seed, cases_run, counterexample, original):
        self.seed = seed
        self.cases_run = cases_run
        self.counterexample = counterexample
        self.original = original
        super().__init__(
            f"property failed at seed={seed} case={cases_run} "
            f"counterexample={counterexample!r} original={original!r}")


def integers(lo, hi):
    return ("integers", lo, hi)


def choices(values):
    return ("choices", tuple(values))


def tuples_of(*generators):
    return ("tuples", generators)


def draw(rng, generator):
    kind = generator[0]
    if kind == "integers":
        return rng.randint(generator[1], generator[2])
    if kind == "choices":
        return generator[1][rng.randrange(len(generator[1]))]
    if kind == "tuples":
        return tuple(draw(rng, item) for item in generator[1])
    raise ValueError("unknown generator")


def _shrink_int(value, lo):
    current = value
    while current > lo:
        nxt = max(lo, (lo + current) // 2)
        yield nxt
        current = nxt


def shrink(generator, value):
    kind = generator[0]
    if kind == "integers":
        yield from _shrink_int(value, generator[1])
    elif kind == "choices":
        for other in generator[1]:
            if other != value:
                yield other
    elif kind == "tuples":
        for index, child in enumerate(generator[1]):
            for smaller in shrink(child, value[index]):
                yield value[:index] + (smaller,) + value[index + 1:]


def check(property_fn, generators, *, seed=0, cases=100, shrink_budget=200):
    """Run a property; on failure shrink toward a minimal counterexample."""
    rng = random.Random(seed)
    for case in range(1, cases + 1):
        value = tuple(draw(rng, generator) for generator in generators)
        try:
            property_fn(*value)
        except AssertionError as original:
            minimal = value
            budget = shrink_budget
            for candidate in shrink(tuple(generators), value):
                if budget <= 0:
                    break
                budget -= 1
                try:
                    property_fn(*candidate)
                except AssertionError:
                    minimal, value = candidate, candidate
            raise PropertyFailure(seed, case, minimal, str(original)) from original
    return {"seed": seed, "cases": cases, "passed": True}

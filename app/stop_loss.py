"""Bounded stop-loss for mechanical retries (Quality Guard QG05).

The same root cause must not be retried forever across SHAs, sessions or
agents. A MacCI failure signature is canonicalized from its failure entries;
after two prior repairs with the identical signature, the next failure stops
dispatching and demands root-cause diagnosis.
"""
from __future__ import annotations

STOP_AFTER = 2
MAX_SIGNATURE_ENTRIES = 12


def failure_signature(failures):
    """Canonical, order-independent key for a MacCI failure list.

    pytest rows contribute (file, test); other rows contribute
    (file-or-empty, category). Nothing outside those fixed fields can shape
    the key, so run ids and timestamps never reset the retry account.
    """
    entries = []
    for item in failures or []:
        if not isinstance(item, dict):
            continue
        file_value = item.get("file")
        test_value = item.get("test")
        if isinstance(file_value, str) and isinstance(test_value, str) and file_value and test_value:
            entries.append((file_value, test_value))
            continue
        category = item.get("category")
        if isinstance(category, str) and category:
            entries.append((file_value if isinstance(file_value, str) else "", category))
    return tuple(sorted(set(entries)))[:MAX_SIGNATURE_ENTRIES]


def retry_decision(prior_signatures, signature, limit=STOP_AFTER):
    """'retry' until the same root cause reached the limit, then stop.

    An empty signature fails closed: unknown causes stop after the limit too,
    and an unclassifiable failure is treated as its own cause ('unknown').
    """
    signature = tuple(signature or ()) or ("unknown",)
    prior = [tuple(item or ()) or ("unknown",) for item in (prior_signatures or [])]
    if sum(1 for item in prior if item == signature) >= limit:
        return "stop_diagnose"
    return "retry"

# MacCI independent review packet

Candidate e514053e37a3555a73e72139ccfec6333323aa16. This packet records local evidence and requests independent review.

```text
242097ea3f697ca5609fd2988a64a635640df1f368b391e9b683ac6ea42d889a  upgrade-runtime.py
d4c45e112f075ae4a2e3426045eadc6edb4549e06d3214b96aa649212ca8ee28  runner.py
0d50f09239187bf490546229400496d7d1cb91ff444b253f1a3b4559f0bdd955  merge_preview.py
d362b2c53917f5184b20e6bea78a82eaa14306c0bfc7c7379ab244b7afc43434  preview_journal.py
```

Process-level results from exact installer bytes and synthetic runtime modules in a temporary directory:

```text
PASS SIGKILL during first migration leaves old entry paths consistent
PASS delayed import stays on its process generation; fresh process sees the new generation
PASS existing import paths work after rollback
installer_sha256 242097ea3f697ca5609fd2988a64a635640df1f368b391e9b683ac6ea42d889a
PASS independent process holding worker.lock blocks activation
PASS independent process holding preview-merge.lock blocks activation
PASS independent process holding main-publish.lock blocks activation
PASS independent process holding receipt-delivery.lock blocks activation
```

Review first-migration quiescence, late imports and lock boundaries, fixed installer and pin permissions, full generation fsync/atomic activation, predecessor integrity and rollback, and indirect Main publisher imports. The SIGKILL test is local process failure evidence. Real power-loss behavior and host activation are still unverified.

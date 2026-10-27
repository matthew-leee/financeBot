"""Research analysis package (Wave 2 deliverables: ``RD-02`` and ``RD-03``).

Wave 2 (`specs/WAVE-2-stop-bleed-and-replay.md`) requires two research artifacts
that are *evidence*, not prose:

* ``RD-02`` -- an execution-cost comparison across venues at OUR order sizes,
  with every number dated and sourced.
* ``RD-03`` -- a KEEP-vs-DISCARD verdict-quality study plus a Gardener sizing
  analysis, both computed from a checked-in offline fixture.

Both analyses live here (not in ``src/``) because they never touch the live
decision path: they read a JSON snapshot and return plain dicts. Keeping them
out of ``src/`` also keeps the runtime import graph free of research-only code.
"""

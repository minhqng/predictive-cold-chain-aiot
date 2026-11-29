#!/usr/bin/env python3
"""Compatibility entrypoint for the historical duplicate-ingest proof command."""

if __package__:
    from .proof_duplicate_ingest import main
else:
    from proof_duplicate_ingest import main


if __name__ == "__main__":
    raise SystemExit(main())

"""Decode IPP responses: python -m tools.decode_ipp."""

from airprint.diagnostics import build_request, decode_value, parse_response
from airprint.diagnostics import decode_main as main

__all__ = ["build_request", "decode_value", "main", "parse_response"]

if __name__ == "__main__":
    raise SystemExit(main())

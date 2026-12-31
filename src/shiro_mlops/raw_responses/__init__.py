"""Fetch one external source per run and keep its raw response bytes (ADR-0021).

Cloud fetching, history backfill and the local import share the source list, object keys and
metadata defined here. Every module in this package imports only the standard library,
boto3/botocore and this package (plus the top-level ``shiro_mlops`` for its version), so the
cloud fetcher ships without the platform's dependencies and never reads ``Settings``.
"""

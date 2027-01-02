"""Backfill of the raw responses the database kept, as the objects cloud fetching writes (ADR-0021 §2.10).

A person runs it. It reads the source database and never writes to it, rebuilds one object per
stored response and writes the objects to the bucket or directory that person names. The object
format is ``shiro_mlops.raw_responses``'s; what is rebuilt, how, and what stops an upload are in
docs/reference/data-contracts.md.
"""

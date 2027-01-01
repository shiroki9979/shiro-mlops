"""Read-only comparisons of two databases' ingestion tables (擷取資料表, ADR-0021).

``tables`` compares them row by row, after a restore or a rebuild; ``parallel_period`` checks
that whatever the host ingested in a period was also fetched in the cloud. Neither writes to
either database. The rules are in docs/reference/data-contracts.md.
"""

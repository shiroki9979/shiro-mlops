"""Import of raw responses into the ingestion tables, from S3 or a local directory (ADR-0021 §2.4).

``shiro_mlops.raw_responses`` defines the objects and writes them; this package only reads them.
Everything outside it reads the import's results from the database: ``ledger`` and ``status``
never touch an object source, and only ``s3`` imports the AWS SDK. The contracts are in
docs/reference/data-contracts.md.
"""

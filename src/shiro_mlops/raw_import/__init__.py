"""Import of raw responses into the ingestion tables, from S3 or a local directory (ADR-0021 §2.4).

``shiro_mlops.raw_responses`` defines the objects and writes them; this package only reads them.
Operations import through ``run_start`` and act on the ``RunStartImport`` it returns; whoever does
not import reads the results from the database, through ``ledger`` and ``status``, which never
touch an object source. Only ``s3`` imports the AWS SDK. The contracts are in
docs/reference/data-contracts.md.
"""

# dbt manifest schema

`manifest-v12.json` is a verbatim copy of [dbt's manifest v12 schema](https://schemas.getdbt.com/dbt/manifest/v12.json).
The CLI tests use this pinned copy to validate exports offline.

To verify the fixture, run this command from the repository root.

```sh
echo 'f29ac66b0ea66b46575da0a5da66b2716f06f25295044234304e16631773ea4c  tests/fixtures/dbt/manifest-v12.json' | sha256sum --check
```

## Refresh the pinned copy

1. Download the schema and compare it with the current fixture.

   ```sh
   curl -fsSL https://schemas.getdbt.com/dbt/manifest/v12.json -o tests/fixtures/dbt/manifest-v12.json
   git diff -- tests/fixtures/dbt/manifest-v12.json
   ```

2. Review upstream changes, then run `sha256sum tests/fixtures/dbt/manifest-v12.json` and update the checksum above.
3. Run `pytest tests/cli/test_manifest.py` and commit the fixture and checksum together.

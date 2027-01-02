PostgreSQL migration scaffolding for monolith storage cutover:

1) Apply schema and extension:

```bash
psql "$DATABASE_URL" -f migrations/postgresql/001_init.sql
psql "$DATABASE_URL" -f migrations/postgresql/002_datasource_schema.sql
```

2) Backfill existing SQLite data from a Railway app container on the private network:

```bash
railway ssh -s <service-with-sqlite-volume> \
  "/opt/venv/bin/python3 /app/migrations/postgresql/remote_internal_backfill.py \
    --sqlite-path /app/data/crypto_news.db \
    --postgres-url \"\$DATABASE_URL\""
```

Notes:

- Do not use a local machine plus Railway public PostgreSQL proxy for large backfills.
- Run the backfill inside a Railway app service that can access both:
  - the SQLite file, for example `/app/data/crypto_news.db`
  - the private PostgreSQL host from `DATABASE_URL`
- `remote_internal_backfill.py` truncates target tables before importing.

3) Cutover runtime config to PostgreSQL mode:

```json
{
  "storage": {
    "backend": "postgres",
    "pgvector_dimensions": 1536
  }
}
```

Environment variable `DATABASE_URL` is the only supported PostgreSQL connection source.

Existing databases that still contain the removed research tables should also apply:

```bash
psql "$DATABASE_URL" -f migrations/postgresql/013_drop_intelligence_domain.sql
```

That migration deletes `telegram_group` and `v2ex` datasources and drops the research tables. New databases created from the current schema do not create those tables.

Existing databases that still have `datasources.purpose` should also apply:

```bash
psql "$DATABASE_URL" -f migrations/postgresql/015_drop_datasource_purpose.sql
```

Runtime startup applies the same change: it deletes intelligence datasources, drops `purpose`, and keeps uniqueness on `(source_type, name)`. Apply it with the code that no longer reads `purpose`. Running it against a process that still selects the column will break datasource reads.

Existing databases also need the watchlist and screening-run tables:

```bash
psql "$DATABASE_URL" -f migrations/postgresql/016_watchlist_and_screening.sql
```

That migration creates the versioned `watchlist` document and `screening_runs` records. Runtime startup creates the same tables when they are missing.

4) Datasource bootstrap behavior:

- On first startup, if `datasources` table is empty, the system imports from `config.jsonc`
- After bootstrap, runtime reads exclusively from the database
- Use REST API (`POST /datasources`) or Telegram commands (`/datasource_add`) to manage datasources at runtime

# Deploying the AI Speaking Reviewer (dedicated VPS)

Not done from the development sessions: this is the runbook for whoever operates the server. Separate VPS, separate from
the panel host and from client servers.

## Pieces
`api` (uvicorn), `worker` (queue), `db` (Postgres 17), `migrate` (runs Alembic once per start). One image
(`Dockerfile`), stack in `deploy/compose.prod.yml`. Audio lives in the `audio` volume, data in `pgdata`.

## First start
1. Build and publish the image through the release pipeline; pin it by digest in `AISR_IMAGE`.
2. `cp deploy/env.example deploy/.env && chmod 600 deploy/.env`; generate the random values on the server. The owner types
   the Azure and DeepSeek keys himself. Set an Azure budget alert.
3. `docker compose -f deploy/compose.prod.yml --env-file deploy/.env up -d`.
4. Reverse proxy with TLS in front of `127.0.0.1:8000`; allow only the LMS and Control Plane origins at the firewall if
   possible. Request body limit 3 MB. `/healthz` is the liveness probe.
5. Create the first tenant from the Control Plane (or `POST /admin/tenants` with the admin key), then its API key.

## Operating notes
- A provider key problem does not fail students' attempts: jobs wait and retry every 5 minutes (ERROR log
  "provider rejected our credentials"). Fix the key in `.env` and restart the worker.
- Scale throughput with `docker compose ... up -d --scale worker=N` (SKIP LOCKED keeps workers apart).
- Back up `pgdata` (the ledger is the billing record) and the `audio` volume; test a restore before launch.
- Changing `AISR_KEY_PEPPER` invalidates all tenant API keys. Rotate an API key by creating a new one, switching the LMS,
  then revoking the old one.
- Open decisions before launch: retention period for recordings and recording-consent text (owner and his lawyer).

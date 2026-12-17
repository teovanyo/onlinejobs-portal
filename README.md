# OnlineJobs.ph Intelligence — Stealth Agents

Portal at https://onlinejobs.stealthagents.us hosted on Coolify (Coolify3).

- Every job post collected from OnlineJobs.ph public jobs API (active + historical),
  with salary parsing to USD/mo, role category, employer history, and links.
- Search / filter / export CSV; companies view; admin outreach view.
- Seed job database is downloaded on first boot from the GitHub release asset
  (`SEED_URL`) into the persistent `/data` volume.
- Outreach contacts + email status live in `/data/outreach.db` (persistent volume).
  Admin machine API: `X-Admin-Token`; unsubscribe page: `/unsubscribe?t=...`.

Env: `ADMIN_PASSWORD`, `ADMIN_TOKEN`, `UNSUB_SECRET`, `SESSION_SECRET`,
`JOBS_DB=/data/onlinejobs.db`, `OUTREACH_DB=/data/outreach.db`, `SEED_URL`.

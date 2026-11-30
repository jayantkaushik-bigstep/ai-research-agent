# ADR 0004: Deploy on one VM with Docker Compose and Caddy

- Status: Withdrawn (2026-11-30). Server deployment was removed from scope; tracker tickets RP-30, 31, 33, 34 and 35 are canceled. The app runs locally with Docker Compose for Postgres and Redis. Kept for reference if deployment is reopened.

## Context
The app must be publicly usable. It needs long-running background jobs, persistent storage, an in-process embedding model and SSE streaming. Free PaaS tiers sleep or time out long jobs. Kubernetes (the company's EKS stack) is more setup than a training project needs.

## Decision
- **Host:** one Ubuntu LTS VM (2 vCPU / 4 GB).
- **Services, in Docker Compose:** caddy (automatic HTTPS, serves the React build, proxies `/api`), api, worker, postgres, redis, and a one-shot migrate service.
- **Images:** built in GitHub Actions, pushed to GHCR, tagged by git SHA.
- **Deploys:** over SSH, with a pre-migration `pg_dump` and automatic rollback if `/api/ready` fails.

## Consequences
- Cheap and simple, and local dev uses the same compose files.
- The single VM is a single point of failure. That's accepted for this project and covered by nightly offsite backups and a tested restore.
- The team owns OS patching (unattended-upgrades) and the firewall (22/80/443).
- Moving to managed Postgres or containers later only changes where the services run, not the code.

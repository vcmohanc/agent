## =============================================================================
## Makefile — shortcuts for Docker operations
## Usage: make <target>
## =============================================================================

# Local DX merges docker-compose.dev.yml (DB on 127.0.0.1:3307).
# Production-shaped starts use the base compose only (DB internal-only).
COMPOSE_DEV  = docker compose -f docker-compose.yml -f docker-compose.dev.yml
COMPOSE_PROD = docker compose -f docker-compose.yml

.PHONY: build up up-dev up-prod down logs shell db-shell restart clean ps help

## Build the app image
build:
	$(COMPOSE_DEV) build --no-cache

## Start all services for local development (detached; DB on 127.0.0.1:3307)
up: up-dev

## Local DX: publish MariaDB to localhost:3307
up-dev:
	$(COMPOSE_DEV) up -d

## Production-shaped: no DB host port publish (requires strong .env secrets)
up-prod:
	$(COMPOSE_PROD) up -d

## Stop all services (keep volumes)
down:
	$(COMPOSE_DEV) down

## Stop all services and remove data volumes
down-v:
	$(COMPOSE_DEV) down -v

## Tail app logs
logs:
	$(COMPOSE_DEV) logs -f app

## Tail DB logs
logs-db:
	$(COMPOSE_DEV) logs -f db

## Open a shell in the running app container
shell:
	$(COMPOSE_DEV) exec app bash

## Open a MySQL shell in the DB container (password from container env, not Makefile)
db-shell:
	$(COMPOSE_DEV) exec db sh -c 'mariadb -u ocruser -p"$$MARIADB_PASSWORD" ocrdatabasedb'

## Restart the app only (without rebuilding)
restart:
	$(COMPOSE_DEV) restart app

## Full rebuild + restart
rebuild:
	$(COMPOSE_DEV) down
	$(COMPOSE_DEV) build --no-cache
	$(COMPOSE_DEV) up -d

## Remove stopped containers, dangling images, unused networks
clean:
	docker system prune -f

## Show running containers
ps:
	$(COMPOSE_DEV) ps

## GPU build + run (requires NVIDIA Container Toolkit)
up-gpu:
	docker compose -f docker-compose.yml -f docker-compose.dev.yml -f docker-compose.gpu.yml up -d

## Show this help
help:
	@grep -E '^##' Makefile | sed 's/## //'

# Changelog - pre_call_processing

## [2026-12-14] - Fix /health/ready get_redis_pool NameError
- **O que mudou:**
  - Corrigido `GET /health/ready` em `main.py` para usar `request.app.state.redis` em vez de `get_redis_pool()` (inexistente).
- **Motivo:** `/health/ready` retornava HTTP 503 com `name 'get_redis_pool' is not defined`. 
- **Usuário:** Ryan Ferrari (via Antigravity).


## [2026-12-14] - Padroniza��o de Health Checks (/health/live, /health/ready) e Heartbeat ARQ
- **O que mudou:**
  - Adicionados endpoints padronizados `GET /health/live` e `GET /health/ready` na API FastAPI.
  - Nos servi�os com Worker ARQ, adicionado `cron_job` a cada 30s gravando `worker:heartbeat:<service>` no Redis (TTL 90s).
- **Motivo:** Permitir monitoramento profundo de APIs, Redis e Workers ARQ pelo `mindflow_sentinel`.
- **Usu�rio:** Ryan Ferrari (via Antigravity).

## [2026-12-14] - Observabilidade Sentinela e Healthcheck Real
- **O que mudou:** Adicionado global exception handler (_notify_sentinel) e timeout de 2s nas checagens do /health/ready.
- **Motivo:** Garantir notificação imediata ao Sentinela em erros 500 de entrada e detecção real de indisponibilidade do Redis.
- **Usuário:** Ryan (via Antigravity)


PYTHON ?= .venv/bin/python
PYTEST ?= .venv/bin/pytest
UVICORN ?= .venv/bin/uvicorn

.PHONY: test demo run-mock run-gateway run-yookassa ui health catalog actions metrics mapping skill reload

test:
	$(PYTEST) -v

demo:
	$(PYTHON) -m scripts.demo

run-mock:
	$(UVICORN) mock_api.main:app --host 127.0.0.1 --port 8001

run-gateway:
	$(UVICORN) gateway.main:app --host 127.0.0.1 --port 8000

run-yookassa:
	OPENAPI_SOURCE=specs/yookassa.yaml REST_BASE_URL=http://127.0.0.1:8001 OPENAPI_POLL_INTERVAL=5 $(UVICORN) gateway.main:app --host 127.0.0.1 --port 8000

ui:
	@echo "Откройте веб-дашборд в браузере: http://127.0.0.1:8000/ui"

health:
	curl -fsS http://127.0.0.1:8000/health | $(PYTHON) -m json.tool

catalog:
	curl -fsS http://127.0.0.1:8000/catalog | $(PYTHON) -m json.tool

actions:
	curl -fsS http://127.0.0.1:8000/actions | $(PYTHON) -m json.tool

metrics:
	curl -fsS http://127.0.0.1:8000/metrics | $(PYTHON) -m json.tool

mapping:
	curl -fsS http://127.0.0.1:8000/mapping | $(PYTHON) -m json.tool

skill:
	curl -fsS http://127.0.0.1:8000/skill

reload:
	curl -fsS -X POST http://127.0.0.1:8000/reload | $(PYTHON) -m json.tool

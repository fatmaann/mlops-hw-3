FROM python:3.12.13-slim-bookworm@sha256:4766d8b510c428e595d74b9cc5bbb2fae8e26316fffb4adc89908d79aacd58a2 AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src
WORKDIR /app
COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock
COPY src/ src/
COPY configs/baseline.json configs/candidate.json configs/
COPY configs/prompts/agent-v1.txt configs/prompts/agent-candidate-v1.txt configs/prompts/
COPY migrations/ migrations/
USER 10001:10001
CMD ["python", "-m", "uvicorn", "nimbusdesk.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]

FROM runtime AS tests
USER 0:0
COPY configs/ configs/
COPY requirements-dev.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements-dev.lock
COPY tests/ tests/
COPY evaluation/ evaluation/
COPY benchmarks/ benchmarks/
COPY tools/configure.py tools/check_source.py tools/check_environment.py tools/check_domain.py tools/check_rag.py tools/check_memory.py tools/check_agent.py tools/evaluate.py tools/check_delivery.py tools/release_status.py tools/
COPY tools/check_llm_health.py tools/
COPY pyproject.toml .env.example ./
USER 10001:10001
ENV PYTHONPATH=/app/src:/app
CMD ["python", "-m", "unittest", "discover", "-s", "tests", "-v"]

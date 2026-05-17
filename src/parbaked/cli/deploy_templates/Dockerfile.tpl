FROM python:3.12-slim

WORKDIR /app

# uv installs faster than pip + ruamel's caching. Single layer so source
# changes don't bust the dep cache.
COPY pyproject.toml ./
RUN pip install --no-cache-dir uv && uv pip install --system --no-cache .

COPY . .

ENV PORT=8000
EXPOSE 8000

# Kernel runtime — parbaked finds your routes/ files and wires the
# auth/admin/health routers itself. No main.py needed.
CMD ["uvicorn", "parbaked.runtime:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]

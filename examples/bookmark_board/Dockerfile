FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim
WORKDIR /app

COPY pyproject.toml ./
RUN uv pip install --system --no-cache -r pyproject.toml \
    && useradd -u 1000 -m parbaked \
    && apt-get update \
    && apt-get install -y --no-install-recommends gosu \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /data

COPY --chown=parbaked:parbaked parbaked.toml models.py hooks.py ./
COPY --chown=parbaked:parbaked routes/ ./routes/
COPY --chown=parbaked:parbaked web/ ./web/

ENTRYPOINT ["/bin/sh", "-ec", "chown -R parbaked:parbaked /data; exec gosu parbaked \"$@\"", "--"]
CMD ["uvicorn", "parbaked.runtime:create_app", "--factory", "--no-proxy-headers", "--host", "0.0.0.0", "--port", "8000"]

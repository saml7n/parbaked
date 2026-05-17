# Build context filter for `parbaked deploy` / `fly deploy`.
#
# Without this file, `COPY . .` in the Dockerfile would bake in your local
# dev DB (parbaked.db — leaks users into prod), .parbaked.json (leaks the
# JWT signing key into the image), and your .venv (slows builds, bloats the
# image by ~90 MB). Mirror .gitignore plus a few build-system extras.

# Python
__pycache__/
*.pyc
.venv/
*.egg-info/
.pytest_cache/
.ruff_cache/

# parbaked — secrets + local DB must never reach a production image
.parbaked.json
*.db
*.sqlite

# Env files — production secrets come from `parbaked secrets`, not the image
.env
.env.local
.env.*.local

# Tooling / OS
.git/
.gitignore
.DS_Store
.vscode/
.idea/

# Docker shouldn't include itself
Dockerfile
.dockerignore

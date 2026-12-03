import os

# app.core.config refuses to import without JWT_SECRET; give tests a throwaway
# one so they don't depend on a local .env (env vars take precedence over .env).
os.environ.setdefault("JWT_SECRET", "test-only-secret")

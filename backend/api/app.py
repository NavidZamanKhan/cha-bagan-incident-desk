"""Minimal FastAPI application scaffold for Cha-Bagan Incident Desk."""

from fastapi import FastAPI


def create_app() -> FastAPI:
    """Create the minimal FastAPI application with temporary health endpoints."""
    app = FastAPI(
        title="Cha-Bagan Incident Desk",
        version="0.1.0",
        description="Starter skeleton for the Cha-Bagan Ops AI incident commander.",
    )

    @app.get("/livez", tags=["health"])
    def livez() -> dict[str, str]:
        """Temporary liveness probe endpoint."""
        return {"status": "ok", "service": "cha-bagan-incident-desk"}

    @app.get("/readyz", tags=["health"])
    def readyz() -> dict[str, str]:
        """Temporary readiness probe endpoint."""
        return {"status": "ready", "mode": "skeleton"}

    return app


app = create_app()

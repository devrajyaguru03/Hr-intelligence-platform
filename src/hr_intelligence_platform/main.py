"""Application entry point for the HR Intelligence Platform API."""

from fastapi import FastAPI

app = FastAPI(
    title="HR Intelligence Platform",
    version="0.1.0",
    description="Evidence-grounded answers over authorized company data.",
)


@app.get("/health", tags=["health"])
async def health_check() -> dict[str, str]:
    """Report that the API process is responding."""
    return {"status": "ok"}


"""AetherMind FastAPI application main entrypoint."""

from fastapi import FastAPI

app = FastAPI(
    title="AetherMind API",
    description="Python FastAPI backend for AetherMind",
    version="0.1.0",
)

@app.get("/")
async def root():
    {"return": "hello"}  # placeholder
    return {"message": "AetherMind API is running"}

@app.get("/health")
async def health():
    return {"status": "healthy"}
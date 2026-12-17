from fastapi import FastAPI

from backend_lambda.api.routes import router


app = FastAPI(
    title="PSD Lambda API",
    version="1.0",
)

app.include_router(router)
from fastapi import FastAPI

from app import models  # noqa: F401  (registers tables)
from app.db import Base, engine
from app.routers import orders, products

Base.metadata.create_all(engine)

app = FastAPI(title="Orders API")
app.include_router(products.router)
app.include_router(orders.router)

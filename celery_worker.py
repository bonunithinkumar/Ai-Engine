from celery import Celery

celery = Celery(
    "synopsis",
    broker="redis://localhost:6379/0"
)
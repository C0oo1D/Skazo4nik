import logging

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.utils import multiple_lifespan, settings
from app.logger import init_logger
from app.routers import include_routers
from app.session import Session
from app.database import init_db
from app.neuralnet import NeuralNet


lifespan = multiple_lifespan(
    init_logger(settings.IS_DEBUG, {('python_multipart', 'httpcore'): logging.WARNING}),
    init_db,
    Session.init,
    NeuralNet.init,
)
include_routers(app := FastAPI(**settings.FASTAPI_KW, docs_url=None, lifespan=lifespan))
app.mount('/static', StaticFiles(directory=settings.STATIC_DIR), name='static')
logging.info('App is loaded')


if __name__ == '__main__':
    from uvicorn import run

    logging.info('App is starting')
    run(app, port=80)
    logging.info('App is closed')

import sys
import logging

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from odinfo.config import check_dirs_and_configs, get_config
from odinfo.domain.models import Base
from odinfo.facade.cache import FacadeCache
from odinfo.facade.odinfo import ODInfoFacade
from odinfo.repositories.game import GameRepository
from odinfo.services.od_api import database_url

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("odinfo.cron")


def check_all_ok():
    """Check that the underlying file system is OK."""
    logging.info("Checking directories and config files...")
    problems = check_dirs_and_configs()
    if problems:
        logging.error('\n'.join(problems))
        sys.exit('\n'.join(problems))
    else:
        logger.info('All OK')


def initialize_database(config) -> GameRepository:
    """Initialize the database and return a repository."""
    db_url = database_url(config, logger.warning)
    if db_url.startswith('sqlite'):
        db_url = db_url.replace('sqlite:///', 'sqlite:///instance/')
    logging.info("Initializing database")
    engine = create_engine(url=db_url,
                           pool_pre_ping=True,
                           pool_size=20,
                           max_overflow=10,
                           pool_timeout=10,
                           pool_recycle=280)
    Base.metadata.create_all(engine)
    session = Session(bind=engine)
    return GameRepository(session)


def update_all(config, repo: GameRepository) -> None:
    """Update all information from the OD into the database."""
    cache = FacadeCache()
    facade = ODInfoFacade(config, repo, cache, on_wait=logger.warning)
    logging.info("Updating Dominions Index...")
    facade.update_dom_index()
    logging.info("Updating all Dominions...")
    facade.update_all()
    logging.info("Updating realmies...")
    facade.update_realmies()
    logging.info("Updating wonders and wars...")
    facade.update_realms()
    logging.info("Updating Town Crier...")
    facade.update_town_crier()
    logging.info("Sending webhook alerts...")
    logging.info("Webhook events sent: %s", facade.send_webhook_alerts())


if __name__ == '__main__':
    check_all_ok()
    config = get_config()
    update_all(config, initialize_database(config))

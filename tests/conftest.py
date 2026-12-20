import shutil
from pathlib import Path

import pytest

from agent_ontology import Caller, OntologyService, demo_data
from agent_ontology.store import Store

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def db(tmp_path):
    return demo_data.seed(tmp_path / "source.db")


@pytest.fixture
def ontology_dir(tmp_path):
    """A private copy, so tests that run the pipeline never edit the repo's ontology."""
    return Path(shutil.copytree(ROOT / "ontology", tmp_path / "ontology"))


@pytest.fixture
def service(db, ontology_dir):
    return OntologyService(ontology_dir, db, store=Store(), connectors=demo_data.connectors(db),
                           today=demo_data.DEMO_TODAY)


@pytest.fixture
def analyst():
    return Caller(role="analyst", user="ana")


@pytest.fixture
def eu_bot():
    return Caller(role="support_agent", agent_id="helpdesk-bot", attrs={"region": "EU"})


@pytest.fixture
def finance():
    return Caller(role="finance_admin", user="fatima")

"""agent-ontology: an agent-ready ontology layer for text-to-SQL."""

from .errors import OntologyError
from .loader import load_ontology
from .models import Caller, Ontology
from .service import OntologyService

__all__ = ["Caller", "Ontology", "OntologyError", "OntologyService", "load_ontology"]
__version__ = "0.1.0"

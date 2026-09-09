"""HTTP route collections for K-Recall."""

from k_recall.routers.publishing import router as publishing_router
from k_recall.routers.reader import router as reader_router

__all__ = ["publishing_router", "reader_router"]

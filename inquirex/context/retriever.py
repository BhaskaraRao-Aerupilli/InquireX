import os
from enum import Enum
from typing import Any, Dict, List, Optional

from langchain_core.callbacks import CallbackManagerForRetrieverRun
from langchain_core.documents import Document
from langchain_core.retrievers import BaseRetriever

# Maximum characters of raw_content to embed per document.
# Defaults to 16 000 chars (~3 500 words) to prevent huge transcripts from saturating CPU embeddings.
_MAX_CONTENT_CHARS = int(os.environ.get("MAX_CONTENT_CHARS", 16000))


class SearchAPIRetriever(BaseRetriever):
    """Search API retriever."""
    pages: List[Dict] = []

    def _get_relevant_documents(
        self, query: str, *, run_manager: CallbackManagerForRetrieverRun
    ) -> List[Document]:

        docs = [
            Document(
                # ``raw_content`` may be explicitly None (the scraper sets it to
                # None for pages that failed to scrape), and slicing None raises
                # TypeError. Coerce to a string before truncating.
                page_content=(page.get("raw_content") or "")[:_MAX_CONTENT_CHARS],
                metadata={
                    "title": page.get("title", ""),
                    "source": page.get("url", ""),
                },
            )
            for page in self.pages
        ]

        return docs

class SectionRetriever(BaseRetriever):
    """
    SectionRetriever:
    This class is used to retrieve sections while avoiding redundant subtopics.
    Supports either dictionaries with section_title/written_content, strings, or Documents.
    """
    sections: List[Any] = []
    
    def _get_relevant_documents(
        self, query: str, *, run_manager: CallbackManagerForRetrieverRun
    ) -> List[Document]:

        docs = []
        for page in self.sections:
            if isinstance(page, dict):
                content = page.get("written_content") or page.get("content") or ""
                title = page.get("section_title") or page.get("title") or "Section"
                if content.strip():
                    docs.append(Document(page_content=content, metadata={"section_title": title}))
            elif isinstance(page, str):
                if page.strip():
                    docs.append(Document(page_content=page.strip(), metadata={"section_title": "Section"}))
            elif isinstance(page, Document):
                docs.append(page)

        return docs
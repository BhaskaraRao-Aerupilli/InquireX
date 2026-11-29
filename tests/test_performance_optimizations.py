import asyncio
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from langchain_core.embeddings import Embeddings

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backend")))

from backend.server.server_utils import CustomLogsHandler, generate_report_files
from inquirex.context.compression import (
    ContextCompressor,
    select_candidate_chunks_for_embedding,
)
from inquirex.memory.embeddings import _FASTEMBED_CACHE, FastEmbeddings


class _RecordingEmbeddings(Embeddings):
    def __init__(self):
        self.calls = []

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(len(texts))
        return [[1.0, 0.0, 0.0] for _ in texts]

    def embed_query(self, text: str) -> list[float]:
        return [1.0, 0.0, 0.0]


class PerformanceOptimizationTests(unittest.TestCase):
    def test_fastembed_model_is_cached_across_instances(self):
        with patch.dict(_FASTEMBED_CACHE, {}, clear=True), patch(
            "fastembed.TextEmbedding", return_value=MagicMock()
        ) as mock_te:
            emb1 = FastEmbeddings("BAAI/bge-small-en-v1.5")
            emb2 = FastEmbeddings("BAAI/bge-small-en-v1.5")
            self.assertIs(emb1.model, emb2.model)
            self.assertEqual(mock_te.call_count, 1)

    def test_lexical_prefilter_caps_large_corpus_chunks(self):
        docs = [
            {
                "url": f"https://example.com/doc-{i}",
                "title": f"Doc {i} on FastAPI" if i == 2 else f"Unrelated doc {i}",
                "raw_content": (("FastAPI async Pydantic validation performance. " if i == 2 else "Generic filler text. ") * 250),
            }
            for i in range(6)
        ]
        selected = select_candidate_chunks_for_embedding(
            docs,
            query="FastAPI Pydantic async performance",
            core_entities=["fastapi", "pydantic", "async"],
            max_doc_chars=12000,
            max_chunks=12,
        )
        self.assertLessEqual(len(selected), 12)
        self.assertTrue(any("FastAPI" in d.get("title", "") for d in selected))

    def test_context_compressor_standard_path_uses_capped_candidates(self):
        fake_embeddings = _RecordingEmbeddings()
        docs = [
            {
                "url": "https://fastapi.tiangolo.com/features",
                "title": "FastAPI Features",
                "raw_content": ("FastAPI uses Pydantic v2 validation and Starlette ASGI performance. " * 400),
            }
        ]
        compressor = ContextCompressor(documents=docs, embeddings=fake_embeddings, similarity_threshold=0.1)

        with patch.dict(os.environ, {"COMPRESSION_THRESHOLD": "100", "MAX_CHUNKS_TO_EMBED": "6"}):
            out = asyncio.run(compressor.async_get_context("FastAPI Pydantic features", max_results=5))

        self.assertIn("FastAPI Features", out)
        self.assertEqual(len(compressor.documents), 1)
        self.assertTrue(fake_embeddings.calls)
        self.assertLessEqual(fake_embeddings.calls[0], 6)

    def test_custom_logs_handler_persists_without_reload(self):
        mock_ws = AsyncMock()
        mock_ws.send_json = AsyncMock()

        with tempfile.TemporaryDirectory() as tmpdir:
            cwd_orig = os.getcwd()
            os.chdir(tmpdir)
            try:
                async def run():
                    handler = CustomLogsHandler(mock_ws, "fast_perf_test")
                    await handler.send_json({"type": "logs", "message": "Step 1"})
                    await handler.send_json({"query": "test topic", "report": "done"})
                    return handler.log_file

                log_path = asyncio.run(run())
                with open(log_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                self.assertEqual(len(saved["events"]), 1)
                self.assertEqual(saved["content"]["query"], "test topic")
                self.assertEqual(saved["content"]["report"], "done")
            finally:
                os.chdir(cwd_orig)

    def test_generate_report_files_runs_exports_concurrently(self):
        async def run():
            with patch("backend.server.server_utils.write_md_to_pdf", new=AsyncMock(return_value="a.pdf")) as p_pdf, \
                 patch("backend.server.server_utils.write_md_to_word", new=AsyncMock(return_value="a.docx")) as p_doc, \
                 patch("backend.server.server_utils.write_text_to_md", new=AsyncMock(return_value="a.md")) as p_md:
                out = await generate_report_files("# Report", "sample")
                self.assertEqual(out, {"pdf": "a.pdf", "docx": "a.docx", "md": "a.md"})
                p_pdf.assert_awaited_once()
                p_doc.assert_awaited_once()
                p_md.assert_awaited_once()

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()

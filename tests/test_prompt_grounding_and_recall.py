import asyncio
import os
import sys
import unittest
from unittest.mock import patch

from langchain_core.embeddings import Embeddings

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from inquirex.actions.query_processing import (
    extract_multi_entity_sub_queries,
    identify_distinct_entities,
)
from inquirex.actions.report_generation import _cap_context, distribute_context_budget
from inquirex.context.compression import (
    ContextCompressor,
    select_candidate_chunks_for_embedding,
)
from inquirex.prompts import PromptFamily
from inquirex.skills.writer import _build_entity_re_retrieval_query
from inquirex.utils.enum import ReportSource, Tone


class _ConstantEmbeddings(Embeddings):
    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[1.0, 0.0] for _ in texts]

    def embed_query(self, text: str) -> list[float]:
        return [1.0, 0.0]


class PromptGroundingAndRecallTests(unittest.TestCase):
    def test_report_and_subtopic_prompts_do_not_request_missing_data_placeholders(self):
        for source in (ReportSource.Web.value, ReportSource.Local.value):
            prompt = PromptFamily.generate_report_prompt(
                question="Compare FastAPI and Django across async support and ecosystem",
                context="Source: https://example.com\nFastAPI supports async ASGI.",
                report_source=source,
            )
            lower = prompt.lower()
            self.assertNotIn("data not available", lower)
            self.assertNotIn("not available in sources", lower)
            self.assertNotIn("not available in the sources", lower)
            self.assertNotIn("destructive capabilities", lower)
            self.assertNotIn("cannot be determined based on the gathered evidence", lower)
            self.assertIn("user's prompt", lower)

        subtopic_prompt = PromptFamily.generate_subtopic_report_prompt(
            current_subtopic="Async Support",
            existing_headers=[],
            relevant_written_contents=[],
            main_topic="FastAPI vs Django",
            context="Some retrieved notes",
            tone=Tone.Objective,
        )
        self.assertIn("established domain knowledge", subtopic_prompt.lower())

        query_prompt = PromptFamily.generate_search_queries_prompt(
            question="Compare FastAPI and Django performance and ORM",
            parent_query="",
            report_type="research_report",
            max_iterations=3,
        )
        self.assertIn("COVER EVERY FACET OF THE USER'S PROMPT", query_prompt)
        self.assertNotIn("Saitama", query_prompt)

    def test_entity_re_retrieval_query_preserves_user_intent(self):
        q1 = _build_entity_re_retrieval_query(
            "Django",
            "Compare FastAPI and Django performance, async support, and admin panel",
            ["FastAPI", "Django"],
        )
        self.assertTrue(q1.startswith("Django "))
        self.assertIn("performance", q1.lower())
        self.assertIn("async", q1.lower())
        self.assertIn("admin", q1.lower())
        self.assertNotIn("destructive", q1.lower())
        self.assertNotIn("FastAPI", q1)

        q2 = _build_entity_re_retrieval_query("Vue", "React vs Vue", ["React", "Vue"])
        self.assertEqual(q2, "Vue key features specifications overview")

    def test_multi_entity_extraction_ignores_criteria_lists(self):
        q = "Compare Python FastAPI and Django across async support, built-in admin, performance, learning curve, and best use cases in a table"
        entities = identify_distinct_entities(q)
        self.assertEqual(entities, ["Python FastAPI", "Django"])

        sub_queries = extract_multi_entity_sub_queries(q)
        self.assertEqual(len(sub_queries), 3)
        self.assertTrue(sub_queries[0].startswith("Python FastAPI "))
        self.assertTrue(sub_queries[1].startswith("Django "))
        self.assertTrue(sub_queries[2].startswith("Python FastAPI vs Django "))
        joined = " ".join(sub_queries).lower()
        self.assertIn("async", joined)
        self.assertNotIn("destructive", joined)

        default_split = extract_multi_entity_sub_queries("React vs Vue")
        self.assertEqual(
            default_split,
            [
                "React key features architecture overview",
                "Vue key features architecture overview",
                "React vs Vue key features architecture overview",
            ],
        )

    def test_lexical_prefilter_preserves_source_diversity(self):
        dominant_doc = {
            "url": "https://example.com/dominant",
            "title": "FastAPI Mega Guide",
            "raw_content": ("FastAPI FastAPI FastAPI performance async Pydantic validation. " * 220),
        }
        second_doc = {
            "url": "https://example.com/benchmarks",
            "title": "Latency Numbers",
            "raw_content": "Benchmark throughput measurements show sub-millisecond routing overhead.",
        }
        third_doc = {
            "url": "https://example.com/security",
            "title": "OAuth2 Security",
            "raw_content": "Built-in OAuth2 JWT dependency injection utilities simplify authentication.",
        }
        selected = select_candidate_chunks_for_embedding(
            [dominant_doc, second_doc, third_doc],
            query="FastAPI performance benchmarks security",
            core_entities=["fastapi"],
            max_chunks=5,
        )
        sources = {d["source"] for d in selected}
        self.assertEqual(len(selected), 5)
        self.assertIn("https://example.com/dominant", sources)
        self.assertIn("https://example.com/benchmarks", sources)
        self.assertIn("https://example.com/security", sources)

    def test_context_compressor_falls_back_instead_of_dropping_all_chunks(self):
        docs = [
            {
                "url": "https://example.com/notes",
                "title": "Web Framework Overview",
                "raw_content": "Starlette handles ASGI routing and middleware pipelines cleanly.",
            }
        ]
        comp = ContextCompressor(documents=docs, embeddings=_ConstantEmbeddings(), similarity_threshold=0.1)
        with patch.dict(os.environ, {"COMPRESSION_THRESHOLD": "8000"}):
            out = asyncio.run(comp.async_get_context("UnrelatedTokenXYZ framework features", max_results=3))
        self.assertIn("Starlette handles ASGI routing", out)

    def test_distribute_context_budget_avoids_starving_paragraphs(self):
        short_block = "Header summary."
        rich_block = "X" * 1000
        text = f"{short_block}\n\n{rich_block}"
        capped = _cap_context(text, max_chars=900)
        self.assertLessEqual(len(capped), 900)
        self.assertTrue(capped.startswith(short_block))
        # Rich block keeps nearly full remaining budget instead of being slashed to 400 chars
        self.assertGreater(len(capped), 800)
        water = distribute_context_budget(["ab", "c" * 500], 100)
        self.assertEqual(water[0], "ab")
        self.assertEqual(len(water[1]), 98)

    def test_blocked_source_urls_fall_back_to_web_search(self):
        from unittest.mock import AsyncMock
        from inquirex.skills.researcher import ResearchConductor

        fake_researcher = type("R", (), {
            "query": "About naruto",
            "agent": "Research Agent",
            "role": "Researcher",
            "cfg": type("Cfg", (), {"curate_sources": False})(),
            "context": None,
            "verbose": False,
            "websocket": None,
            "retrievers": [],
            "source_urls": ["https://www.fandom.com/topics/anime"],
            "complement_source_urls": False,
            "query_domains": [],
            "report_source": "web",
            "research_costs": 0.0,
        })()
        conductor = ResearchConductor(fake_researcher)
        conductor._get_context_by_urls = AsyncMock(return_value=[])
        conductor._get_context_by_web_search = AsyncMock(return_value=["Naruto is a Japanese manga series by Masashi Kishimoto."])

        ctx = asyncio.run(conductor.conduct_research())
        conductor._get_context_by_web_search.assert_awaited_once()
        self.assertIn("Naruto is a Japanese manga series", "\n".join(ctx))

    def test_scraper_falls_back_to_tavily_extract_when_bs_blocked(self):
        from inquirex.scraper.scraper import Scraper
        from inquirex.utils.workers import WorkerPool

        pool = WorkerPool(max_workers=2)
        scraper = Scraper(
            urls=["https://www.fandom.com/topics/anime"],
            user_agent="Mozilla/5.0",
            scraper="bs",
            worker_pool=pool,
        )

        class FakeBS:
            def __init__(self, link, session=None, query=""):
                pass

            def scrape(self):
                return "", [], ""

        class FakeTavilyExtract:
            def __init__(self, link, session=None):
                pass

            def scrape(self):
                return ("Anime portal content " * 15).strip(), [], "Anime | Fandom"

        with patch("inquirex.scraper.scraper.BeautifulSoupScraper", FakeBS), \
             patch("inquirex.scraper.scraper.TavilyExtract", FakeTavilyExtract), \
             patch.dict(os.environ, {"TAVILY_API_KEY": "tvly-test"}):
            res = asyncio.run(scraper.run())

        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["title"], "Anime | Fandom")
        self.assertIn("Anime portal content", res[0]["raw_content"])

    def test_get_context_by_urls_plans_and_emits_subqueries(self):
        from unittest.mock import AsyncMock
        from inquirex.skills.researcher import ResearchConductor

        fake_researcher = type("R", (), {
            "query": "About naruto",
            "verbose": False,
            "websocket": None,
            "query_domains": [],
            "vector_store": None,
            "scraper_manager": type("SM", (), {
                "browse_urls": AsyncMock(return_value=[{"url": "https://example.com", "raw_content": "Naruto Uzumaki lore " * 20}]),
            })(),
            "context_manager": type("CM", (), {
                "get_similar_content_by_query": AsyncMock(return_value=["Naruto Uzumaki is a shinobi."]),
            })(),
        })()
        conductor = ResearchConductor(fake_researcher)
        conductor._get_new_urls = AsyncMock(return_value=["https://example.com"])
        conductor.plan_research = AsyncMock(return_value=["Naruto origin", "Naruto abilities"])

        ctx = asyncio.run(conductor._get_context_by_urls(["https://example.com"]))
        conductor.plan_research.assert_awaited_once()
        self.assertEqual(conductor.researcher.context_manager.get_similar_content_by_query.await_count, 2)
        self.assertIn("Naruto Uzumaki is a shinobi.", ctx)

    def test_youtube_url_routing_and_bot_wall_fallback(self):
        from inquirex.scraper.scraper import Scraper, _is_blocked_or_empty_content
        from inquirex.scraper.youtube import YouTubeScraper, extract_youtube_video_id
        from inquirex.utils.workers import WorkerPool

        self.assertEqual(extract_youtube_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ"), "dQw4w9WgXcQ")
        self.assertEqual(extract_youtube_video_id("https://youtu.be/dQw4w9WgXcQ?t=10"), "dQw4w9WgXcQ")
        self.assertEqual(extract_youtube_video_id("https://www.youtube.com/shorts/abc123XYZ00"), "abc123XYZ00")
        self.assertIsNone(extract_youtube_video_id("https://example.com/article"))

        self.assertTrue(_is_blocked_or_empty_content("Please turn on JavaScript and reload the page. " * 4))
        self.assertFalse(_is_blocked_or_empty_content("Detailed technical documentation about ASGI servers. " * 6))

        pool = WorkerPool(max_workers=2)
        scraper = Scraper(
            urls=["https://www.youtube.com/watch?v=dQw4w9WgXcQ"],
            user_agent="Mozilla/5.0",
            scraper="bs",
            worker_pool=pool,
        )
        self.assertIs(scraper.get_scraper("https://www.youtube.com/watch?v=dQw4w9WgXcQ"), YouTubeScraper)

    def test_github_raw_and_reddit_json_helpers(self):
        from inquirex.scraper.beautiful_soup.beautiful_soup import BeautifulSoupScraper

        class FakeResp:
            def __init__(self, status_code, text="", json_data=None):
                self.status_code = status_code
                self.text = text
                self._json = json_data

            def json(self):
                return self._json

        class FakeSession:
            def get(self, url, **_kwargs):
                if "raw.githubusercontent.com/octocat/Spoon-Knife/main/README.md" in url:
                    return FakeResp(200, text="# Spoon-Knife\n" + ("Repository documentation details. " * 10))
                if "reddit.com/r/python/comments/xyz/post.json" in url:
                    return FakeResp(
                        200,
                        json_data=[
                            {"data": {"children": [{"data": {"title": "FastAPI tips", "selftext": "Use async dependencies cleanly. " * 6}}]}},
                            {"data": {"children": [{"data": {"body": "Great advice on connection pooling."}}]}},
                        ],
                    )
                return FakeResp(404)

        gh = BeautifulSoupScraper("https://github.com/octocat/Spoon-Knife", session=FakeSession())
        gh_text, gh_imgs, gh_title = gh.scrape()
        self.assertEqual(gh_title, "octocat/Spoon-Knife")
        self.assertIn("Repository documentation details", gh_text)
        self.assertEqual(gh_imgs, [])

        rd = BeautifulSoupScraper("https://www.reddit.com/r/python/comments/xyz/post/", session=FakeSession())
        rd_text, _, rd_title = rd.scrape()
        self.assertEqual(rd_title, "FastAPI tips")
        self.assertIn("connection pooling", rd_text)

    def test_generic_prompt_with_youtube_url_preserves_video_context(self):
        from unittest.mock import AsyncMock
        from inquirex.skills.researcher import ResearchConductor

        fake_researcher = type("R", (), {
            "query": "about this link",
            "verbose": False,
            "websocket": None,
            "query_domains": [],
            "vector_store": None,
            "scraper_manager": type("SM", (), {
                "browse_urls": AsyncMock(return_value=[{
                    "url": "https://www.youtube.com/watch?v=dekjXsxUZHE",
                    "title": "Pokemon XYZ Episode 25 Research Battle",
                    "raw_content": "Video Title: Pokemon XYZ Episode 25\nTranscript:\nAsh and Alain battle with Greninja and Charizard. " * 25,
                }]),
            })(),
            "context_manager": type("CM", (), {
                "get_similar_content_by_query": AsyncMock(return_value=[]),
            })(),
        })()
        conductor = ResearchConductor(fake_researcher)
        conductor._get_new_urls = AsyncMock(return_value=["https://www.youtube.com/watch?v=dekjXsxUZHE"])
        conductor.plan_research = AsyncMock(return_value=["Pokemon XYZ Episode 25 summary"])

        ctx = asyncio.run(conductor._get_context_by_urls(["https://www.youtube.com/watch?v=dekjXsxUZHE"]))
        planned_arg = conductor.plan_research.call_args[0][0]
        self.assertIn("Pokemon XYZ Episode 25 Research Battle", planned_arg)
        joined = "\n".join(ctx)
        self.assertIn("Ash and Alain battle with Greninja and Charizard", joined)

    def test_cap_context_scales_down_for_dense_non_ascii_scripts(self):
        telugu_text = ("పోకీమాన్ ఎపిసోడ్ విశ్లేషణ " * 400).strip()
        capped = _cap_context(telugu_text, max_chars=12000)
        self.assertLessEqual(len(capped), 6000)

    def test_prompt_url_overrides_stale_source_urls(self):
        from unittest.mock import AsyncMock
        from inquirex.skills.researcher import ResearchConductor

        fake_researcher = type("R", (), {
            "query": "https://www.youtube.com/watch?v=NQ6gWHMvna8 about this link",
            "agent": "Research Agent",
            "role": "Researcher",
            "cfg": type("Cfg", (), {"curate_sources": False})(),
            "context": None,
            "verbose": False,
            "websocket": None,
            "retrievers": [],
            "source_urls": ["https://www.youtube.com/watch?v=OLD_VIDEO_ID"],
            "complement_source_urls": False,
            "query_domains": [],
            "report_source": "sources",
            "research_costs": 0.0,
        })()
        conductor = ResearchConductor(fake_researcher)
        conductor._get_context_by_urls = AsyncMock(return_value=["New video content"])

        ctx = asyncio.run(conductor.conduct_research())
        conductor._get_context_by_urls.assert_awaited_once_with(["https://www.youtube.com/watch?v=NQ6gWHMvna8"])
        self.assertEqual(ctx, ["New video content"])

    def test_non_streaming_report_fallback_forwards_to_websocket(self):
        from unittest.mock import AsyncMock
        from types import SimpleNamespace
        from inquirex.actions.report_generation import generate_report

        ws = SimpleNamespace(send_json=AsyncMock())
        cfg = SimpleNamespace(
            smart_llm_model="qwen/qwen3.8-27b",
            smart_llm_provider="groq",
            smart_token_limit=2000,
            llm_kwargs={},
            total_words=1000,
            report_format="markdown",
            language="english",
        )
        calls = {"n": 0}

        async def fake_completion(**kwargs):
            calls["n"] += 1
            if kwargs.get("stream"):
                raise RuntimeError("429 OTPM limit")
            return "# Episode Analysis\nFallback report body."

        with patch("inquirex.actions.report_generation.create_chat_completion", side_effect=fake_completion):
            out = asyncio.run(
                generate_report(
                    query="test",
                    context="some context",
                    agent_role_prompt="system",
                    report_type="research_report",
                    tone=SimpleNamespace(value="Objective"),
                    report_source="web",
                    websocket=ws,
                    cfg=cfg,
                )
            )
        self.assertIn("Fallback report body.", out)
        ws.send_json.assert_awaited_once_with({"type": "report", "output": out})


if __name__ == "__main__":
    unittest.main()

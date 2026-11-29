import asyncio
import hashlib
import os
import time
from typing import List, Dict, Set, Optional, Any
from fastapi import WebSocket

from inquirex import InquireXResearcher


class DetailedReport:
    def __init__(
        self,
        query: str,
        report_type: str,
        report_source: str,
        source_urls: List[str] = [],
        document_urls: List[str] = [],
        query_domains: List[str] = [],
        config_path: str = None,
        tone: Any = "",
        websocket: WebSocket = None,
        subtopics: List[Dict] = [],
        headers: Optional[Dict] = None,
        complement_source_urls: bool = False,
        mcp_configs=None,
        mcp_strategy=None,
        max_search_results=None,
        agent=None,
        role=None,
        doc_path=None,
    ):
        self.query = query
        self.report_type = report_type
        self.report_source = report_source
        self.source_urls = source_urls
        self.document_urls = document_urls
        self.query_domains = query_domains
        self.config_path = config_path
        self.tone = tone
        self.websocket = websocket
        self.subtopics = subtopics
        self.headers = headers or {}
        self.complement_source_urls = complement_source_urls
        self.max_search_results = max_search_results
        self.doc_path = doc_path
        
        # Generate a unique research ID for this report
        self.research_id = self._generate_research_id(query)
        
        # Initialize researcher with optional MCP parameters
        inquirex_params = {
            "query": self.query,
            "query_domains": self.query_domains,
            "report_type": "research_report",
            "report_source": self.report_source,
            "source_urls": self.source_urls,
            "document_urls": self.document_urls,
            "config_path": self.config_path,
            "tone": self.tone,
            "websocket": self.websocket,
            "headers": self.headers,
            "complement_source_urls": self.complement_source_urls,
        }
        if agent is not None:
            inquirex_params["agent"] = agent
        if role is not None:
            inquirex_params["role"] = role

        # Add MCP parameters if provided
        if mcp_configs is not None:
            inquirex_params["mcp_configs"] = mcp_configs
        if mcp_strategy is not None:
            inquirex_params["mcp_strategy"] = mcp_strategy

        self.inquirex_researcher = InquireXResearcher(**inquirex_params)

        # Override max_search_results_per_query / doc_path if provided per user
        if max_search_results is not None:
            self.inquirex_researcher.cfg.max_search_results_per_query = int(max_search_results)
        if doc_path:
            self.inquirex_researcher.cfg.doc_path = doc_path
            self.inquirex_researcher.cfg.validate_doc_path()
        self.existing_headers: List[Dict] = []
        self.global_context: List[str] = []
        self.global_written_sections: List[str] = []
        self.global_urls: Set[str] = set(
            self.source_urls) if self.source_urls else set()
        self._state_lock = asyncio.Lock()

    def _generate_research_id(self, query: str) -> str:
        """Generate a unique research ID from query and timestamp."""
        timestamp = str(int(time.time()))
        query_hash = hashlib.md5(query.encode()).hexdigest()[:8]
        return f"detailed_{timestamp}_{query_hash}"

    async def run(self) -> str:
        await self._initial_research()
        subtopics, report_introduction = await asyncio.gather(
            self._get_all_subtopics(),
            self.inquirex_researcher.write_introduction(),
        )
        _, report_body = await self._generate_subtopic_reports(subtopics)
        self.inquirex_researcher.visited_urls.update(self.global_urls)
        report = await self._construct_detailed_report(report_introduction, report_body)
        return report

    async def _initial_research(self) -> None:
        await self.inquirex_researcher.conduct_research()
        self.global_context = self.inquirex_researcher.context
        self.global_urls = self.inquirex_researcher.visited_urls

    async def _get_all_subtopics(self) -> List[Dict]:
        subtopics_data = await self.inquirex_researcher.get_subtopics()

        all_subtopics = []
        if subtopics_data and subtopics_data.subtopics:
            for subtopic in subtopics_data.subtopics:
                all_subtopics.append({"task": subtopic.task})
        else:
            print(f"Unexpected subtopics data format: {subtopics_data}")

        return all_subtopics

    async def _generate_subtopic_reports(self, subtopics: List[Dict]) -> tuple:
        concurrency = max(1, int(os.getenv("DETAILED_SUBTOPIC_CONCURRENCY", "3")))
        sem = asyncio.Semaphore(concurrency)

        async def _run_bounded(subtopic: Dict) -> Dict[str, str]:
            async with sem:
                return await self._get_subtopic_report(subtopic)

        results = await asyncio.gather(*(_run_bounded(subtopic) for subtopic in subtopics))
        subtopic_reports = [res for res in results if res and res.get("report")]
        subtopics_report_body = "".join(f"\n\n\n{res['report']}" for res in subtopic_reports)
        return subtopic_reports, subtopics_report_body

    def _hashable_context(self, input_context: List[str] | List[dict]):
        # Convert context to strings to ensure hashability (handle both strings and dicts from MCP)
        context_items = []
        
        for item in input_context:
            if isinstance(item, dict):
                # Convert dict context to string format
                title = item.get("title", "No title")
                content = item.get("body", item.get("content", ""))
                context_str = f"Title: {title}\nContent: {content}"
                context_items.append(context_str)
            else:
                context_items.append(str(item))
        
        return context_items

    async def _get_subtopic_report(self, subtopic: Dict) -> Dict[str, str]:
        current_subtopic_task = subtopic.get("task")
        async with self._state_lock:
            visited_snapshot = set(self.global_urls)
            context_snapshot = list(set(self._hashable_context(self.global_context)))
            written_snapshot = list(self.global_written_sections)
            headers_snapshot = list(self.existing_headers)

        subtopic_assistant = InquireXResearcher(
            query=current_subtopic_task,
            query_domains=self.query_domains,
            report_type="subtopic_report",
            report_source=self.report_source,
            websocket=self.websocket,
            headers=self.headers,
            parent_query=self.query,
            subtopics=self.subtopics,
            visited_urls=visited_snapshot,
            agent=self.inquirex_researcher.agent,
            role=self.inquirex_researcher.role,
            tone=self.tone,
            complement_source_urls=self.complement_source_urls,
            source_urls=self.source_urls,
            # Propagate MCP configuration so follow-up researchers can use MCP
            mcp_configs=self.inquirex_researcher.mcp_configs,
            mcp_strategy=self.inquirex_researcher.mcp_strategy
        )

        # Propagate max_search_results / doc_path overrides to subtopic researcher
        if self.max_search_results is not None:
            subtopic_assistant.cfg.max_search_results_per_query = int(max_search_results) if (max_search_results := self.max_search_results) is not None else subtopic_assistant.cfg.max_search_results_per_query
        if self.doc_path:
            subtopic_assistant.cfg.doc_path = self.doc_path
            subtopic_assistant.cfg.validate_doc_path()

        subtopic_assistant.context = context_snapshot
        await subtopic_assistant.conduct_research()

        draft_section_titles = await subtopic_assistant.get_draft_section_titles(current_subtopic_task)

        if not isinstance(draft_section_titles, str):
            draft_section_titles = str(draft_section_titles)

        parse_draft_section_titles = self.inquirex_researcher.extract_headers(draft_section_titles)
        parse_draft_section_titles_text = [header.get(
            "text", "") for header in parse_draft_section_titles]

        relevant_contents = await subtopic_assistant.get_similar_written_contents_by_draft_section_titles(
            current_subtopic_task, parse_draft_section_titles_text, written_snapshot
        )

        # Write subtopic report (images are pre-generated at the main research level)
        subtopic_report = await subtopic_assistant.write_report(
            existing_headers=headers_snapshot,
            relevant_written_contents=relevant_contents,
        )

        extracted_sections = self.inquirex_researcher.extract_sections(subtopic_report)
        extracted_headers = self.inquirex_researcher.extract_headers(subtopic_report)
        async with self._state_lock:
            self.global_written_sections.extend(extracted_sections)
            merged_ctx = set(self._hashable_context(self.global_context))
            merged_ctx.update(self._hashable_context(subtopic_assistant.context))
            self.global_context = list(merged_ctx)
            self.global_urls.update(subtopic_assistant.visited_urls)
            self.existing_headers.append({
                "subtopic task": current_subtopic_task,
                "headers": extracted_headers,
            })

        return {"topic": subtopic, "report": subtopic_report}

    async def _construct_detailed_report(self, introduction: str, report_body: str) -> str:
        toc = self.inquirex_researcher.table_of_contents(report_body)
        conclusion = await self.inquirex_researcher.write_report_conclusion(report_body)
        conclusion_with_references = self.inquirex_researcher.add_references(
            conclusion, self.inquirex_researcher.visited_urls)
        report = f"{introduction}\n\n{toc}\n\n{report_body}\n\n{conclusion_with_references}"
        
        # Note: Images are now pre-generated during conduct_research() and embedded during write_report()
        return report

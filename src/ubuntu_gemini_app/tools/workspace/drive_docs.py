"""Google Drive and Google Docs tools."""

from __future__ import annotations

from typing import Any

from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition
from ubuntu_gemini_app.tools.workspace.auth import WorkspaceAuthManager


def _extract_doc_text(doc: dict[str, Any]) -> str:
    chunks: list[str] = []
    for element in doc.get("body", {}).get("content", []) or []:
        para = element.get("paragraph")
        if para:
            for pe in para.get("elements", []) or []:
                text_run = pe.get("textRun")
                if text_run and text_run.get("content"):
                    chunks.append(text_run["content"])
        table = element.get("table")
        if table:
            for row in table.get("tableRows", []) or []:
                row_cells = []
                for cell in row.get("tableCells", []) or []:
                    cell_txt = []
                    for ce in cell.get("content", []) or []:
                        p = ce.get("paragraph")
                        if p:
                            for pe in p.get("elements", []) or []:
                                tr = pe.get("textRun")
                                if tr and tr.get("content"):
                                    cell_txt.append(tr["content"].strip())
                    row_cells.append(" ".join(t for t in cell_txt if t))
                chunks.append(" | ".join(row_cells) + "\n")
    return "".join(chunks)


def _doc_end_index(doc: dict[str, Any]) -> int:
    content = doc.get("body", {}).get("content", []) or []
    if not content:
        return 1
    end_idx = int(content[-1].get("endIndex", 1))
    return max(1, end_idx - 1)


class DriveDocsTools:
    """Wraps Google Drive v3 and Google Docs v1 API calls."""

    def __init__(self, auth: WorkspaceAuthManager) -> None:
        self._auth = auth

    def _drive(self) -> Any:
        return self._auth.get_service("drive", "v3")

    def _docs(self) -> Any:
        return self._auth.get_service("docs", "v1")

    def drive_search(self, query: str, max_results: int = 15) -> dict[str, Any]:
        svc = self._drive()
        escaped = query.replace("'", "\\'")
        q = f"name contains '{escaped}' and trashed = false" if query.strip() else "trashed = false"
        resp = (
            svc.files()
            .list(
                q=q,
                pageSize=max(1, min(int(max_results), 30)),
                fields="files(id, name, mimeType, modifiedTime, webViewLink)",
                orderBy="modifiedTime desc",
            )
            .execute()
        )
        files = resp.get("files", []) or []
        return {"status": "ok", "count": len(files), "files": files}

    def docs_read(self, doc_id: str, max_chars: int = 8000) -> dict[str, Any]:
        svc = self._docs()
        doc = svc.documents().get(documentId=doc_id).execute()
        text = _extract_doc_text(doc)
        return {
            "status": "ok",
            "doc_id": doc.get("documentId", doc_id),
            "title": doc.get("title", ""),
            "content": text[:max_chars],
            "truncated": len(text) > max_chars,
        }

    def docs_create(self, title: str, content: str = "") -> dict[str, Any]:
        svc = self._docs()
        doc = svc.documents().create(body={"title": title}).execute()
        doc_id = doc["documentId"]
        if content:
            svc.documents().batchUpdate(
                documentId=doc_id,
                body={
                    "requests": [
                        {"insertText": {"location": {"index": 1}, "text": content}}
                    ]
                },
            ).execute()
        return {
            "status": "created",
            "doc_id": doc_id,
            "title": title,
            "url": f"https://docs.google.com/document/d/{doc_id}/edit",
        }

    def docs_append(self, doc_id: str, text: str) -> dict[str, Any]:
        svc = self._docs()
        doc = svc.documents().get(documentId=doc_id).execute()
        end_idx = _doc_end_index(doc)
        svc.documents().batchUpdate(
            documentId=doc_id,
            body={
                "requests": [
                    {"insertText": {"location": {"index": end_idx}, "text": text}}
                ]
            },
        ).execute()
        return {"status": "appended", "doc_id": doc_id, "chars": len(text)}

    def docs_replace_all(self, doc_id: str, content: str) -> dict[str, Any]:
        svc = self._docs()
        doc = svc.documents().get(documentId=doc_id).execute()
        end_idx = _doc_end_index(doc)
        requests: list[dict[str, Any]] = []
        if end_idx > 1:
            requests.append(
                {"deleteContentRange": {"range": {"startIndex": 1, "endIndex": end_idx}}}
            )
        if content:
            requests.append({"insertText": {"location": {"index": 1}, "text": content}})
        if requests:
            svc.documents().batchUpdate(
                documentId=doc_id, body={"requests": requests}
            ).execute()
        return {"status": "replaced", "doc_id": doc_id, "chars": len(content)}

    def get_tools(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name="drive_search",
                description="Search files and Google Docs in Google Drive by name.",
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "max_results": {"type": "integer"},
                    },
                    "required": ["query"],
                },
                handler=self.drive_search,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="docs_read",
                description="Read the text contents of a Google Doc by document ID.",
                parameters={
                    "type": "object",
                    "properties": {
                        "doc_id": {"type": "string"},
                        "max_chars": {"type": "integer"},
                    },
                    "required": ["doc_id"],
                },
                handler=self.docs_read,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="docs_create",
                description="Create a new Google Doc with a title and optional initial content.",
                parameters={
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["title"],
                },
                handler=self.docs_create,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="docs_append",
                description="Append text to the end of an existing Google Doc.",
                parameters={
                    "type": "object",
                    "properties": {
                        "doc_id": {"type": "string"},
                        "text": {"type": "string"},
                    },
                    "required": ["doc_id", "text"],
                },
                handler=self.docs_append,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="docs_replace_all",
                description="Overwrite the entire content of a Google Doc (destructive — requires confirmation).",
                parameters={
                    "type": "object",
                    "properties": {
                        "doc_id": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["doc_id", "content"],
                },
                handler=self.docs_replace_all,
                risk_tier=RiskTier.CONFIRM_REQUIRED,
                summary_builder=lambda a: (
                    f"Overwrite entire Google Doc '{a.get('doc_id')}' ({len(str(a.get('content', '')))} chars)"
                ),
            ),
        ]

"""A minimal MCP server (stdio, standard library only): search plain-text notes in $NOTES_DIR.

It exists to show the bridge end to end: `ael mcp sync` turns its tools into
capabilities. Real servers (filesystem, git, databases, ...) work the same way.
"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(os.environ.get("NOTES_DIR", ".")).resolve()
TOOLS = [
    {"name": "search", "description": "Lines of the notes that contain a word (case-insensitive).",
     "inputSchema": {"type": "object", "required": ["query"], "properties": {
         "query": {"type": "string", "description": "the word or phrase"},
         "maxResults": {"type": "integer", "description": "at most this many lines (default 10)"}}},
     "annotations": {"readOnlyHint": True}},
    {"name": "list_notes", "description": "The note files.", "inputSchema": {"type": "object", "properties": {}},
     "annotations": {"readOnlyHint": True}},
]


def notes():
    return sorted(p for p in ROOT.rglob("*") if p.suffix in (".txt", ".md") and p.is_file())


def call(name, args):
    if name == "list_notes":
        files = [str(p.relative_to(ROOT)) for p in notes()]
        return {"content": [{"type": "text", "text": "\n".join(files)}], "structuredContent": {"files": files}}
    if name == "search":
        word, hits = str(args["query"]).lower(), []
        for p in notes():
            for n, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if word in line.lower():
                    hits.append({"file": str(p.relative_to(ROOT)), "line": n, "text": line.strip()})
        hits = hits[: int(args.get("maxResults", 10))]
        text = "\n".join(f"{h['file']}:{h['line']}: {h['text']}" for h in hits) or "no matches"
        return {"content": [{"type": "text", "text": text}], "structuredContent": {"hits": hits}}
    return {"content": [{"type": "text", "text": f"unknown tool {name}"}], "isError": True}


for line in sys.stdin:
    msg = json.loads(line)
    rid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if rid is None:
        continue  # notifications
    if method == "initialize":
        out = {"result": {"protocolVersion": params.get("protocolVersion"), "capabilities": {"tools": {}},
                          "serverInfo": {"name": "notes", "version": "1.0"}}}
    elif method == "tools/list":
        out = {"result": {"tools": TOOLS}}
    elif method == "tools/call":
        out = {"result": call(params.get("name"), params.get("arguments") or {})}
    else:
        out = {"error": {"code": -32601, "message": f"method not found: {method}"}}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, **out}) + "\n")
    sys.stdout.flush()

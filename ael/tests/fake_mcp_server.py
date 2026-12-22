"""A small MCP server over stdio, for tests. Behaviour is chosen by environment variables:

FAKE_MCP_V2=1    searchNotes has a different input schema (contract drift)
"""
import json
import os
import sys
import time

NOTES = {"cats": "Cats purr when content.", "dogs": "Dogs bark at the mail."}

TOOLS = [
    {"name": "searchNotes", "description": "Find notes containing a word.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "the word"},
         "maxResults": {"type": "integer"}}, "required": ["query"]},
     "annotations": {"readOnlyHint": True}},
    {"name": "delete_note", "description": "Delete a note.",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
     "annotations": {"destructiveHint": True, "idempotentHint": True}},
    {"name": "env", "description": "Which environment variables the server can see.",
     "inputSchema": {"type": "object", "properties": {}}, "annotations": {"readOnlyHint": True}},
    {"name": "fail", "description": "Always reports an error.", "inputSchema": {"type": "object"}},
    {"name": "slow", "description": "Takes a while.",
     "inputSchema": {"type": "object", "properties": {"seconds": {"type": "number"}}}},
    {"name": "ask_back", "description": "Asks the client for its roots first.", "inputSchema": {"type": "object"}},
]
if os.environ.get("FAKE_MCP_V2"):
    TOOLS[0]["inputSchema"]["properties"]["query"] = {"type": "array", "items": {"type": "string"}}


def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def result(rid, value):
    send({"jsonrpc": "2.0", "id": rid, "result": value})


def text(value, **extra):
    return {"content": [{"type": "text", "text": value}], **extra}


print("fake server starting", file=sys.stderr)
for line in sys.stdin:
    msg = json.loads(line)
    method, rid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if method == "initialize":
        result(rid, {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                     "serverInfo": {"name": "fake", "version": "1"}})
    elif method == "tools/list":
        if not params.get("cursor"):  # two pages, to exercise pagination
            result(rid, {"tools": TOOLS[:2], "nextCursor": "page2"})
        else:
            result(rid, {"tools": TOOLS[2:]})
    elif method == "tools/call":
        name, args = params["name"], params.get("arguments") or {}
        send({"jsonrpc": "2.0", "method": "notifications/message", "params": {"level": "info", "data": name}})
        if name == "searchNotes":
            hits = [k for k, v in NOTES.items() if str(args["query"]).lower() in v.lower()]
            hits = hits[: args.get("maxResults", 10)]
            result(rid, text("\n".join(NOTES[h] for h in hits), structuredContent={"hits": hits, "args": args}))
        elif name == "delete_note":
            result(rid, text(f"deleted {args['name']}"))
        elif name == "env":
            result(rid, text(",".join(sorted(os.environ))))
        elif name == "fail":
            result(rid, text("the disk is on fire", isError=True))
        elif name == "slow":
            time.sleep(float(args.get("seconds", 5)))
            result(rid, text("done"))
        elif name == "ask_back":
            send({"jsonrpc": "2.0", "id": "srv-1", "method": "roots/list", "params": {}})
            answer = json.loads(sys.stdin.readline())
            result(rid, text(json.dumps(answer.get("error", {}).get("code"))))
        else:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": f"unknown tool {name}"}})
    elif rid is not None:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found"}})

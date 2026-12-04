"""Expose an Agentify manifest as an MCP server (stdio). Works with Claude Desktop, Claude Code, Cursor, etc."""
import asyncio, json
import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from .core import Agentify


def build(af: Agentify) -> Server:
    srv = Server(f"agentify-{af.app['name'].lower().replace(' ', '-')}")

    @srv.list_tools()
    async def _list():
        tools = [types.Tool(name=t["name"], description=af.describe(t), inputSchema=af.json_schema(t),
                            annotations=types.ToolAnnotations(readOnlyHint=t["risk"] == "read",
                                                              destructiveHint=t["risk"] == "destructive"))
                 for t in af.tools.values()]
        tools.append(types.Tool(name="describe_app", description="What this legacy app does, its tools and their risk levels. Call first.",
                                inputSchema={"type": "object", "properties": {}}, annotations=types.ToolAnnotations(readOnlyHint=True)))
        tools.append(types.Tool(name="list_pending_actions", description="Previews waiting for confirmation or human approval.",
                                inputSchema={"type": "object", "properties": {}}, annotations=types.ToolAnnotations(readOnlyHint=True)))
        return tools

    @srv.call_tool()
    async def _call(name: str, arguments: dict):
        if name == "describe_app":
            res = {"app": af.app["name"], "purpose": af.app.get("purpose"),
                   "tools": [{"name": t["name"], "risk": t["risk"], "description": t["description"]} for t in af.tools.values()],
                   "rules": ["Write tools: call once for a preview, show it to the user, then call again with confirm_token.",
                             "Destructive tools also need a human to approve the action_id outside the chat.",
                             "Amounts are rupees, dates are ISO, phone numbers are redacted."]}
        elif name == "list_pending_actions":
            res = {"pending": af.pending()}
        else:
            res = await asyncio.to_thread(af.run, name, arguments or {})
        return [types.TextContent(type="text", text=json.dumps(res, ensure_ascii=False, indent=1))]

    return srv


async def serve(af: Agentify):
    srv = build(af)
    async with stdio_server() as (r, w):
        await srv.run(r, w, srv.create_initialization_options())

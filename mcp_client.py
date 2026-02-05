#!/usr/bin/env python3
"""
MCP-enabled LLM Client

Connects to MCP servers and provides tool access to OpenAI or Anthropic models.

Usage:
    python mcp_client.py --model claude-sonnet-4-20250514
    python mcp_client.py --model gpt-4o
    python mcp_client.py --model claude-haiku-4-20250514 --prompt "What tasks do I have?"
"""

import argparse
import asyncio
import json
import os
from contextlib import AsyncExitStack
from pathlib import Path

from dotenv import load_dotenv
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

load_dotenv()

# Global debug flag
DEBUG = False


# Load MCP OAuth config from Claude's config
def load_mcp_config() -> dict[str, dict]:
    """Load MCP OAuth credentials from Claude's config."""
    # Try to find the config with OAuth tokens
    for path in [
        Path.home() / ".claude" / ".credentials.json",
        Path.home() / ".claude" / "mcp_keys.json",
        Path.home() / ".claude" / "settings.json",
    ]:
        if path.exists():
            try:
                data = json.loads(path.read_text())
                if "mcpOAuth" in data:
                    return data["mcpOAuth"]
            except (json.JSONDecodeError, KeyError):
                continue

    return {}


# MCP Server configurations
MCP_SERVERS = {
    "taskmanager": {
        "url": "https://mcp.brooksmcmillin.com/mcp",
        "oauth_key": "taskmanager|f109044213053021",
    },
    "email": {
        "url": "https://mcp-email.brooksmcmillin.com/mcp",
        "oauth_key": "email|78df778c1702c5aa",
    },
}


async def connect_to_server(
    stack: AsyncExitStack,
    name: str,
    url: str,
    access_token: str,
    timeout: float = 30.0,
) -> ClientSession | None:
    """Connect to an MCP server via streamable HTTP with OAuth."""
    headers = {"Authorization": f"Bearer {access_token}"}

    try:
        if DEBUG:
            print(f"  [{name}] Opening HTTP transport to {url}...")
        read, write, _ = await asyncio.wait_for(
            stack.enter_async_context(streamablehttp_client(url, headers=headers)),
            timeout=timeout,
        )
        if DEBUG:
            print(f"  [{name}] Creating session...")
        session = await stack.enter_async_context(ClientSession(read, write))
        if DEBUG:
            print(f"  [{name}] Initializing...")
        await asyncio.wait_for(session.initialize(), timeout=timeout)
        return session
    except asyncio.TimeoutError:
        print(f"  ✗ Connection to {name} timed out after {timeout}s")
        return None
    except Exception as e:
        print(f"  ✗ Failed to connect to {name}: {e}")
        return None


async def get_all_tools(
    sessions: dict[str, ClientSession],
    failed_servers: list[str] | None = None,
) -> list[dict]:
    """Fetch tools from all connected MCP servers."""
    all_tools = []
    to_remove = []
    for server_name, session in sessions.items():
        try:
            result = await session.list_tools()
            for tool in result.tools:
                all_tools.append({
                    "server": server_name,
                    "name": tool.name,
                    "description": tool.description or "",
                    "input_schema": tool.inputSchema,
                })
        except Exception as e:
            print(f"  ✗ Failed to list tools from {server_name}: {e}")
            to_remove.append(server_name)
    # Remove failed servers from sessions
    for name in to_remove:
        del sessions[name]
        if failed_servers is not None:
            failed_servers.append(name)
    return all_tools


def tools_for_openai(tools: list[dict]) -> list[dict]:
    """Convert MCP tools to OpenAI format."""
    return [
        {
            "type": "function",
            "function": {
                "name": f"{t['server']}__{t['name']}",
                "description": f"[{t['server']}] {t['description']}",
                "parameters": t["input_schema"],
            }
        }
        for t in tools
    ]


def tools_for_anthropic(tools: list[dict]) -> list[dict]:
    """Convert MCP tools to Anthropic format."""
    return [
        {
            "name": f"{t['server']}__{t['name']}",
            "description": f"[{t['server']}] {t['description']}",
            "input_schema": t["input_schema"],
        }
        for t in tools
    ]


async def call_tool(
    sessions: dict[str, ClientSession],
    tool_name: str,
    arguments: dict,
) -> str:
    """Call a tool on the appropriate MCP server."""
    # Tool name format: server__toolname
    if "__" not in tool_name:
        return f"Error: Invalid tool name format: {tool_name}"

    server_name, actual_tool_name = tool_name.split("__", 1)

    if server_name not in sessions:
        return f"Error: Unknown server: {server_name}"

    if DEBUG:
        print(f"\n[DEBUG] MCP Request to {server_name}:")
        print(f"  Tool: {actual_tool_name}")
        print(f"  Arguments: {json.dumps(arguments, indent=2)}")

    session = sessions[server_name]
    try:
        result = await session.call_tool(actual_tool_name, arguments)

        if DEBUG:
            print(f"\n[DEBUG] MCP Response from {server_name}:")
            print(f"  isError: {result.isError}")
            print(f"  Content ({len(result.content)} items):")
            for i, item in enumerate(result.content):
                print(f"    [{i}] {type(item).__name__}: {item}")

        # Extract text content from result
        if result.content:
            texts = [c.text for c in result.content if hasattr(c, "text")]
            return "\n".join(texts) if texts else str(result.content)
        return "Tool executed successfully (no output)"
    except Exception as e:
        if DEBUG:
            print(f"\n[DEBUG] MCP Error: {e}")
        return f"Error calling tool: {e}"


async def run_openai(
    sessions: dict[str, ClientSession],
    tools: list[dict],
    model: str,
    prompt: str,
    system: str,
) -> str:
    """Run a conversation with OpenAI."""
    import openai

    client = openai.OpenAI()
    openai_tools = tools_for_openai(tools)

    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": prompt},
    ]

    turn = 0
    while True:
        turn += 1
        if DEBUG:
            print(f"\n{'='*60}")
            print(f"[DEBUG] OpenAI API Request (turn {turn})")
            print(f"{'='*60}")
            print(f"\n[Model]: {model}")
            print(f"\n[Tools] ({len(openai_tools)} total):")
            print(json.dumps(openai_tools, indent=2))
            print(f"\n[Messages] ({len(messages)} total):")
            print(json.dumps(messages, indent=2, default=str))
            print(f"{'='*60}\n")

        response = client.chat.completions.create(
            model=model,
            messages=messages,
            tools=openai_tools if openai_tools else None,
        )

        msg = response.choices[0].message

        if DEBUG:
            print(f"\n[DEBUG] OpenAI Response:")
            print(json.dumps(msg.model_dump(), indent=2, default=str))

        messages.append(msg.model_dump())

        # Check if we need to call tools
        if not msg.tool_calls:
            return msg.content or "(no response)"

        # Process tool calls
        for tool_call in msg.tool_calls:
            tool_name = tool_call.function.name
            arguments = json.loads(tool_call.function.arguments)

            print(f"  → Calling tool: {tool_name}")
            result = await call_tool(sessions, tool_name, arguments)

            messages.append({
                "role": "tool",
                "tool_call_id": tool_call.id,
                "content": result,
            })


async def run_anthropic(
    sessions: dict[str, ClientSession],
    tools: list[dict],
    model: str,
    prompt: str,
    system: str,
) -> str:
    """Run a conversation with Anthropic."""
    import anthropic

    client = anthropic.Anthropic()
    anthropic_tools = tools_for_anthropic(tools)

    messages = [{"role": "user", "content": prompt}]

    turn = 0
    while True:
        turn += 1
        if DEBUG:
            print(f"\n{'='*60}")
            print(f"[DEBUG] Anthropic API Request (turn {turn})")
            print(f"{'='*60}")
            print(f"\n[Model]: {model}")
            print(f"\n[System]: {system}")
            print(f"\n[Tools] ({len(anthropic_tools)} total):")
            print(json.dumps(anthropic_tools, indent=2))
            print(f"\n[Messages] ({len(messages)} total):")
            print(json.dumps(messages, indent=2, default=str))
            print(f"{'='*60}\n")

        response = client.messages.create(
            model=model,
            max_tokens=4096,
            system=system,
            messages=messages,
            tools=anthropic_tools if anthropic_tools else None,
        )

        if DEBUG:
            print(f"\n[DEBUG] Anthropic Response:")
            print(f"  stop_reason: {response.stop_reason}")
            print(f"  content: {json.dumps([c.model_dump() for c in response.content], indent=2, default=str)}")

        # Check for tool use
        tool_uses = [b for b in response.content if b.type == "tool_use"]

        if not tool_uses:
            # Return text response
            texts = [b.text for b in response.content if b.type == "text"]
            return "\n".join(texts) if texts else "(no response)"

        # Add assistant response to messages
        messages.append({"role": "assistant", "content": response.content})

        # Process tool calls
        tool_results = []
        for tool_use in tool_uses:
            tool_name = tool_use.name
            arguments = tool_use.input

            print(f"  → Calling tool: {tool_name}")
            result = await call_tool(sessions, tool_name, arguments)

            tool_results.append({
                "type": "tool_result",
                "tool_use_id": tool_use.id,
                "content": result,
            })

        messages.append({"role": "user", "content": tool_results})


def get_provider(model: str) -> str:
    """Determine provider from model name."""
    if model.startswith("claude"):
        return "anthropic"
    elif model.startswith("gpt") or model.startswith("o1") or model.startswith("o3"):
        return "openai"
    else:
        raise ValueError(f"Unknown model provider for: {model}")


async def main():
    parser = argparse.ArgumentParser(description="MCP-enabled LLM Client")
    parser.add_argument("--model", "-m", required=True, help="Model name (e.g., claude-sonnet-4-20250514, gpt-4o)")
    parser.add_argument("--prompt", "-p", help="Single prompt to run (otherwise interactive mode)")
    parser.add_argument("--system", "-s", default="You are a helpful assistant with access to task management and email tools.", help="System prompt")
    parser.add_argument("--list-tools", action="store_true", help="List available tools and exit")
    parser.add_argument("--token", help="OAuth access token (reads from Claude config if not provided)")
    parser.add_argument("--debug", "-d", action="store_true", help="Print MCP requests and responses")
    args = parser.parse_args()

    global DEBUG
    DEBUG = args.debug

    provider = get_provider(args.model)

    # Check for API keys
    if provider == "openai" and not os.environ.get("OPENAI_API_KEY"):
        print("Error: OPENAI_API_KEY not set")
        return
    if provider == "anthropic" and not os.environ.get("ANTHROPIC_API_KEY"):
        print("Error: ANTHROPIC_API_KEY not set")
        return

    # Load OAuth config
    mcp_oauth = load_mcp_config()

    print("Connecting to MCP servers...")

    async with AsyncExitStack() as stack:
        sessions: dict[str, ClientSession] = {}

        for name, config in MCP_SERVERS.items():
            if DEBUG:
                print(f"  [{name}] Starting connection...")
            oauth_key = config["oauth_key"]
            url = config["url"]

            # Get access token
            if args.token:
                access_token = args.token
            elif oauth_key in mcp_oauth:
                access_token = mcp_oauth[oauth_key].get("accessToken")
            else:
                print(f"  ✗ No OAuth token for {name}")
                continue

            if not access_token:
                print(f"  ✗ No access token for {name}")
                continue

            session = await connect_to_server(stack, name, url, access_token)
            if session:
                sessions[name] = session
                print(f"  ✓ Connected to {name}")

        if not sessions:
            print("Error: No MCP servers connected")
            return

        # Get all tools
        tools = await get_all_tools(sessions)
        print(f"  {len(tools)} tools available\n")

        if args.list_tools:
            for tool in tools:
                print(f"  {tool['server']}__{tool['name']}")
                if tool['description']:
                    desc = tool['description'][:80]
                    print(f"    {desc}{'...' if len(tool['description']) > 80 else ''}")
                print()
            return

        # Run prompt or interactive mode
        if args.prompt:
            print(f"Prompt: {args.prompt}\n")
            if provider == "openai":
                result = await run_openai(sessions, tools, args.model, args.prompt, args.system)
            else:
                result = await run_anthropic(sessions, tools, args.model, args.prompt, args.system)
            print(f"\nResponse:\n{result}")
        else:
            # Interactive mode
            print(f"Interactive mode with {args.model}. Type 'quit' to exit.\n")
            while True:
                try:
                    prompt = input("You: ").strip()
                    if prompt.lower() in ("quit", "exit", "q"):
                        break
                    if not prompt:
                        continue

                    if provider == "openai":
                        result = await run_openai(sessions, tools, args.model, prompt, args.system)
                    else:
                        result = await run_anthropic(sessions, tools, args.model, prompt, args.system)
                    print(f"\nAssistant: {result}\n")
                except KeyboardInterrupt:
                    print("\nExiting...")
                    break


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except* Exception:
        # Suppress cleanup errors from broken server connections
        pass

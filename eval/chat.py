"""Chat with a local Ollama model that can use golf_mcp.py's tools.

Unlike run_eval.py, tools really run here: the model picks a tool, the MCP
server executes it, and the model writes an answer from the result. Every
question is logged to eval/chat_log.jsonl so good test questions can be
copied into questions.jsonl later.

    python -X utf8 eval/chat.py
    python -X utf8 eval/chat.py --model llama3.1:8b --think

Type /reset to clear the conversation, /quit to exit.
"""
import argparse
import asyncio
import json
import sys
from datetime import datetime

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from run_eval import EVAL_DIR, OLLAMA, REPO, system_prompt

MAX_TOOL_ROUNDS = 5
LOG = EVAL_DIR / "chat_log.jsonl"


def to_ollama(tools):
    return [{"type": "function", "function": {
        "name": t.name, "description": t.description or "", "parameters": t.inputSchema}}
        for t in tools]


async def chat(a):
    params = StdioServerParameters(
        command=sys.executable, args=["-X", "utf8", str(REPO / "golf_mcp.py")], cwd=str(REPO),
    )
    print("Starting golf_mcp.py ...")
    async with stdio_client(params, errlog=open("nul" if sys.platform == "win32" else "/dev/null", "w")) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            tools = to_ollama((await session.list_tools()).tools)
            print(f"{len(tools)} tools loaded. Model {a.model}. Type /quit to exit, /reset to start over.\n")

            history = [{"role": "system", "content": system_prompt(init.instructions)}]
            async with httpx.AsyncClient(timeout=600) as client:
                while True:
                    q = (await asyncio.to_thread(input, "you> ")).strip()
                    if not q:
                        continue
                    if q == "/quit":
                        break
                    if q == "/reset":
                        history = history[:1]
                        print("(conversation cleared)\n")
                        continue

                    history.append({"role": "user", "content": q})
                    used = []
                    for _ in range(MAX_TOOL_ROUNDS):
                        r = await client.post(OLLAMA, json={
                            "model": a.model, "messages": history, "tools": tools,
                            "stream": False, "think": a.think,
                            "options": {"num_ctx": a.ctx, "temperature": 0},
                        })
                        r.raise_for_status()
                        resp = r.json()
                        msg = resp["message"]
                        history.append(msg)
                        calls = msg.get("tool_calls") or []
                        if not calls:
                            break
                        for c in calls:
                            name, args = c["function"]["name"], c["function"].get("arguments") or {}
                            print(f"  [tool] {name}({json.dumps(args)})")
                            try:
                                result = await session.call_tool(name, args)
                                text = "\n".join(p.text for p in result.content if hasattr(p, "text"))
                            except Exception as e:  # bad tool name or arguments
                                text = f"Error: {e}"
                            used.append({"tool": name, "args": args, "result": text})
                            history.append({"role": "tool", "tool_name": name, "content": text})

                    answer = msg.get("content") or "(no answer)"
                    tokens = resp.get("prompt_eval_count") or 0
                    print(f"\nmodel> {answer}\n")
                    if tokens >= a.ctx * 0.9:
                        print(f"  (warning: conversation is {tokens} tokens, near the {a.ctx} limit; /reset soon)\n")

                    with open(LOG, "a", encoding="utf-8") as f:
                        f.write(json.dumps({
                            "time": datetime.now().isoformat(timespec="seconds"), "model": a.model,
                            "question": q, "tools": used, "answer": answer,
                        }) + "\n")


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--model", default="qwen3:8b")
    p.add_argument("--ctx", type=int, default=16384)
    p.add_argument("--think", action="store_true")
    asyncio.run(chat(p.parse_args()))


if __name__ == "__main__":
    main()

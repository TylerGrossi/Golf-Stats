"""Score a local Ollama model on picking the right golf_mcp.py tool.

Launches golf_mcp.py over stdio as a real MCP client, hands its tool list to
an Ollama model, asks each question in questions.jsonl, and checks the tool
and arguments the model chose. Tools are never executed; this measures
tool *selection* only.

    python -X utf8 eval/run_eval.py                      # qwen3:8b, all questions
    python -X utf8 eval/run_eval.py --model llama3.1:8b
    python -X utf8 eval/run_eval.py --think --limit 5    # let qwen3 reason first
"""
import argparse
import asyncio
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

EVAL_DIR = Path(__file__).resolve().parent
REPO = EVAL_DIR.parent
OLLAMA = "http://127.0.0.1:11434/api/chat"

# Real clients (Claude apps) tell the model today's date; without it, "since July"
# can't be resolved to a year.
SYSTEM = (
    f"Today is {datetime.now():%Y-%m-%d}. You are a golf analytics assistant for Tyler. "
    "Use the provided tools to answer questions about Tyler's golf data. If a question "
    "doesn't need his data, answer directly without calling a tool."
)


async def fetch_tools():
    """Start golf_mcp.py and return its tools in Ollama's format, defaults, and
    the server's instructions (which Claude also receives)."""
    params = StdioServerParameters(
        command=sys.executable, args=["-X", "utf8", str(REPO / "golf_mcp.py")], cwd=str(REPO)
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            listed = (await session.list_tools()).tools
    tools, defaults = [], {}
    for t in listed:
        tools.append({"type": "function", "function": {
            "name": t.name, "description": t.description or "", "parameters": t.inputSchema}})
        props = t.inputSchema.get("properties", {})
        defaults[t.name] = {k: v["default"] for k, v in props.items() if "default" in v}
    return tools, defaults, init.instructions or ""


def system_prompt(instructions):
    return SYSTEM + ("\n\n" + instructions if instructions else "")


def arg_ok(expected, actual):
    """Compare one argument. Strings are case-insensitive; '~x' means 'contains x';
    a list means any of these values is fine."""
    if isinstance(expected, list):
        return any(arg_ok(e, actual) for e in expected)
    if actual is None:
        return False
    if isinstance(expected, str):
        a = str(actual).strip().lower()
        if expected.startswith("~"):
            return expected[1:].lower() in a
        return a == expected.lower()
    try:
        return float(actual) == float(expected)
    except (TypeError, ValueError):
        return False


def score(item, call, defaults):
    """Return (tool_ok, args_ok, bad_args) for one question."""
    expect = item["expect"]
    if call is None:  # "none" in expect means answering without a tool is also fine
        ok = not expect or "none" in expect
        return ok, ok, []
    if call["name"] not in expect:
        return False, False, []
    given = {**defaults.get(call["name"], {}), **call["arguments"]}
    bad = [k for k, v in item.get("args", {}).items() if not arg_ok(v, given.get(k))]
    return True, not bad, bad


def ask(client, model, tools, system, question, ctx, think):
    body = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": question}],
        "tools": tools,
        "stream": False,
        "think": think,
        "options": {"num_ctx": ctx, "temperature": 0},
    }
    r = client.post(OLLAMA, json=body, timeout=600)
    r.raise_for_status()
    return r.json()


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--model", default="qwen3:8b")
    p.add_argument("--ctx", type=int, default=16384, help="context window passed to Ollama")
    p.add_argument("--think", action="store_true", help="let reasoning models think first")
    p.add_argument("--limit", type=int, help="only run the first N questions")
    p.add_argument("--questions", default=str(EVAL_DIR / "questions.jsonl"))
    a = p.parse_args()

    items = [json.loads(l) for l in open(a.questions, encoding="utf-8") if l.strip()]
    items = items[: a.limit] if a.limit else items

    print("Loading tools from golf_mcp.py ...")
    tools, defaults, instructions = asyncio.run(fetch_tools())
    system = system_prompt(instructions)
    print(f"{len(tools)} tools. Model {a.model}, context {a.ctx}, think={a.think}\n")

    rows = []
    with httpx.Client() as client:
        for item in items:
            t0 = time.time()
            resp = ask(client, a.model, tools, system, item["q"], a.ctx, a.think)
            secs = time.time() - t0
            calls = resp["message"].get("tool_calls") or []
            call = calls[0]["function"] if calls else None
            if call and isinstance(call.get("arguments"), str):
                call["arguments"] = json.loads(call["arguments"] or "{}")
            tool_ok, args_ok, bad = score(item, call, defaults)
            rows.append({
                "id": item["id"], "question": item["q"], "expected": item["expect"],
                "expected_args": item.get("args", {}),
                "got": call["name"] if call else None,
                "got_args": call["arguments"] if call else None,
                "n_calls": len(calls), "tool_ok": tool_ok, "args_ok": args_ok,
                "bad_args": bad, "prompt_tokens": resp.get("prompt_eval_count"),
                "seconds": round(secs, 1),
                "reply": None if call else (resp["message"].get("content") or "")[:300],
            })
            mark = "OK " if args_ok else ("ARG" if tool_ok else "X  ")
            print(f"[{mark}] Q{item['id']:>2} {secs:5.1f}s  {call['name'] if call else '(no tool)'}")

    n = len(rows)
    tool_hits = sum(r["tool_ok"] for r in rows)
    arg_hits = sum(r["args_ok"] for r in rows)
    max_prompt = max((r["prompt_tokens"] or 0) for r in rows)

    print(f"\nModel: {a.model}   Questions: {n}")
    print(f"Right tool:        {tool_hits}/{n}  ({tool_hits / n:.0%})")
    print(f"Right tool + args: {arg_hits}/{n}  ({arg_hits / n:.0%})")
    print(f"Prompt size:       {max_prompt} tokens (context {a.ctx})")
    if max_prompt >= a.ctx:
        print("WARNING: prompt filled the context window; tool descriptions were cut off.")
    misses = [r for r in rows if not r["args_ok"]]
    if misses:
        print("\nMisses:")
        for r in misses:
            print(f"  Q{r['id']} \"{r['question']}\"")
            print(f"      expected {r['expected'] or '(no tool)'} {r['expected_args'] or ''}")
            print(f"      got      {r['got'] or '(no tool)'} {r['got_args'] or ''}")

    out_dir = EVAL_DIR / "results"
    out_dir.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = (a.model.replace(":", "-").replace("/", "-") + ("-think" if a.think else "")
            + "_" + Path(a.questions).stem)
    out = out_dir / f"{name}_{stamp}.json"
    out.write_text(json.dumps({
        "model": a.model, "think": a.think, "ctx": a.ctx, "questions": n,
        "tool_accuracy": tool_hits / n, "tool_and_args_accuracy": arg_hits / n,
        "prompt_tokens": max_prompt, "results": rows,
    }, indent=2), encoding="utf-8")
    print(f"\nSaved {out.relative_to(REPO)}")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
Mini-Agent — 最小可运行的 AI Agent

参考 Hermes Agent (~40,000 行生产代码) 的架构，提炼出 Agent 的 7 个最小必要组件：
  1. LLM 客户端      — 调用语言模型
  2. 系统提示词       — 定义 Agent 行为
  3. 工具 Schema      — 描述可用工具
  4. 工具处理函数     — 实际执行操作
  5. 工具分发表       — 路由工具名称到函数
  6. 对话循环         — LLM 调用→工具执行→循环
  7. 消息历史         — 维护对话上下文

依赖: pip install openai
用法: python mini_agent.py
"""

import os
import sys

# Windows 管道模式下 stdio 默认编码可能非 UTF-8，导致中文输入损坏和流式输出崩溃
for _stream in (sys.stdin, sys.stdout, sys.stderr):
    if _stream and hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

import json
import re
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from openai import OpenAI


def _load_dotenv():
    """从 .env 文件加载环境变量，.env 文件优先于系统环境变量"""
    env_path = Path(__file__).parent / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if key:
            os.environ[key] = value

_load_dotenv()


# ============================================================================
# ① 工具 Schema 定义
#    对应 Hermes tools/registry.py get_definitions() — 生成 OpenAI function-calling 格式
# ============================================================================

TOOL_SCHEMAS = [
    {
        "name": "run_command",
        "description": "Execute a shell command and return stdout, stderr, and exit code.",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "The shell command to execute"},
                "workdir": {"type": "string", "description": "Working directory (default: current)"},
                "timeout": {"type": "integer", "description": "Timeout in seconds (default: 120)", "default": 120},
            },
            "required": ["command"],
        },
    },
    {
        "name": "read_file",
        "description": "Read a text file's contents with line numbers. Supports pagination via offset/limit.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path to file (absolute or relative)"},
                "offset": {"type": "integer", "description": "Start line number, 1-indexed (default: 1)", "default": 1},
                "limit": {"type": "integer", "description": "Max lines to read (default: 500)", "default": 500},
            },
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": "Write content to a file. Creates parent directories if needed. Overwrites existing content.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path to write"},
                "content": {"type": "string", "description": "Content to write"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "search_files",
        "description": "Search file contents by regex pattern or find files by glob pattern.",
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Regex pattern for content search, or glob for file search"},
                "path": {"type": "string", "description": "Directory to search in (default: current directory)", "default": "."},
                "search_type": {
                    "type": "string",
                    "enum": ["content", "files"],
                    "description": "'content' to grep inside files, 'files' to find by name (default: content)",
                    "default": "content",
                },
            },
            "required": ["pattern"],
        },
    },
]

# 包装为 OpenAI function-calling 格式 
TOOLS = [{"type": "function", "function": s} for s in TOOL_SCHEMAS]


# ============================================================================
# ② 工具处理函数
#    对应 Hermes tools/*.py — 每个 handler 签名: (args: dict) -> str (JSON)
# ============================================================================

def handle_run_command(args: dict) -> str:
    """对应 Hermes tools/terminal_tool.py — 执行 Shell 命令"""
    command = args["command"]
    workdir = args.get("workdir", ".")
    timeout = min(args.get("timeout", 120), 300)  # 上限 300s

    try:
        result = subprocess.run(
            command, shell=True, cwd=workdir, timeout=timeout,
            capture_output=True, text=True,
        )
        return json.dumps({
            "stdout": result.stdout[-5000:],      # 截断防止超长输出
            "stderr": result.stderr[-2000:],
            "returncode": result.returncode,
        }, ensure_ascii=False)
    except subprocess.TimeoutExpired:
        return json.dumps({"error": f"Command timed out after {timeout}s", "returncode": -1})
    except Exception as e:
        return json.dumps({"error": str(e), "returncode": -1})


def handle_read_file(args: dict) -> str:
    """对应 Hermes tools/file_tools.py read_file — 读取文件内容带行号"""
    path = Path(args["path"])
    offset = args.get("offset", 1)
    limit = args.get("limit", 500)

    if not path.exists():
        return json.dumps({"error": f"File not found: {path}"})
    if not path.is_file():
        return json.dumps({"error": f"Not a file: {path}"})

    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        selected = lines[offset - 1 : offset - 1 + limit]
        # 带行号格式: "  1  | content" — 类似 Hermes 的 awk 输出
        numbered = [f"{i + offset:>6}\t{line}" for i, line in enumerate(selected)]
        return json.dumps({
            "content": "\n".join(numbered),
            "total_lines": len(lines),
            "shown": f"lines {offset}-{offset + len(selected) - 1}",
        }, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": str(e)})


def handle_write_file(args: dict) -> str:
    """对应 Hermes tools/file_tools.py write_file — 写入文件"""
    path = Path(args["path"])
    content = args["content"]

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return json.dumps({
            "success": True,
            "path": str(path),
            "bytes_written": len(content.encode("utf-8")),
        })
    except Exception as e:
        return json.dumps({"error": str(e)})


def handle_search_files(args: dict) -> str:
    """对应 Hermes tools/file_tools.py search — 搜索文件内容或文件名"""
    pattern = args["pattern"]
    search_path = Path(args.get("path", "."))
    search_type = args.get("search_type", "content")

    results = []
    try:
        if search_type == "files":
            # glob 模式: 按文件名匹配
            for p in search_path.rglob(pattern):
                if p.is_file() and len(results) < 50:
                    results.append({"path": str(p)})
        else:
            # content 模式: 正则搜索文件内容
            regex = re.compile(pattern, re.IGNORECASE)
            for p in search_path.rglob("*"):
                if not p.is_file() or len(results) >= 30:
                    break
                # 跳过二进制和大文件
                if p.stat().st_size > 100_000:
                    continue
                try:
                    for i, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                        if regex.search(line):
                            results.append({
                                "path": str(p),
                                "line": i,
                                "content": line.strip()[:200],
                            })
                            if len(results) >= 30:
                                break
                except Exception:
                    continue
        return json.dumps({"results": results, "count": len(results)}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": str(e)})


# ============================================================================
# 工具分发表
# ============================================================================

TOOL_HANDLERS = {
    "run_command": handle_run_command,
    "read_file": handle_read_file,
    "write_file": handle_write_file,
    "search_files": handle_search_files,
}


# ============================================================================
# 系统提示词
# ============================================================================

SYSTEM_PROMPT = f"""You are a helpful AI assistant with access to tools for executing commands, \
reading/writing files, and searching code.

IMPORTANT RULES:
- When you say you will do something, immediately call the appropriate tool in the same response.
- Do NOT just describe what you would do — actually execute it using tools.
- Use absolute paths when writing or reading files.
- After completing a task, summarize what you did.

Working directory: {os.getcwd()}
Operating system: {os.name}
When using relative paths, they resolve against the working directory above."""


# ============================================================================
# MiniAgent 类 — Agent 核心
# ============================================================================

class MiniAgent:
    """最小 AI Agent — 封装 LLM 调用 + 工具执行 + 对话循环"""

    def __init__(self, model: str = "gpt-4o", base_url: str = None, api_key: str = None,
                 max_iterations: int = 20):
        # 对应 Hermes agent_init.py: 构建 LLM 客户端
        self.client = OpenAI(
            api_key=api_key or os.environ.get("OPENAI_API_KEY"),
            base_url=base_url or os.environ.get("OPENAI_BASE_URL"),
        )
        self.model = model
        self.max_iterations = max_iterations
        self.messages: list[dict] = []  # 消息历史

    # ------------------------------------------------------------------
    # 流式 API 调用 
    #
    # 关键: 流式响应中 tool_calls 以 delta 增量片段到达，必须按 index 累积:
    #   chunk 1: {id:"call_xxx", function:{name:"read_file"}}
    #   chunk 2: {function:{arguments:'{"pat'}}
    #   chunk 3: {function:{arguments:'h":"/tmp/test.txt"}'}}
    # 流结束后构造统一响应对象，使下游 run() 不感知流式/非流式差异
    # ------------------------------------------------------------------

    @staticmethod
    def _sanitize(text: str) -> str:
        """清除非法 UTF-16 代理字符（某些 API 流式返回中会出现）"""
        return text.encode("utf-8", errors="ignore").decode("utf-8")

    def _stream_api_call(self, messages: list[dict], tools: list[dict]) -> SimpleNamespace:
        """流式调用 LLM，实时打印文本，累积 tool_calls，返回统一响应对象"""
        content_parts = []
        tool_calls_acc: dict[int, dict] = {}  # index → {id, function: {name, arguments}}
        finish_reason = None

        stream = self.client.chat.completions.create(
            model=self.model,
            messages=messages,
            tools=tools if tools else None,
            stream=True,
            max_tokens=8192,
        )

        stdout_encoding = getattr(sys.stdout, "encoding", "utf-8") or "utf-8"

        for chunk in stream:
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            delta = choice.delta

            # 实时打印文本内容（流式输出的核心体验）
            if delta.content:
                text = self._sanitize(delta.content)
                content_parts.append(text)
                try:
                    print(text, end="", flush=True)
                except UnicodeEncodeError:
                    # Windows GBK 终端可能无法输出 emoji 等 Unicode 字符
                    safe = text.encode(stdout_encoding, errors="replace").decode(stdout_encoding, errors="replace")
                    print(safe, end="", flush=True)

            # 累积 tool_call delta 片段
            if delta.tool_calls:
                for tc_delta in delta.tool_calls:
                    idx = tc_delta.index
                    if idx not in tool_calls_acc:
                        tool_calls_acc[idx] = {
                            "id": tc_delta.id or "",
                            "function": {"name": "", "arguments": ""},
                        }
                    if tc_delta.id:
                        tool_calls_acc[idx]["id"] = tc_delta.id
                    if tc_delta.function.name:
                        tool_calls_acc[idx]["function"]["name"] = tc_delta.function.name
                    if tc_delta.function.arguments:
                        tool_calls_acc[idx]["function"]["arguments"] += self._sanitize(tc_delta.function.arguments)

            if choice.finish_reason:
                finish_reason = choice.finish_reason

        # 构造与非流式格式一致的响应对象 — 下游 run() 无需区分流式/非流式
        tool_calls_list = None
        if tool_calls_acc:
            tool_calls_list = []
            for idx in sorted(tool_calls_acc):
                tc = tool_calls_acc[idx]
                tool_calls_list.append(SimpleNamespace(
                    id=tc["id"],
                    function=SimpleNamespace(
                        name=tc["function"]["name"],
                        arguments=tc["function"]["arguments"],
                    ),
                ))

        full_content = "".join(content_parts) if content_parts else None
        return SimpleNamespace(
            choices=[SimpleNamespace(
                finish_reason=finish_reason or "stop",
                message=SimpleNamespace(
                    role="assistant",
                    content=full_content,
                    tool_calls=tool_calls_list,
                ),
            )],
        )

    # ------------------------------------------------------------------
    # 工具分发 — 对应 Hermes tool_executor.py + tool_dispatch_helpers.py
    # ------------------------------------------------------------------

    def _dispatch_tool(self, tool_call) -> dict:
        """执行单个工具调用，返回 tool result 消息 dict"""
        name = tool_call.function.name
        try:
            args = json.loads(tool_call.function.arguments)
        except (json.JSONDecodeError, TypeError):
            args = {}

        handler = TOOL_HANDLERS.get(name)
        if not handler:
            result = json.dumps({"error": f"Unknown tool: {name}"})
        else:
            try:
                result = handler(args)
            except Exception as e:
                result = json.dumps({"error": f"Tool '{name}' failed: {e}"})

        return {
            "role": "tool",
            "content": str(result),
            "tool_call_id": tool_call.id,
        }

    # ------------------------------------------------------------------
    # Agent 主循环
    # 核心骨架:
    #   while iterations < max:
    #       response = call_llm(messages, tools)
    #       if response has tool_calls:
    #           execute tools → append results → loop back
    #       else:
    #           return final_text  # 任务完成
    # ------------------------------------------------------------------

    def run(self, user_message: str) -> str:
        """运行 Agent: 用户消息 → LLM 调用 → 工具执行 → 循环 → 最终回复"""
        self.messages.append({"role": "user", "content": user_message})

        for iteration in range(self.max_iterations):
            # 组装 API 请求: system prompt + 对话历史
            api_messages = [{"role": "system", "content": SYSTEM_PROMPT}] + self.messages

            # 带重试的 API 调用
            response = None
            for attempt in range(3):
                try:
                    response = self._stream_api_call(api_messages, TOOLS)
                    break
                except Exception as e:
                    if attempt < 2:
                        wait = 2 ** attempt
                        print(f"\n  [retry in {wait}s: {e}]")
                        time.sleep(wait)
                    else:
                        return f"[API error after retries: {e}]"

            assistant_msg = response.choices[0].message

            # 无工具调用 → 任务完成，返回最终文本
            if not assistant_msg.tool_calls:
                self.messages.append({"role": "assistant", "content": assistant_msg.content})
                return assistant_msg.content or ""

            # 有工具调用 → 追加 assistant 消息（含 tool_calls），执行工具
            self.messages.append({
                "role": "assistant",
                "content": assistant_msg.content,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        },
                    }
                    for tc in assistant_msg.tool_calls
                ],
            })

            # 逐个执行工具并追加结果
            for tc in assistant_msg.tool_calls:
                print(f"\n  \033[36m[tool: {tc.function.name}]\033[0m", flush=True)
                result_msg = self._dispatch_tool(tc)
                self.messages.append(result_msg)

            print()  # 工具执行完毕后的空行分隔

        return "[Agent reached maximum iterations]"


# ============================================================================
# CLI 入口
# ============================================================================

def main():
    import argparse

    parser = argparse.ArgumentParser(description="Mini-Agent: 最小可运行的 AI Agent")
    parser.add_argument("--model", default=os.environ.get("MINI_AGENT_MODEL", "gpt-4o"),
                        help="Model name (default: gpt-4o)")
    parser.add_argument("--base-url", default=os.environ.get("OPENAI_BASE_URL"),
                        help="OpenAI-compatible API base URL")
    parser.add_argument("--api-key", default=os.environ.get("OPENAI_API_KEY"),
                        help="API key (or set OPENAI_API_KEY)")
    parser.add_argument("--max-iterations", type=int, default=20,
                        help="Max agent loop iterations (default: 20)")
    args = parser.parse_args()

    if not args.api_key:
        print("Error: Set OPENAI_API_KEY or pass --api-key")
        sys.exit(1)

    agent = MiniAgent(
        model=args.model,
        base_url=args.base_url,
        api_key=args.api_key,
        max_iterations=args.max_iterations,
    )

    print(f"\n\033[1mMini-Agent\033[0m (model: {args.model})")
    print(f"Working dir: {os.getcwd()}")
    print("Type 'exit' or Ctrl+C to quit")
    print("-" * 50)

    while True:
        try:
            user_input = input("\n\033[32m>\033[0m ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nGoodbye!")
            break

        if not user_input or user_input.lower() in ("exit", "quit"):
            print("Goodbye!")
            break

        try:
            response = agent.run(user_input)
            if response:
                print()  # 流式输出后的尾部换行
        except KeyboardInterrupt:
            print("\n\033[33m[interrupted]\033[0m")
        except Exception as e:
            print(f"\n\033[31m[error: {e}]\033[0m")


if __name__ == "__main__":
    main()

# Mini-Agent - 最小可运行的 AI Agent

Mini-Agent 是一个基于 Hermes Agent 架构的简化版本，它包含了 Agent 的 7 个最小必要组件。

## 功能点

- LLM 客户端 - 调用语言模型
- 系统提示词 - 定义 Agent 行为
- 工具 Schema - 描述可用工具
- 工具处理函数 - 实际执行操作
- 工具分发表 - 路由工具名称到函数
- 对话循环 - LLM 调用→工具执行→循环
- 消息历史 - 维护对话上下文

## 安装依赖

```bash
pip install openai
```

## 使用方法

```bash
python mini_agent.py
```

## 主要功能

- 从 `.env` 文件加载环境变量。
- 定义工具 Schema 和处理函数。
- 提供工具分发表，用于路由工具名称到函数。
- 使用系统提示词来定义 Agent 行为。
- 实现了 MiniAgent 类，封装了 LLM 调用、工具执行和对话循环。
- 提供了 CLI 入口，简化了交互过程。
"""Сервер инструментов для чата с поддержкой MCP по stdio."""
import argparse
import asyncio
import json
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool,TextContent
from tenderchat.runtime import AgentTools,Memory
from tenderchat.sources import Demo,Kontur
from tenderchat.documents import SafeError
from tenderchat.catalog import GROUPS
from tenderchat.llm import PROMPT


async def run():
    p = argparse.ArgumentParser()
    p.add_argument('--source',choices=['demo','kontur'],default='demo')
    p.add_argument('--db')
    args = p.parse_args()
    source = Demo() if args.source=='demo' else Kontur()
    mem = Memory(args.source,args.db)
    t = AgentTools(source,mem)
    t.enabled.update(GROUPS)
    app = Server('tender-chat',version='1.0',instructions=PROMPT)
    lock = asyncio.Lock()

    @app.list_tools()
    async def tools():
        return [Tool(name=f['name'],description=f['description'],inputSchema=f['parameters'])
                for entry in t.schemas() for f in [entry['function']] if f['name']!='load_tools']

    @app.call_tool()
    async def execute(name,arguments):
        async with lock:
            if name=='load_tools':
                raise ValueError('Клиент MCP уже получил все инструменты.')
            t.new_drafts.clear()
            try:
                data = await asyncio.to_thread(t.invoke,name,arguments or {})
                return [TextContent(type='text',text=json.dumps(data,ensure_ascii=False))]
            except SafeError as err:
                raise ValueError(str(err)) from None
            except Exception:
                raise ValueError('Не удалось выполнить действие. Проверьте конфигурацию.') from None

    try:
        async with stdio_server() as (reader,writer):
            await app.run(reader,writer,app.create_initialization_options())
    finally:
        mem.close()


if __name__=='__main__':
    asyncio.run(run())

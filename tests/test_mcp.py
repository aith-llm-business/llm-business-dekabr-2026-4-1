import asyncio
import json
import sys
import unittest
from pathlib import Path

try:
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client
    AVAILABLE = True
except ImportError:
    AVAILABLE = False


@unittest.skipUnless(AVAILABLE,'Нет пакета mcp')
class MCPTest(unittest.TestCase):
    def test_real_stdio(self):
        async def run():
            root = Path(__file__).resolve().parents[1]
            args = ['-B',str(root/'mcp_server.py'),'--db',':memory:']
            async with stdio_client(StdioServerParameters(command=sys.executable,args=args)) as (r,w):
                async with ClientSession(r,w) as c:
                    server = await c.initialize()
                    self.assertIn('собственник',server.instructions)
                    names = {t.name for t in (await c.list_tools()).tools}
                    self.assertEqual(len(names),12)
                    self.assertNotIn('confirm',names)
                    async def call(name,params):
                        result = await c.call_tool(name,params)
                        self.assertFalse(result.isError)
                        return json.loads(result.content[0].text)
                    found = await call('search_tenders',{})
                    self.assertEqual(found['candidates'][0]['id'],'T101')
                    hits = await call('find_evidence',{'tender_id':'T101','term':'акт'})
                    self.assertEqual(hits['snippets'][0]['location'],'п. 4.2')
                    pending = await call('propose_decision',{'tender_id':'T101','status':'Отклонена'})
                    self.assertFalse(pending['applied'])
                    self.assertEqual((await call('context',{}))['decisions'],[])
        asyncio.run(asyncio.wait_for(run(),timeout=30))

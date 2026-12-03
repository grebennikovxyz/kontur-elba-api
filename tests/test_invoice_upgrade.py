import asyncio
import base64
from contextlib import asynccontextmanager
from copy import deepcopy
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import sys

from test_workflow import BANK, BILL, BODY, CARD, ExampleElba, ORG, SELLER, run_tool, uuid4
from api import ElbaError
from card_file import read_card
from invoice import render
from payment import payment_text
from pypdf import PdfReader
from io import BytesIO


class InvoiceLayout(unittest.TestCase):
    def setUp(self):
        self.bill = dict(deepcopy(BODY), number="А-001", sumsWithNds=False)
        self.bank = ExampleElba().call("list_bank_accounts")["bankAccounts"][0]
        self.org = {"inn":"780000000000"}

    def test_payment_order_amount_identity_and_delimiters(self):
        text = payment_text(self.bill, SELLER, self.org, self.bank, Decimal("219.60"))
        fields = text.split("|")
        self.assertEqual(fields[0], "ST00012")
        self.assertEqual([f.split("=")[0] for f in fields[1:6]], ["Name","PersonalAcc","BankName","BIC","CorrespAcc"])
        self.assertIn("Name=ИП Агентов Кодекс Крабович", fields)
        self.assertIn("PayeeINN=780000000000", fields)
        self.assertFalse(any(f.startswith("KPP=") for f in fields))
        self.assertIn("Sum=21960", fields)
        self.assertIn("Purpose=Оплата по счёту № А-001 от 03.12.2026", fields)
        self.assertNotEqual(text, payment_text(dict(self.bill,number="А-002"), SELLER,self.org,self.bank,Decimal("219.60")))
        same_number = dict(self.bill, id=str(uuid4()))
        self.assertNotEqual(payment_text(same_number,SELLER,self.org,self.bank,Decimal("219.60")),
                            payment_text(dict(same_number,id=str(uuid4())),SELLER,self.org,self.bank,Decimal("219.60")))
        with self.assertRaises(ElbaError):
            payment_text(self.bill,"ООО | Тест",self.org,self.bank,Decimal(1))
        with self.assertRaises(ElbaError):
            payment_text(self.bill,SELLER,self.org,self.bank,Decimal("1.001"))

    def test_multipage_items_and_profile(self):
        self.bill["warehouseItems"] *= 75
        data = render(self.bill, SELLER,self.org,self.bank,CARD,
                      {"address":"Учебный адрес", "signer_role":"ИП","signer_name":"Агентов К. К."})
        pages = PdfReader(BytesIO(data)).pages
        self.assertGreater(len(pages), 1)
        texts = [p.extract_text() for p in pages]
        self.assertIn("Товары (работы, услуги)", texts[1])
        self.assertIn("Учебный адрес", texts[0])
        combined = "\n".join(texts)
        self.assertEqual(combined.count("Печать каталога"), 75)
        self.assertEqual(" ".join(combined.split()).count("Оплата по QR"), 1)
        self.assertIn("16 470,00", combined)
        self.assertIn("Агентов К. К.",texts[-1])

    def test_inline_files(self):
        data = "ООО «Пример»".encode()
        file = {"id":"1","mimeType":"text/plain","size":len(data),"data":base64.b64encode(data).decode()}
        self.assertEqual(read_card(file)["untrusted_document_text"], data.decode())
        with self.assertRaises(ElbaError):
            read_card(dict(file, size=len(data)+1))
        with self.assertRaises(ElbaError):
            read_card(dict(file,digest={"value":"X"*43}))
        pdf = render(self.bill, SELLER,self.org,self.bank,CARD)
        self.assertIn(SELLER,read_card(dict(file,mimeType="application/pdf",size=len(pdf),data=base64.b64encode(pdf).decode()))["untrusted_document_text"])

    def test_invalid_payment_fields_before_creation(self):
        with tempfile.TemporaryDirectory() as state, patch.dict(os.environ,{"LOCALAPPDATA":state}):
            api=ExampleElba()
            with self.assertRaises(ElbaError):
                run_tool("issue_document",{"kind":"bill","request_id":str(uuid4()),"document":dict(BODY,number="А|2"),
                         "seller_name":SELLER,"contractor_card":CARD},api)
            self.assertFalse(api.writes)

    def test_upgrade_existing_profile(self):
        from contextlib import closing
        from ledger import connect
        from workflow import profile
        with tempfile.TemporaryDirectory() as state, patch.dict(os.environ,{"LOCALAPPDATA":state}):
            with closing(connect()) as conn, conn:
                conn.execute("CREATE TABLE seller (org TEXT PRIMARY KEY,name TEXT NOT NULL,bank TEXT)")
                conn.execute("INSERT INTO seller VALUES (?,?,?)",(ORG,SELLER,BANK))
            self.assertEqual(profile(ORG),(SELLER,BANK,{}))
            run_tool("set_seller_profile",{"organizationId":ORG,"seller_name":SELLER,"print_details":{"signer_name":"Агентов К. К."}},ExampleElba())
            self.assertEqual(profile(ORG),(SELLER,BANK,{"signer_name":"Агентов К. К."}))


class ModernElba(ExampleElba):
    key = "synthetic-local-test"

    def call(self,name,**args):
        if name == "list_organizations":
            return {"organizations":[{"id":ORG,"inn":"780000000000"},{"id":"00000000-0000-4000-8000-000000000001","inn":"7900000000"}]}
        if name == "search_products":
            return {"id":BILL,"status":"inProcess","type":"searchProducts"}
        if name == "get_long_running_tasks":
            return {"status":"completed","result":{"products":[]}}
        return super().call(name,**args)


@asynccontextmanager
async def wire(state):
    env = {k:os.environ[k] for k in ("SYSTEMROOT","WINDIR","TEMP","TMP") if k in os.environ}
    env["LOCALAPPDATA"] = state
    child = await asyncio.create_subprocess_exec(sys.executable,"-B",__file__,"--server",env=env,
        stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,limit=2_000_000)
    async def rpc(method, params=None, caps=None):
        meta = {"io.modelcontextprotocol/protocolVersion":"2026-07-28",
                "io.modelcontextprotocol/clientCapabilities":caps or {},
                "io.modelcontextprotocol/clientInfo":{"name":"test","version":"1"}}
        msg = {"jsonrpc":"2.0","id":str(uuid4()),"method":method,"params":{**(params or {}),"_meta":meta}}
        child.stdin.write((json.dumps(msg)+"\n").encode())
        await child.stdin.drain()
        line = await asyncio.wait_for(child.stdout.readline(),20)
        return json.loads(line)
    try:
        yield rpc
    finally:
        child.stdin.close()
        await asyncio.wait_for(child.wait(),10)


class ModernProtocol(unittest.IsolatedAsyncioTestCase):
    async def test_extensions_and_reconnect(self):
        caps={"extensions":{"io.modelcontextprotocol/tasks":{},"io.modelcontextprotocol/files":{}},"elicitation":{"form":{}}}
        with tempfile.TemporaryDirectory() as state:
            async with wire(state) as rpc:
                discovery = (await rpc("server/discover"))["result"]["capabilities"]
                self.assertIn("io.modelcontextprotocol/skills",discovery["extensions"])
                skill = (await rpc("skills/list"))["result"]["skills"][0]
                uri = {"uri":skill["uri"]}
                self.assertEqual((await rpc("skills/get",uri))["result"]["skill"], skill)
                text = (await rpc("resources/read",uri))["result"]["contents"][0]["text"].encode()
                self.assertEqual("sha256:"+hashlib.sha256(text).hexdigest(),skill["resources"][0]["digest"])
                self.assertEqual((await rpc("resources/read",{"uri":"file:///no"}))["error"]["code"],-32602)
                legacy_tools = (await rpc("tools/list"))["result"]["tools"]
                self.assertNotIn("read_requisites_file",[t["name"] for t in legacy_tools])
                tools = (await rpc("tools/list",caps=caps))["result"]["tools"]
                self.assertIn("read_requisites_file",[t["name"] for t in tools])
                args = {"kind":"bill","document":BODY,"request_id":str(uuid4()),"contractor_card":CARD,"seller_name":SELLER}
                call = {"name":"issue_document","arguments":args}
                form = (await rpc("tools/call",call,caps))["result"]
                self.assertEqual(form["resultType"],"input_required")
                choices=form["inputRequests"]["seller"]["params"]["requestedSchema"]["properties"]["organizationId"]["oneOf"]
                def reply(action):
                    return dict(call,requestState=form["requestState"],inputResponses={"seller":{
                        "action":action,"content":{"organizationId":choices[1]["const"]}}})
                self.assertTrue((await rpc("tools/call",reply("decline"),caps))["result"]["isError"])
                done=(await rpc("tools/call",reply("accept"),caps))["result"]
                self.assertEqual(done["content"][1]["resource"]["mimeType"],"application/pdf")
                search={"name":"search_products","arguments":{"organizationId":choices[0]["const"],"body":{"filter":{"productName":"Товар"}}}}
                task=(await rpc("tools/call",search,caps))["result"]
                self.assertEqual((task["resultType"], task["status"]),("task","working"))
                cancel=(await rpc("tools/call",search,caps))["result"]["taskId"]
                self.assertEqual((await rpc("tasks/cancel",{"taskId":cancel},caps))["result"]["resultType"],"complete")
                self.assertEqual((await rpc("tasks/get",{"taskId":cancel},caps))["result"]["status"],"cancelled")
            async with wire(state) as rpc:
                key={"taskId":task["taskId"]}
                self.assertEqual((await rpc("tasks/get",key))["error"]["code"],-32021)
                done=(await rpc("tasks/get",key,caps))["result"]
                self.assertEqual(done["status"],"completed")
                self.assertEqual(json.loads(done["result"]["content"][0]["text"]),{"products":[]})


if __name__ == "__main__" and "--server" in sys.argv:
    from server import main
    api=ModernElba()
    with patch("server.Client", return_value=api), patch("onboarding.Client", return_value=api), patch("mcp_tasks.Client",return_value=api):
        asyncio.run(main())

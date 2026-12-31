import base64,io,zipfile,json,tempfile,unittest
from pathlib import Path
import sys
from vektor.webapp import App
from mvp_tests.auth_fixture import CREDS, login
from vektor.importer import extract_file
from vektor.contracts import ContractError

class ImportTests(unittest.TestCase):
    def data(self,ext,b):
        return dict(ext=ext,content=base64.b64encode(b).decode(),synthetic=True)
    def test_text(self):
        for encoding in ('cp1251','utf-8-sig'):
            for ext in ('txt','md'):
                self.assertEqual(extract_file(self.data(ext,'Привет'.encode(encoding))),'Привет')
    def test_subtitles(self):
        for ext in ('srt','vtt'):
            text='WEBVTT\n\n1\n00:00:02.100 --> 00:00:03.100\n<v Ирина>Пришлю протокол завтра.</v>'
            self.assertEqual(extract_file(self.data(ext,text.encode())),'Ирина: Пришлю протокол завтра.')
    def test_invalid(self):
        for ext,b in [('docx',b'broken'),('txt',b'a'*12001),('pdf',b'a'),('txt',b'')]:
            with self.assertRaises(ContractError):extract_file(self.data(ext,b))
    def test_pdf_text_layer_and_api(self):
        root=Path(__file__).resolve().parents[1]
        raw=(root/'demo/demo-risk.pdf').read_bytes()
        expected=(root/'demo/demo-risk.txt').read_text(encoding='utf8').strip()
        self.assertEqual(extract_file(self.data('pdf',raw)),expected)
        with tempfile.TemporaryDirectory() as tmp:
            app=App(runtime=tmp,credentials=CREDS); auth=login(app)
            def call(route,d):
                raw=json.dumps(d).encode()
                status=[]
                res=b''.join(app({'PATH_INFO':route,'REQUEST_METHOD':'POST','CONTENT_TYPE':'application/json','CONTENT_LENGTH':str(len(raw)),'wsgi.input':io.BytesIO(raw),**auth},lambda s,h:status.append(s)))
                self.assertEqual(status,['200 OK'],res[:200])
                return json.loads(res)
            text=call('/api/import',self.data('pdf',raw))['text']
            r=call('/api/analyze',{'text':text,'synthetic':True})
            self.assertEqual(len(r['items']),5)
            self.assertEqual(r['items'][1]['status'],'требует согласования')
            self.assertEqual(r['items'][2]['status'],'противоречит')
            d=call('/api/drafts',{'review_token':r['review_token'],'version':r['version'],'decisions':[{'id':'M02','decision':'override','override_reason':'Получено письменное согласование'},{'id':'M03','decision':'clarify'}]})
            self.assertIn('15%',d['email'])
            self.assertIn('40 календарных дней',d['email'])
    def test_pdf_without_text_and_encrypted(self):
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'vendor'))
        from pypdf import PdfWriter
        for encrypted in (False,True):
            w=PdfWriter()
            w.add_blank_page(width=600,height=800)
            if encrypted: w.encrypt('password')
            b=io.BytesIO(); w.write(b)
            with self.assertRaises(ContractError):
                extract_file(self.data('pdf',b.getvalue()))
    def test_flow(self):
        f=io.BytesIO()
        with zipfile.ZipFile(f,'w') as z:
            z.writestr('word/document.xml','<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:p><w:r><w:t>Ирина: Подтверждаю </w:t></w:r><w:r><w:t>скидку 8%.</w:t></w:r></w:p></w:document>')
        with tempfile.TemporaryDirectory() as tmp:
            app=App(runtime=tmp,credentials=CREDS); auth=login(app)
            def call(route,d=None):
                raw=json.dumps(d).encode()
                status=[]
                res=b''.join(app({'PATH_INFO':route,'REQUEST_METHOD':'POST' if d else 'GET','CONTENT_TYPE':'application/json','CONTENT_LENGTH':str(len(raw)),'wsgi.input':io.BytesIO(raw),**auth},lambda s,h:status.append(s)))
                self.assertEqual(status,['200 OK'],res[:200])
                return json.loads(res) if d else res
            for path in ['/','/assets/portal.css','/assets/import.js','/assets/app.js']: self.assertTrue(call(path))
            text=call('/api/import',self.data('docx',f.getvalue()))['text']
            report=call('/api/analyze',dict(text=text,synthetic=True))
            result=call('/api/drafts',dict(review_token=report['review_token'],version=report['version'],decisions=[dict(id='M01',decision='confirm')]))
            self.assertIn('скидку 8%',result['email'])

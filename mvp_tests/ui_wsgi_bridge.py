"""WSGI bridge for isolated browser regression. No external integration or live LLM."""
import base64, io, json, sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from wsgiref.util import setup_testing_defaults
from vektor.webapp import App

with TemporaryDirectory() as runtime:
    app=App(runtime=runtime,auth_required=False,public=False,allow_custom_live=False,
            crm_config={"MVP_CRM_MODE":"demo"})
    for line in sys.stdin:
        try:
            req=json.loads(line)
            uri=urlsplit(req["url"])
            env={}
            setup_testing_defaults(env)
            raw=base64.b64decode(req["body"])
            env.update(REQUEST_METHOD=req["method"],PATH_INFO=uri.path,
                       QUERY_STRING=uri.query,HTTP_HOST=uri.netloc,SERVER_NAME=uri.hostname,
                       SERVER_PORT=str(uri.port or 80),CONTENT_LENGTH=str(len(raw)))
            env["wsgi.input"]=io.BytesIO(raw)
            for k,v in req["headers"].items():
                if k.lower()=="content-type":
                    env["CONTENT_TYPE"]=v
                elif k.lower()!="content-length":
                    env["HTTP_"+k.upper().replace("-","_")]=v
            captured={}
            def start(status,headers,exc_info=None):
                captured.update(status=int(status.split()[0]),headers=dict(headers))
            result=b"".join(app(env,start))
            captured["body"]=base64.b64encode(result).decode("ascii")
            print(json.dumps(captured),flush=True)
        except Exception as e:
            print(json.dumps({"error":str(e)}),flush=True)

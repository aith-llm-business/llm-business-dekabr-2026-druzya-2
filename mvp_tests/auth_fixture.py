import io
import json

CREDS = {"demo-plus":"test-plus-only-123456", "demo-free":"test-free-only-123456"}


def request(app, path, body=None, headers=None):
    raw = json.dumps(body,ensure_ascii=False).encode() if body is not None else b""
    env = {"PATH_INFO":path,"REQUEST_METHOD":"POST" if body is not None else "GET","CONTENT_TYPE":"application/json","CONTENT_LENGTH":str(len(raw)),"HTTP_HOST":"localhost:8765","wsgi.input":io.BytesIO(raw),**(headers or {})}
    result = []
    data = b"".join(app(env, lambda s,h: result.extend([s,h])))
    return int(result[0].split()[0]), data, dict(result[1])


def login(app, username="demo-plus"):
    status, data, headers = request(app,"/api/login",{"username":username,"password":CREDS[username]})
    assert status == 200, data
    return {"HTTP_COOKIE":headers["Set-Cookie"].split(";",1)[0],"HTTP_X_CSRF_TOKEN":json.loads(data)["csrf"]}

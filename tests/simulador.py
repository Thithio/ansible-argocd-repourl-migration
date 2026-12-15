"""Simula o que a automação usa: a API do Kubernetes/OpenShift com o Argo CD e um servidor git/Helm por HTTP.

Só biblioteca padrão e o próprio git. Todos os nomes e credenciais são fictícios.
"""
import base64
import copy
import hashlib
import json
import os
import pathlib
import re
import ssl
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

USUARIO, SENHA = "ana", "s3nh@ c/ espaço"
TOKEN = "sha256~token-ficticio-dos-testes"
NS = "argocd"


def _basic():
    return "Basic " + base64.b64encode(f"{USUARIO}:{SENHA}".encode()).decode()


def _subir(classe, tls=None, escuta="127.0.0.1"):
    srv = ThreadingHTTPServer((escuta, 0), classe)
    if tls:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(*tls)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class ArgoFalso:
    """Guarda as Applications e imita o controller: depois do refresh, compara com o repoURL atual."""

    def __init__(self, tls, origem_nova):
        self.apps, self.projetos, self.eventos, self.refresh = {}, [], [], {}
        self.origem_nova = origem_nova
        self.trava = threading.Lock()
        argo = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def responder(self, codigo, corpo=None, cab=None):
                dados = json.dumps(corpo if corpo is not None else {}).encode()
                self.send_response(codigo)
                for k, v in (cab or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(dados)))
                self.end_headers()
                self.wfile.write(dados)

            def autorizado(self):
                if self.headers.get("Authorization") == "Bearer " + TOKEN:
                    return True
                self.responder(401, {"message": "Unauthorized"})
                return False

            def do_GET(self):
                p = urllib.parse.urlsplit(self.path).path
                if p == "/.well-known/oauth-authorization-server":
                    return self.responder(200, {"authorization_endpoint": argo.url + "/oauth/authorize"})
                if p == "/oauth/authorize":
                    if self.headers.get("Authorization") != _basic() or self.headers.get("X-CSRF-Token") != "1":
                        return self.responder(401)
                    argo.eventos.append("login")
                    return self.responder(302, cab={"Location": f"{argo.url}/implicit#access_token={TOKEN}&token_type=Bearer"})
                if not self.autorizado():
                    return None
                if p == "/apis/user.openshift.io/v1/users/~":
                    return self.responder(200, {"metadata": {"name": USUARIO}})
                if p.endswith("/useroauthaccesstokens"):
                    agora = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    return self.responder(200, {"items": [
                        {"metadata": {"name": "sha256~antigo", "creationTimestamp": "2020-01-01T00:00:00Z"},
                         "clientName": "openshift-challenging-client"},
                        {"metadata": {"name": argo.nome_token(), "creationTimestamp": agora},
                         "clientName": "openshift-challenging-client"},
                        {"metadata": {"name": "sha256~navegador", "creationTimestamp": agora},
                         "clientName": "openshift-browser-client"}]})
                # Como na API real, namespace inexistente devolve 200 com lista vazia.
                no_ns = f"/namespaces/{NS}/" in p
                with argo.trava:
                    if p.endswith("/appprojects"):
                        return self.responder(200, {"items": argo.projetos if no_ns else []})
                    if p.endswith("/applications"):
                        return self.responder(200, {"items": list(argo.apps.values()) if no_ns else []})
                    app = argo.apps.get(p.rsplit("/", 1)[1])
                    if app is None:
                        return self.responder(404, {"message": "not found"})
                    argo.controller(app)
                    return self.responder(200, app)

            def do_PATCH(self):
                corpo = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if not self.autorizado():
                    return None
                u = urllib.parse.urlsplit(self.path)
                nome = u.path.rsplit("/", 1)[1]
                with argo.trava:
                    if self.headers["Content-Type"] == "application/merge-patch+json":
                        argo.apps[nome]["metadata"].setdefault("annotations", {}).update(corpo["metadata"]["annotations"])
                        return self.responder(200, argo.apps[nome])
                    nova = copy.deepcopy(argo.apps[nome])
                    for op in corpo:
                        *pais, fim = [int(x) if x.isdigit() else x for x in op["path"].strip("/").split("/")]
                        alvo = nova
                        for x in pais:
                            alvo = alvo[x]
                        if op["op"] == "test" and alvo[fim] != op["value"]:
                            return self.responder(422, {"message": "test failed at " + op["path"]})
                        if op["op"] == "replace":
                            alvo[fim] = op["value"]
                    if "dryRun=All" in u.query:
                        argo.eventos.append("dry-run " + nome)
                    else:
                        argo.apps[nome] = nova
                        argo.eventos.append("patch " + nome)
                    return self.responder(200, nova)

            def do_DELETE(self):
                if self.autorizado():
                    certo = self.path.rsplit("/", 1)[1] == argo.nome_token()
                    argo.eventos.append("token revogado" if certo else "revogou o token errado")
                    self.responder(200 if certo else 404)

        self.srv = _subir(H, tls)
        self.url = f"https://127.0.0.1:{self.srv.server_port}"

    @staticmethod
    def nome_token():
        return "sha256~" + base64.urlsafe_b64encode(hashlib.sha256(TOKEN[7:].encode()).digest()).decode().rstrip("=")

    def controller(self, app):
        nome, anot = app["metadata"]["name"], app["metadata"].get("annotations", {})
        if "argocd.argoproj.io/refresh" not in anot:
            return
        self.refresh[nome] = self.refresh.get(nome, 0) + 1
        if self.refresh[nome] < 2:   # o refresh demora uma consulta
            return
        self.refresh[nome] = 0
        del anot["argocd.argoproj.io/refresh"]
        campo = "sources" if "sources" in app["spec"] else "source"
        app["status"]["sync"]["comparedTo"] = {campo: copy.deepcopy(app["spec"][campo])}
        if nome == "quebra":
            na_nova = app["spec"]["source"]["repoURL"].startswith(self.origem_nova)
            app["status"]["health"]["status"] = "Degraded" if na_nova else "Healthy"

    def criar(self, nome, url, *, path=None, chart=None, rev="HEAD", project="default", saude="Healthy",
              donos=None, anotacoes=None, values=None):
        fonte = {"repoURL": url, "targetRevision": rev}
        fonte.update({"path": path} if path else {"chart": chart})
        if values:
            fonte["helm"] = {"valueFiles": values}
        self.apps[nome] = {
            "metadata": {"name": nome, "namespace": NS, "annotations": anotacoes or {},
                         **({"ownerReferences": donos} if donos else {})},
            "spec": {"project": project, "destination": {"namespace": "apps"}, "source": fonte},
            "status": {"sync": {"status": "Synced", "comparedTo": {"source": copy.deepcopy(fonte)}},
                       "health": {"status": saude}}}

    def url_de(self, nome):
        return self.apps[nome]["spec"]["source"]["repoURL"]


def servidor_git(raiz, anonimo=False, escuta="127.0.0.1", endereco="127.0.0.1"):
    """Repositórios bare em <raiz>/**.git (com login, salvo anonimo) e index.yaml de Helm (sem login)."""
    raiz = pathlib.Path(raiz)
    backend = subprocess.check_output(["git", "--exec-path"], text=True).strip() + "/git-http-backend"

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def responder(self, codigo, dados=b"", cab=()):
            self.send_response(codigo)
            for k, v in cab:
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(dados)))
            self.end_headers()
            self.wfile.write(dados)

        def tratar(self):
            caminho, _, qs = self.path.partition("?")
            corpo = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if caminho.endswith("/index.yaml"):
                arq = raiz / caminho.strip("/")
                return self.responder(200, arq.read_bytes()) if arq.exists() else self.responder(404)
            if not anonimo and self.headers.get("Authorization") != _basic():
                return self.responder(401, b"HTTP Basic: Access denied", [("WWW-Authenticate", 'Basic realm="git"')])
            # Como GitLab e GitHub, aceita a URL do repositório com ou sem ".git".
            repo, servico = re.match(r"/(.+?)(?:\.git)?(/info/refs|/git-upload-pack)$", caminho).groups()
            if not (raiz / (repo + ".git")).is_dir():
                return self.responder(404)
            caminho = f"/{repo}.git{servico}"
            env = dict(os.environ, GIT_PROJECT_ROOT=str(raiz), GIT_HTTP_EXPORT_ALL="1", PATH_INFO=caminho,
                       QUERY_STRING=qs, REQUEST_METHOD=self.command, CONTENT_LENGTH=str(len(corpo)),
                       CONTENT_TYPE=self.headers.get("Content-Type", ""),
                       HTTP_CONTENT_ENCODING=self.headers.get("Content-Encoding", ""),
                       GIT_PROTOCOL=self.headers.get("Git-Protocol", ""))
            cab, _, dados = subprocess.run([backend], input=corpo, env=env, capture_output=True).stdout.partition(b"\r\n\r\n")
            pares = [tuple(x.decode().split(": ", 1)) for x in cab.split(b"\r\n") if b": " in x]
            status = next((int(v.split()[0]) for k, v in pares if k.lower() == "status"), 200)
            return self.responder(status, dados, [p for p in pares if p[0].lower() != "status"])

        do_GET = do_POST = tratar

    srv = _subir(H, escuta=escuta)
    return srv, f"http://{endereco}:{srv.server_port}/"


def criar_repo(destino, arquivos, branch="main"):
    """Cria um repositório bare em <destino> com um commit contendo {caminho: conteúdo}."""
    destino = pathlib.Path(destino)
    trab = destino.parent / (destino.name + ".trab")
    trab.mkdir(parents=True)
    for nome, texto in arquivos.items():
        arq = trab / nome
        arq.parent.mkdir(parents=True, exist_ok=True)
        arq.write_text(texto)
    git = ["git", "-c", "user.name=Teste", "-c", "user.email=teste@example.com", "-c", "commit.gpgsign=false"]
    for cmd in (["init", "-q", "-b", branch], ["add", "-A"], ["commit", "-q", "-m", "inicial"]):
        subprocess.run(git + cmd, cwd=trab, check=True)
    subprocess.run(["git", "clone", "-q", "--bare", str(trab), str(destino)], check=True)

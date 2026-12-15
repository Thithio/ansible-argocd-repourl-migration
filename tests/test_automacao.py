"""Roda os playbooks de verdade contra um Argo CD e um git simulados.

Uso, na raiz do repositório:  python3 -m unittest -v tests/test_automacao.py
Precisa de ansible-playbook, git e openssl no PATH.
"""
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).parent))
import simulador as sim  # noqa: E402

RAIZ = pathlib.Path(__file__).resolve().parent.parent
CHART = {"Chart.yaml": "name: loja\nversion: 1.0.0\n", "values.yaml": "replicas: 2\n"}
HELM = """apiVersion: v1
entries:
  painel:
    - {{version: 1.2.0, digest: aaa}}
  fila:
    - {{version: 2.0.0, digest: {digest}}}
"""


def em(pasta, arquivos):
    return {f"{pasta}/{k}": v for k, v in arquivos.items()}


class Automacao(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name).resolve()
        self.git_antigo, self.antiga = sim.servidor_git(self.tmp / "antigo")
        self.git_novo, self.nova = sim.servidor_git(self.tmp / "novo")

        igual = {**em("loja/prod", CHART), **em("quebra/prod", CHART)}
        sim.criar_repo(self.tmp / "antigo/time/charts.git", {**igual, **em("difere/prod", {"values.yaml": "replicas: 1\n"}),
                                                            **em("sumiu/prod", CHART)})
        sim.criar_repo(self.tmp / "novo/time/charts.git", {**igual, **em("difere/prod", {"values.yaml": "replicas: 9\n"})})
        sim.criar_repo(self.tmp / "antigo/time/sub/site.git", em("k8s", CHART))
        sim.criar_repo(self.tmp / "novo/org/site.git", em("k8s", CHART))
        for lado, digest in (("antigo", "bbb"), ("novo", "ccc")):
            (self.tmp / lado / "helm").mkdir()
            (self.tmp / lado / "helm/index.yaml").write_text(HELM.format(digest=digest))

        cert, chave = self.tmp / "ca.pem", self.tmp / "ca.key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=127.0.0.1",
                        "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", chave, "-out", cert],
                       check=True, capture_output=True)
        self.argo = argo = sim.ArgoFalso((cert, chave), self.nova)
        for srv in (self.git_antigo, self.git_novo, argo.srv):
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)

        charts = self.antiga + "time/charts.git"
        argo.projetos = [{"metadata": {"name": "default"}, "spec": {"sourceRepos": ["*"]}},
                         {"metadata": {"name": "restrito"}, "spec": {"sourceRepos": [self.antiga + "*"]}}]
        argo.criar("loja", charts, path="loja/prod", values=["values.yaml"])
        argo.criar("site", self.antiga + "time/sub/site", path="k8s")          # sem .git, de propósito
        argo.criar("painel", self.antiga + "helm", chart="painel", rev="1.2.0")
        argo.criar("quebra", charts, path="quebra/prod")
        argo.criar("difere", charts, path="difere/prod")
        argo.criar("fila", self.antiga + "helm", chart="fila", rev="2.0.0")
        argo.criar("versao", self.antiga + "helm", chart="painel", rev="9.9.9")
        argo.criar("sumiu", charts, path="sumiu/prod")
        argo.criar("subindo", charts, path="loja/prod", saude="Progressing")
        argo.criar("restrita", charts, path="loja/prod", project="restrito")
        argo.criar("gerada", charts, path="loja/prod", donos=[{"kind": "ApplicationSet", "name": "g"}])
        argo.criar("filha", charts, path="loja/prod", anotacoes={"argocd.argoproj.io/tracking-id": "mae:x"})
        argo.criar("outra", "https://git.example.com/x.git", path="y")

        self.mapa = {self.antiga + "time/sub/site.git": self.nova + "org/site.git"}
        self.inventario(autenticacao="token")

    def inventario(self, **extra):
        inv = self.tmp / "inv"
        (inv / "group_vars").mkdir(parents=True, exist_ok=True)
        (inv / "hosts.ini").write_text((RAIZ / "inventories/exemplo-kubernetes/hosts.ini").read_text())
        dados = {"ambiente": "teste", "api": self.argo.url, "ca_path": str(self.tmp / "ca.pem"), "namespace": sim.NS,
                 "origem_antiga": self.antiga, "origem_nova": self.nova, "mapa_repositorios": self.mapa,
                 "exigir_aprovacao": True, "registro_base": str(self.tmp / "logs/teste"),
                 "intervalo_s": 1, "timeout_verificacao_s": 6, **extra}
        (inv / "group_vars/argocd.yml").write_text(json.dumps({f"argocd_{k}": v for k, v in dados.items()}))

    def rodar(self, playbook, *opcoes, ok=True, token=sim.TOKEN, usuario=sim.USUARIO, senha=sim.SENHA, **extra):
        # Credenciais por arquivo: na linha de comando elas apareceriam na saída do -vvv e no ps.
        cred = self.tmp / "cred.json"
        cred.write_text(json.dumps({"usuario": usuario, "senha": senha, "argocd_registro_base": str(self.tmp / "logs/teste")}))
        cmd = ["ansible-playbook", "-i", self.tmp / "inv/hosts.ini", RAIZ / f"playbooks/{playbook}.yml", "-e", f"@{cred}"]
        for k, v in extra.items():
            cmd += ["-e", f"{k}={v}"]
        env = {**os.environ, "ANSIBLE_CONFIG": str(RAIZ / "ansible.cfg"), "ANSIBLE_NOCOLOR": "1", "ARGOCD_K8S_TOKEN": token}
        r = subprocess.run(cmd + list(opcoes), cwd=RAIZ, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.saida = r.stdout + r.stderr
        self.assertEqual(r.returncode == 0, ok, self.saida[-6000:])
        return self.saida

    def pasta(self, tipo):
        return sorted((self.tmp / "logs").glob(f"teste-{tipo}-*"))[-1]

    def levantar(self, **kw):
        self.rodar("levantamento", **kw)
        return {p["app"]: p for p in json.loads((self.pasta("levantamento") / "plano.json").read_text())}

    def patches(self):
        return [e for e in self.argo.eventos if e.startswith("patch")]

    def test_levantamento_classifica_e_nao_altera(self):
        plano = self.levantar()
        self.assertEqual({k: v["situacao"] for k, v in plano.items()}, {
            "loja": "TROCAR", "site": "TROCAR", "painel": "TROCAR", "quebra": "TROCAR",
            "difere": "PULADA", "fila": "PULADA", "subindo": "PULADA",
            "restrita": "BLOQUEADA", "gerada": "BLOQUEADA", "filha": "BLOQUEADA",
            "sumiu": "AUSENTE", "versao": "AUSENTE"})
        self.assertIn("APPPROJECT_BLOQUEIA", plano["restrita"]["motivo"])
        self.assertEqual(plano["site"]["urls_novas"], [self.nova + "org/site.git"])
        self.assertEqual(self.argo.eventos, [])

    def test_sem_o_mapa_o_repositorio_movido_fica_ausente(self):
        self.mapa = {}
        self.inventario(autenticacao="token")
        self.assertEqual(self.levantar(apps="site")["site"]["situacao"], "AUSENTE")

    def test_mapa_invalido_para_antes_de_tudo(self):
        self.mapa = {"https://outro.example.com/x.git": self.nova + "x.git"}
        self.inventario(autenticacao="token")
        self.assertIn("argocd_mapa_repositorios: cada chave", self.rodar("levantamento", ok=False))

    def test_troca_validacao_e_volta(self):
        self.levantar()
        antes = {n: self.argo.url_de(n) for n in self.argo.apps}
        aprovado = self.pasta("levantamento")

        self.rodar("troca", aprovado=aprovado, modo="dry-run")
        self.assertEqual(self.patches(), [])

        self.assertIn("Trocadas e verificadas: 3 de 3", self.rodar("troca", aprovado=aprovado, confirmar="APLICAR", apps="loja,site,painel"))
        self.assertEqual(self.argo.url_de("loja"), self.nova + "time/charts.git")
        self.assertEqual(self.argo.url_de("site"), self.nova + "org/site.git")
        self.assertEqual(self.argo.url_de("painel"), self.nova + "helm")
        troca = self.pasta("troca")
        self.assertIn("Trocadas conferidas: 3; com drift: 0", self.rodar("validar", registro=troca))

        self.argo.apps["loja"]["status"]["health"]["status"] = "Degraded"
        self.assertIn("loja: estado Synced/Degraded", self.rodar("validar", registro=troca, ok=False))
        self.argo.apps["loja"]["status"]["health"]["status"] = "Healthy"

        self.rodar("reverter", registro=troca, confirmar="REVERTER")
        self.assertEqual({n: self.argo.url_de(n) for n in self.argo.apps}, antes)

    def test_falha_volta_sozinha_e_para_o_lote(self):
        self.levantar()
        self.rodar("troca", aprovado=self.pasta("levantamento"), confirmar="APLICAR", apps="loja,quebra,site", ok=False)
        self.assertEqual(self.argo.url_de("loja"), self.nova + "time/charts.git")
        self.assertEqual(self.argo.url_de("quebra"), self.antiga + "time/charts.git")
        self.assertEqual(self.argo.url_de("site"), self.antiga + "time/sub/site")
        registro = [json.loads(x) for x in (self.pasta("troca") / "alteracoes.jsonl").read_text().splitlines()]
        self.assertEqual(registro[-1]["resultado"], "FALHOU_REVERTIDA")

    def test_travas_antes_de_alterar(self):
        self.assertIn("Nada foi feito", self.rodar("troca", ok=False))
        self.assertIn("levantamento revisado", self.rodar("troca", confirmar="APLICAR", ok=False))
        self.levantar(apps="loja")
        saida = self.rodar("troca", aprovado=self.pasta("levantamento"), confirmar="APLICAR", apps="loja,painel")
        self.assertIn("painel: não está no plano aprovado", saida)
        self.assertEqual(self.patches(), ["patch loja"])

    def test_login_openshift_revoga_o_proprio_token(self):
        self.inventario(autenticacao="openshift")
        self.levantar(apps="loja", token="")
        self.assertEqual(self.argo.eventos, ["login", "token revogado"])
        self.assertIn("Login recusado pelo OpenShift", self.rodar("levantamento", senha="errada", token="", ok=False))

    def test_erros_de_acesso_sao_claros(self):
        self.assertIn("exporte ARGOCD_K8S_TOKEN", self.rodar("levantamento", token="", ok=False))
        self.assertIn("Applications: HTTP 401", re.sub(r"\s+", " ", self.rodar("levantamento", token="errado", ok=False)))
        self.assertIn("Login recusado no git", self.rodar("levantamento", senha="errada", ok=False))
        self.inventario(autenticacao="token", namespace="nao-existe")
        self.assertIn("Nenhuma Application no namespace", self.rodar("levantamento", ok=False))

    def test_repositorios_publicos_sem_usuario(self):
        for lado in ("antigo", "novo"):
            srv, url = sim.servidor_git(self.tmp / lado, anonimo=True)
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            setattr(self, {"antigo": "antiga", "novo": "nova"}[lado], url)
        self.mapa = {}
        self.inventario(autenticacao="token")
        self.argo.criar("publica", self.antiga + "time/charts.git", path="loja/prod")
        self.assertEqual(self.levantar(apps="publica", usuario="", senha="")["publica"]["situacao"], "TROCAR")

    def test_segredos_nao_aparecem_na_saida(self):
        self.levantar(apps="loja")
        for saida in (self.rodar("troca", "-vvv", aprovado=self.pasta("levantamento"), confirmar="APLICAR", apps="loja"),):
            self.assertNotIn(sim.TOKEN, saida)
            self.assertNotIn(sim.SENHA, saida)
            self.assertNotIn(sim._basic()[6:], saida)
        for arq in (self.tmp / "logs").rglob("*"):
            if arq.is_file():
                self.assertNotIn(sim.TOKEN, arq.read_text())
                self.assertNotIn(sim.SENHA, arq.read_text())


if __name__ == "__main__":
    unittest.main()

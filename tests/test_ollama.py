"""Panneau de droite sur un serveur Ollama : Codex CLI garde le panneau, Ollama calcule ses réponses."""

import json
import stat
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from samdario import cli as samdario
from samdario import ollama as ollama
from samdario import state as state
from samdario import team as team

NAMES = {"claude": "Alma", "codex": "Milo"}


def not_found(name):
    """Le message d'Ollama 0.40.19 pour un modèle absent : le nom est complété par :latest s'il n'a pas de tag."""
    full = name if ":" in name.rsplit("/", 1)[-1] else f"{name}:latest"
    return {"error": f"model '{full}' not found"}


class FakeOllama:
    """Un faux serveur Ollama : version, catalogue, fiche des modèles, création de variantes."""

    def __init__(self, version="0.40.19", models=None, catalogue_status=200, create_status=200, token=None,
                 show_status=200, create_answer=None, redirect=None, moved=None, truncated=False,
                 cut_after_create=False, show_after_create=None, gateway_error=None, receipt_missing=False,
                 receipt_to=None, show_redirect_404=False, moved_code=307):
        self.version = version
        self.models = dict(models if models is not None else {
            "qwen3.8:27b": "temperature 0.7\nnum_ctx 32768",
            "gpt-oss:20b": "",
        })
        self.catalogue_status = catalogue_status
        self.create_status = create_status
        self.show_status = show_status
        self.create_answer = create_answer or {"status": "success"}
        self.redirect = redirect  # autre serveur
        self.moved = moved or {}  # chemin → autre chemin du même serveur
        self.moved_code = moved_code
        self.truncated = truncated
        self.cut_after_create = cut_after_create  # écrit, puis coupe la réponse
        self.show_after_create = show_after_create  # code de /api/show sur la variante créée
        self.created = set()
        self.incompatible = set()
        self.receipt_to = receipt_to  # adresse du reçu après un POST /api/create redirigé en 303
        self.show_redirect_404 = show_redirect_404  # /api/show redirige vers un reçu introuvable
        self.receipt_missing = receipt_missing  # le POST écrit, puis redirige vers un reçu en 404
        self.gateway_error = gateway_error  # (code, écrite ?) : la passerelle répond ce code, Ollama a pu écrire
        self.token = token
        self.requests = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data[:5] if fake.truncated else data)

            def handle_request(self, body=None):
                fake.requests.append((self.command, self.path, self.headers.get("Authorization"), body))
                if fake.redirect or self.path in fake.moved:
                    self.send_response(307 if fake.redirect else fake.moved_code)
                    self.send_header("Location", fake.redirect + self.path if fake.redirect else fake.moved[self.path])
                    self.end_headers()
                    return None
                if fake.token and self.headers.get("Authorization") != f"Bearer {fake.token}":
                    return self.reply(401, {"error": "unauthorized"})
                self.path = self.path.removeprefix("/ailleurs")  # un chemin redirigé sur le même serveur
                self.path = self.path.rstrip("/") or "/"  # /api/show/ : chemin normalisé par une passerelle
                if self.path == "/api/version":
                    return self.reply(200, {"version": fake.version})
                if self.path == "/api/tags":
                    if fake.catalogue_status != 200:
                        return self.reply(fake.catalogue_status, {"error": "forbidden"})
                    return self.reply(200, {"models": [{"name": name} for name in fake.models]})
                if self.path == "/api/show" and fake.show_redirect_404 and self.command == "POST":
                    fake.show_redirect_404 = False  # une seule fois : le contrôle qui précède la création
                    self.send_response(303)
                    self.send_header("Location", "/recu/" + body["model"])
                    self.end_headers()
                    return None
                if self.path.startswith("/recu/samdario/"):  # le reçu imite le message d'absence d'Ollama
                    return self.reply(404, not_found(self.path.removeprefix("/recu/")))
                if self.path == "/api/create" and self.command == "GET":
                    return self.reply(405, {"error": "method not allowed"})
                if self.path == "/api/show":
                    if fake.show_after_create and body.get("model") in fake.created:
                        if fake.show_after_create == 404:  # disparue : le 404 d'Ollama qui nomme le modèle
                            fake.models.pop(body["model"], None)
                            return self.reply(404, not_found(body["model"]))
                        return self.reply(fake.show_after_create, {"error": "fiche indisponible"})
                    if fake.show_status != 200:
                        return self.reply(fake.show_status, {"error": "fiche refusée"})
                    name = body.get("model")
                    if name in fake.incompatible:  # existe, mais manifeste incompatible : 404 d'un autre motif
                        return self.reply(404, {"error": "no compatible manifest for this runner"})
                    if name not in fake.models:
                        return self.reply(404, not_found(name))
                    return self.reply(200, {"parameters": fake.models[name], "model_info": {}})
                if self.path == "/api/create":
                    if fake.create_status != 200:
                        return self.reply(fake.create_status, {"error": "création interdite"})
                    inherited = {line.partition(" ")[0]: line for line in fake.models.get(body["from"], "").splitlines()}
                    inherited.update({key: f"{key} {value}" for key, value in body.get("parameters", {}).items()})
                    if fake.create_answer.get("status") == "success":
                        fake.models[body["model"]] = "\n".join(inherited.values())
                        fake.created.add(body["model"])
                    if fake.receipt_missing or fake.receipt_to:
                        self.send_response(303)
                        self.send_header("Location", fake.receipt_to or "/recu/introuvable")
                        self.end_headers()
                        return None
                    if fake.gateway_error:
                        code, written = fake.gateway_error
                        if not written:
                            fake.models.pop(body["model"], None)
                            fake.created.discard(body["model"])
                        return self.reply(code, {"error": "délai de la passerelle dépassé"})
                    if fake.cut_after_create:
                        self.send_response(200)
                        self.send_header("Content-Length", "50")
                        self.end_headers()
                        self.wfile.write(b'{"sta')
                        return None
                    return self.reply(200, fake.create_answer)
                return self.reply(404, {"error": "not found"})

            def do_GET(self):
                self.handle_request()

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                self.handle_request(json.loads(self.rfile.read(length) or b"{}"))

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        self.thread.start()

    def close(self):
        if self.thread.is_alive():
            self.server.shutdown()
        self.server.server_close()

    def posted(self, path):
        return [body for method, request_path, _, body in self.requests if method == "POST" and request_path == path]


class OllamaBase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="samdario ollama ")
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.profile = self.home / "config" / "samdario" / "ollama.json"
        self.said = []

    def serve(self, **options):
        fake = FakeOllama(**options)
        self.addCleanup(fake.close)
        return fake

    def setup_with(self, *answers, env=None, interactive=True):
        replies = iter(answers)
        asked = []

        def ask(question):
            asked.append(question)
            return next(replies)

        settings = ollama.setup(ask=ask, say=self.said.append, env=env or {}, path=self.profile,
                                interactive=interactive)
        return settings, asked


class ValuesTest(unittest.TestCase):
    def test_server_address_is_normalized(self):
        for text, expected in (("https://ollama.example.org", "https://ollama.example.org"),
                               (" https://ollama.example.org/ ", "https://ollama.example.org"),
                               ("https://ollama.example.org/v1", "https://ollama.example.org"),
                               ("https://ollama.example.org/v1/", "https://ollama.example.org"),
                               ("http://192.168.1.20:11434", "http://192.168.1.20:11434"),
                               ("http://host.docker.internal:11434/", "http://host.docker.internal:11434")):
            with self.subTest(text=text):
                self.assertEqual(ollama.normalize_url(text), expected)
        for text in ("", "ollama.example.org", "ftp://ollama.example.org", "https://", "https://a b.org",
                     "https://ollama.example.org?x=1", "https://user:secret@ollama.example.org"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                ollama.normalize_url(text)

    def test_model_names(self):
        for name in ("qwen3.8:27b", "gpt-oss:20b", "samdario/qwen3.8-27b-t0.2-ctx65536", "hf.co/org/model:Q4_K_M"):
            with self.subTest(name=name):
                self.assertTrue(ollama.valid_model(name))
        for name in ("", " qwen", "qwen 3", "-qwen", "qwen:", "qwen::1", "../qwen", 'qw"en'):
            with self.subTest(name=name):
                self.assertFalse(ollama.valid_model(name))

    def test_temperature_and_context_bounds(self):
        self.assertEqual(ollama.parse_temperature("0,2"), 0.2)
        self.assertEqual(ollama.parse_temperature(" 1 "), 1.0)
        self.assertIsNone(ollama.parse_temperature(""))
        for text in ("-0.1", "2.1", "chaud", "nan", "inf"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                ollama.parse_temperature(text)
        self.assertEqual(ollama.parse_context("65536"), 65536)
        self.assertEqual(ollama.parse_context(" 65 536 "), 65536)
        self.assertIsNone(ollama.parse_context(""))
        for text in ("100", "64k", "3.5", "-4096", "99999999"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                ollama.parse_context(text)

    def test_show_parameters_are_read_from_their_text(self):
        text = 'temperature 0.2\nnum_ctx 65536\nstop "<|im_end|>"\nstop "<|endoftext|>"'
        self.assertEqual(ollama.parse_parameters(text), {"temperature": "0.2", "num_ctx": "65536",
                                                         "stop": '"<|im_end|>"\n"<|endoftext|>"'})
        self.assertEqual(ollama.parse_parameters(""), {})

    def test_variant_names_are_readable_and_unique(self):
        self.assertRegex(ollama.variant_name("qwen3.8:27b", 0.2, 65536), r"^samdario/qwen3\.8-27b-t0\.2-ctx65536-[0-9a-f]{16}$")
        self.assertRegex(ollama.variant_name("hf.co/org/model:Q4", None, 8192), r"^samdario/hf\.co-org-model-q4-ctx8192-[0-9a-f]{16}$")
        self.assertTrue(ollama.valid_model(ollama.variant_name("hf.co/org/model:Q4", 0.25, 8192)))
        self.assertNotEqual(ollama.variant_name("qwen3.8:27b", 0.2, None), ollama.variant_name("qwen3.8:27b", 0.2, None))

    def test_port_is_checked_with_the_address(self):
        for text in ("http://ollama.example.org:71434", "http://ollama.example.org:1143x", "http://ollama.example.org:0"):
            with self.subTest(text=text), self.assertRaises(ValueError) as raised:
                ollama.normalize_url(text)
            self.assertIn("port", str(raised.exception))

    def test_versions(self):
        self.assertTrue(ollama.keeps_model_temperature("0.40.19"))
        self.assertTrue(ollama.keeps_model_temperature("0.40.14"))
        self.assertTrue(ollama.keeps_model_temperature("1.0.0-rc1"))
        self.assertFalse(ollama.keeps_model_temperature("0.40.13"))
        self.assertFalse(ollama.keeps_model_temperature("0.33.0"))
        self.assertFalse(ollama.keeps_model_temperature("inconnue"))


class CodexCommandTest(unittest.TestCase):
    def test_overrides_declare_a_provider_on_the_server(self):
        settings = ollama.Settings(url="https://ollama.example.org", model="qwen3.8:27b")
        self.assertEqual(ollama.codex_overrides(settings), [
            "-c", 'model_providers.samdario_ollama.name="Ollama (Sam & Dario)"',
            "-c", 'model_providers.samdario_ollama.base_url="https://ollama.example.org/v1"',
            "-c", 'model_providers.samdario_ollama.wire_api="responses"',
            "-c", 'model_provider="samdario_ollama"',
            "-c", "features.apps=false",
            "-c", 'web_search="disabled"',
            "-m", "qwen3.8:27b",
        ])
        full = ollama.Settings(url="https://ollama.example.org", model="qwen3.8:27b", token_env="OLLAMA_JETON",
                               context=65536)
        overrides = ollama.codex_overrides(full)
        self.assertIn('model_providers.samdario_ollama.env_key="OLLAMA_JETON"', overrides)
        self.assertEqual(overrides[-2:], ["-c", "model_context_window=65536"])

    def test_codex_command_without_ollama_is_unchanged(self):
        before = samdario.agent_command(Path("/tmp/etat"), "codex", "q", NAMES)
        self.assertEqual(samdario.agent_command(Path("/tmp/etat"), "codex", "q", NAMES, ollama=None), before)
        self.assertFalse(any("samdario_ollama" in arg for arg in before))

    def test_codex_command_with_ollama(self):
        settings = ollama.Settings(url="https://ollama.example.org", model="qwen3.8:27b")
        codex = samdario.agent_command(Path("/tmp/etat"), "codex", "q", NAMES, ollama=settings)
        plain = samdario.agent_command(Path("/tmp/etat"), "codex", "q", NAMES)
        extra = ollama.codex_overrides(settings)
        start = codex.index("-m") - (len(extra) - 2)
        self.assertEqual(codex[start:start + len(extra)], extra)
        self.assertEqual(codex[:start] + codex[start + len(extra):], plain)  # rien d'autre ne change
        self.assertLess(start, codex.index("--"))
        claude = samdario.agent_command(Path("/tmp/etat"), "claude", "q", NAMES, ollama=settings)
        self.assertEqual(claude, samdario.agent_command(Path("/tmp/etat"), "claude", "q", NAMES))

    def test_pane_reads_the_settings_of_the_session(self):
        settings = ollama.Settings(url="https://ollama.example.org", model="qwen3.8:27b", context=65536)
        with tempfile.TemporaryDirectory(prefix="samdario-", dir="/tmp") as directory:
            folder = Path(directory)
            state.initialize(folder, cwd=directory)
            (folder / "question").write_text("Question", encoding="utf-8")
            with state.transaction(folder) as db:
                team.store(db, NAMES)
                ollama.store(db, settings)
            with patch("samdario.cli.os.execvpe") as launch, \
                    patch("samdario.auto.codex_developer_instructions", return_value=""):
                samdario.main(["_pane", directory, "codex", "1"])
            argv = launch.call_args.args[1]
            self.assertIn('model_provider="samdario_ollama"', argv)
            self.assertEqual(argv[argv.index("-m") + 1], "qwen3.8:27b")
            with patch("samdario.cli.os.execvpe") as launch:
                samdario.main(["_pane", directory, "claude", "1"])
            self.assertFalse(any("samdario_ollama" in arg for arg in launch.call_args.args[1]))

    def test_session_without_settings(self):
        with tempfile.TemporaryDirectory(prefix="samdario-", dir="/tmp") as directory:
            state.initialize(Path(directory), cwd=directory)
            with state.transaction(Path(directory)) as db:
                self.assertIsNone(ollama.of(db))

    def test_pane_title_shows_model_and_server(self):
        settings = ollama.Settings(url="https://ollama.example.org:8443", model="qwen3.8:27b")
        self.assertEqual(ollama.label(settings), "qwen3.8:27b @ ollama.example.org:8443")


class ProfileTest(OllamaBase):
    def test_profile_is_personal_and_keeps_only_the_variable_name(self):
        settings = ollama.Settings(url="https://ollama.example.org", model="qwen3.8:27b", token_env="OLLAMA_JETON",
                                   context=65536)
        ollama.save_profile(self.profile, settings)
        self.assertEqual(stat.S_IMODE(self.profile.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.profile.parent.stat().st_mode), 0o700)
        self.assertEqual(ollama.load_profile(self.profile), settings)
        self.assertEqual(json.loads(self.profile.read_text(encoding="utf-8"))["token_env"], "OLLAMA_JETON")

    def test_profile_path_follows_xdg(self):
        self.assertEqual(ollama.profile_path({"XDG_CONFIG_HOME": "/x/config"}, Path("/home/u")),
                         Path("/x/config/samdario/ollama.json"))
        self.assertEqual(ollama.profile_path({}, Path("/home/u")), Path("/home/u/.config/samdario/ollama.json"))
        self.assertEqual(ollama.profile_path({"XDG_CONFIG_HOME": "relatif"}, Path("/home/u")),
                         Path("/home/u/.config/samdario/ollama.json"))

    def test_unreadable_profile_counts_as_missing(self):
        self.assertIsNone(ollama.load_profile(self.profile))
        self.profile.parent.mkdir(parents=True)
        for content in ("{", "[]", '{"url": "ftp://x", "model": "qwen"}', '{"url": "https://x.org", "model": ""}',
                        '{"url": "https://x.org", "model": "q", "context": "grand"}'):
            with self.subTest(content=content):
                self.profile.write_text(content, encoding="utf-8")
                self.assertIsNone(ollama.load_profile(self.profile))


class ClientTest(OllamaBase):
    def test_reads_version_catalogue_and_model_settings(self):
        fake = self.serve()
        client = ollama.Client(fake.url)
        self.assertEqual(client.version(), "0.40.19")
        self.assertEqual(client.models(), ["qwen3.8:27b", "gpt-oss:20b"])
        self.assertEqual(client.show("qwen3.8:27b"), {"temperature": "0.7", "num_ctx": "32768"})
        self.assertIsNone(client.show("absent:1b"))

    def test_private_catalogue(self):
        fake = self.serve(catalogue_status=403)
        self.assertIsNone(ollama.Client(fake.url).models())

    def test_token_is_sent_when_given(self):
        fake = self.serve(token="secret")
        with self.assertRaises(ollama.OllamaError):
            ollama.Client(fake.url).version()
        self.assertEqual(ollama.Client(fake.url, token="secret").version(), "0.40.19")

    def test_token_never_follows_a_redirect(self):
        elsewhere = self.serve()
        fake = self.serve(redirect=elsewhere.url)
        self.assertEqual(ollama.Client(fake.url, token="secret").version(), "0.40.19")
        self.assertEqual(fake.requests[0][2], "Bearer secret")
        self.assertEqual([auth for _, _, auth, _ in elsewhere.requests], [None])

    def test_token_follows_a_redirect_on_the_same_server(self):
        fake = self.serve(token="secret", moved={"/api/version": "/ailleurs/api/version"})
        self.assertEqual(ollama.Client(fake.url, token="secret").version(), "0.40.19")
        self.assertEqual([auth for _, _, auth, _ in fake.requests], ["Bearer secret", "Bearer secret"])

    def test_post_follows_a_redirect_on_the_same_server(self):
        fake = self.serve(token="secret", moved={"/api/show": "/ailleurs/api/show"})
        self.assertEqual(ollama.Client(fake.url, token="secret").show("gpt-oss:20b"), {})
        self.assertEqual([(m, auth, body) for m, _, auth, body in fake.requests],
                         [("POST", "Bearer secret", {"model": "gpt-oss:20b"})] * 2)

    def test_interrupted_answer_is_a_connection_error(self):
        fake = self.serve(truncated=True)
        with self.assertRaises(ollama.OllamaError) as raised:
            ollama.Client(fake.url).version()
        self.assertIn("interrompue", str(raised.exception))

    def test_create_sends_the_parameters_without_streaming(self):
        fake = self.serve()
        ollama.Client(fake.url).create("samdario/qwen3.8-27b-t0.2", "qwen3.8:27b", {"temperature": 0.2})
        self.assertEqual(fake.posted("/api/create"), [{"model": "samdario/qwen3.8-27b-t0.2", "from": "qwen3.8:27b",
                                                       "parameters": {"temperature": 0.2}, "stream": False}])

    def test_refused_creation_raises_with_the_server_message(self):
        fake = self.serve(create_status=403)
        with self.assertRaises(ollama.OllamaError) as raised:
            ollama.Client(fake.url).create("samdario/x-t1", "qwen3.8:27b", {"temperature": 1.0})
        self.assertIn("création interdite", str(raised.exception))

    def test_unreachable_server(self):
        fake = self.serve()
        url = fake.url
        fake.close()
        with self.assertRaises(ollama.OllamaError) as raised:
            ollama.Client(url, timeout=2).version()
        self.assertIn("injoignable", str(raised.exception))


class FirstLaunchTest(OllamaBase):
    def test_choose_an_installed_model(self):
        fake = self.serve()
        settings, asked = self.setup_with(fake.url, "", "1")
        self.assertEqual(settings, ollama.Settings(url=fake.url, model="qwen3.8:27b", context=32768))
        self.assertEqual(ollama.load_profile(self.profile), settings)
        listing = "\n".join(self.said)
        self.assertIn("1. qwen3.8:27b", listing)
        self.assertIn("température 0.7 · contexte 32768", listing)
        self.assertIn("2. gpt-oss:20b", listing)
        self.assertIn("réglages du modèle", listing)
        self.assertIn("v. Créer une variante", listing)
        self.assertIn("[http://localhost:11434]", asked[0])

    def test_exported_anthropic_base_url_is_offered_first(self):
        fake = self.serve()
        settings, asked = self.setup_with("", "", "2", env={"ANTHROPIC_BASE_URL": fake.url + "/"})
        self.assertIn(f"[{fake.url}]", asked[0])
        self.assertEqual(settings.url, fake.url)
        self.assertEqual(settings.model, "gpt-oss:20b")
        self.assertIsNone(settings.context)

    def test_unreachable_or_invalid_server_is_asked_again(self):
        fake = self.serve()
        closed = self.serve()
        closed.close()
        settings, asked = self.setup_with("pas une adresse", closed.url, "", fake.url, "", "1")
        self.assertEqual(settings.url, fake.url)
        self.assertEqual(sum("Serveur Ollama" in question for question in asked), 3)
        self.assertTrue(any("injoignable" in line for line in self.said))

    def test_old_server_is_reported(self):
        fake = self.serve(version="0.33.0")
        self.setup_with(fake.url, "", "1")
        self.assertTrue(any("0.40.14" in line for line in self.said))

    def test_private_catalogue_asks_for_the_name(self):
        fake = self.serve(catalogue_status=403)
        settings, asked = self.setup_with(fake.url, "", "absent:1b", "qwen3.8:27b")
        self.assertEqual(settings.model, "qwen3.8:27b")
        self.assertTrue(any("catalogue" in line for line in self.said))
        self.assertTrue(any("absent:1b" in line and "introuvable" in line for line in self.said))

    def test_refused_model_details_accept_the_typed_name(self):
        fake = self.serve(catalogue_status=403, show_status=403)
        settings, _ = self.setup_with(fake.url, "", "qwen3.8:27b")
        self.assertEqual(settings, ollama.Settings(url=fake.url, model="qwen3.8:27b"))
        self.assertTrue(any("sans vérification" in line for line in self.said))

    def test_refused_model_details_still_list_the_models(self):
        fake = self.serve(show_status=403)
        settings, _ = self.setup_with(fake.url, "", "2")
        self.assertEqual(settings.model, "gpt-oss:20b")
        self.assertIn("réglages illisibles", "\n".join(self.said))

    def test_failing_catalogue_falls_back_to_the_typed_name(self):
        fake = self.serve(catalogue_status=500)
        settings, _ = self.setup_with(fake.url, "", "qwen3.8:27b")
        self.assertEqual(settings.model, "qwen3.8:27b")
        self.assertTrue(any("liste des modèles" in line and "500" in line for line in self.said))

    def test_model_typed_by_name_in_the_list(self):
        fake = self.serve()
        settings, _ = self.setup_with(fake.url, "", "9", "gpt-oss:20b")
        self.assertEqual(settings.model, "gpt-oss:20b")

    def test_token_variable(self):
        fake = self.serve(token="secret")
        env = {"OLLAMA_JETON": "secret"}
        settings, asked = self.setup_with(fake.url, "", "1NVALIDE", "ABSENTE", "OLLAMA_JETON", "1", env=env)
        self.assertEqual(settings.token_env, "OLLAMA_JETON")
        self.assertNotIn("secret", self.profile.read_text(encoding="utf-8"))
        self.assertEqual(sum("jeton" in question for question in asked), 4)

    def test_token_variable_can_be_given_before_any_refusal(self):
        fake = self.serve()  # /api/version public : seul le jeton déclaré d'avance protège l'inférence
        settings, _ = self.setup_with(fake.url, "OLLAMA_JETON", "1", env={"OLLAMA_JETON": "secret"})
        self.assertEqual(settings.token_env, "OLLAMA_JETON")
        self.assertIn('model_providers.samdario_ollama.env_key="OLLAMA_JETON"', ollama.codex_overrides(settings))

    def test_s_at_the_model_choice_returns_to_the_server(self):
        first, second = self.serve(show_status=500), self.serve()
        settings, asked = self.setup_with(first.url, "", "1", "s", second.url, "", "2")
        self.assertEqual((settings.url, settings.model), (second.url, "gpt-oss:20b"))
        self.assertEqual(sum("Serveur Ollama" in question for question in asked), 2)

    def test_server_refusing_without_token_asks_again(self):
        fake = self.serve(token="secret")
        settings, asked = self.setup_with(fake.url, "", "", fake.url, "", "OLLAMA_JETON", "1", env={"OLLAMA_JETON": "secret"})
        self.assertEqual(settings.token_env, "OLLAMA_JETON")
        self.assertTrue(any("401" in line for line in self.said))
        self.assertEqual(sum("Serveur Ollama" in question for question in asked), 2)  # Entrée vide : autre serveur


class VariantTest(OllamaBase):
    def test_create_a_variant_after_confirmation(self):
        fake = self.serve()
        settings, asked = self.setup_with(fake.url, "", "v", "1", "0,2", "65536", "o")
        name = settings.model
        self.assertRegex(name, r"^samdario/qwen3\.8-27b-t0\.2-ctx65536-[0-9a-f]{16}$")
        self.assertEqual(settings, ollama.Settings(url=fake.url, model=name, context=65536))
        self.assertEqual(fake.posted("/api/create"), [{"model": name, "from": "qwen3.8:27b",
                                                       "parameters": {"temperature": 0.2, "num_ctx": 65536},
                                                       "stream": False}])
        self.assertIn(name, asked[-1])
        self.assertIn(fake.url.split("//")[1], asked[-1])  # le serveur de destination est nommé

    def test_variant_keeps_the_base_context_when_only_the_temperature_changes(self):
        fake = self.serve()
        settings, _ = self.setup_with(fake.url, "", "v", "qwen3.8:27b", "1", "", "o")
        self.assertRegex(settings.model, r"^samdario/qwen3\.8-27b-t1-[0-9a-f]{16}$")
        self.assertEqual(settings.context, 32768)
        self.assertEqual(fake.posted("/api/create")[0]["parameters"], {"temperature": 1.0})

    def test_variant_needs_at_least_one_setting_and_valid_values(self):
        fake = self.serve()
        settings, asked = self.setup_with(fake.url, "", "v", "1", "", "", "3", "", "8192", "o")
        self.assertRegex(settings.model, r"^samdario/qwen3\.8-27b-ctx8192-[0-9a-f]{16}$")
        self.assertTrue(any("au moins" in line for line in self.said))
        self.assertTrue(any("0 et 2" in line for line in self.said))

    def test_declined_creation_returns_to_the_list(self):
        fake = self.serve()
        settings, _ = self.setup_with(fake.url, "", "v", "1", "0.2", "", "n", "2")
        self.assertEqual(settings.model, "gpt-oss:20b")
        self.assertEqual(fake.posted("/api/create"), [])

    def test_a_variant_is_never_reused_automatically(self):
        fake = self.serve()
        first, _ = self.setup_with(fake.url, "", "v", "1", "0.2", "", "o")
        self.profile.unlink()
        second, _ = self.setup_with(fake.url, "", "v", "1", "0.2", "", "o")
        self.assertNotEqual(first.model, second.model)
        self.assertEqual([body["model"] for body in fake.posted("/api/create")], [first.model, second.model])

    def test_a_taken_name_is_never_replaced(self):
        fake = self.serve()
        taken = "samdario/qwen3.8-27b-t0.2-" + "0" * 16
        fake.models[taken] = "temperature 0.2\ntop_k 5"
        with patch("samdario.ollama.secrets.token_hex", side_effect=["0" * 16, "1" * 16]):
            settings, _ = self.setup_with(fake.url, "", "v", "1", "0.2", "", "o")
        self.assertEqual(settings.model, "samdario/qwen3.8-27b-t0.2-" + "1" * 16)
        self.assertEqual(fake.models[taken], "temperature 0.2\ntop_k 5")
        self.assertEqual([body["model"] for body in fake.posted("/api/create")], [settings.model])

    def test_name_taken_during_confirmation_is_not_replaced(self):
        fake = self.serve()
        answers = iter([fake.url, "", "v", "1", "0.2", "", "o", "2"])

        def ask(question):
            if question.startswith("Créer la variante"):
                fake.models[question.split()[3]] = "temperature 0.9"  # une autre session a pris ce nom
            return next(answers)

        settings = ollama.setup(ask=ask, say=self.said.append, env={}, path=self.profile)
        self.assertEqual(settings.model, "gpt-oss:20b")
        self.assertEqual(fake.posted("/api/create"), [])
        self.assertTrue(any("vient d’être pris" in line for line in self.said))

    def test_context_is_read_on_the_created_variant(self):
        fake = self.serve()
        answers = iter([fake.url, "", "v", "1", "0.2", "", "o"])

        def ask(question):
            if question.startswith("Créer la variante"):
                fake.models["qwen3.8:27b"] = "num_ctx 8192"  # la base change avant la création
            return next(answers)

        settings = ollama.setup(ask=ask, say=self.said.append, env={}, path=self.profile)
        self.assertEqual(settings.context, 8192)

    def test_cut_answer_after_writing_keeps_the_created_variant(self):
        fake = self.serve(cut_after_create=True)
        settings, _ = self.setup_with(fake.url, "", "v", "1", "0.2", "", "o")
        self.assertEqual(len(fake.posted("/api/create")), 1)
        self.assertEqual(settings.model, fake.posted("/api/create")[0]["model"])
        self.assertTrue(any("existe bien" in line for line in self.said))

    def test_failed_last_check_never_adopts_a_model(self):
        fake = self.serve()
        answers = iter([fake.url, "", "v", "1", "0.2", "", "o", "2"])

        def ask(question):
            if question.startswith("Créer la variante"):
                name = question.split()[3]
                fake.models[name] = "temperature 0.9"  # pris par une autre session…
                fake.show_after_create, fake.created = 503, {name}  # … et le dernier contrôle échoue
            return next(answers)

        settings = ollama.setup(ask=ask, say=self.said.append, env={}, path=self.profile)
        self.assertEqual(settings.model, "gpt-oss:20b")
        self.assertEqual(fake.posted("/api/create"), [])
        self.assertTrue(any("rien n’a été créé" in line for line in self.said))

    def test_gateway_error_after_writing_keeps_the_variant(self):
        for code in (500, 502, 504, 524):
            with self.subTest(code=code):
                fake = self.serve(gateway_error=(code, True))
                settings, _ = self.setup_with(fake.url, "", "v", "1", "0.2", "", "o")
                self.assertEqual(settings.model, fake.posted("/api/create")[0]["model"])
                self.assertTrue(any("existe bien" in line for line in self.said))
                self.profile.unlink()

    def test_any_failure_after_writing_keeps_the_variant(self):
        for code in (303, 404, 403):  # reçu redirigé puis introuvable, ou passerelle qui répond 4xx après l'écriture
            with self.subTest(code=code):
                fake = self.serve(gateway_error=(code, True))
                settings, _ = self.setup_with(fake.url, "", "v", "1", "0.2", "", "o")
                self.assertEqual(settings.model, fake.posted("/api/create")[0]["model"])
                self.assertEqual(len(fake.posted("/api/create")), 1)
                self.profile.unlink()

    def test_missing_receipt_with_an_unreadable_variant_is_uncertain(self):
        for status in (503, 404):  # fiche momentanément illisible, ou pas encore visible
            with self.subTest(status=status):
                fake = self.serve(receipt_missing=True, show_after_create=status)
                settings, _ = self.setup_with(fake.url, "", "v", "1", "0.2", "", "o", "2")
                self.assertEqual(settings.model, "gpt-oss:20b")
                self.assertEqual(len(fake.posted("/api/create")), 1)
                self.assertTrue(any("incertaine" in line for line in self.said))
                self.assertFalse(any("refusée" in line for line in self.said))
                self.said.clear()
                self.profile.unlink()

    def test_redirected_404_never_frees_a_taken_name(self):
        fake = self.serve()
        answers = iter([fake.url, "", "v", "1", "0.2", "", "o", "2"])

        def ask(question):
            if question.startswith("Créer la variante"):
                fake.models[question.split()[3]] = "temperature 0.9"  # une autre session prend le nom…
                fake.show_redirect_404 = True  # … et le dernier contrôle est redirigé vers un 404
            return next(answers)

        settings = ollama.setup(ask=ask, say=self.said.append, env={}, path=self.profile)
        self.assertEqual(settings.model, "gpt-oss:20b")
        self.assertEqual(fake.posted("/api/create"), [])

    def test_receipt_back_on_the_create_address_is_not_a_refusal(self):
        fake = self.serve(receipt_to="/api/create", show_after_create=404)
        self.setup_with(fake.url, "", "v", "1", "0.2", "", "o", "2")
        self.assertEqual(len(fake.posted("/api/create")), 1)
        self.assertTrue(any("incertaine" in line for line in self.said))
        self.assertFalse(any("refusée" in line for line in self.said))

    def test_show_normalized_with_a_slash_still_allows_a_variant(self):
        for code in (307, 308):
            with self.subTest(code=code):
                fake = self.serve(moved={"/api/show": "/api/show/"}, moved_code=code)
                settings, _ = self.setup_with(fake.url, "", "v", "1", "0.2", "", "o")
                self.assertEqual([body["model"] for body in fake.posted("/api/create")], [settings.model])
                self.profile.unlink()

    def test_308_is_followed_even_by_an_old_urllib(self):
        """Python 3.9 et 3.10 ne suivent pas les 308 : le client ne doit pas dépendre de la version de urllib."""
        base = urllib.request.HTTPRedirectHandler
        original = base.redirect_request

        def old_redirect_request(handler, req, fp, code, msg, headers, newurl):
            if code == 308:  # comme urllib avant Python 3.11
                raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)
            return original(handler, req, fp, code, msg, headers, newurl)

        fake = self.serve(moved={"/api/version": "/ailleurs/api/version", "/api/show": "/api/show/"}, moved_code=308)
        saved = base.__dict__.get("http_error_308")  # absent avant Python 3.11
        if saved is not None:
            delattr(base, "http_error_308")
        try:
            with patch.object(base, "redirect_request", old_redirect_request):
                client = ollama.Client(fake.url)
                self.assertEqual(client.version(), "0.40.19")
                self.assertEqual(client.show("gpt-oss:20b"), {})
        finally:
            if saved is not None:
                base.http_error_308 = saved

    def test_incompatible_manifest_is_not_an_absence(self):
        fake = self.serve()
        fake.incompatible.add("qwen3.8:27b")
        with self.assertRaises(ollama.OllamaError):
            ollama.Client(fake.url).show("qwen3.8:27b")
        self.assertIsNone(ollama.Client(fake.url).show("absent:1b"))
        self.assertIsNone(ollama.Client(fake.url).show("samdario/sans-tag"))  # Ollama répond « …:latest »

    def test_direct_refusal_is_still_a_refusal(self):
        fake = self.serve(create_status=403)
        self.setup_with(fake.url, "", "v", "1", "0.2", "", "o", "2")
        self.assertTrue(any("refusée" in line for line in self.said))

    def test_gateway_error_without_the_variant_is_uncertain(self):
        fake = self.serve(gateway_error=(524, False))
        settings, _ = self.setup_with(fake.url, "", "v", "1", "0.2", "", "o", "2")
        self.assertEqual(settings.model, "gpt-oss:20b")
        self.assertTrue(any("incertaine" in line for line in self.said))
        self.assertFalse(any("refusée" in line for line in self.said))

    def test_cut_answer_before_the_variant_appears_is_uncertain(self):
        fake = self.serve(cut_after_create=True, create_answer={"status": "queued"})  # pas encore écrite
        settings, _ = self.setup_with(fake.url, "", "v", "1", "0.2", "", "o", "2")
        self.assertEqual(settings.model, "gpt-oss:20b")
        self.assertTrue(any("incertaine" in line for line in self.said))
        self.assertFalse(any("refusée" in line for line in self.said))

    def test_unreadable_created_variant_leaves_the_context_unknown(self):
        for status in (403, 503):
            with self.subTest(status=status):
                fake = self.serve(show_after_create=status)
                settings, _ = self.setup_with(fake.url, "", "v", "1", "0.2", "", "o")
                self.assertIsNone(settings.context)  # jamais l'ancien contexte de la base
                self.assertTrue(any("contexte inconnu" in line for line in self.said))
                self.profile.unlink()

    def test_vanished_created_variant_returns_to_the_choice(self):
        fake = self.serve(show_after_create=404)
        settings, _ = self.setup_with(fake.url, "", "v", "1", "0.2", "", "o", "2")
        self.assertEqual(settings.model, "gpt-oss:20b")
        self.assertTrue(any("introuvable" in line for line in self.said))

    def test_close_temperatures_never_share_a_variant(self):
        fake = self.serve()
        first, _ = self.setup_with(fake.url, "", "v", "1", "0.1234561", "", "o")
        self.profile.unlink()
        second, _ = self.setup_with(fake.url, "", "v", "1", "0.1234562", "", "o")
        self.assertNotEqual(first.model, second.model)
        self.assertEqual(len(fake.posted("/api/create")), 2)

    def test_variants_of_bases_with_similar_names_stay_apart(self):
        fake = self.serve(models={"equipe/modele:7b": "", "equipe-modele:7b": ""})
        first, _ = self.setup_with(fake.url, "", "v", "1", "0.2", "", "o")
        self.profile.unlink()
        second, _ = self.setup_with(fake.url, "", "v", "2", "0.2", "", "o")
        self.assertNotEqual(first.model, second.model)
        self.assertEqual([body["from"] for body in fake.posted("/api/create")], ["equipe/modele:7b", "equipe-modele:7b"])

    def test_creation_counts_only_when_confirmed(self):
        fake = self.serve(create_answer={"status": "queued"})
        settings, _ = self.setup_with(fake.url, "", "v", "1", "0.2", "", "o", "2")
        self.assertEqual(settings.model, "gpt-oss:20b")
        self.assertTrue(any("non confirmée" in line for line in self.said))

    def test_variant_from_a_typed_base_with_a_private_catalogue(self):
        fake = self.serve(catalogue_status=403)
        settings, _ = self.setup_with(fake.url, "", "v", "qwen3.8:27b", "0.2", "", "o")
        self.assertRegex(settings.model, r"^samdario/qwen3\.8-27b-t0\.2-[0-9a-f]{16}$")
        self.assertEqual([body["model"] for body in fake.posted("/api/create")], [settings.model])

    def test_refused_creation_is_explained_and_another_model_can_be_chosen(self):
        fake = self.serve(create_status=403)
        settings, _ = self.setup_with(fake.url, "", "v", "1", "0.2", "", "o", "1")
        self.assertEqual(settings.model, "qwen3.8:27b")
        self.assertTrue(any("création interdite" in line for line in self.said))

    def test_variant_needs_readable_model_details(self):
        fake = self.serve(show_status=403)
        settings, _ = self.setup_with(fake.url, "", "v", "1", "2")
        self.assertEqual(settings.model, "gpt-oss:20b")
        self.assertEqual(fake.posted("/api/create"), [])
        self.assertTrue(any("variante" in line and "impossible" in line for line in self.said))

    def test_variant_from_an_unknown_base_is_refused(self):
        fake = self.serve()
        settings, _ = self.setup_with(fake.url, "", "v", "absent:1b", "2")
        self.assertEqual(settings.model, "gpt-oss:20b")
        self.assertTrue(any("introuvable" in line for line in self.said))


class NextLaunchTest(OllamaBase):
    def saved(self, fake, **options):
        settings = ollama.Settings(url=fake.url, model="qwen3.8:27b", context=32768, **options)
        ollama.save_profile(self.profile, settings)
        return settings

    def test_enter_keeps_the_saved_choice(self):
        fake = self.serve()
        saved = self.saved(fake)
        settings, asked = self.setup_with("")
        self.assertEqual(settings, saved)
        self.assertTrue(any("qwen3.8:27b @ 127.0.0.1" in line for line in self.said))
        self.assertIn("m pour changer de modèle", asked[0])

    def test_m_changes_only_the_model(self):
        fake = self.serve()
        self.saved(fake)
        settings, asked = self.setup_with("m", "2")
        self.assertEqual(settings, ollama.Settings(url=fake.url, model="gpt-oss:20b"))
        self.assertFalse(any("Serveur Ollama" in question for question in asked))
        self.assertEqual(ollama.load_profile(self.profile), settings)

    def test_s_changes_the_server(self):
        first, second = self.serve(), self.serve()
        self.saved(first)
        settings, _ = self.setup_with("s", second.url, "", "2")
        self.assertEqual(settings.url, second.url)

    def test_refused_details_keep_the_saved_choice(self):
        fake = self.serve(show_status=403)
        saved = self.saved(fake)
        settings, asked = self.setup_with("")
        self.assertEqual(settings, saved)
        self.assertFalse(any("Serveur Ollama" in question for question in asked))

    def test_context_follows_the_server(self):
        fake = self.serve(models={"qwen3.8:27b": "num_ctx 8192"})
        self.saved(fake)
        settings, _ = self.setup_with("")
        self.assertEqual(settings.context, 8192)
        self.assertEqual(ollama.load_profile(self.profile).context, 8192)

    def test_s_after_m_returns_to_the_server(self):
        first, second = self.serve(), self.serve()
        self.saved(first)
        settings, _ = self.setup_with("m", "s", second.url, "", "2")
        self.assertEqual((settings.url, settings.model), (second.url, "gpt-oss:20b"))

    def test_missing_saved_model_asks_again(self):
        fake = self.serve()
        ollama.save_profile(self.profile, ollama.Settings(url=fake.url, model="parti:7b"))
        settings, _ = self.setup_with("", "1")
        self.assertEqual(settings.model, "qwen3.8:27b")
        self.assertTrue(any("parti:7b" in line and "introuvable" in line for line in self.said))

    def test_unreachable_saved_server_asks_again(self):
        fake, closed = self.serve(), self.serve()
        ollama.save_profile(self.profile, ollama.Settings(url=closed.url, model="qwen3.8:27b"))
        closed.close()
        settings, _ = self.setup_with("", fake.url, "", "1")
        self.assertEqual(settings.url, fake.url)

    def test_missing_token_variable_is_reported(self):
        fake = self.serve(token="secret")
        self.saved(fake, token_env="OLLAMA_JETON")
        with self.assertRaises(ValueError) as raised:
            self.setup_with("")
        self.assertIn("OLLAMA_JETON", str(raised.exception))
        self.assertIn("définie", str(raised.exception))
        settings, _ = self.setup_with("", env={"OLLAMA_JETON": "secret"})
        self.assertEqual(settings.token_env, "OLLAMA_JETON")

    def test_missing_token_variable_still_allows_another_server(self):
        first, second = self.serve(token="secret"), self.serve()
        self.saved(first, token_env="OLLAMA_JETON")
        settings, _ = self.setup_with("s", second.url, "", "2")
        self.assertEqual((settings.url, settings.token_env), (second.url, ""))

    def test_wrong_port_is_asked_again(self):
        fake = self.serve()
        settings, asked = self.setup_with("http://127.0.0.1:71434", fake.url, "", "1")
        self.assertEqual(settings.url, fake.url)
        self.assertTrue(any("port" in line for line in self.said))

    def test_interrupted_server_asks_for_another_one(self):
        broken, fake = self.serve(truncated=True), self.serve()
        settings, _ = self.setup_with(broken.url, "", fake.url, "", "1")
        self.assertEqual(settings.url, fake.url)
        self.assertTrue(any("interrompue" in line for line in self.said))

    def test_without_terminal_the_saved_choice_is_used_as_is(self):
        fake = self.serve()
        saved = self.saved(fake)
        settings, asked = self.setup_with(interactive=False)
        self.assertEqual((settings, asked), (saved, []))

    def test_without_terminal_and_without_profile(self):
        with self.assertRaises(ValueError) as raised:
            self.setup_with(interactive=False)
        self.assertIn("samdario --ollama", str(raised.exception))


class LaunchTest(OllamaBase):
    def test_option_runs_the_questions_after_the_names(self):
        settings = ollama.Settings(url="https://ollama.example.org", model="qwen3.8:27b")
        order = []
        with patch("samdario.cli.check_installation"), \
                patch("samdario.team.setup", side_effect=lambda *a: order.append("prénoms") or dict(NAMES)), \
                patch("samdario.ollama.setup", side_effect=lambda **k: order.append("ollama") or settings), \
                patch("samdario.cli.start") as start:
            samdario.main(["--ollama", "Question"])
        self.assertEqual(order, ["prénoms", "ollama"])
        self.assertEqual(start.call_args.kwargs["ollama"], settings)
        with patch("samdario.cli.check_installation"), patch("samdario.team.setup", return_value=dict(NAMES)), \
                patch("samdario.ollama.setup") as asked, patch("samdario.cli.start") as start:
            samdario.main(["Question"])
        asked.assert_not_called()
        self.assertIsNone(start.call_args.kwargs["ollama"])

    def test_launch_stores_the_settings_and_titles_the_right_pane(self):
        settings = ollama.Settings(url="https://ollama.example.org", model="qwen3.8:27b")
        titles, stored = {}, []

        def tmux(directory, command, *args, data=None):
            if command in ("new-session", "split-window"):
                with state.transaction(directory) as db:
                    stored.append(ollama.of(db))
                return "%0" if command == "new-session" else "%1"
            if command == "set-option" and "@samdario" in args:
                titles[args[args.index("-t") + 1]] = args[-1]
            return ""

        with patch("samdario.cli.tmux", side_effect=tmux), patch("samdario.cli.shutil.which", return_value="ok"), \
                patch("samdario.cli.subprocess.run"), redirect_stdout(StringIO()):
            samdario.start("Question", names=NAMES, ollama=settings)
        self.assertEqual(stored, [settings, settings])
        self.assertEqual(titles, {"%0": "Alma · Claude", "%1": "Milo · Codex · qwen3.8:27b @ ollama.example.org"})


if __name__ == "__main__":
    unittest.main()

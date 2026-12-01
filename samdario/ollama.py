"""Panneau de droite sur un serveur Ollama : Codex CLI garde le panneau, Ollama calcule ses réponses.

Codex reçoit un fournisseur à lui (`model_providers.samdario_ollama`, API Responses) par des options `-c` : la
configuration de Codex de l'utilisateur n'est pas modifiée. Le choix du serveur et du modèle est demandé dans le
terminal au premier `samdario --ollama`, puis gardé dans un profil personnel, hors du projet : les assistants ne
peuvent donc pas changer l'adresse où partent leurs messages. Codex ne transmet ni température ni taille de
contexte ; une variante du modèle, créée sur le serveur à la demande, les fixe.
"""

import http.client
import json
import math
import os
import re
import secrets
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Callable, Optional

PROVIDER = "samdario_ollama"
DEFAULT_URL = "http://localhost:11434"
VARIANT_PREFIX = "samdario/"
TEMPERATURE_FIX = (0, 40, 14)  # avant : Ollama impose 1,0 aux clients sans température, comme Codex
MIN_CONTEXT, MAX_CONTEXT = 256, 2_097_152
TIMEOUT, CREATE_TIMEOUT = 15, 300
META_KEY = "ollama"
PART = r"[A-Za-z0-9][A-Za-z0-9._-]*"
MODEL = re.compile(rf"{PART}(?:/{PART})*(?::{PART})?")
VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class ChangeServer(Exception):
    """L'utilisateur a tapé « s » au choix du modèle : revenir au choix du serveur."""


class OllamaError(RuntimeError):
    """Le serveur n'a pas donné de réponse exploitable. `status` : le code HTTP, s'il y en a un ; `redirected` :
    vrai si une redirection a changé de méthode ou de serveur, donc si ce code ne répond pas à la requête
    envoyée ; `detail` : le message d'erreur du serveur."""

    def __init__(self, message: str, status: Optional[int] = None, redirected: bool = False, detail: str = ""):
        super().__init__(message)
        self.status, self.redirected, self.detail = status, redirected, detail


@dataclass(frozen=True)
class Settings:
    url: str
    model: str
    token_env: str = ""
    context: Optional[int] = None

    @property
    def host(self) -> str:
        return urllib.parse.urlsplit(self.url).netloc


# --- Valeurs saisies ---------------------------------------------------------------------------------------------

def normalize_url(text: str) -> str:
    """L'adresse du serveur, sans barre finale ni `/v1` : Sam & Dario ajoute lui-même le chemin de chaque API."""
    url = text.strip().rstrip("/")
    if url.endswith("/v1"):
        url = url[:-3].rstrip("/")
    parts = urllib.parse.urlsplit(url)
    try:
        port = parts.port  # lève ValueError pour un port hors limites ou non numérique
    except ValueError:
        port = 0
    if port == 0:
        raise ValueError("Adresse invalide : le port est un nombre entre 1 et 65535")
    if parts.scheme not in ("http", "https") or not parts.hostname or " " in url:
        raise ValueError("Adresse invalide : écris-la en entier, par exemple https://ollama.exemple.org")
    if parts.query or parts.fragment or parts.username or parts.password:
        raise ValueError("Adresse invalide : ni paramètres, ni identifiants dans l’adresse")
    return url


def valid_model(name: str) -> bool:
    return bool(MODEL.fullmatch(name))


def parse_temperature(text: str) -> Optional[float]:
    text = text.strip().replace(",", ".")
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not 0 <= value <= 2:  # faux aussi pour nan
        raise ValueError("La température doit être un nombre entre 0 et 2, par exemple 0,2")
    return value


def parse_context(text: str) -> Optional[int]:
    text = re.sub(r"\s", "", text)
    if not text:
        return None
    if not text.isdigit() or not MIN_CONTEXT <= int(text) <= MAX_CONTEXT:
        raise ValueError(f"Le contexte est un nombre entier de jetons, entre {MIN_CONTEXT} et {MAX_CONTEXT}")
    return int(text)


def parse_parameters(text: str) -> dict[str, str]:
    """Les paramètres d'un modèle, tels que `/api/show` les écrit : une ligne « nom valeur » par paramètre.
    Les valeurs d'un paramètre répété (stop) sont toutes gardées, une par ligne : deux listes différentes
    ne doivent jamais passer pour égales."""
    found: dict[str, list[str]] = {}
    for line in text.splitlines():
        key, _, value = line.strip().partition(" ")
        if key:
            found.setdefault(key, []).append(value.strip())
    return {key: "\n".join(values) for key, values in found.items()}


def variant_name(base: str, temperature: Optional[float], context: Optional[int]) -> str:
    """Un nom lisible, suivi d'une clé aléatoire de 64 bits : chaque création a son propre nom, et une variante
    n'est jamais réutilisée ni remplacée par une autre session."""
    stem = re.sub(r"[^a-z0-9._-]+", "-", base.lower()).strip("-.")
    readable = (f"-t{temperature:g}" if temperature is not None else "") + (f"-ctx{context}" if context else "")
    return f"{VARIANT_PREFIX}{stem}{readable}-{secrets.token_hex(8)}"


def keeps_model_temperature(version: str) -> bool:
    numbers = re.match(r"(\d+)\.(\d+)\.(\d+)", version)
    return bool(numbers) and tuple(int(n) for n in numbers.groups()) >= TEMPERATURE_FIX


def label(settings: Settings) -> str:
    return f"{settings.model} @ {settings.host}"


# --- Codex et la session -----------------------------------------------------------------------------------------

def codex_overrides(settings: Settings) -> list[str]:
    """Les options qui branchent Codex sur le serveur. Une chaîne JSON est une chaîne TOML valide."""
    provider = {"name": "Ollama (Sam & Dario)", "base_url": f"{settings.url}/v1", "wire_api": "responses"}
    if settings.token_env:
        provider["env_key"] = settings.token_env
    overrides = []
    for key, value in provider.items():
        overrides += ["-c", f"model_providers.{PROVIDER}.{key}={json.dumps(value)}"]
    # Les applications du compte ChatGPT (connecteurs, dont GitHub) ajoutent des centaines d'outils à chaque requête :
    # environ 65 000 jetons mesurés, plus que le contexte d'un modèle local. Un modèle Ollama n'y a pas accès.
    # La recherche web de Codex passe, avec Ollama, par ollama.com : elle échoue (« This model requires an Ollama
    # account ») si le serveur n'est pas connecté à un compte Ollama.
    overrides += ["-c", f"model_provider={json.dumps(PROVIDER)}", "-c", "features.apps=false",
                  "-c", 'web_search="disabled"', "-m", settings.model]
    if settings.context:
        overrides += ["-c", f"model_context_window={settings.context}"]
    return overrides


def store(db, settings: Settings) -> None:
    db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (META_KEY, json.dumps(asdict(settings))))


def of(db) -> Optional[Settings]:
    row = db.execute("SELECT value FROM meta WHERE key = ?", (META_KEY,)).fetchone()
    return _settings(json.loads(row[0])) if row else None


# --- Profil personnel --------------------------------------------------------------------------------------------

def profile_path(env=os.environ, home: Optional[Path] = None) -> Path:
    base = env.get("XDG_CONFIG_HOME", "")
    root = Path(base) if base and Path(base).is_absolute() else (home or Path.home()) / ".config"
    return root / "samdario" / "ollama.json"


def _settings(data: object) -> Optional[Settings]:
    """Des réglages valides, ou None : un profil modifié à la main ne doit pas lancer Codex n'importe où."""
    if not isinstance(data, dict):
        return None
    try:
        url, model = normalize_url(str(data.get("url", ""))), data.get("model")
    except ValueError:
        return None
    token_env, context = data.get("token_env") or "", data.get("context")
    if not isinstance(model, str) or not valid_model(model):
        return None
    if not isinstance(token_env, str) or (token_env and not VARIABLE.fullmatch(token_env)):
        return None
    if context is not None and (not isinstance(context, int) or not MIN_CONTEXT <= context <= MAX_CONTEXT):
        return None
    return Settings(url=url, model=model, token_env=token_env, context=context)


def load_profile(path: Path) -> Optional[Settings]:
    try:
        return _settings(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None


def save_profile(path: Path, settings: Settings) -> None:
    """Écrit le profil d'un coup, lisible par son propriétaire seul. Il garde le nom de la variable du jeton,
    jamais le jeton."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".ollama-", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(asdict(settings), stream, ensure_ascii=False, indent=2)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        _remove(temporary)
        raise


def _remove(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


# --- Serveur -----------------------------------------------------------------------------------------------------

def _origin(url: str) -> tuple:
    parts = urllib.parse.urlsplit(url)
    port = parts.port if parts.port is not None else (443 if parts.scheme == "https" else 80)
    return parts.scheme, (parts.hostname or "").lower(), port


class _TokenRedirects(urllib.request.HTTPRedirectHandler):
    """Une redirection garde le jeton sur le même serveur (protocole, hôte, port), jamais vers un autre."""

    def __init__(self, token: str, origin: tuple):
        super().__init__()
        self.token, self.origin = token, origin
        self.elsewhere = False  # une redirection a changé de méthode ou de serveur (un gestionnaire par requête)

    # urllib ne suit les 308 qu'à partir de Python 3.11 : sur 3.9 et 3.10, ils sont traités ici comme des 307.
    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if code in (307, 308) and req.get_method() == "POST" and _origin(newurl) == self.origin:
            # urllib ne suit pas un POST en 307/308 : même méthode et même corps, sur le même serveur seulement.
            new = urllib.request.Request(newurl, data=req.data, method="POST",
                                         headers={"Content-Type": "application/json"})
        else:
            new = super().redirect_request(req, fp, 307 if code == 308 else code, msg, headers, newurl)
        if new is not None and (new.get_method() != req.get_method() or _origin(newurl) != self.origin):
            self.elsewhere = True
        if new is not None and self.token and _origin(newurl) == self.origin:
            new.add_unredirected_header("Authorization", f"Bearer {self.token}")
        return new


class Client:
    """Les appels utiles de l'API d'Ollama, avec un délai et un message clair à chaque échec."""

    def __init__(self, url: str, token: str = "", timeout: float = TIMEOUT):
        self.url, self.token, self.timeout = url, token, timeout

    def _call(self, path: str, body: Optional[dict] = None, timeout: Optional[float] = None) -> dict:
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.url + path, data=data, headers={"Content-Type": "application/json"})
        if self.token:  # jamais recopié par une redirection, qui peut mener à un autre hôte
            request.add_unredirected_header("Authorization", f"Bearer {self.token}")
        redirects = _TokenRedirects(self.token, _origin(self.url))  # rien de partagé entre deux requêtes
        try:
            with urllib.request.build_opener(redirects).open(request, timeout=timeout or self.timeout) as response:
                answer = json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            detail = _error_text(exc)
            raise OllamaError(f"{path} : {exc.code} {detail}", exc.code, redirects.elsewhere, detail) from exc
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise OllamaError(f"serveur injoignable ({reason})") from exc
        except http.client.HTTPException as exc:  # réponse interrompue (IncompleteRead…)
            raise OllamaError(f"serveur injoignable (réponse interrompue : {type(exc).__name__})") from exc
        except ValueError as exc:
            raise OllamaError(f"{path} : réponse illisible") from exc
        if not isinstance(answer, dict):
            raise OllamaError(f"{path} : réponse illisible")
        if answer.get("error"):
            raise OllamaError(f"{path} : {answer['error']}")
        return answer

    def version(self) -> str:
        return str(self._call("/api/version").get("version", "inconnue"))

    def models(self) -> Optional[list[str]]:
        """Les modèles installés ; None si le serveur ne publie pas son catalogue."""
        try:
            answer = self._call("/api/tags")
        except OllamaError as exc:
            if exc.status in (401, 403, 404):
                return None
            raise
        return [m["name"] for m in answer.get("models", []) if isinstance(m, dict) and isinstance(m.get("name"), str)]

    def show(self, model: str) -> Optional[dict[str, str]]:
        """Les paramètres du modèle ; None s'il n'existe pas sur ce serveur."""
        try:
            answer = self._call("/api/show", {"model": model})
        except OllamaError as exc:
            if _proves_absence(exc, model):
                return None
            raise
        return parse_parameters(str(answer.get("parameters") or ""))

    def create(self, name: str, base: str, parameters: dict) -> None:
        answer = self._call("/api/create", {"model": name, "from": base, "parameters": parameters, "stream": False},
                            timeout=CREATE_TIMEOUT)
        if answer.get("status") != "success":
            raise OllamaError(f"/api/create : création non confirmée (statut {answer.get('status')!r})")


def _proves_absence(exc: OllamaError, model: str) -> bool:
    """Seul le 404 répondu à la consultation elle-même, où Ollama nomme le modèle introuvable, prouve l'absence.
    Ollama complète un nom sans tag par :latest. Un manifeste incompatible, ou un reçu atteint par une
    redirection qui change de méthode ou de serveur, répondent aussi 404 pour un nom qui peut être pris."""
    if exc.status != 404 or exc.redirected:
        return False
    names = {model} if ":" in model.rsplit("/", 1)[-1] else {model, f"{model}:latest"}
    return exc.detail in {f"model '{name}' not found" for name in names}


def _error_text(exc: urllib.error.HTTPError) -> str:
    try:
        return str(json.loads(exc.read()).get("error") or exc.reason)
    except (ValueError, AttributeError, OSError, http.client.HTTPException):
        return str(exc.reason)


# --- Questions dans le terminal ----------------------------------------------------------------------------------

class Dialog:
    """Le parcours du premier lancement et des suivants. `ask` et `say` sont injectés, comme pour les prénoms."""

    def __init__(self, ask: Callable[[str], str], say: Callable[[str], None], env):
        self.ask, self.say, self.env = ask, say, env

    def client(self, url: str, token_env: str) -> Client:
        return Client(url, token=self.env.get(token_env, "") if token_env else "")

    # Serveur

    def server(self) -> tuple[str, str, Client]:
        default = self._default_url()
        while True:
            try:
                url = normalize_url(self.ask(f"Serveur Ollama [{default}] : ") or default)
            except ValueError as exc:
                self.say(str(exc))
                continue
            token_env = self._token_variable("Variable d’environnement du jeton (Entrée : aucun) : ")
            connected = self._connect(url, token_env)
            if connected:
                return connected

    def _default_url(self) -> str:
        try:
            return normalize_url(self.env.get("ANTHROPIC_BASE_URL", ""))
        except ValueError:
            return DEFAULT_URL

    def _connect(self, url: str, token_env: str) -> Optional[tuple[str, str, Client]]:
        """Le serveur joint. Un jeton n'est vérifiable que si le serveur le demande : un serveur dont seule
        l'inférence est protégée accepte /api/version sans jeton, d'où la question posée avant."""
        while True:
            client = self.client(url, token_env)
            try:
                self._check_version(client.version())
                return url, token_env, client
            except OllamaError as exc:
                if exc.status not in (401, 403):
                    self.say(f"Serveur {url} : {exc}")
                    return None
                self.say(f"Le serveur demande un jeton ({exc.status}).")
            token_env = self._token_variable("Variable d’environnement contenant le jeton (Entrée : autre serveur) : ")
            if not token_env:
                return None

    def _token_variable(self, question: str) -> str:
        while True:
            name = self.ask(question).strip()
            if not name:
                return ""
            if not VARIABLE.fullmatch(name):
                self.say("Nom de variable invalide : lettres, chiffres et _, sans chiffre au début.")
            elif not self.env.get(name):
                self.say(f"La variable {name} n’est pas définie dans ce terminal : exporte-la, puis relance.")
            else:
                return name

    def _check_version(self, version: str) -> None:
        if not keeps_model_temperature(version):
            self.say(f"Attention : Ollama {version} impose une température de 1 aux requêtes de Codex. "
                     "La température d’une variante ne compte qu’à partir d’Ollama 0.40.14.")

    # Modèle

    def model(self, client: Client) -> tuple[str, Optional[int]]:
        while True:
            try:
                models = client.models()
            except OllamaError as exc:
                self.say(f"La liste des modèles est illisible ({exc}) : écris le nom du modèle.")
                models = []
            if models is None:
                self.say("Ce serveur ne publie pas la liste de ses modèles (catalogue privé) : écris le nom du modèle.")
            elif not models:
                self.say("Aucun modèle n’est installé sur ce serveur : écris le nom d’un modèle.")
            else:
                self._list(client, models)
            self.say("  v. Créer une variante (température, contexte)   s. Changer de serveur")
            chosen = self._pick(client, models or [])
            if chosen:
                return chosen

    def _list(self, client: Client, models: list[str]) -> None:
        self.say("Modèles du serveur :")
        for number, name in enumerate(models, 1):
            self.say(f"  {number}. {name}   {self._describe(client, name)}")

    def _describe(self, client: Client, name: str) -> str:
        try:
            parameters = client.show(name) or {}
        except OllamaError:
            return "réglages illisibles"
        shown = [f"température {parameters['temperature']}"] if "temperature" in parameters else []
        shown += [f"contexte {parameters['num_ctx']}"] if "num_ctx" in parameters else []
        return " · ".join(shown) or "réglages du modèle"

    def _pick(self, client: Client, models: list[str]) -> Optional[tuple[str, Optional[int]]]:
        answer = self.ask("Choix (numéro, nom du modèle, v ou s) : ").strip()
        if answer.lower() == "s":
            raise ChangeServer
        if answer.lower() == "v":
            return self.variant(client, models)
        if answer.isdigit():
            if 1 <= int(answer) <= len(models):
                return self._existing(client, models[int(answer) - 1])
            self.say(f"Pas de modèle numéro {answer}.")
            return None
        return self._existing(client, answer)

    def _existing(self, client: Client, name: str) -> Optional[tuple[str, Optional[int]]]:
        parameters = self._parameters(client, name)
        if parameters is None:
            return None
        return name, _context_of(parameters)

    def _parameters(self, client: Client, name: str) -> Optional[dict[str, str]]:
        """Les paramètres du modèle ; {} si le serveur refuse sa fiche (le nom est alors retenu sans
        vérification) ; None pour redemander."""
        if not valid_model(name):
            self.say(f"Nom de modèle invalide : {name!r}")
            return None
        try:
            parameters = client.show(name)
        except OllamaError as exc:
            if exc.status in (401, 403):
                self.say(f"Le serveur refuse la fiche des modèles ({exc.status}) : {name} est retenu sans vérification.")
                return {}
            self.say(f"Modèle {name} : {exc}")
            return None
        if parameters is None:
            self.say(f"Modèle {name} introuvable sur ce serveur.")
        return parameters

    # Variante

    def variant(self, client: Client, models: list[str]) -> Optional[tuple[str, Optional[int]]]:
        answer = self.ask("Modèle de base (numéro ou nom) : ").strip()
        base = models[int(answer) - 1] if answer.isdigit() and 1 <= int(answer) <= len(models) else answer
        try:
            return self._variant(client, base)
        except OllamaError as exc:
            self.say(f"Création de variante impossible : le serveur refuse de décrire ses modèles ({exc}).")
            return None

    def _variant(self, client: Client, base: str) -> Optional[tuple[str, Optional[int]]]:
        if not valid_model(base):
            self.say(f"Nom de modèle invalide : {base!r}")
            return None
        base_parameters = client.show(base)  # une fiche refusée empêche de comparer : pas de variante à l'aveugle
        if base_parameters is None:
            self.say(f"Modèle {base} introuvable sur ce serveur.")
            return None
        temperature, context = self._variant_settings()
        name = self._free_name(client, base, temperature, context)
        host = urllib.parse.urlsplit(client.url).netloc
        if self.ask(f"Créer la variante {name} sur {host} ? [o/N] ").strip().lower() not in ("o", "oui", "y", "yes"):
            return None
        parameters = {key: value for key, value in (("temperature", temperature), ("num_ctx", context))
                      if value is not None}
        try:
            taken = client.show(name) is not None
        except OllamaError as exc:  # aucune création envoyée : rien à récupérer
            self.say(f"Nom {name} invérifiable ({exc}) : rien n’a été créé, recommence.")
            return None
        if taken:  # pris entre-temps : jamais remplacé
            self.say(f"Le nom {name} vient d’être pris sur le serveur : recommence.")
            return None
        try:
            client.create(name, base, parameters)
        except OllamaError as exc:
            if not self._written_anyway(client, name, exc):
                return None
        else:
            self.say(f"Variante {name} créée.")
        return self._created(client, name)

    def _written_anyway(self, client: Client, name: str, exc: OllamaError) -> bool:
        """Après l'envoi de la création, quel que soit l'échec (code, redirection, coupure) : le nom confirmé est
        relu d'abord. La variante existe : elle est retenue. Refus seulement si la relecture confirme son absence
        et que le POST lui-même a répondu 4xx ; tout le reste (relecture impossible, reçu redirigé, pas de
        réponse, 5xx d'une passerelle…) laisse la création incertaine."""
        try:
            exists = client.show(name) is not None
            checked = True
        except OllamaError:
            exists, checked = False, False
        if exists:
            self.say(f"La réponse du serveur s’est perdue ({exc}), mais la variante {name} existe bien.")
            return True
        if checked and exc.status is not None and 400 <= exc.status < 500 and not exc.redirected:
            self.say(f"Création refusée par le serveur : {exc}")
        else:
            self.say(f"Création de {name} incertaine ({exc}) : elle peut apparaître dans un instant. "
                     "Pour la reprendre, tape son nom au choix du modèle plutôt que de recréer une variante.")
        return False

    def _created(self, client: Client, name: str) -> Optional[tuple[str, Optional[int]]]:
        """La variante telle qu'Ollama l'a créée, avec son contexte : la base a pu changer depuis sa lecture.
        Fiche illisible : contexte inconnu, jamais l'ancien. Variante disparue : retour au choix."""
        try:
            created = client.show(name)
        except OllamaError as exc:
            self.say(f"Fiche de {name} illisible ({exc}) : contexte inconnu, Codex gardera ses réglages.")
            return name, None
        if created is None:
            self.say(f"Variante {name} introuvable après sa création.")
            return None
        return name, _context_of(created)

    def _free_name(self, client: Client, base: str, temperature, context) -> str:
        for _ in range(5):
            name = variant_name(base, temperature, context)
            if client.show(name) is None:
                return name
        raise OllamaError("aucun nom de variante libre après cinq tirages")

    def _variant_settings(self) -> tuple[Optional[float], Optional[int]]:
        while True:
            temperature = self._read("Température (0 à 2, Entrée : celle du modèle) : ", parse_temperature)
            context = self._read("Contexte en jetons (Entrée : celui du modèle) : ", parse_context)
            if temperature is not None or context is not None:
                return temperature, context
            self.say("Donne au moins une température ou un contexte.")

    def _read(self, question: str, parse: Callable):
        while True:
            try:
                return parse(self.ask(question))
            except ValueError as exc:
                self.say(str(exc))

def _context_of(parameters: dict[str, str]) -> Optional[int]:
    value = parameters.get("num_ctx", "")
    return int(value) if value.isdigit() and MIN_CONTEXT <= int(value) <= MAX_CONTEXT else None


# --- Parcours complet --------------------------------------------------------------------------------------------

def setup(ask: Callable[[str], str] = input, say: Callable[[str], None] = print, env=os.environ,
          path: Optional[Path] = None, interactive: bool = True) -> Settings:
    """Les réglages de la session. Sans terminal, le profil enregistré est repris tel quel."""
    path = path or profile_path(env)
    saved = load_profile(path)
    if not interactive:
        if saved is None:
            raise ValueError("Aucun serveur Ollama enregistré : lance d’abord samdario --ollama dans un terminal.")
        _require_token(saved, env)
        return saved
    dialog = Dialog(ask, say, env)
    settings = _next_launch(dialog, saved) if saved else None
    if not saved:
        say("Panneau de droite : Codex sur un serveur Ollama.")
    while settings is None:
        url, token_env, client = dialog.server()
        try:
            model, context = dialog.model(client)
        except ChangeServer:
            continue
        settings = Settings(url=url, model=model, token_env=token_env, context=context)
    save_profile(path, settings)
    say(f"Panneau de droite : Codex sur {label(settings)}.")
    return settings


def _next_launch(dialog: Dialog, saved: Settings) -> Optional[Settings]:
    """Entrée : le choix enregistré ; m : un autre modèle du même serveur ; s : un autre serveur (None)."""
    dialog.say(f"Panneau de droite : Codex sur {label(saved)}.")
    answer = dialog.ask("Entrée pour lancer, m pour changer de modèle, s pour changer de serveur : ").strip().lower()
    if answer == "s":
        return None
    _require_token(saved, dialog.env)
    client = dialog.client(saved.url, saved.token_env)
    try:
        if answer != "m":
            kept = _kept(dialog, client, saved)
            if kept is not None:
                return kept
        model, context = dialog.model(client)
        return replace(saved, model=model, context=context)
    except ChangeServer:
        return None
    except OllamaError as exc:
        dialog.say(f"Serveur {saved.url} : {exc}")
        return None


def _require_token(saved: Settings, env) -> None:
    if saved.token_env and not env.get(saved.token_env):
        raise ValueError(f"La variable {saved.token_env}, qui contient le jeton de {saved.host}, n’est pas "
                         "définie dans ce terminal : exporte-la, ou relance samdario --ollama et tape s pour "
                         "changer de serveur.")


def _kept(dialog: Dialog, client: Client, saved: Settings) -> Optional[Settings]:
    """Le choix enregistré, avec le contexte que le serveur annonce aujourd'hui ; None si le modèle a disparu.
    Une fiche refusée (401, 403) garde le choix tel quel, sans vérification."""
    try:
        parameters = client.show(saved.model)
    except OllamaError as exc:
        if exc.status not in (401, 403):
            raise
        dialog.say(f"Le serveur refuse la fiche de {saved.model} ({exc.status}) : choix gardé sans vérification.")
        return saved
    if parameters is None:
        dialog.say(f"Modèle {saved.model} introuvable sur {saved.host}.")
        return None
    return replace(saved, context=_context_of(parameters))

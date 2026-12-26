"""Configuration + secrets. Credentials come ONLY from environment variables / a secrets manager."""
from __future__ import annotations
import copy, logging, os
from dataclasses import dataclass
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parent.parent


def _merge(a: dict, b: dict) -> dict:
    out = copy.deepcopy(a)
    for k, v in (b or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def _coerce(s: str):
    try:
        return yaml.safe_load(s)
    except Exception:
        return s


def load_dotenv(path: Path | None = None) -> None:
    """Auto-load variables from .env file into os.environ if not already set."""
    env_file = path or (ROOT / ".env")
    if env_file.exists():
        try:
            for line in env_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"\'')
                if k and k not in os.environ:
                    os.environ[k] = v
        except Exception:
            pass


def load_config(path: str | None = None, overrides: list[str] | None = None) -> dict:
    load_dotenv()
    cfg = yaml.safe_load((ROOT / "config" / "default.yaml").read_text())
    local = ROOT / "config" / "local.yaml"
    for p in [local, Path(path) if path else None]:
        if p and p.exists():
            cfg = _merge(cfg, yaml.safe_load(p.read_text()) or {})
    for ov in overrides or []:                      # e.g. intraday.rvol_min=1.5
        key, val = ov.split("=", 1)
        node = cfg
        parts = key.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = _coerce(val)
    return cfg


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Secrets:
    api_key: str
    client_code: str
    pin: str
    totp_secret: str

    def __repr__(self) -> str:  # never leak
        return "Secrets(***)"

    @classmethod
    def from_env(cls) -> "Secrets":
        names = {"api_key": "ANGEL_API_KEY", "client_code": "ANGEL_CLIENT_CODE",
                 "pin": "ANGEL_PIN", "totp_secret": "ANGEL_TOTP_SECRET"}
        vals = {k: os.environ.get(v, "") for k, v in names.items()}
        missing = [names[k] for k, v in vals.items() if not v]
        if missing:
            raise ConfigError(f"Missing environment variables: {', '.join(missing)}")
        return cls(**vals)

    def values(self) -> list[str]:
        return [v for v in (self.api_key, self.client_code, self.pin, self.totp_secret) if v]


class RedactFilter(logging.Filter):
    """Scrubs secret values (and anything we register, e.g. JWTs) from every log record."""
    def __init__(self, secrets: list[str] | None = None):
        super().__init__()
        self.secrets = [s for s in (secrets or []) if s and len(s) >= 4]

    def add(self, s: str) -> None:
        if s and len(s) >= 4:
            self.secrets.append(s)

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        for s in self.secrets:
            msg = msg.replace(s, "***")
        record.msg, record.args = msg, ()
        return True


_redactor = RedactFilter()


def setup_logging(secrets: Secrets | None = None, level: str = "INFO", logfile: str | None = "out/agent.log"):
    if secrets:
        for v in secrets.values():
            _redactor.add(v)
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if logfile:
        Path(logfile).parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(logfile))
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.handlers.clear()
    for h in handlers:
        h.setFormatter(fmt)
        h.addFilter(_redactor)
        root.addHandler(h)
    root.setLevel(level)


def register_secret(s: str) -> None:
    _redactor.add(s)

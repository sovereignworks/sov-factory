"""Declarative per-program manifest loader for sov-program.toml (multi-platform & env)."""
from dataclasses import dataclass
import errno
import os
from pathlib import Path
import re
import stat
import tomllib


class ProgramConfigError(ValueError):
    """Raised when a sov-program.toml manifest fails schema or safety validation."""


CONFIG_FILENAME = "sov-program.toml"
MAX_CONFIG_BYTES = 65536
SUPPORTED_SCHEMA_VERSIONS = (1,)
VALID_KINDS = ("cli", "service", "web", "library", "desktop", "mobile", "embedded", "infra")
VALID_RUNTIMES = ("python", "rust", "node", "go", "swift", "dotnet", "c", "cpp", "web", "generic")
VALID_RUNNERS = ("native", "container", "emulated", "cross")
VALID_TARGETS = (
    "linux-x86_64", "linux-arm64", "macos-arm64", "macos-x86_64",
    "windows-x86_64", "windows-arm64", "ios", "android", "web", "wasm", "embedded",
)
VALID_ENVIRONMENTS = ("dev", "test", "uat", "prod")
VALID_MUTATION = ("off", "pr", "nightly")
VALID_E2E_VISUAL = ("off", "test", "uat")
VALID_FORMAL_PROOF = ("off", "z3", "lean4")
VALID_ATTACK_PERSONAS = ("happy_path", "sad_path", "security_redteam", "chaos_recovery")
VALID_DATA_POLICIES = ("synthetic", "isolated-copy", "read-only-mirror", "prod")

_NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_TOP_KEYS = frozenset({"schema_version", "program", "limits", "testing", "attack_loop", "commands", "deploy"})
_PROGRAM_KEYS = frozenset({"name", "kind", "runtime", "targets", "runner", "toolchain", "environments"})
_LIMIT_KEYS = frozenset({"max_file_lines", "max_src_lines", "max_test_lines"})
_TEST_KEYS = frozenset({"core_gates", "property_fuzz", "mutation", "e2e_visual", "formal_proof"})
_ATTACK_KEYS = frozenset({"enabled", "target_env", "personas", "require_reproducer", "max_rounds", "auto_fix"})
_DEPLOY_KEYS = frozenset({"host_role", "data_policy", "external_publish", "requires_qual_gate"})
_COMMAND_KEYS = ("build", "test", "fuzz", "mutation", "e2e", "formal_proof", "start_candidate")
_UAT_POLICIES = frozenset({"synthetic", "isolated-copy", "read-only-mirror"})


def _err(msg: str) -> None:
    raise ProgramConfigError(msg)


def _has_control(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _table(raw: dict, key: str) -> dict:
    val = raw.get(key, {})
    if not isinstance(val, dict):
        _err(f"{key} must be a table")
    return val


def _keys(d: dict, ok: frozenset[str], where: str) -> None:
    if bad := set(d) - ok:
        _err(f"unknown key in {where}: {sorted(bad)[0]}")


def _strs(val, where: str, ok: tuple[str, ...] | None = None, *, unique: bool = True) -> tuple[str, ...]:
    if not isinstance(val, list):
        _err(where)
    allowed = frozenset(ok) if ok is not None else None
    out, seen = [], set()
    for item in val:
        if (
            not isinstance(item, str)
            or not item
            or _has_control(item)
            or (unique and item in seen)
            or (allowed is not None and item not in allowed)
        ):
            _err(where)
        seen.add(item)
        out.append(item)
    return tuple(out)


def _int(val, default: int, lo: int, hi: int) -> int:
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, int) or not lo <= val <= hi:
        _err("invalid integer")
    return val


def _bool(val, default: bool) -> bool:
    if val is None:
        return default
    if not isinstance(val, bool):
        _err("invalid boolean")
    return val


def _enum(val, ok: tuple[str, ...], where: str) -> str:
    if not isinstance(val, str) or val not in ok:
        _err(f"invalid {where}")
    return val


def _safe_str(val, default: str, where: str) -> str:
    if val is None:
        return default
    if not isinstance(val, str) or _has_control(val):
        _err(f"invalid {where}")
    return val


def _cmd(val) -> tuple[str, ...] | None:
    if val is None:
        return None
    if not isinstance(val, list) or not val:
        _err("command must be a non-empty string list")
    return _strs(val, "command", unique=False)


@dataclass(frozen=True)
class LimitsConfig:
    max_file_lines: int
    max_src_lines: int
    max_test_lines: int


@dataclass(frozen=True)
class TestingConfig:
    core_gates: bool
    property_fuzz: bool
    mutation: str
    e2e_visual: str
    formal_proof: str


@dataclass(frozen=True)
class AttackLoopConfig:
    enabled: bool
    target_env: str
    personas: tuple[str, ...]
    require_reproducer: bool
    max_rounds: int
    auto_fix: bool


@dataclass(frozen=True)
class CommandsConfig:
    build: tuple[str, ...] | None
    test: tuple[str, ...] | None
    fuzz: tuple[str, ...] | None
    mutation: tuple[str, ...] | None
    e2e: tuple[str, ...] | None
    formal_proof: tuple[str, ...] | None
    start_candidate: tuple[str, ...] | None


@dataclass(frozen=True)
class DeployEnvConfig:
    host_role: str
    data_policy: str
    external_publish: bool
    requires_qual_gate: bool


@dataclass(frozen=True)
class ProgramConfig:
    schema_version: int
    name: str
    kind: str
    runtime: str
    targets: tuple[str, ...]
    runner: str
    toolchain: str
    environments: tuple[str, ...]
    limits: LimitsConfig
    testing: TestingConfig
    attack_loop: AttackLoopConfig
    commands: CommandsConfig
    deploy: dict[str, DeployEnvConfig]


def _build(raw: dict) -> ProgramConfig:
    if not isinstance(raw, dict):
        _err("root must be a TOML table")
    _keys(raw, _TOP_KEYS, "config")
    sv = raw.get("schema_version", 1)
    if isinstance(sv, bool) or not isinstance(sv, int) or sv not in SUPPORTED_SCHEMA_VERSIONS:
        _err(f"unsupported schema_version: {sv!r}")

    p = raw.get("program")
    if not isinstance(p, dict):
        _err("missing [program] table")
    _keys(p, _PROGRAM_KEYS, "program")
    name = p.get("name")
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        _err("invalid program.name")
    kind = _enum(p.get("kind"), VALID_KINDS, "program.kind")
    runtime = _enum(p.get("runtime"), VALID_RUNTIMES, "program.runtime")
    runner = _enum(p.get("runner", "native"), VALID_RUNNERS, "program.runner")
    toolchain = _safe_str(p.get("toolchain"), "", "program.toolchain")
    envs = _strs(p["environments"], "environments", VALID_ENVIRONMENTS) if "environments" in p else VALID_ENVIRONMENTS
    targets = _strs(p["targets"], "targets", VALID_TARGETS) if "targets" in p else ("linux-x86_64",)
    if not envs or not targets:
        _err("environments and targets must be non-empty")

    lm = _table(raw, "limits")
    _keys(lm, _LIMIT_KEYS, "limits")
    limits = LimitsConfig(
        _int(lm.get("max_file_lines"), 500, 50, 2000),
        _int(lm.get("max_src_lines"), 3000, 100, 20000),
        _int(lm.get("max_test_lines"), 2000, 50, 20000),
    )

    ts = _table(raw, "testing")
    _keys(ts, _TEST_KEYS, "testing")
    core_gates = _bool(ts.get("core_gates"), True)
    e2e_visual = _enum(ts.get("e2e_visual", "off"), VALID_E2E_VISUAL, "testing.e2e_visual")
    if ("prod" in envs and not core_gates) or (e2e_visual != "off" and e2e_visual not in envs):
        _err("invalid testing policy for declared environments")
    testing = TestingConfig(
        core_gates=core_gates,
        property_fuzz=_bool(ts.get("property_fuzz"), False),
        mutation=_enum(ts.get("mutation", "off"), VALID_MUTATION, "testing.mutation"),
        e2e_visual=e2e_visual,
        formal_proof=_enum(ts.get("formal_proof", "off"), VALID_FORMAL_PROOF, "testing.formal_proof"),
    )

    al = _table(raw, "attack_loop")
    _keys(al, _ATTACK_KEYS, "attack_loop")
    enabled = _bool(al.get("enabled"), False)
    target_env = _enum(al.get("target_env", "test"), ("test", "uat"), "attack_loop.target_env")
    personas = _strs(al["personas"], "personas", VALID_ATTACK_PERSONAS) if "personas" in al else ("happy_path", "sad_path", "security_redteam")
    require_repro = _bool(al.get("require_reproducer"), True)
    max_rounds = _int(al.get("max_rounds"), 3, 1, 10)
    auto_fix = _bool(al.get("auto_fix"), False)
    if enabled and (target_env not in envs or not personas or not require_repro):
        _err("attack_loop requires target_env in environments, non-empty personas, and require_reproducer=true")
    attack = AttackLoopConfig(enabled, target_env, personas, require_repro, max_rounds, auto_fix)

    cm = _table(raw, "commands")
    _keys(cm, frozenset(_COMMAND_KEYS), "commands")
    cmds = CommandsConfig(*(_cmd(cm.get(k)) for k in _COMMAND_KEYS))

    dr = _table(raw, "deploy")
    for k in dr:
        if k not in envs:
            _err(f"deploy.{k} is not in declared environments")
    deploy: dict[str, DeployEnvConfig] = {}
    for env in envs:
        d0 = (
            DeployEnvConfig("", "synthetic", False, False) if env in ("dev", "test")
            else DeployEnvConfig("", "isolated-copy", False, False) if env == "uat"
            else DeployEnvConfig("", "prod", False, True)
        )
        ov = _table(dr, env)
        _keys(ov, _DEPLOY_KEYS, f"deploy.{env}")
        d = DeployEnvConfig(
            host_role=_safe_str(ov.get("host_role"), d0.host_role, "host_role"),
            data_policy=_enum(ov.get("data_policy", d0.data_policy), VALID_DATA_POLICIES, "data_policy"),
            external_publish=_bool(ov.get("external_publish"), d0.external_publish),
            requires_qual_gate=_bool(ov.get("requires_qual_gate"), d0.requires_qual_gate),
        )
        if env in ("dev", "test") and (d.data_policy != "synthetic" or d.external_publish):
            _err(f"unsafe {env} deploy policy")
        if env == "uat" and (d.data_policy not in _UAT_POLICIES or d.external_publish):
            _err("unsafe uat deploy policy")
        if env == "prod" and not d.requires_qual_gate:
            _err("prod requires_qual_gate must be true")
        deploy[env] = d

    return ProgramConfig(sv, name, kind, runtime, targets, runner, toolchain, envs, limits, testing, attack, cmds, deploy)


def loads_program_config(text: str) -> ProgramConfig:
    if not isinstance(text, str):
        _err("config text must be str")
    try:
        return _build(tomllib.loads(text))
    except tomllib.TOMLDecodeError as exc:
        raise ProgramConfigError(str(exc)) from exc


def _open_posix_pinned(path: Path, o_dir: int, o_nofollow: int, o_nonblock: int, file_flags: int) -> int:
    """Traverse every path component with O_DIRECTORY|O_NOFOLLOW to prevent ancestor/TOCTOU symlinks."""
    dir_flags = os.O_RDONLY | o_dir | o_nofollow | o_nonblock
    parts = path.parts
    if path.is_absolute():
        anchor, rel_parts = parts[0], parts[1:]
    else:
        anchor, rel_parts = ".", parts
    try:
        dfd = os.open(anchor, os.O_RDONLY | o_dir | o_nonblock)
    except OSError as exc:
        raise ProgramConfigError(str(exc)) from exc
    try:
        for part in rel_parts[:-1]:
            if part in ("", "."):
                continue
            if part == "..":
                _err("parent traversal rejected")
            nxt = os.open(part, dir_flags, dir_fd=dfd)
            os.close(dfd)
            dfd = nxt
        leaf = rel_parts[-1] if rel_parts else ""
        if leaf in ("", "."):
            return os.open(CONFIG_FILENAME, file_flags, dir_fd=dfd)
        if leaf == "..":
            _err("parent traversal rejected")
        try:
            sub = os.open(leaf, dir_flags, dir_fd=dfd)
        except OSError as exc:
            if exc.errno == errno.ENOTDIR:
                return os.open(leaf, file_flags, dir_fd=dfd)
            raise
        try:
            return os.open(CONFIG_FILENAME, file_flags, dir_fd=sub)
        finally:
            os.close(sub)
    except OSError as exc:
        raise ProgramConfigError(str(exc)) from exc
    finally:
        os.close(dfd)


def _is_link_or_reparse(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _open_manifest(path: Path) -> int:
    """Open manifest using kernel O_DIRECTORY|O_NOFOLLOW|dir_fd pinning on POSIX, or trusted-local fallback on Windows."""
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_nonblock = getattr(os, "O_NONBLOCK", 0)
    o_binary = getattr(os, "O_BINARY", 0)
    o_dir = getattr(os, "O_DIRECTORY", 0)
    file_flags = os.O_RDONLY | o_nofollow | o_nonblock | o_binary
    if o_dir and o_nofollow and os.open in getattr(os, "supports_dir_fd", set()):
        return _open_posix_pinned(path, o_dir, o_nofollow, o_nonblock, file_flags)
    # Trusted-local-checkout fallback for Windows (lacks POSIX O_NOFOLLOW/dir_fd; not TOCTOU-atomic)
    cur = Path(path.anchor) if path.is_absolute() else Path(".")
    for part in (path.parts[1:] if path.is_absolute() else path.parts):
        if part in ("", "."):
            continue
        if part == "..":
            _err("parent traversal rejected")
        cur = cur / part
        try:
            if _is_link_or_reparse(os.lstat(cur)):
                _err("symlink ancestor or config path rejected")
        except OSError as exc:
            raise ProgramConfigError(str(exc)) from exc
    try:
        st = os.lstat(path)
        target = path / CONFIG_FILENAME if stat.S_ISDIR(st.st_mode) else path
        if _is_link_or_reparse(os.lstat(target)):
            _err("symlink config file rejected")
        return os.open(target, file_flags)
    except OSError as exc:
        raise ProgramConfigError(str(exc)) from exc


def load_program_config(path: str | Path) -> ProgramConfig:
    if isinstance(path, str) and not path:
        _err("empty config path")
    fd = _open_manifest(Path(path))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            _err("config path is not a regular file")
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, MAX_CONFIG_BYTES + 1 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_CONFIG_BYTES:
                _err("config exceeds MAX_CONFIG_BYTES")
    finally:
        os.close(fd)
    try:
        return loads_program_config(b"".join(chunks).decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise ProgramConfigError("invalid utf-8") from exc

"""Provider-neutral CLI connections for Rally workers.

Every adapter does the same three things: build a command, run it with a hard
timeout, and return the final response. Provider-specific authentication stays
with the user's own CLI; Rally never pools a subscription or copies its token.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import time
from typing import Callable, Dict, List, Optional, Tuple


class AgentError(RuntimeError):
    pass


class RunStopped(AgentError):
    """Raised when an operator STOP sentinel interrupts an active worker turn."""


# Explicit allowlist of ambient environment variables a worker process may
# inherit. Runner secrets (RESEND_API_KEY, RALLY_POLL_TOKEN, RALLY_CLOUD_TOKEN,
# etc.) are excluded by default so a prompt-injected worker cannot print them.
BASE_ENV_ALLOWLIST = (
    "PATH", "HOME", "USER", "LOGNAME", "SHELL",
    "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ",
    "TMPDIR", "TEMP", "TMP",
    "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "no_proxy",
)

FAMILY_ENV_ALLOWLIST = {
    "anthropic": ("ANTHROPIC_API_KEY", "CLAUDE_CONFIG_DIR"),
    "google": ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION"),
    "openai": ("OPENAI_API_KEY", "CODEX_HOME"),
    "xai": ("XAI_API_KEY", "GROK_HOME"),
}


def worker_environment(
    extra_env: Optional[Dict[str, str]] = None,
    family: Optional[str] = None,
) -> Dict[str, str]:
    """Build a minimal, allowlisted environment for a worker subprocess."""
    allowed = set(BASE_ENV_ALLOWLIST)
    if family and family in FAMILY_ENV_ALLOWLIST:
        allowed.update(FAMILY_ENV_ALLOWLIST[family])
    env = {
        key: value
        for key, value in os.environ.items()
        if key in allowed and value
    }
    env.update({key: value for key, value in (extra_env or {}).items() if value})
    return env


def _terminate_process_group(proc: subprocess.Popen) -> None:
    """Terminate the worker and any background children it spawned."""
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = None
    if pgid is not None:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            pass
    else:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
        else:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass


def assert_pins(agents: Dict[str, Dict]) -> None:
    """Refuse a fleet without at least two distinct model families.

    The Antigravity CLI also serves Claude models, so an unpinned run can quietly
    become one family reviewing itself while every log line still looks healthy.
    That failure invalidates the premise of the whole system, so it is checked
    before a run starts rather than trusted to configuration.
    """
    if len(agents) < 2:
        raise AgentError("Rally needs at least two configured workers")
    fams = [(name, a.get("family"), a.get("model")) for name, a in agents.items()]
    seen: Dict[str, str] = {}
    for name, fam, model in fams:
        if not fam:
            raise AgentError("agent %s has no declared family" % name)
        if fam in seen:
            raise AgentError(
                "same-family workers: %s (%s) and %s are both %s. "
                "Every configured Rally worker must declare a distinct family."
                % (name, model, seen[fam], fam)
            )
        seen[fam] = name
    # Execution symmetry. Discovered on the first live run: agy carried
    # --dangerously-skip-permissions and claude carried nothing, so claude could
    # only read source. It still recorded items as "done", which makes the
    # verification invariant a fiction rather than a check. Neither agent may be
    # the privileged one.
    caps = {n: bool(a.get("exec_flags")) for n, a in agents.items()}
    if len(set(caps.values())) > 1:
        able = [n for n, v in caps.items() if v]
        unable = [n for n, v in caps.items() if not v]
        raise AgentError(
            "execution asymmetry: %s can run commands, %s cannot. The agent that "
            "cannot execute can only read source, so its verification is a weaker "
            "claim than the one recorded. Give every worker exec_flags, or none."
            % (", ".join(able), ", ".join(unable)))

    agy = agents.get("agy", {})
    if agy and not str(agy.get("model", "")).startswith("gemini-"):
        raise AgentError(
            "agy model %r is not a gemini model. The Antigravity CLI also serves "
            "Claude models; pin it to gemini-* or the run is single-family."
            % agy.get("model")
        )


def _run(cmd: List[str], workdir: str, timeout: int,
         extra_env: Optional[Dict[str, str]] = None,
         family: Optional[str] = None,
         should_stop: Optional[Callable[[], bool]] = None) -> str:
    process_env = worker_environment(extra_env, family=family)
    if should_stop and should_stop():
        raise RunStopped("stopped by operator before worker launch")
    with tempfile.TemporaryFile() as output_file:
        proc = subprocess.Popen(
            cmd,
            cwd=workdir,
            stdin=subprocess.DEVNULL,
            stdout=output_file,
            stderr=subprocess.STDOUT,
            env=process_env,
            start_new_session=True,
        )
        deadline = time.monotonic() + timeout
        try:
            while True:
                if should_stop and should_stop():
                    _terminate_process_group(proc)
                    raise RunStopped("stopped by operator during turn")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _terminate_process_group(proc)
                    raise AgentError("turn exceeded %ds" % timeout)
                try:
                    proc.wait(timeout=min(0.2, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            # Always clean up any background descendants spawned in this group.
            _terminate_process_group(proc)
        output_file.seek(0)
        out = output_file.read().decode("utf-8", errors="replace")
        if proc.returncode != 0:
            raise AgentError("exit %d: %s" % (proc.returncode, out[-800:]))
        return out


def _call_run(cmd: List[str], workdir: str, timeout: int,
              extra_env: Optional[Dict[str, str]], cfg: Dict,
              default_family: str) -> str:
    """Invoke _run while preserving compatibility with test monkeypatches of _run."""
    family = cfg.get("family") or default_family
    should_stop = cfg.get("_should_stop")
    if _run is _REAL_RUN:
        return _run(cmd, workdir, timeout, extra_env, family=family, should_stop=should_stop)
    return _run(cmd, workdir, timeout, extra_env)


_REAL_RUN = _run


def run_claude(prompt: str, workdir: str, cfg: Dict, timeout: int) -> str:
    """Note the permission flag, which is load-bearing rather than convenience.

    Without it every command claude tries is approval-gated, and since nobody is
    at a terminal to approve, claude can read source but can never *run* anything.
    It can therefore never produce the second, independent execution that rule 1
    requires, so agy's work could only ever be verified by reading. The first live
    run stalled precisely there and the agents wrote the diagnosis into the
    checklist themselves (r-20260828-cf40c3, item c8).

    `agy` has carried `--dangerously-skip-permissions` from the start. Matching it
    here is what makes the two sides equally capable; the asymmetry, not the
    permission, was the bug. Both agents are pointed at a scratch workdir.
    """
    if cfg.get("adapter") == "agy":
        agy_cfg = dict(cfg)
        agy_cfg.pop("effort", None)
        return run_agy(prompt, workdir, agy_cfg, timeout)
    cmd = [cfg.get("bin", "claude"), "-p",
           "--model", cfg["model"],
           "--effort", cfg.get("effort", "high")]
    # Read from config exactly as run_agy does. Hardcoding the flag here made
    # config/rally.json able to lie: assert_pins decides symmetry from exec_flags,
    # so removing claude's entry would abort the run as "asymmetric" while this
    # function still passed the flag. One source, and the assertion means what it says.
    cmd += list(cfg.get("exec_flags") or [])
    mcp_config = cfg.get("mcp_config_path")
    if mcp_config:
        cmd += ["--mcp-config", mcp_config, "--strict-mcp-config"]
    cmd.append(prompt)
    return _call_run(cmd, workdir, timeout, cfg.get("connector_env"), cfg, "anthropic")


def run_agy(prompt: str, workdir: str, cfg: Dict, timeout: int, schema_path: str = "") -> str:
    """Note the flag order.

    `agy` parses flags Go style, so a bare `-p` swallows the next token: written
    as `agy -p --model X "prompt"` the CLI takes `--model` as the prompt and
    silently discards the real one. The prompt must be attached as -p=... and
    must come last. Verified 2026-08-28.
    """
    cmd = [cfg.get("bin", "agy"), "--model", cfg["model"]]
    effort = cfg.get("effort")
    if effort in ("low", "medium", "high"):
        cmd += ["--effort", effort]
    cmd += ["--print-timeout", "%ds" % max(60, timeout - 30)]
    cmd += list(cfg.get("exec_flags") or [])
    # `--json-schema` is refused unless --output-format is json/stream-json, which
    # changes the whole reply shape. The runner's reconcile() is the real
    # enforcement, so the schema stays opt-in rather than on by default.
    if schema_path:
        cmd += ["--output-format", "json", "--json-schema", schema_path]
    cmd.append("-p=" + prompt)
    return _call_run(cmd, workdir, timeout, cfg.get("connector_env"), cfg, "google")


def _codex_mcp_override(path: str) -> str:
    """Translate Rally's isolated MCP JSON into one invocation-local TOML value."""
    with open(path) as handle:
        server = (json.load(handle).get("mcpServers") or {}).get("rally-connectors") or {}
    command = server.get("command")
    if not command:
        raise AgentError("Codex connector configuration has no gateway command")
    args = ", ".join(json.dumps(str(value)) for value in (server.get("args") or []))
    env = ", ".join(
        "%s = %s" % (key, json.dumps(str(value)))
        for key, value in sorted((server.get("env") or {}).items())
    )
    return (
        "mcp_servers.rally-connectors={ command = %s, args = [%s], env = { %s } }"
        % (json.dumps(str(command)), args, env)
    )


def run_codex(prompt: str, workdir: str, cfg: Dict, timeout: int,
              schema_path: str = "") -> str:
    """Run Codex with the user's own sign-in and an invocation-local boundary.

    ``--ignore-user-config`` is load-bearing: a customer's unrelated global MCP
    servers must not silently enter a governed Rally run. The sole connector
    gateway is added back for this invocation from the immutable run snapshot.
    Codex writes its final message to a private temporary file so CLI progress on
    stderr cannot corrupt the Rally JSON envelope.
    """
    cmd = [
        cfg.get("bin", "codex"), "exec",
        "--model", cfg["model"],
        "--cd", workdir,
        "--ephemeral",
        "--ignore-user-config",
        "--skip-git-repo-check",
        "--color", "never",
    ]
    cmd += list(cfg.get("exec_flags") or [])
    mcp_config = cfg.get("mcp_config_path")
    if mcp_config:
        cmd += ["-c", _codex_mcp_override(mcp_config)]
    if schema_path:
        cmd += ["--output-schema", schema_path]

    output_path = ""
    try:
        with tempfile.NamedTemporaryFile(
                prefix="rally-codex-", suffix=".txt", delete=False) as handle:
            output_path = handle.name
        cmd += ["--output-last-message", output_path, prompt]
        combined = _call_run(cmd, workdir, timeout, cfg.get("connector_env"), cfg, "openai")
        with open(output_path, errors="replace") as handle:
            final = handle.read().strip()
        return final or combined
    finally:
        if output_path:
            try:
                os.unlink(output_path)
            except OSError:
                pass


def run_grok(prompt: str, workdir: str, cfg: Dict, timeout: int) -> str:
    """Run xAI Grok Build in a dedicated Rally profile.

    Grok can load user plugins, MCP servers, memory, and compatibility settings.
    Rally therefore refuses the default user profile: an operator first signs in
    with the official browser/device flow (or configures XAI_API_KEY) under a
    dedicated ``GROK_HOME``. Connector-backed runs stay disabled until Rally can
    inject its sole gateway without admitting profile-global MCP servers.
    """
    profile_home = str(cfg.get("profile_home") or "").strip()
    if not profile_home or not os.path.isabs(profile_home):
        raise AgentError("Grok requires an absolute, dedicated profile_home")
    if cfg.get("mcp_config_path"):
        raise AgentError("Grok connector isolation is not enabled yet")
    cmd = [
        cfg.get("bin", "grok"),
        "--no-auto-update",
        "--cwd", workdir,
        "--model", cfg["model"],
        "--output-format", "plain",
        "--no-plan",
        "--no-subagents",
        "--no-memory",
        "--disable-web-search",
    ]
    effort = cfg.get("effort")
    if effort in ("low", "medium", "high"):
        cmd += ["--effort", effort]
    cmd += list(cfg.get("exec_flags") or [])
    cmd += ["-p", prompt]
    env = dict(cfg.get("connector_env") or {})
    env["GROK_HOME"] = profile_home
    return _call_run(cmd, workdir, timeout, env, cfg, "xai")


DISPATCH = {"claude": run_claude, "agy": run_agy, "codex": run_codex, "grok": run_grok}


def run_agent(name: str, prompt: str, workdir: str, cfg: Dict, timeout: int,
              schema_path: str = "") -> str:
    adapter = cfg.get("adapter") or name
    if adapter == "agy":
        return run_agy(prompt, workdir, cfg, timeout, schema_path)
    if adapter == "codex":
        return run_codex(prompt, workdir, cfg, timeout, schema_path)
    if adapter == "claude":
        return run_claude(prompt, workdir, cfg, timeout)
    if adapter == "grok":
        return run_grok(prompt, workdir, cfg, timeout)
    raise AgentError("unknown agent adapter %r for %s" % (adapter, name))

#!/usr/bin/env python3
"""Small, dependency-free control client for a running Tessera server.

Works from any machine that can reach the server (bigmsi over Tailscale,
pckr258, nrodia) and needs nothing but Python 3.9+ and, for uploads, curl.

    export TESSERA_URL=https://bigmsi.tail500ddf.ts.net:8420
    export TESSERA_EMAIL=you@example.org TESSERA_PASSWORD=...
    ./tessera_ctl.py projects list
    ./tessera_ctl.py projects update 3 --set pi_name="Diego Veloza Diaz"
    ./tessera_ctl.py runs update 12 --set description="10 ns NPT production"
    ./tessera_ctl.py artifacts upload 12 traj.xtc topol.tpr
    ./tessera_ctl.py push /data/run --project LJ_GC

A token from `TESSERA_TOKEN` wins over email/password. Credentials are never
written to disk; the cached token lives in ~/.cache/tessera/token.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_URL = "https://bigmsi.tail500ddf.ts.net:8420"
TOKEN_PATH = Path.home() / ".cache" / "tessera" / "token"


class TesseraError(RuntimeError):
    pass


def base_url() -> str:
    return os.environ.get("TESSERA_URL", DEFAULT_URL).rstrip("/")


def cached_token() -> str | None:
    token = os.environ.get("TESSERA_TOKEN")
    if token:
        return token.strip()
    try:
        return TOKEN_PATH.read_text().strip() or None
    except OSError:
        return None


def login(force: bool = False) -> str:
    if os.environ.get("TESSERA_SSH"):
        return "ssh"

    token = None if force else cached_token()
    if token:
        return token

    email = os.environ.get("TESSERA_EMAIL")
    password = os.environ.get("TESSERA_PASSWORD")
    if not email or not password:
        raise TesseraError(
            "Set TESSERA_TOKEN, or TESSERA_EMAIL and TESSERA_PASSWORD, to authenticate."
        )

    body = urllib.parse.urlencode({"username": email, "password": password}).encode()
    request = urllib.request.Request(
        f"{base_url()}/api/v1/auth/login",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        raise TesseraError(f"Login failed ({error.code}): {error.read()[:200]!r}") from error

    token = payload["access_token"]
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_PATH.write_text(token)
    TOKEN_PATH.chmod(0o600)
    return token


def call_via_ssh(method: str, path: str, payload: dict | None = None) -> object:
    """Run the request on a host that can reach the server, over SSH."""
    import shlex

    host = os.environ["TESSERA_SSH"]
    # Non-interactive SSH does not source the profile, so name the path.
    remote_ctl = os.environ.get("TESSERA_REMOTE_CTL", "~/.local/bin/tessera-ctl")
    # Quote the path: a query string reaches the remote shell unquoted, where
    # zsh treats '?' and '&' as syntax and fails before tessera-ctl runs.
    command = f"{remote_ctl} raw {method} {shlex.quote(path)}"
    if payload is not None:
        command += " --data " + shlex.quote(json.dumps(payload))

    result = subprocess.run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            # A stale ControlMaster socket on the client refuses new sessions.
            "-o",
            "ControlMaster=no",
            "-o",
            "ControlPath=none",
            host,
            command,
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise TesseraError(f"remote call failed: {result.stderr.strip()[:300] or result.stdout[:300]}")
    return json.loads(result.stdout) if result.stdout.strip() else None


def call(method: str, path: str, payload: dict | None = None) -> object:
    if os.environ.get("TESSERA_SSH"):
        return call_via_ssh(method, path, payload)

    token = login()
    url = f"{base_url()}/api/v1/{path.lstrip('/')}"
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Authorization": f"Bearer {token}"}
    if data is not None:
        headers["Content-Type"] = "application/json"

    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            raw = response.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")[:400]
        raise TesseraError(f"{method} {path} -> {error.code}: {detail}") from error


def parse_set(pairs: list[str]) -> dict:
    """Parse --set key=value, coercing booleans and numbers."""
    out: dict = {}
    for item in pairs:
        if "=" not in item:
            raise TesseraError(f"--set expects key=value, got {item!r}")
        key, value = item.split("=", 1)
        key = key.strip()
        value = value.strip()
        if value.lower() in ("true", "false"):
            out[key] = value.lower() == "true"
        elif value.lower() in ("null", "none", ""):
            out[key] = None
        else:
            try:
                out[key] = int(value)
            except ValueError:
                try:
                    out[key] = float(value)
                except ValueError:
                    out[key] = value
    return out


def cmd_login(args) -> None:
    login(force=args.force)
    print("ok: token cached")


def cmd_projects(args) -> None:
    if args.action == "list":
        print(json.dumps(call("GET", "projects"), indent=2))
    elif args.action == "create":
        payload = parse_set(args.set or [])
        if args.name:
            payload["name"] = args.name
        print(json.dumps(call("POST", "projects", payload), indent=2))
    elif args.action == "update":
        payload = parse_set(args.set or [])
        print(json.dumps(call("PATCH", f"projects/{args.id}", payload), indent=2))
    elif args.action == "get":
        print(json.dumps(call("GET", f"projects/{args.id}"), indent=2))


def cmd_runs(args) -> None:
    if args.action == "list":
        query = f"?project_name={urllib.parse.quote(args.project)}" if args.project else ""
        print(json.dumps(call("GET", f"runs{query}"), indent=2))
    elif args.action == "get":
        print(json.dumps(call("GET", f"runs/{args.id}"), indent=2))
    elif args.action == "update":
        payload = parse_set(args.set or [])
        print(json.dumps(call("PATCH", f"runs/{args.id}", payload), indent=2))


def cmd_upload(args) -> None:
    if os.environ.get("TESSERA_SSH"):
        raise TesseraError(
            "artifacts upload needs the file on the server side; use "
            "`attach --project P --run R <files>` here, which uploads from this "
            "host and registers the files on the existing run."
        )
    token = login()
    files = [Path(item) for item in args.files]
    for path in files:
        if not path.is_file():
            raise TesseraError(f"not a file: {path}")
    command = [
        "curl",
        "-sS",
        "-X",
        "POST",
        f"{base_url()}/api/v1/runs/{args.run_id}/artifacts/upload",
        "-H",
        f"Authorization: Bearer {token}",
    ]
    for path in files:
        command += ["-F", f"files=@{path}"]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise TesseraError(f"upload failed: {result.stderr[:400]}")
    print(result.stdout)


def cmd_push(args) -> None:
    """Delegate to the packaged CLI, which knows how to push blobs to Drive."""
    script = Path(__file__).resolve().parent / ".." / "src"
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{script.resolve()}:{env.get('PYTHONPATH', '')}"
    interpreter = os.environ.get("TESSERA_PUSH_PYTHON")
    if not interpreter:
        candidate = Path.home() / "tessera-src" / ".venv" / "bin" / "python"
        interpreter = str(candidate) if candidate.is_file() else sys.executable
    command = [
        interpreter,
        "-m",
        "mddatalake.cli.main",
        "push",
        args.directory,
        "--project",
        args.project,
    ]
    if args.name:
        command += ["--name", args.name]
    if args.description:
        command += ["--description", args.description]
    if args.record:
        command += ["--record", args.record]
    if getattr(args, "kind", None):
        command += ["--kind", args.kind]
    result = subprocess.run(command, env=env)
    raise SystemExit(result.returncode)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def cmd_verify(args) -> None:
    """Check local files against a run's artifacts, then delete them if asked.

    Deleting a file whose upload silently failed is unrecoverable, so nothing is
    removed until every file matches the lake by name, size and SHA-256.
    """
    directory = Path(args.directory)
    if not directory.is_dir():
        raise TesseraError(f"not a directory: {directory}")

    listing = call("GET", f"/runs?project_name={args.project}&limit=1000") or {}
    run = next(
        (item for item in listing.get("runs", []) if item.get("run_name") == args.run),
        None,
    )
    if run is None:
        raise TesseraError(f"no run {args.project}/{args.run}")

    artifacts = call("GET", f"/runs/{run['id']}/artifacts") or []
    if isinstance(artifacts, dict):
        artifacts = artifacts.get("artifacts", [])
    by_name = {str(item["file_name"]): item for item in artifacts}

    local_files = sorted(path for path in directory.rglob("*") if path.is_file())
    if not local_files:
        raise TesseraError(f"no files under {directory}")

    verified: list[Path] = []
    problems: list[str] = []
    for path in local_files:
        recorded = by_name.get(path.name)
        if recorded is None:
            problems.append(f"not in the run: {path.name}")
            continue
        size = path.stat().st_size
        if recorded.get("file_size_bytes") not in (None, size):
            problems.append(f"size differs: {path.name} (local {size}, lake {recorded.get('file_size_bytes')})")
            continue
        if recorded.get("checksum_sha256") and sha256_of(path) != recorded["checksum_sha256"]:
            problems.append(f"checksum differs: {path.name}")
            continue
        verified.append(path)

    print(f"{len(verified)} file(s) verified against {args.project}/{args.run}, {len(problems)} problem(s)")
    for problem in problems:
        print(f"  {problem}")

    if problems:
        raise TesseraError("not deleting anything: every file must be verified first")

    if not args.clean:
        print("nothing deleted; re-run with --clean to remove the verified files")
        return

    for path in verified:
        path.unlink()
    for sub in sorted((p for p in directory.rglob("*") if p.is_dir()), reverse=True):
        try:
            sub.rmdir()
        except OSError:
            pass
    try:
        directory.rmdir()
        print(f"deleted {len(verified)} verified file(s) and {directory}")
    except OSError:
        print(f"deleted {len(verified)} verified file(s)")


def cmd_attach(args) -> None:
    """Delegate to the packaged CLI: uploads the files, emits an attach record."""
    source = (Path(__file__).resolve().parent / ".." / "src").resolve()
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{source}:{env.get('PYTHONPATH', '')}"
    interpreter = os.environ.get("TESSERA_PUSH_PYTHON")
    if not interpreter:
        candidate = Path.home() / "tessera-src" / ".venv" / "bin" / "python"
        interpreter = str(candidate) if candidate.is_file() else sys.executable
    command = [
        interpreter, "-m", "mddatalake.cli.main", "attach",
        *args.files,
        "--project", args.project,
        "--run", args.run,
    ]
    if args.record:
        command += ["--record", args.record]
    if getattr(args, "artifact_type", None):
        command += ["--type", args.artifact_type]
    result = subprocess.run(command, env=env)
    raise SystemExit(result.returncode)


def cmd_raw(args) -> None:
    payload = json.loads(args.data) if args.data else None
    print(json.dumps(call(args.method.upper(), args.path, payload), indent=2))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", help="Tessera base URL (or TESSERA_URL)")
    sub = parser.add_subparsers(dest="command", required=True)

    auth = sub.add_parser("login", help="authenticate and cache a token")
    auth.add_argument("--force", action="store_true")
    auth.set_defaults(func=cmd_login)

    projects = sub.add_parser("projects", help="project operations")
    projects.add_argument("action", choices=["list", "get", "create", "update"])
    projects.add_argument("id", nargs="?")
    projects.add_argument("--name")
    projects.add_argument("--set", action="append", metavar="KEY=VALUE")
    projects.set_defaults(func=cmd_projects)

    runs = sub.add_parser("runs", help="run operations")
    runs.add_argument("action", choices=["list", "get", "update"])
    runs.add_argument("id", nargs="?")
    runs.add_argument("--project")
    runs.add_argument("--set", action="append", metavar="KEY=VALUE")
    runs.set_defaults(func=cmd_runs)

    artifacts = sub.add_parser("artifacts", help="artifact operations")
    artifacts_sub = artifacts.add_subparsers(dest="action", required=True)
    upload = artifacts_sub.add_parser("upload", help="attach files to an existing run")
    upload.add_argument("run_id", type=int)
    upload.add_argument("files", nargs="+")
    upload.set_defaults(func=cmd_upload)

    push = sub.add_parser("push", help="ingest a directory (needs the Tessera package)")
    push.add_argument("directory")
    push.add_argument("--project", required=True)
    push.add_argument("--name")
    push.add_argument("--description")
    push.add_argument("--record")
    push.add_argument("--kind", required=True, choices=["simulation", "inputs"])
    push.set_defaults(func=cmd_push)

    attach = sub.add_parser(
        "attach", help="add files to a run that already exists (needs the Tessera package)"
    )
    attach.add_argument("files", nargs="+")
    attach.add_argument("--project", "-p", required=True)
    attach.add_argument("--run", "-r", required=True)
    attach.add_argument("--record")
    attach.add_argument("--type", dest="artifact_type")
    attach.set_defaults(func=cmd_attach)

    verify = sub.add_parser(
        "verify", help="check local files against a run, then optionally delete them"
    )
    verify.add_argument("directory")
    verify.add_argument("--project", "-p", required=True)
    verify.add_argument("--run", "-r", required=True)
    verify.add_argument("--clean", action="store_true", help="delete the verified files")
    verify.set_defaults(func=cmd_verify)

    raw = sub.add_parser("raw", help="call any endpoint")
    raw.add_argument("method")
    raw.add_argument("path")
    raw.add_argument("--data")
    raw.set_defaults(func=cmd_raw)

    args = parser.parse_args()
    if getattr(args, "url", None):
        os.environ["TESSERA_URL"] = args.url

    try:
        args.func(args)
    except TesseraError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Deploy golf_mcp.py to Google Cloud Run as a remote MCP server (custom connector for
claude.ai and the Claude mobile app).

Cloud Build builds the Dockerfile from the files whitelisted in .gcloudignore (the server,
paths.py, Golf Stats.xlsx and data/derived/), so the deployed server answers from the data
as of the last deploy. Redeploy after logging rounds (log_round.py does it when the service
has been deployed before).

Access control: the service allows unauthenticated requests because Claude's connector can't
send Google credentials, and the MCP endpoint lives at /<secret>/mcp instead. The secret is
generated once and kept in .mcp_secret (gitignored). Anyone with the full URL can read the golf
data, so don't share it; delete .mcp_secret and redeploy to rotate it (then update the connector).

One-time setup (see CLAUDE.md, "Remote connector"):
    gcloud auth login
    gcloud config set project <project-id>

    python -X utf8 scripts/deploy_cloud_run.py           # deploy and print the connector URL
    python -X utf8 scripts/deploy_cloud_run.py --url     # just print the connector URL
"""
import argparse
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import paths  # noqa: E402

SERVICE = "golf-mcp"
REGION = "us-east1"          # a Cloud Run free-tier region
SECRET_FILE = paths.ROOT / ".mcp_secret"
APIS = ["run.googleapis.com", "cloudbuild.googleapis.com", "artifactregistry.googleapis.com"]


def _gcloud_exe():
    exe = shutil.which("gcloud")
    if exe:
        return exe
    default = Path.home() / "AppData/Local/Google/Cloud SDK/google-cloud-sdk/bin/gcloud.cmd"
    return str(default) if default.exists() else None


def gcloud(*args, capture=False):
    exe = _gcloud_exe()
    if not exe:
        sys.exit("Google Cloud CLI not found. Install it from https://cloud.google.com/sdk/docs/install, "
                 "then run `gcloud auth login` and `gcloud config set project <project-id>`.")
    out = subprocess.run([exe, *args], cwd=paths.ROOT, text=True, encoding="utf-8", errors="replace",
                         capture_output=capture)
    if out.returncode:
        sys.exit(f"gcloud {' '.join(args[:3])} failed" + (f":\n{out.stderr.strip()}" if capture else "."))
    return (out.stdout or "").strip()


def secret() -> str:
    if not SECRET_FILE.exists():
        SECRET_FILE.write_text(secrets.token_urlsafe(32), encoding="utf-8")
    return SECRET_FILE.read_text(encoding="utf-8").strip()


def connector_url() -> str:
    url = gcloud("run", "services", "describe", SERVICE, "--region", REGION,
                 "--format", "value(status.url)", capture=True)
    return f"{url}/{secret()}/mcp"


def deploy():
    project = gcloud("config", "get-value", "project", capture=True)
    if not project or project == "(unset)":
        sys.exit("No Google Cloud project set. Run `gcloud config set project <project-id>`.")
    print(f"Project {project}, region {REGION}. Enabling APIs (no-op if already on) ...", flush=True)
    gcloud("services", "enable", *APIS, "--quiet")
    print("Building and deploying (3-6 minutes) ...", flush=True)
    gcloud("run", "deploy", SERVICE, "--source", ".", "--region", REGION,
           "--allow-unauthenticated",              # Claude can't send Google credentials; see docstring
           "--memory", "1Gi", "--cpu", "1",
           "--min-instances", "0", "--max-instances", "1",   # scale to zero: free tier, cold starts
           "--timeout", "120",
           "--set-env-vars", f"GOLF_MCP_SECRET={secret()}",
           "--quiet")
    safeguards(project)


def safeguards(project):
    """Keep storage inside the free tier: every deploy pushes a ~0.5 GB image and a source zip.
    Artifact Registry keeps the 2 newest images; the Cloud Build source bucket drops zips after
    7 days. Idempotent, so it runs after every deploy. (The $1 monthly budget alert is set on the
    billing account in the console.)"""
    import json
    import tempfile
    policy = [{"name": "keep-latest-2", "action": {"type": "Keep"}, "mostRecentVersions": {"keepCount": 2}},
              {"name": "delete-older", "action": {"type": "Delete"},
               "condition": {"tagState": "ANY", "olderThan": "1d"}}]
    lifecycle = {"rule": [{"action": {"type": "Delete"}, "condition": {"age": 7}}]}
    with tempfile.TemporaryDirectory() as tmp:
        pol, life = Path(tmp) / "policy.json", Path(tmp) / "lifecycle.json"
        pol.write_text(json.dumps(policy), encoding="utf-8")
        life.write_text(json.dumps(lifecycle), encoding="utf-8")
        gcloud("artifacts", "repositories", "set-cleanup-policies", "cloud-run-source-deploy",
               "--location", REGION, "--policy", str(pol), "--no-dry-run", "--quiet", capture=True)
        gcloud("storage", "buckets", "update", f"gs://run-sources-{project}-{REGION}",
               "--lifecycle-file", str(life), capture=True)
    print("Safeguards: Artifact Registry keeps the 2 newest images; source zips expire after 7 days.")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--url", action="store_true", help="print the connector URL without deploying")
    a = ap.parse_args()
    if not a.url:
        deploy()
    print(f"\nConnector URL (keep private):\n  {connector_url()}")
    if not a.url:
        print("\nclaude.ai > Customize > Connectors > + Add > Add custom connector: paste the URL, "
              "choose 'No sign in'. It then shows up in the Claude mobile app.")


if __name__ == "__main__":
    main()

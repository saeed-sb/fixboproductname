import hashlib, json, os, pathlib, subprocess, tarfile, tempfile, urllib.parse, zipfile
ROOT = pathlib.Path.cwd()
REQUEST = json.loads((ROOT / ".github/maintenance/request.json").read_text(encoding="utf-8"))
REPO = os.environ["GITHUB_REPOSITORY"]
HEAD = os.environ["GITHUB_SHA"]
DEFAULT = os.environ["GITHUB_REF_NAME"]

def command(args, cwd=None, binary=False):
    p = subprocess.run(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode:
        raise RuntimeError("Command failed: " + " ".join(args[:4]) + "\n" + p.stderr.decode("utf-8", "replace")[-2000:])
    return p.stdout if binary else p.stdout.decode("utf-8").strip()

def api(path, method="GET"):
    raw = command(["gh", "api", "--method", method, "repos/" + REPO + "/" + path])
    return json.loads(raw) if raw else None

current = api("git/ref/heads/" + urllib.parse.quote(DEFAULT, safe=""))["object"]["sha"]
if current != HEAD:
    raise RuntimeError("The default branch advanced; this request needs a fresh source review.")
result = {"request": REQUEST["id"], "commit": HEAD, "release": None, "deleted": [], "skipped": []}
release = REQUEST.get("release")
if release:
    tag = release["tag"]
    if not tag or not all(c.isalnum() or c in ".-_" for c in tag):
        raise RuntimeError("Invalid release tag.")
    package_name = release["package_name"]
    if "/" in package_name or "\\" in package_name or package_name in ("", ".", ".."):
        raise RuntimeError("Invalid package name.")
    with tempfile.TemporaryDirectory(prefix="repo-release-") as temporary:
        temporary = pathlib.Path(temporary)
        stage = temporary / "source"
        stage.mkdir()
        archive = temporary / "source.tar"
        archive.write_bytes(command(["git", "archive", "--format=tar", HEAD], binary=True))
        command(["tar", "-xf", str(archive), "-C", str(stage)])
        package_root = stage / release.get("module_root", "")
        if release.get("composer_install"):
            command(["composer", "install", "--no-dev", "--prefer-dist", "--no-interaction", "--optimize-autoloader", "--no-scripts"], cwd=package_root)
        output = temporary / release["asset"]
        excluded = {".git", ".github", ".devtools", "node_modules", "tests", "test", "coverage"}
        def include(path):
            parts = path.relative_to(package_root).parts
            return not any(part in excluded or part.startswith(".release") or part.startswith(".i18n-release") for part in parts)
        paths = sorted(path for path in package_root.rglob("*") if path.is_file() and include(path))
        if not paths:
            raise RuntimeError("The package is empty.")
        if release.get("format") == "tar.gz":
            with tarfile.open(output, "w:gz") as bundle:
                for path in paths:
                    bundle.add(path, arcname=package_name + "/" + path.relative_to(package_root).as_posix(), recursive=False)
        else:
            with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
                for path in paths:
                    bundle.write(path, package_name + "/" + path.relative_to(package_root).as_posix())
            with zipfile.ZipFile(output) as bundle:
                bad = bundle.testzip()
                if bad:
                    raise RuntimeError("Invalid archive entry: " + bad)
        digest = hashlib.sha256(output.read_bytes()).hexdigest()
        checksums = temporary / "SHA256SUMS.txt"
        checksums.write_text(digest + "  " + output.name + "\n", encoding="utf-8")
        validation = temporary / "validation.json"
        validation.write_text(json.dumps({"source": HEAD, "package_sha256": digest, "files": len(paths), "validation": REQUEST.get("validation", {})}, ensure_ascii=False, indent=2), encoding="utf-8")
        notes = temporary / "release-notes.md"
        notes.write_text(release["notes"] + "\n\nSource commit: " + HEAD + ".\n", encoding="utf-8")
        args = ["gh", "release", "create", tag, str(output), str(checksums), str(validation), "--repo", REPO, "--target", HEAD, "--title", release["name"], "--notes-file", str(notes)]
        if release.get("prerelease"):
            args.append("--prerelease")
        command(args)
        published = api("releases/tags/" + urllib.parse.quote(tag, safe=""))
        names = {asset["name"] for asset in published["assets"]}
        if not {output.name, checksums.name, validation.name}.issubset(names):
            raise RuntimeError("Release assets were not verified.")
        result["release"] = published["html_url"]

for branch in REQUEST.get("branches", []):
    name = branch["name"]
    if name == DEFAULT:
        raise RuntimeError("Refusing to delete the default branch.")
    path = "git/ref/heads/" + urllib.parse.quote(name, safe="")
    p = subprocess.run(["gh", "api", "repos/" + REPO + "/" + path], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode:
        result["skipped"].append({"branch": name, "reason": "ref missing or inaccessible"})
        continue
    remote = json.loads(p.stdout)["object"]["sha"]
    if remote != branch["sha"]:
        result["skipped"].append({"branch": name, "reason": "branch advanced"})
        continue
    ancestor = subprocess.run(["git", "merge-base", "--is-ancestor", remote, HEAD], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if ancestor.returncode:
        raise RuntimeError("Branch is not preserved in the published history: " + name)
    api("git/refs/heads/" + urllib.parse.quote(name, safe=""), method="DELETE")
    result["deleted"].append(name)
summary = "### Repository maintenance\n\n- Commit: " + HEAD + "\n- Deleted merged branches: " + str(len(result["deleted"])) + "\n"
if result["release"]:
    summary += "- Release: " + result["release"] + "\n"
if result["skipped"]:
    summary += "- Skipped changed or unavailable refs: " + str(len(result["skipped"])) + "\n"
with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
    handle.write(summary)
print(json.dumps(result, ensure_ascii=True))

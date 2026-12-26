import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import urlopen

IDE_RELEASES = "https://data.services.jetbrains.com/products/releases?code=IIU&latest=true&type=release"
PLUGIN_DOWNLOAD = "https://plugins.jetbrains.com/pluginManager"
AGP_METADATA = "https://dl.google.com/dl/android/maven2/com/android/tools/build/gradle/maven-metadata.xml"
BRANCH_PREFIX = "automation/intellij-agp/"
MARKER_PREFIX = "<!-- intellij-agp-update "
PLUGIN_JAR = "android/lib/studio-platform.jar"
VERSION_PROPERTIES = "com/android/version.properties"


def stable_version(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d+\.\d+\.\d+", value):
        raise ValueError(f"Unsupported stable version: {value!r}")
    return tuple(map(int, value.split(".")))


def version_text(version):
    return ".".join(map(str, version))


def normalize_build(value):
    if value.startswith("IU-"):
        value = value[3:]
    if not re.fullmatch(r"\d+\.\d+(\.\d+)?", value):
        raise ValueError("Unsupported IntelliJ IDEA build number")
    return value


def resolve_ide_build(pinned):
    if pinned:
        return normalize_build(pinned)
    with urlopen(IDE_RELEASES, timeout=30) as response:
        releases = json.load(response)["IIU"]
    stable = [release for release in releases if release["type"] == "release"]
    if not stable:
        raise ValueError("No stable IntelliJ IDEA release found")
    return max((normalize_build(release["build"]) for release in stable), key=lambda x: tuple(map(int, x.split("."))))


def plugin_update_id(url):
    parsed = urlsplit(url)
    match = re.fullmatch(r"/files/22989/(\d+)/android-[A-Za-z0-9._-]+\.zip", parsed.path)
    if parsed.scheme != "https" or parsed.netloc != "downloads.marketplace.jetbrains.com" or not match:
        raise ValueError("Unexpected Android plugin download URL")
    return match.group(1)


def resolve_plugin(build):
    query = urlencode({"action": "download", "id": "org.jetbrains.android", "build": f"IU-{build}", "os": "Linux", "arch": "X86_64"})
    url = subprocess.check_output(
        ["curl", "--fail", "--silent", "--show-error", "--head", "--location", "--proto", "=https",
         "--max-time", "60", "--output", os.devnull, "--write-out", "%{url_effective}", f"{PLUGIN_DOWNLOAD}?{query}"],
        text=True,
    )
    return url, plugin_update_id(url)


def download_plugin(url, destination):
    plugin_update_id(url)
    subprocess.run(
        ["curl", "--fail", "--silent", "--show-error", "--location", "--proto", "=https", "--retry", "2",
         "--max-time", "600", "--max-filesize", str(600 * 1024 * 1024), "--output", str(destination), url],
        check=True,
    )


def read_plugin_properties(archive):
    with zipfile.ZipFile(archive) as plugin, tempfile.TemporaryFile() as jar_file:
        entry = plugin.getinfo(PLUGIN_JAR)
        if entry.file_size > 800 * 1024 * 1024:
            raise ValueError("Unexpected studio-platform.jar size")
        with plugin.open(entry) as jar_stream:
            shutil.copyfileobj(jar_stream, jar_file)
        jar_file.seek(0)
        with zipfile.ZipFile(jar_file) as jar:
            entry = jar.getinfo(VERSION_PROPERTIES)
            if entry.file_size > 64 * 1024:
                raise ValueError("Unexpected AGP metadata size")
            source = jar.read(entry).decode("utf-8")
    properties = {}
    for line in source.splitlines():
        match = re.fullmatch(r"\s*(buildVersion|lastStableBuildVersion|isAgpReleaseBranch)\s*=\s*(\S+)\s*", line)
        if match:
            key, value = match.groups()
            if key in properties:
                raise ValueError(f"Duplicate plugin metadata key: {key}")
            properties[key] = value
    return properties


def agp_limit(properties):
    released = properties["isAgpReleaseBranch"]
    if released not in ("true", "false"):
        raise ValueError("Unexpected isAgpReleaseBranch value")
    # 安定版IDEではAgpReleaseBranchProviderの判定に従い、明示的なAGPリリースブランチ以外はlastStableを使う。
    key = "buildVersion" if released == "true" else "lastStableBuildVersion"
    return stable_version(properties[key])


def load_limit(build, url, update_id, cache_path):
    if cache_path.exists():
        data = json.loads(cache_path.read_text())
        if data.get("build") != build or data.get("update_id") != update_id:
            raise ValueError("Cached IntelliJ build does not match")
        return agp_limit(data["properties"])
    with tempfile.TemporaryDirectory() as directory:
        archive = Path(directory) / "android.zip"
        download_plugin(url, archive)
        properties = read_plugin_properties(archive)
    limit = agp_limit(properties)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps({"build": build, "update_id": update_id, "properties": properties}))
    return limit


def latest_compatible_agp(metadata, limit):
    candidates = []
    for node in ET.fromstring(metadata).findall("./versioning/versions/version"):
        if re.fullmatch(r"\d+\.\d+\.\d+", node.text or ""):
            version = stable_version(node.text)
            if version[:2] <= limit[:2]:
                candidates.append(version)
    if not candidates:
        raise ValueError("No compatible stable AGP version found")
    return max(candidates)


def catalog_path(value):
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts or ".." in path.parts or not re.fullmatch(r"[A-Za-z0-9_./-]+", value):
        raise ValueError("version_catalog must be a simple repository-relative path")
    return str(path)


def catalog_version(source, key):
    return stable_version(tomllib.loads(source)["versions"][key])


def replace_catalog_version(source, key, version):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", key):
        raise ValueError("Unsupported version_key")
    in_versions = False
    found = 0
    result = []
    for line in source.splitlines(keepends=True):
        header = re.match(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$", line.rstrip("\r\n"))
        if header:
            in_versions = header.group(1).strip() == "versions"
        if in_versions:
            line, count = re.subn(rf'^(\s*{re.escape(key)}\s*=\s*)(["\'])\d+\.\d+\.\d+\2(?=\s*(?:#|$))',
                                  lambda m: f"{m[1]}{m[2]}{version_text(version)}{m[2]}", line)
            found += count
        result.append(line)
    updated = "".join(result)
    if found != 1 or catalog_version(updated, key) != version:
        raise ValueError("Expected exactly one simple AGP version entry")
    return updated


def marker(catalog, key, target_version):
    data = json.dumps({"catalog": catalog, "key": key, "target": version_text(target_version)}, separators=(",", ":"))
    return f"{MARKER_PREFIX}{data} -->"


def managed_target(pr, repo, base, catalog, key):
    head = pr.get("head") or {}
    head_repo = head.get("repo") or {}
    if head_repo.get("full_name") != repo or pr["base"]["ref"] != base or not head.get("ref", "").startswith(BRANCH_PREFIX):
        return None
    for line in (pr.get("body") or "").splitlines():
        if line.startswith(MARKER_PREFIX) and line.endswith(" -->"):
            data = json.loads(line[len(MARKER_PREFIX):-4])
            if data.get("catalog") == catalog and data.get("key") == key:
                return stable_version(data["target"])
    return None


class Github:
    def __init__(self, repo):
        self.repo = repo

    def api(self, path="", method="GET", data=None):
        command = ["gh", "api", "--method", method, f"repos/{self.repo}{path}"]
        payload = None
        if data is not None:
            command.extend(["--input", "-"])
            payload = json.dumps(data)
        response = subprocess.run(command, input=payload, text=True, stdout=subprocess.PIPE, check=True)
        return json.loads(response.stdout)

    def open_prs(self, base):
        page = 1
        while True:
            query = urlencode({"state": "open", "base": base, "per_page": 100, "page": page})
            prs = self.api(f"/pulls?{query}")
            yield from prs
            if len(prs) < 100:
                return
            page += 1

    def close_pr(self, pr):
        self.api(f"/pulls/{pr['number']}", "PATCH", {"state": "closed"})


def update_pr(github, build, catalog, key, target):
    base = github.api()["default_branch"]
    base_sha = github.api(f"/git/ref/heads/{quote(base, safe='')}")["object"]["sha"]
    file_path = f"/contents/{quote(catalog, safe='/')}"
    file = github.api(f"{file_path}?{urlencode({'ref': base_sha})}")
    source = base64.b64decode(file["content"]).decode("utf-8")
    current = catalog_version(source, key)
    managed = [(pr, version) for pr in github.open_prs(base) if (version := managed_target(pr, github.repo, base, catalog, key)) is not None]

    if target <= current:
        for pr, _ in managed:
            github.close_pr(pr)
        return ""

    existing = next((pr for pr, version in managed if version == target), None)
    if existing is None:
        updated = replace_catalog_version(source, key, target)
        # 先に新しいPRを作り、作成失敗で既存の更新候補が失われないようにする。
        branch = f"{BRANCH_PREFIX}{version_text(target)}-{uuid.uuid4().hex[:12]}"
        github.api("/git/refs", "POST", {"ref": f"refs/heads/{branch}", "sha": base_sha})
        github.api(file_path, "PUT", {
            "message": f"AGPを{version_text(target)}へ更新",
            "content": base64.b64encode(updated.encode()).decode(),
            "sha": file["sha"],
            "branch": branch,
        })
        body = "\n".join([
            marker(catalog, key, target),
            f"IntelliJ IDEA build: `{build}`",
            f"AGP: `{version_text(current)}` → `{version_text(target)}`",
            "",
            "Androidプラグインの互換性情報とGoogle Mavenの安定版を照合した更新候補です。",
            "Draft PRとして作成しています。Ready for reviewへの変更とCIの実行は手動で行います。",
        ])
        existing = github.api("/pulls", "POST", {
            "title": f"AGPを{version_text(target)}へ更新",
            "head": branch,
            "base": base,
            "body": body,
            "draft": True,
        })
    for pr, _ in managed:
        if pr["number"] != existing["number"]:
            github.close_pr(pr)
    return existing["html_url"]


def write_output(name, value):
    print(f"{name}={value}")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        output.write(f"{name}={value}\n")


def main():
    command = sys.argv[1]
    if command == "ide":
        build = resolve_ide_build(os.environ.get("INTELLIJ_BUILD", ""))
        url, update_id = resolve_plugin(build)
        write_output("intellij_build", build)
        write_output("plugin_url", url)
        write_output("plugin_update_id", update_id)
        return
    if command != "update":
        raise ValueError("Unknown command")
    build = normalize_build(os.environ["INTELLIJ_BUILD"])
    url = os.environ["PLUGIN_URL"]
    update_id = plugin_update_id(url)
    cache_path = Path(os.environ["RUNNER_TEMP"]) / f"intellij-agp-{build}-{update_id}.json"
    limit = load_limit(build, url, update_id, cache_path)
    with urlopen(AGP_METADATA, timeout=30) as response:
        target = latest_compatible_agp(response.read(), limit)
    write_output("agp_version", version_text(target))
    dry_run = os.environ["DRY_RUN"]
    if dry_run not in ("true", "false"):
        raise ValueError("dry_run must be true or false")
    url = "" if dry_run == "true" else update_pr(
        Github(os.environ["GITHUB_REPOSITORY"]), build, catalog_path(os.environ["VERSION_CATALOG"]), os.environ["VERSION_KEY"], target,
    )
    write_output("pull_request_url", url)


if __name__ == "__main__":
    main()

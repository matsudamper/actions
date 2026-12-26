import base64
import io
import tempfile
import unittest
import zipfile
from pathlib import Path

import update


CATALOG = '[versions]\nagp = "9.4.0" # keep\nother = "1.0.0"\n'
PATH = "gradle/libs.versions.toml"
KEY = "agp"


class FakeGithub:
    repo = "example/repo"

    def __init__(self, prs=(), source=CATALOG, fail_create=False):
        self.prs = list(prs)
        self.source = source
        self.calls = []
        self.fail_create = fail_create

    def api(self, path="", method="GET", data=None):
        self.calls.append((path, method, data))
        if path == "":
            return {"default_branch": "main"}
        if path == "/git/ref/heads/main":
            return {"object": {"sha": "base"}}
        if path.startswith("/contents/") and method == "GET":
            return {"content": base64.b64encode(self.source.encode()).decode(), "sha": "blob"}
        if path == "/pulls" and method == "POST":
            if self.fail_create:
                raise RuntimeError("create failed")
            return {"number": 100, "html_url": "https://example.test/pull/100"}
        return {}

    def open_prs(self, base):
        return iter(self.prs)

    def close_pr(self, pr):
        self.calls.append((f"/pulls/{pr['number']}", "PATCH", {"state": "closed"}))


def managed_pr(number, target, *, repo="example/repo", base="main", branch=None, body=None):
    return {
        "number": number,
        "html_url": f"https://example.test/pull/{number}",
        "base": {"ref": base},
        "head": {"repo": {"full_name": repo}, "ref": branch or f"{update.BRANCH_PREFIX}{number}"},
        "body": body if body is not None else update.marker(PATH, KEY, target),
    }


class DetectorTest(unittest.TestCase):
    def test_archive_and_release_flag(self):
        jar = io.BytesIO()
        with zipfile.ZipFile(jar, "w") as archive:
            archive.writestr(update.VERSION_PROPERTIES, "buildVersion = 9.4.0\nlastStableBuildVersion = 9.3.2\nisAgpReleaseBranch = true\n")
        with tempfile.TemporaryDirectory() as directory:
            plugin = Path(directory) / "android.zip"
            with zipfile.ZipFile(plugin, "w") as archive:
                archive.writestr(update.PLUGIN_JAR, jar.getvalue())
            properties = update.read_plugin_properties(plugin)
        self.assertEqual(update.agp_limit(properties), (9, 4, 0))
        properties["isAgpReleaseBranch"] = "false"
        self.assertEqual(update.agp_limit(properties), (9, 3, 2))
        properties["isAgpReleaseBranch"] = "maybe"
        with self.assertRaises(ValueError):
            update.agp_limit(properties)

    def test_maven_versions(self):
        metadata = b"<metadata><versioning><versions><version>9.4.0</version><version>9.4.10</version><version>9.4.11-rc01</version><version>9.5.0</version><version>9.3.8</version></versions></versioning></metadata>"
        self.assertEqual(update.latest_compatible_agp(metadata, (9, 4, 0)), (9, 4, 10))
        self.assertEqual(update.latest_compatible_agp(metadata, (9, 3, 2)), (9, 3, 8))

    def test_identity(self):
        self.assertEqual(update.normalize_build("IU-263.9005.84"), "263.9005.84")
        self.assertEqual(update.plugin_update_id("https://downloads.marketplace.jetbrains.com/files/22989/1238571/android-263.9005.84-linux-x86_64.zip?updateId=1238571"), "1238571")
        with self.assertRaises(ValueError):
            update.plugin_update_id("https://invalid.example/files/22989/1238571/android-test.zip")

    def test_catalog(self):
        updated = update.replace_catalog_version(CATALOG, KEY, (9, 4, 1))
        self.assertEqual(updated, CATALOG.replace("9.4.0", "9.4.1"))
        with self.assertRaises(ValueError):
            update.replace_catalog_version('[versions]\nagp = { require = "9.4.0" }\n', KEY, (9, 4, 1))
        with self.assertRaises(ValueError):
            update.catalog_path("../version.toml")


class DraftUpdateTest(unittest.TestCase):
    def test_new_candidate_replaces_only_managed_prs(self):
        unrelated = managed_pr(9, (9, 4, 1), repo="other/repo")
        manual = managed_pr(10, (9, 4, 1), branch="my-branch")
        old = managed_pr(11, (9, 4, 1))
        github = FakeGithub([unrelated, manual, old])
        result = update.update_pr(github, "263.9005.84", PATH, KEY, (9, 4, 2))
        self.assertEqual(result, "https://example.test/pull/100")
        writes = [(path, method, data) for path, method, data in github.calls if method != "GET"]
        self.assertEqual([method for _, method, _ in writes], ["POST", "PUT", "POST", "PATCH"])
        self.assertTrue(writes[2][2]["draft"])
        self.assertEqual(writes[2][2]["body"], "\n".join([
            update.marker(PATH, KEY, (9, 4, 2)),
            "IntelliJ IDEA build: `263.9005.84`",
            "AGP: `9.4.0` → `9.4.2`",
            "",
            "Androidプラグインの互換性情報とGoogle Mavenの安定版を照合した更新候補です。",
        ]))
        self.assertEqual(writes[3][0], "/pulls/11")
        self.assertEqual(base64.b64decode(writes[1][2]["content"]).decode(), CATALOG.replace("9.4.0", "9.4.2"))

    def test_existing_candidate_is_not_recreated(self):
        github = FakeGithub([managed_pr(11, (9, 4, 1))])
        self.assertEqual(update.update_pr(github, "263.9005.84", PATH, KEY, (9, 4, 1)), "https://example.test/pull/11")
        self.assertTrue(all(method == "GET" for _, method, _ in github.calls))

    def test_create_failure_does_not_close_existing_pr(self):
        github = FakeGithub([managed_pr(11, (9, 4, 1))], fail_create=True)
        with self.assertRaises(RuntimeError):
            update.update_pr(github, "263.9005.84", PATH, KEY, (9, 4, 2))
        self.assertFalse(any(method == "PATCH" for _, method, _ in github.calls))

    def test_no_update_closes_obsolete_managed_prs_only(self):
        github = FakeGithub([managed_pr(11, (9, 4, 1)), managed_pr(12, (9, 4, 1), body="manual")],
                            source=CATALOG.replace("9.4.0", "9.4.1"))
        self.assertEqual(update.update_pr(github, "263.9005.84", PATH, KEY, (9, 4, 1)), "")
        self.assertEqual([(path, method) for path, method, _ in github.calls if method != "GET"], [("/pulls/11", "PATCH")])


if __name__ == "__main__":
    unittest.main()

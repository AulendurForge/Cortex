"""Exercise the offline shell entry points without any network or Docker access."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class OfflineCommands(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.bundle = self.home / "bundle with spaces"
        self.calls = self.home / "calls"
        self.env = dict(os.environ, PATH=f"{self.home}:{os.environ['PATH']}", YES="1",
                        CORTEX_MODELS_DIR=str(self.home / "models"), BUNDLE=str(self.bundle),
                        OUTPUT_DIR=str(self.bundle), SKIP_WHEELS="1", SKIP_BUILD="1",
                        BUNDLE_COMPRESSION="none", VERIFY_CHECKSUMS="true", COPY_MODELS="true")
        self.write_command("docker", """#!/bin/bash
set -eu
echo "$*" >> calls
case "$1" in
  image)
    if [ -f importing ] && [ ! -f loaded ]; then exit 1; fi
    case "$*" in
      *Size*) echo 4 ;;
      *RepoDigests*) echo ;;
      *) echo "${IMAGE_ID:-sha256:ab}" ;;
    esac ;;
  save)
    if [ "$2" = -o ]; then printf data > "$3"; else printf data; fi ;;
  load) touch loaded ;;
  pull|build) ;;
  *) exit 1 ;;
esac
""")
        (self.home / "scripts").mkdir()
        for script in ("load-offline-deployment.sh", "prepare-offline-deployment.sh"):
            shutil.copy(ROOT / "scripts" / script, self.home / "scripts" / script)
        shutil.copy(ROOT / "versions.env", self.home)

    def write_command(self, name, code):
        file = self.home / name
        file.write_text(code)
        file.chmod(0o700)

    def command(self, name, ok=True):
        result = subprocess.run(["bash", f"scripts/{name}-offline-deployment.sh"], cwd=self.home,
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.assertEqual(result.returncode == 0, ok, result.stdout)
        return result.stdout

    def prepare(self):
        self.command("prepare")
        self.calls.unlink()
        (self.home / "importing").touch()

    def test_round_trip_and_idempotence(self):
        self.prepare()
        self.command("load")
        self.assertIn("load -i", self.calls.read_text())
        self.calls.unlink()
        self.command("load")
        self.assertNotIn("load -i", self.calls.read_text())

    def test_local_postgres_is_saved_without_registry_pull(self):
        self.command("prepare")
        images = json.loads((self.bundle / "images.json").read_text())
        database, = [i for i in images if i["ref"].startswith("postgres:cortex-")]
        calls = self.calls.read_text().splitlines()
        self.assertTrue(any(c.startswith("save ") and c.endswith(database["ref"]) for c in calls))
        self.assertFalse(any(c.startswith("pull ") and database["ref"] in c for c in calls))

    def test_custom_registry_postgres_is_still_pulled(self):
        with (self.home / "versions.env").open("a") as f:
            print("POSTGRES_IMAGE=postgres:16.16-trixie", file=f)
        self.command("prepare")
        self.assertIn("pull -q postgres:16.16-trixie", self.calls.read_text())

    def test_rebuilds_from_source_by_default(self):
        self.write_command("make", '#!/bin/sh\necho "$*" >> builds\n')
        self.env.pop("SKIP_BUILD")
        self.command("prepare")
        self.assertIn("build-deps", (self.home / "builds").read_text())

    @unittest.skipUnless(shutil.which("zstd"), "requires zstd")
    def test_zstd(self):
        self.env["BUNDLE_COMPRESSION"] = "zstd"
        self.prepare()
        first = json.loads((self.bundle / "images.json").read_text())[0]
        data = subprocess.check_output(["zstd", "-dc", self.bundle / first["file"]])
        self.assertEqual(data, b"data")
        self.command("load")

    def test_incomplete_or_corrupt_bundle_never_calls_docker(self):
        self.prepare()
        for file in [self.bundle / "checksums.sha256", self.bundle / "images.json",
                     self.bundle / "versions.env", next((self.bundle / "images").glob("*.tar"))]:
            with self.subTest(name=file.name):
                original = file.read_bytes()
                try:
                    file.unlink()
                    self.command("load", ok=False)
                    file.write_bytes(b"broken")
                    self.command("load", ok=False)
                    self.assertFalse(self.calls.exists())
                finally:
                    file.write_bytes(original)

    def test_unexpected_loaded_image_id_fails(self):
        self.prepare()
        self.env["IMAGE_ID"] = "sha256:wrong"
        self.assertIn("does not match", self.command("load", ok=False))

    def test_model_files_respect_destination_and_do_not_replace_existing_files(self):
        self.prepare()
        files = self.bundle / "models" / "tiny" / "files"
        files.mkdir(parents=True)
        (files / "weights").write_bytes(b"sample")
        with (self.bundle / "checksums.sha256").open("a") as f:
            print(hashlib.sha256(b"sample").hexdigest(), " models/tiny/files/weights", file=f)
        self.command("load")
        dest = self.home / "models" / "weights"
        self.assertEqual(dest.read_bytes(), b"sample")
        dest.write_bytes(b"preserve")
        self.command("load")
        self.assertEqual(dest.read_bytes(), b"preserve")


if __name__ == "__main__":
    unittest.main()

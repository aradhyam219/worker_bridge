"""Focused checks for the dependency image example."""
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "isolation"
SIX_HASH = "4721f391ed90541fddacab5acf947aa0d3dc7d27b2e1e8eda2be8970586c3274"
SIX_WHEEL = "six-1.17.0-py2.py3-none-any.whl"


def read(path):
    return Path(path).read_text(encoding="utf-8")


class DependencyImageExampleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dockerfile = read(EXAMPLE / "Dockerfile")
        cls.requirements = read(EXAMPLE / "requirements.txt")
        cls.example_test = read(EXAMPLE / "test_dependency.py")
        cls.doc = read(ROOT / "docs" / "ISOLATION.md")
        cls.workflow = read(ROOT / ".github" / "workflows" / "bridge.yml")
        isolation = read(ROOT / "worker_bridge" / "isolation.py")
        match = re.search(r"IMAGE = '([^']+)'", isolation)
        cls.default_image = match.group(1) if match else ""

    def test_base_defaults_to_current_isolation_image(self):
        self.assertTrue(self.default_image)
        self.assertIn(f"ARG BASE_IMAGE={self.default_image}", self.dockerfile)
        self.assertIn("FROM ${BASE_IMAGE}", self.dockerfile)
        self.assertIn("WORKDIR /workspace", self.dockerfile)
        self.assertNotIn("ENTRYPOINT", self.dockerfile)
        self.assertNotIn("BASE_IMAGE=sha256:", self.dockerfile)
        self.assertNotIn("BASE_IMAGE=sha256:", self.doc)

    def test_root_only_for_build_steps_then_nonroot_restored(self):
        self.assertEqual(self.dockerfile.count("USER root"), 1)
        root_at = self.dockerfile.index("USER root")
        install_at = self.dockerfile.index("python -m pip install")
        restored_at = self.dockerfile.index("USER 65532:65532")
        copied_at = self.dockerfile.rindex("COPY --chmod=0644")
        self.assertLess(root_at, install_at)
        self.assertLess(install_at, restored_at)
        self.assertLess(copied_at, restored_at)
        self.assertIn("chmod 0755 /opt/worker-bridge-example", self.dockerfile[copied_at:restored_at])
        self.assertEqual(self.dockerfile.count("USER 65532:65532"), 1)
        self.assertGreater(restored_at, root_at)
        for token in ("docker.sock", "--privileged"):
            self.assertNotIn(token, self.dockerfile)

    def test_copies_use_chmod_0644(self):
        self.assertIn("COPY --chmod=0644 requirements.txt", self.dockerfile)
        self.assertIn(f"COPY --chmod=0644 wheels/{SIX_WHEEL}", self.dockerfile)
        self.assertIn("COPY --chmod=0644 test_dependency.py", self.dockerfile)
        self.assertNotIn("chmod 644", self.dockerfile)

    def test_six_pin_uses_exact_hash_and_offline_wheel_install(self):
        self.assertIn("six==1.17.0", self.requirements)
        self.assertIn(f"--hash=sha256:{SIX_HASH}", self.requirements)
        self.assertEqual(len(SIX_HASH), 64)
        self.assertEqual(len(re.findall(r"[0-9a-f]{64}", self.requirements)), 1)
        self.assertIn("--require-hashes", self.dockerfile)
        self.assertIn("--only-binary=:all:", self.dockerfile)
        self.assertIn("--no-index", self.dockerfile)
        self.assertIn("--find-links=/opt/worker-bridge-example/wheels", self.dockerfile)
        self.assertIn(SIX_WHEEL, self.dockerfile)
        self.assertIn("python -m pip install", self.dockerfile)

    def test_example_test_imports_six_without_network(self):
        self.assertIn("import six", self.example_test)
        self.assertIn('"1.17.0"', self.example_test)
        self.assertIn("unittest.main()", self.example_test)
        for token in ("socket", "urllib", "requests", "http.client"):
            self.assertNotIn(token, self.example_test)

    def test_ci_builds_and_runs_example_offline_on_linux_after_build_isolation(self):
        workflow = self.workflow
        step_at = workflow.index("Test offline dependency image example")
        step = workflow[step_at:]
        build_isolation_at = workflow.index("python -m worker_bridge.cli build-isolation")
        download_at = step.index("python -m pip download")
        build_at = step.index("docker build --network=none")
        uid_at = step.index("os.geteuid() == 65532")
        run_at = step.index("/opt/worker-bridge-example/test_dependency.py")
        self.assertLess(build_isolation_at, step_at)
        self.assertLess(download_at, build_at)
        self.assertLess(build_at, uid_at)
        self.assertLess(uid_at, run_at)
        self.assertIn("if: runner.os == 'Linux'", step)
        self.assertIn("python -m tests.isolated_backend", workflow[:step_at])
        self.assertIn("python -m tests.isolated_project", workflow[:step_at])
        self.assertIn("$RUNNER_TEMP/worker-bridge-example", step)
        self.assertIn('--require-hashes', step)
        self.assertIn("-r examples/isolation/requirements.txt", step)
        self.assertIn('-d "$example_context/wheels"', step)
        self.assertIn(f"--build-arg BASE_IMAGE={self.default_image}", step)
        self.assertIn("docker run --rm --network=none", step)
        self.assertIn("assert os.geteuid() == 65532", step)
        self.assertNotIn("--user", step)

    def test_docs_describe_offline_staging_and_cli_flow(self):
        self.assertIn("worker-bridge build-isolation", self.doc)
        self.assertIn("python -m pip download --only-binary=:all: --require-hashes", self.doc)
        self.assertIn("-d examples/isolation/wheels", self.doc)
        self.assertIn("docker tag <image-id> worker-bridge-isolated:local-pinned", self.doc)
        self.assertIn("docker build --network=none", self.doc)
        self.assertIn("--build-arg BASE_IMAGE=", self.doc)
        self.assertNotIn("BASE_IMAGE=sha256:", self.doc)
        self.assertIn("worker-bridge policy execution", self.doc)
        self.assertIn("--mode isolated", self.doc)
        self.assertIn("--network none", self.doc)
        self.assertIn("65532", self.doc)
        self.assertIn("python -B -m unittest discover -s tests -p test_dependency.py", self.doc)


if __name__ == "__main__":
    unittest.main()

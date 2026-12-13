#!/usr/bin/env python3
"""Static checks for macOS code signing: every build is signed with the same self-signed Funnel Cloud Services
certificate (so the designated requirement and macOS TCC grants survive updates), with an ad-hoc fallback when the
signing secrets are absent (forks / pull requests), and the secrets never reach untrusted triggers."""
import os, re, subprocess, sys, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as handle:
        return handle.read()


class WorkflowSigning(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wf = read(".github", "workflows", "build-release.yml")
        start = cls.wf.index("  build-macos:")
        end = cls.wf.index("  build-windows:")
        cls.macos = cls.wf[start:end]

    def test_uses_both_secrets_only_in_the_macos_job(self):
        for name in ("MACOS_SIGN_P12_BASE64", "MACOS_SIGN_P12_PASSWORD"):
            self.assertIn("secrets." + name, self.macos)
            self.assertEqual(self.wf.count("secrets." + name), 1, name + " must be referenced exactly once")

    def test_secrets_are_not_inlined_in_run_scripts(self):
        for match in re.finditer(r"run: \|\n((?:          .*\n|\n)+)", self.macos):
            self.assertNotIn("secrets.", match.group(1))

    def test_no_untrusted_triggers(self):
        code = "\n".join(line for line in self.wf.splitlines() if not line.lstrip().startswith("#"))
        self.assertNotIn("pull_request", code)   # also covers pull_request_target

    def test_temporary_keychain_import_and_partition_list(self):
        for needle in ("security create-keychain", "security import", "-f pkcs12", "security set-key-partition-list",
                       "::add-mask::$MACOS_SIGN_P12_PASSWORD", "security find-identity -p codesigning"):
            self.assertIn(needle, self.macos)
        self.assertIn("B2O_SIGN_IDENTITY: $" + "{{ steps.sign.outputs.identity }}", self.macos)

    def test_ad_hoc_fallback_when_secrets_absent(self):
        self.assertRegex(self.macos, r'-z "\$\{MACOS_SIGN_P12_BASE64:-\}" \|\| -z "\$\{MACOS_SIGN_P12_PASSWORD:-\}"')
        self.assertIn("signed ad hoc", self.macos)
        self.assertIn('echo "identity=" >> "$GITHUB_OUTPUT"', self.macos)

    def test_keychain_is_deleted_even_on_failure(self):
        cleanup = self.macos[self.macos.index("Remove the signing keychain"):]
        self.assertIn("if: always()", cleanup)
        self.assertIn("security delete-keychain", cleanup)

    def test_ci_prints_and_checks_the_designated_requirement(self):
        self.assertIn("codesign -dr -", self.macos)
        self.assertIn("codesign --verify --deep --strict", self.macos)
        self.assertIn("certificate leaf = H", self.macos)

    def test_other_jobs_have_no_signing_secrets(self):
        self.assertNotIn("MACOS_SIGN", self.wf[self.wf.index("  build-windows:"):])


class BuildAppSigning(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = read("build_app.sh")
        cls.block = cls.text[cls.text.index("# Code signing."):cls.text.index("defaults write")]

    def test_identity_mode_uses_hardened_runtime_and_no_timestamp(self):
        self.assertIn("B2O_SIGN_IDENTITY", self.block)
        self.assertIn('codesign --force --options runtime --timestamp=none -s "$SIGN_IDENTITY"', self.block)
        self.assertIn("codesign --verify --deep --strict", self.block)
        self.assertIn("codesign -dr -", self.block)

    def test_nested_code_is_signed_before_the_bundle(self):
        order = [self.block.index(x) for x in ('sign_one "$STAGE/Contents/Resources/b2o-screencap"', 'sign_one "$STAGE/Contents/Resources/ffmpeg"',
                                                 "Contents/Resources/pylib", "Contents/Frameworks", 'sign_one "$STAGE" --deep')]
        self.assertEqual(order, sorted(order))

    def test_designated_requirement_pins_bundle_id_and_leaf_certificate(self):
        self.assertIn('designated => identifier \\"$BUNDLE_ID\\" and certificate leaf = H\\"$LEAF_SHA1\\"', self.block)
        self.assertIn('BUNDLE_ID="com.browser2onvif.app"', self.text)

    def test_identity_failures_are_fatal(self):
        self.assertIn('|| die "codesign failed for $target"', self.block)
        self.assertIn('|| die "codesign verification failed"', self.block)

    def test_ad_hoc_fallback_is_kept(self):
        self.assertIn('codesign --force --deep --sign - "$STAGE"', self.block)
        self.assertLess(self.block.index("else\n  # Sign the helper first"), self.block.index('codesign --force --deep --sign - "$STAGE"'))

    def test_scripts_parse(self):
        for name in ("build_app.sh", "build_dmg.sh"):
            self.assertEqual(subprocess.run(["bash", "-n", os.path.join(ROOT, name)]).returncode, 0, name)

    def test_no_certificate_material_in_the_repo(self):
        tracked = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True).stdout.split()
        self.assertEqual([f for f in tracked if f.endswith((".p12", ".pfx", ".pem", ".key"))], [])


class ReadmeNote(unittest.TestCase):
    def test_readme_mentions_consistent_certificate_and_roadmap(self):
        text = read("README.md")
        self.assertIn("consistent Funnel Cloud Services certificate", text)
        self.assertIn("Apple notarization is still on the [roadmap]", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)

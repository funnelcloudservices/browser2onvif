#!/usr/bin/env python3
"""Tests for the bare-metal Linux installer (install.sh) and its README documentation."""
import os
import shutil
import stat
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "install.sh")
README = os.path.join(ROOT, "README.md")

passed = 0
failed = 0


def ok(cond, msg):
    global passed, failed
    if cond:
        passed += 1
        print(f"PASS {msg}")
    else:
        failed += 1
        print(f"FAIL {msg}")


def section(name):
    print(f"\n== {name}")


def run_script(args, env=None):
    merged = os.environ.copy()
    if env:
        merged.update(env)
    return subprocess.run(
        ["bash", SCRIPT, *args],
        capture_output=True,
        text=True,
        env=merged,
        timeout=60,
    )


def read_text(path):
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


# ---------------------------------------------------------------- basic file & lint checks
section("Syntax, permissions & hygiene")
ok(os.path.isfile(SCRIPT), "install.sh exists at repo root")
ok(bool(os.stat(SCRIPT).st_mode & stat.S_IXUSR), "install.sh is executable")

src = read_text(SCRIPT)
ok(src.startswith("#!/usr/bin/env bash\n"), "install.sh uses #!/usr/bin/env bash shebang")
ok("set -euo pipefail" in src, "install.sh enables set -euo pipefail")
ok('main "$@"' in src.splitlines()[-3:], "install.sh wraps execution in main at EOF")

syntax = subprocess.run(["bash", "-n", SCRIPT], capture_output=True, text=True, timeout=15)
ok(syntax.returncode == 0, f"bash -n install.sh passes ({syntax.stderr.strip() or 'ok'})")

shellcheck = shutil.which("shellcheck")
if shellcheck:
    sc = subprocess.run([shellcheck, "-S", "warning", SCRIPT], capture_output=True, text=True, timeout=30)
    ok(sc.returncode == 0, f"shellcheck passes ({sc.stderr.strip() or sc.stdout.strip() or 'ok'})")
else:
    print("SKIP shellcheck not installed")

# Hygiene: no personal info, private LAN IPs, or secret leakage
ok("10.0.0." not in src, "install.sh contains no private 10.0.0.x addresses")
ok("192.168." not in src, "install.sh contains no hardcoded 192.168.x addresses")
ok("matt" not in src.lower(), "install.sh contains no personal name")
ok('cat "${DATA_DIR}/ui-token"' not in src, "install.sh never prints ui-token contents")

# ---------------------------------------------------------------- help & dry-run
section("--help and --dry-run")
res = run_script(["--help"])
ok(res.returncode == 0, "--help exits 0")
for flag in ("--ref", "--branch", "--port", "--host", "--user", "--no-service", "--dry-run", "--uninstall", "--purge"):
    ok(flag in res.stdout, f"--help documents {flag}")

if sys.platform.startswith("linux"):
    dry = run_script(["--dry-run"])
    ok(dry.returncode == 0, f"--dry-run exits 0 ({dry.stderr.strip() or 'ok'})")
    ok("DRY RUN" in dry.stdout, "--dry-run prints DRY RUN header")
    ok("/opt/browser2onvif" in dry.stdout, "--dry-run shows default install dir /opt/browser2onvif")
    ok("/var/lib/browser2onvif" in dry.stdout, "--dry-run shows default data dir /var/lib/browser2onvif")
    ok("0.0.0.0:8090" in dry.stdout, "--dry-run shows default 0.0.0.0:8090 bind")

    dry_un = run_script(["--uninstall", "--dry-run"])
    ok(dry_un.returncode == 0 and "preserved" in dry_un.stdout, "--uninstall --dry-run shows data preserved")

    dry_purge = run_script(["--uninstall", "--purge", "--dry-run"])
    ok(dry_purge.returncode == 0 and "WOULD BE REMOVED" in dry_purge.stdout, "--uninstall --purge --dry-run shows data removal")

# ---------------------------------------------------------------- systemd unit generation
section("systemd unit generation (--print-unit)")
if sys.platform.startswith("linux"):
    unit = run_script([
        "--print-unit",
        "--user", "camuser",
        "--port", "8095",
        "--host", "127.0.0.1",
        "--install-dir", "/srv/b2o",
        "--data-dir", "/srv/b2o-data",
        "--config-dir", "/srv/b2o-etc",
    ])
    ok(unit.returncode == 0, "--print-unit exits 0")
    u = unit.stdout
    ok("[Unit]" in u and "[Service]" in u and "[Install]" in u, "unit has [Unit], [Service], [Install]")
    ok("User=camuser" in u, "unit sets User=camuser")
    ok("WorkingDirectory=/srv/b2o/app" in u, "unit sets WorkingDirectory")
    ok("Environment=B2O_DOCKER=1" in u, "unit sets B2O_DOCKER=1 for LAN UI + persistent token")
    ok("Environment=B2O_DATA_DIR=/srv/b2o-data" in u, "unit sets B2O_DATA_DIR")
    ok("Environment=B2O_UI_HOST=127.0.0.1" in u, "unit sets B2O_UI_HOST")
    ok("Environment=B2O_UI_PORT=8095" in u, "unit sets B2O_UI_PORT")
    ok("EnvironmentFile=-/srv/b2o-etc/browser2onvif.env" in u, "unit loads optional EnvironmentFile")
    ok("ExecStart=/srv/b2o/venv/bin/python3 /srv/b2o/app/docker/entrypoint.py" in u, "unit ExecStart uses venv + entrypoint.py")
    ok("Restart=on-failure" in u, "unit sets Restart=on-failure")
    ok("NoNewPrivileges=true" in u, "unit sets NoNewPrivileges=true")
    ok("StandardOutput=journal" in u and "StandardError=journal" in u, "unit logs to journald")
    ok("WantedBy=multi-user.target" in u, "unit WantedBy=multi-user.target")

# ---------------------------------------------------------------- argument validation
section("Argument validation")
bad_cases = [
    (["--port", "0"], "rejects --port 0"),
    (["--port", "70000"], "rejects --port 70000"),
    (["--port", "abc"], "rejects non-numeric --port"),
    (["--user", "BAD USER"], "rejects invalid --user"),
    (["--ref", "../evil"], "rejects traversal --ref"),
    (["--purge"], "rejects --purge without --uninstall"),
    (["--install-dir", "/"], "rejects --install-dir /"),
    (["--unknown-flag"], "rejects unknown flag"),
]
for argv, label in bad_cases:
    r = run_script(argv)
    ok(r.returncode != 0, label)

# ---------------------------------------------------------------- OS & arch detection (mocked uname)
section("OS & architecture detection")
with tempfile.TemporaryDirectory(prefix="b2o-uname-") as fake_bin:
    uname_path = os.path.join(fake_bin, "uname")

    def test_uname(fake_s, fake_m, expect_ok, label):
        with open(uname_path, "w", encoding="utf-8") as handle:
            handle.write(
                f"#!/usr/bin/env bash\n"
                f'if [[ "$1" == "-s" ]]; then echo "{fake_s}"; '
                f'elif [[ "$1" == "-m" ]]; then echo "{fake_m}"; '
                f'else echo "{fake_s}"; fi\n'
            )
        os.chmod(uname_path, 0o755)
        r = run_script(["--dry-run"], env={"PATH": fake_bin + ":" + os.environ.get("PATH", "")})
        if expect_ok:
            ok(r.returncode == 0, label)
        else:
            ok(r.returncode != 0 and "ERROR:" in r.stderr, label)

    test_uname("Darwin", "arm64", False, "rejects macOS (Darwin) cleanly")
    test_uname("Linux", "x86_64", True, "accepts Linux x86_64 (amd64)")
    test_uname("Linux", "aarch64", True, "accepts Linux aarch64 (arm64)")
    test_uname("Linux", "armv7l", False, "rejects unsupported architecture armv7l")

# ---------------------------------------------------------------- distro package managers
section("Distro package manager support")
ok("apt-get" in src and "dnf" in src and "pacman" in src, "supports apt-get, dnf, and pacman")
ok("intel-media-va-driver" in src and "mesa-va-drivers" in src, "includes optional VA-API drivers")
ok("pulseaudio" in src, "includes optional PulseAudio support")
ok("pillow>=11.0,<14" in src, "matches Dockerfile Pillow version constraint")

# ---------------------------------------------------------------- offline local install / upgrade / uninstall
section("Temp-prefix install, idempotent upgrade, uninstall & purge")
if sys.platform.startswith("linux"):
    with tempfile.TemporaryDirectory(prefix="b2o-inst-") as tmp:
        opt_dir = os.path.join(tmp, "opt")
        data_dir = os.path.join(tmp, "data")
        etc_dir = os.path.join(tmp, "etc")

        # Pre-seed a stub venv pointing to system python3 + no-op pip so this test needs no network
        venv_bin = os.path.join(opt_dir, "venv", "bin")
        os.makedirs(venv_bin, exist_ok=True)
        os.symlink(sys.executable, os.path.join(venv_bin, "python3"))
        stub_pip = os.path.join(venv_bin, "pip")
        with open(stub_pip, "w", encoding="utf-8") as handle:
            handle.write("#!/usr/bin/env bash\nexit 0\n")
        os.chmod(stub_pip, 0o755)

        inst = run_script([
            "--source-dir", ROOT,
            "--install-dir", opt_dir,
            "--data-dir", data_dir,
            "--config-dir", etc_dir,
            "--port", "18090",
            "--host", "127.0.0.1",
            "--no-service",
            "--skip-deps",
        ])
        ok(inst.returncode == 0, f"fresh install succeeds ({inst.stderr.strip() or 'ok'})")
        ok(os.path.isfile(os.path.join(opt_dir, "app", "ui_server.py")), "app/ui_server.py installed")
        ok(os.path.isfile(os.path.join(opt_dir, "app", "docker", "entrypoint.py")), "app/docker/entrypoint.py installed")
        ok(os.path.isfile(os.path.join(opt_dir, "app", "ui", "index.html")), "app/ui/index.html installed")
        ok(os.path.isfile(os.path.join(opt_dir, "bin", "browser2onvif")), "wrapper script installed")
        ok(os.path.isfile(os.path.join(etc_dir, "browser2onvif.env")), "env config file created")
        ok((os.stat(data_dir).st_mode & 0o777) == 0o700, "data dir has mode 0700")

        wrapper_chk = subprocess.run(["bash", "-n", os.path.join(opt_dir, "bin", "browser2onvif")],
                                     capture_output=True, text=True, timeout=15)
        ok(wrapper_chk.returncode == 0, "generated wrapper script passes bash -n")

        # Simulate user data and verify upgrade preserves it
        cam_file = os.path.join(data_dir, "cameras.json")
        with open(cam_file, "w", encoding="utf-8") as handle:
            handle.write('{"cameras": [{"id": "cam-1"}]}\n')

        upg = run_script([
            "--source-dir", ROOT,
            "--install-dir", opt_dir,
            "--data-dir", data_dir,
            "--config-dir", etc_dir,
            "--port", "18095",
            "--no-service",
            "--skip-deps",
        ])
        ok(upg.returncode == 0, "re-run upgrade succeeds")
        ok("cam-1" in read_text(cam_file), "upgrade preserves cameras.json")
        ok("B2O_UI_PORT=18095" in read_text(os.path.join(etc_dir, "browser2onvif.env")), "upgrade updates explicit --port")

        # Uninstall without --purge preserves data and config
        un = run_script([
            "--uninstall",
            "--install-dir", opt_dir,
            "--data-dir", data_dir,
            "--config-dir", etc_dir,
        ])
        ok(un.returncode == 0, "--uninstall succeeds")
        ok(not os.path.exists(opt_dir), "--uninstall removes install dir")
        ok(os.path.isfile(cam_file), "--uninstall preserves cameras.json")
        ok(os.path.isfile(os.path.join(etc_dir, "browser2onvif.env")), "--uninstall preserves config file")

        # Uninstall with --purge removes everything
        purge = run_script([
            "--uninstall", "--purge",
            "--install-dir", opt_dir,
            "--data-dir", data_dir,
            "--config-dir", etc_dir,
        ])
        ok(purge.returncode == 0, "--uninstall --purge succeeds")
        ok(not os.path.exists(data_dir), "--uninstall --purge removes data dir")
        ok(not os.path.exists(etc_dir), "--uninstall --purge removes config dir")

# ---------------------------------------------------------------- README documentation
section("README Bare-Metal Linux documentation")
readme = read_text(README)
ok("## Bare-Metal Linux" in readme, "README has Bare-Metal Linux section")
ok("raw.githubusercontent.com/funnelcloudservices/browser2onvif/main/install.sh" in readme, "README includes curl one-liner")
ok("--uninstall" in readme and "--purge" in readme, "README documents uninstall and purge")
ok("systemctl status browser2onvif" in readme and "journalctl -u browser2onvif" in readme, "README documents systemd commands")
ok("--dry-run" in readme, "README documents --dry-run preview")
ok("install.sh.sha256" in readme and "sha256sum -c install.sh.sha256" in readme, "README documents SHA-256 checksum verification")
ok("gh attestation verify install.sh -R funnelcloudservices/browser2onvif" in readme, "README documents gh attestation verify")

# ---------------------------------------------------------------- CI workflow & attestations
section("CI release workflow: install.sh checksum & GitHub attestations")
WF_PATH = os.path.join(ROOT, ".github", "workflows", "build-release.yml")
wf_raw = read_text(WF_PATH)
try:
    import yaml
    wf = yaml.safe_load(wf_raw)
except ImportError:
    wf = None

ok(isinstance(wf, dict) and "jobs" in wf, "build-release.yml is valid YAML")
if isinstance(wf, dict):
    test_steps = wf["jobs"]["test"]["steps"]
    ok(any("bash -n install.sh" in (s.get("run") or "") for s in test_steps), "test job runs bash -n install.sh")
    ok("tests/test_linux_installer.py" in (test_steps[-1].get("run") or ""), "test job runs tests/test_linux_installer.py")

    rel = wf["jobs"]["release"]
    ok(rel.get("needs") == ["test", "build-macos"], "release job preserves macOS-first needs")
    ok("refs/tags/v" in str(rel.get("if", "")), "release job runs on version tags only")
    rel_perms = rel.get("permissions") or {}
    ok(rel_perms.get("contents") == "write" and rel_perms.get("id-token") == "write" and rel_perms.get("attestations") == "write",
       "release job sets contents/id-token/attestations: write")
    rel_steps = rel.get("steps") or []
    ok(any((s.get("uses") or "").startswith("actions/checkout@") for s in rel_steps), "release job checks out repo for install.sh")
    ok(any("sha256sum install.sh > install.sh.sha256" in (s.get("run") or "") for s in rel_steps), "release job generates install.sh.sha256")
    rel_attest = [s for s in rel_steps if (s.get("uses") or "").startswith("actions/attest-build-provenance@")]
    ok(len(rel_attest) == 1, "release job uses actions/attest-build-provenance")
    if rel_attest:
        subj = str((rel_attest[0].get("with") or {}).get("subject-path", ""))
        ok("artifacts/*.dmg" in subj and "artifacts/install.sh" in subj, "release job attests both macOS .dmg and install.sh")

    rel_win = wf["jobs"]["release-windows"]
    ok("refs/tags/v" in str(rel_win.get("if", "")), "release-windows job runs on version tags only")
    win_perms = rel_win.get("permissions") or {}
    ok(win_perms.get("contents") == "write" and win_perms.get("id-token") == "write" and win_perms.get("attestations") == "write",
       "release-windows job sets contents/id-token/attestations: write")
    win_steps = rel_win.get("steps") or []
    win_attest = [s for s in win_steps if (s.get("uses") or "").startswith("actions/attest-build-provenance@")]
    ok(len(win_attest) == 1, "release-windows job uses actions/attest-build-provenance")
    if win_attest:
        wsubj = str((win_attest[0].get("with") or {}).get("subject-path", ""))
        ok("artifacts/*-Windows-Setup.exe" in wsubj, "release-windows job attests Windows Setup.exe")

print(f"\n{passed}/{passed + failed} passed")
sys.exit(0 if failed == 0 else 1)

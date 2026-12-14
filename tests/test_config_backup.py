#!/usr/bin/env python3
"""Configuration export / import / backups: export shape, secrets left out, import preview, merge vs replace,
address and port conflicts, invalid input, backup rotation and restore. Temp folders only: HOME and the data folder
point into a fresh temp dir before anything is imported, so the real cameras.json is never read or written."""
import copy, datetime, json, os, stat, sys, tempfile, threading, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="b2o-config-")
os.environ["HOME"] = TMP
os.environ["B2O_DATA_DIR"] = os.path.join(TMP, "data")
os.environ["B2O_UPDATE_CHECK"] = "0"
sys.path[:0] = [ROOT]
import app_core, config_backup as cb, ui_server, unifi  # noqa: E402

CONFIG = app_core.config_path()
assert os.path.realpath(CONFIG).startswith(os.path.realpath(TMP)), "refusing to run outside a temp folder"
FOLDER = os.path.dirname(CONFIG)
A, B, C, D = ("aaaaaaaa-1111-4111-8111-111111111111", "bbbbbbbb-2222-4222-8222-222222222222",
              "cccccccc-3333-4333-8333-333333333333", "dddddddd-4444-4444-8444-444444444444")
WEBHOOK = "https://ha.example.net/api/webhook/very-secret-id"


def slurp(path, mode="r"):
    with open(path, mode, **({} if "b" in mode else {"encoding": "utf-8"})) as handle:
        return handle.read()


def clean(entry, camera_id):
    return ui_server.Controller.clean_spec(entry, camera_id)


def cam(camera_id, name, **extra):
    body = dict({"name": name, "url": "https://example.com/" + name.lower()}, **extra)
    spec = clean(body, camera_id)
    if "assigned_ip" in extra:
        spec["assigned_ip"] = extra["assigned_ip"]
    return spec


def base_config():
    return {"cameras": [cam(A, "Scanner", headless=True, assigned_ip="10.0.0.50"),
                        cam(B, "AirNav", width=1920, height=1080, fps=15,
                            crop={"mode": "selector", "selector": "#map"}, actions=[{"type": "hide", "selector": ".ad"}])],
            "start_on_open": True, "open_at_login": True, "unifi_host": "https://192.168.1.1", "unifi_username": "viewer",
            "unifi_password_saved": True, "unifi_api_key_saved": True, "onvif_username": "nvr", "onvif_require_auth": True,
            "onvif_password_saved": True, "last_update_check": 123.0, "skipped_version": "1.2.3",
            "alerts": {"enabled": True, "webhook_url": WEBHOOK, "storm_count": 3, "storm_minutes": 30}}


def write_config(config):
    app_core.save_config(config)


def reset_folder():
    for name in os.listdir(FOLDER):
        if name.startswith("cameras."):
            os.unlink(os.path.join(FOLDER, name))


def at(day, second=0):
    return datetime.datetime(2026, 12, day, 10, 0, second)


class Export(unittest.TestCase):
    def test_shape(self):
        doc = cb.export_config(base_config(), False, "1.4.0", now=datetime.datetime(2026, 12, 13, 22, 30, tzinfo=datetime.timezone.utc))
        self.assertEqual((doc["format"], doc["schema_version"], doc["app_version"], doc["exported_at"], doc["includes_secrets"]),
                         ("browser2onvif-config", 1, "1.4.0", "2026-12-13T22:30:00Z", False))
        self.assertEqual([c["id"] for c in doc["cameras"]], [A, B])
        self.assertEqual(doc["cameras"][0]["assigned_ip"], "10.0.0.50")
        self.assertEqual(doc["cameras"][1]["actions"], [{"type": "hide", "selector": ".ad"}])
        self.assertEqual(set(doc["settings"]), {"start_on_open", "unifi_host", "unifi_username", "alerts"})
        self.assertTrue(doc["not_included"])
        json.dumps(doc)

    def test_secrets_left_out_by_default(self):
        text = json.dumps(cb.export_config(base_config(), False, "x"))
        self.assertNotIn(WEBHOOK, text)
        self.assertNotIn("webhook_url", text)
        for key in ("_saved", "open_at_login", "onvif_", "last_update_check", "skipped_version"):
            self.assertNotIn('"' + key if not key.startswith("_") else key + '"', text)
        doc = cb.export_config(base_config(), True, "x")
        self.assertEqual(doc["settings"]["alerts"]["webhook_url"], WEBHOOK)
        self.assertTrue(doc["includes_secrets"])
        self.assertNotIn("unifi_password_saved", json.dumps(doc))

    def test_export_is_a_copy(self):
        config = base_config()
        doc = cb.export_config(config, False, "x")
        doc["cameras"][0]["name"] = "changed"
        self.assertEqual(config["cameras"][0]["name"], "Scanner")

    def test_controller_export_never_reads_keychain_items(self):
        ctl = ui_server.Controller()
        ctl.config = base_config()
        with mock.patch.object(unifi, "load_secret", side_effect=AssertionError("no secrets read")):
            data, filename = ctl.export_config(include_secrets=True)
        self.assertRegex(filename, r"^browser2onvif-config-\d{8}-\d{6}\.json$")
        doc = json.loads(data)
        self.assertEqual(doc["settings"]["alerts"]["webhook_url"], WEBHOOK)
        doc.pop("not_included")
        self.assertNotIn("password", json.dumps(doc).lower())
        self.assertNotIn("profiles", json.dumps(doc))

    def test_round_trip_changes_nothing(self):
        config = base_config()
        parsed = cb.read_import(json.loads(json.dumps(cb.export_config(config, False, "x"))), clean)
        self.assertEqual((parsed["skipped"], parsed["settings_skipped"]), ([], []))
        plan = cb.plan_import(config, parsed, "replace")
        self.assertEqual((plan["added"], plan["replaced"], plan["removed"], plan["settings_changed"]), ([], [], [], []))
        self.assertEqual(len(plan["unchanged"]), 2)
        self.assertEqual(plan["config"], config)    # the webhook stays: the file simply had none


class ReadImport(unittest.TestCase):
    def doc(self, cameras, settings=None, **extra):
        return dict({"format": cb.FORMAT, "schema_version": 1, "app_version": "1", "cameras": cameras, "settings": settings or {}}, **extra)

    def test_file_level_errors(self):
        for data, text in (([], "JSON object"), ({"format": "other"}, "not a Browser2ONVIF"), ({"foo": 1}, "no cameras"),
                           (self.doc([], schema_version=2), "newer"), (self.doc([], schema_version="1"), "schema_version"),
                           (self.doc([], schema_version=0), "schema_version"), (self.doc("x"), "must be a list"),
                           (self.doc([], settings="x"), "settings"), (self.doc([{}] * (cb.MAX_CAMERAS + 1)), "at most")):
            with self.assertRaises(ValueError, msg=str(data)[:60]) as ctx:
                cb.read_import(data, clean)
            self.assertIn(text, str(ctx.exception))

    def test_bad_entries_are_skipped_with_reasons(self):
        good = cam(A, "Good")
        entries = [good, "text", dict(good, id="not-an-id", name="BadId"), dict(good, name="Dup"),
                   {"id": C, "name": "NoUrl"}, {"id": D, "name": "Evil", "url": "javascript:alert(1)"},
                   {"id": B, "name": "BadCrop", "url": "https://x.example", "crop": {"mode": "rect", "x": 5}},
                   {"id": "eeeeeeee-5555-4555-8555-555555555555", "name": "BadStep", "url": "https://x.example", "actions": [{"type": "js"}]}]
        parsed = cb.read_import(self.doc(entries), clean)
        self.assertEqual([c["name"] for c in parsed["cameras"]], ["Good"])
        reasons = {s["name"]: s["reason"] for s in parsed["skipped"]}
        self.assertEqual(reasons["(no name)"], "not a camera entry")
        self.assertEqual(reasons["BadId"], "the id is not valid")
        self.assertIn("twice", reasons["Dup"])
        self.assertIn("required", reasons["NoUrl"])
        for name in ("Evil", "BadCrop", "BadStep"):
            self.assertTrue(reasons[name])
        self.assertEqual([s["index"] for s in parsed["skipped"]], [2, 3, 4, 5, 6, 7, 8])

    def test_ids_addresses_and_raw_files(self):
        parsed = cb.read_import({"cameras": [{"name": "NoId", "url": "https://x.example", "assigned_ip": "127.0.0.1"},
                                             dict(cam(A.upper(), "Upper"), assigned_ip="10.0.0.9")],
                                 "start_on_open": False, "open_at_login": True}, clean)
        self.assertEqual(parsed["source"], "backup")
        self.assertRegex(parsed["cameras"][0]["id"], cb._UUID.pattern)
        self.assertNotIn("assigned_ip", parsed["cameras"][0])
        self.assertEqual((parsed["cameras"][1]["id"], parsed["cameras"][1]["assigned_ip"]), (A, "10.0.0.9"))
        self.assertEqual(parsed["settings"], {"start_on_open": False})
        self.assertEqual(len(parsed["warnings"]), 2)

    def test_settings_are_validated_one_by_one(self):
        parsed = cb.read_import(self.doc([], {"start_on_open": "yes", "auto_check_updates": False, "unifi_host": "ftp://x",
                                              "update_feed_url": "http://insecure.example/feed", "unifi_username": "a\nb",
                                              "blueiris_host": "bi.local:81", "open_at_login": True, "unifi_password_saved": True,
                                              "alerts": {"enabled": True, "storm_count": 999, "webhook_url": "nope", "storm_minutes": 10}}), clean)
        self.assertEqual(parsed["settings"], {"auto_check_updates": False, "blueiris_host": "bi.local:81",
                                              "alerts": {"enabled": True, "storm_minutes": 10}})
        self.assertEqual(sorted(s["key"] for s in parsed["settings_skipped"]),
                         ["alerts.storm_count", "alerts.webhook_url", "start_on_open", "unifi_host", "unifi_username", "update_feed_url"])
        self.assertFalse(parsed["includes_secrets"])

    def test_screen_sources_are_skipped_in_docker(self):
        entry = {"id": C, "name": "Desk", "source_type": "display", "display_id": 1, "url": ""}
        with mock.patch("platform_compat.linux_runtime", lambda: True):
            parsed = cb.read_import(self.doc([entry]), clean)
        self.assertEqual(parsed["cameras"], [])
        self.assertIn("Docker", parsed["skipped"][0]["reason"])


class Plan(unittest.TestCase):
    def parsed(self, cameras, settings=None):
        return cb.read_import({"format": cb.FORMAT, "schema_version": 1, "cameras": cameras, "settings": settings or {}}, clean)

    def test_merge(self):
        current = base_config()
        before = copy.deepcopy(current)
        plan = cb.plan_import(current, self.parsed([dict(current["cameras"][1], fps=5), cam(C, "Radar")]), "merge")
        self.assertEqual(current, before)                        # preview changes nothing
        self.assertEqual([c["name"] for c in plan["added"]], ["Radar"])
        self.assertEqual([(c["name"], c["changes"]) for c in plan["replaced"]], [("AirNav", ["fps"])])
        self.assertEqual(plan["removed"], [])
        self.assertEqual([c["id"] for c in plan["config"]["cameras"]], [A, B, C])
        self.assertEqual(plan["config"]["cameras"][0], current["cameras"][0])

    def test_replace(self):
        current = base_config()
        plan = cb.plan_import(current, self.parsed([cam(C, "Radar"), dict(current["cameras"][1])]), "replace")
        self.assertEqual([c["name"] for c in plan["removed"]], ["Scanner"])
        self.assertEqual([c["id"] for c in plan["config"]["cameras"]], [C, B])
        self.assertEqual([c["name"] for c in plan["unchanged"]], ["AirNav"])
        for key in ("open_at_login", "unifi_password_saved", "onvif_require_auth", "last_update_check", "alerts"):
            self.assertEqual(plan["config"][key], current[key])  # never-exported settings stay
        with self.assertRaises(ValueError):
            cb.plan_import(current, self.parsed([]), "wipe")

    def test_pinned_address_is_kept_when_the_file_has_none(self):
        current = base_config()
        entry = dict(current["cameras"][0])
        entry.pop("assigned_ip")
        plan = cb.plan_import(current, self.parsed([entry]), "merge")
        self.assertEqual(plan["config"]["cameras"][0]["assigned_ip"], "10.0.0.50")
        self.assertEqual(plan["replaced"], [])

    def test_settings_diff_masks_the_webhook(self):
        current = base_config()
        plan = cb.plan_import(current, self.parsed([], {"start_on_open": False, "unifi_host": "https://192.168.1.2",
                                                        "alerts": {"webhook_url": "https://other.example/hook", "storm_count": 3}}), "merge")
        changes = {c["key"]: (c["old"], c["new"]) for c in plan["settings_changed"]}
        self.assertEqual(changes, {"start_on_open": (True, False), "unifi_host": ("https://192.168.1.1", "https://192.168.1.2"),
                                   "alerts.webhook_url": (cb.HIDDEN, cb.HIDDEN)})
        self.assertNotIn("other.example", json.dumps(cb.preview_view(plan)))
        self.assertEqual(plan["config"]["alerts"]["webhook_url"], "https://other.example/hook")

    def test_alerts_cannot_be_on_without_an_address(self):
        current = base_config()
        current.pop("alerts")
        plan = cb.plan_import(current, self.parsed([], {"alerts": {"enabled": True, "storm_count": 4}}), "merge")
        self.assertFalse(plan["config"]["alerts"]["enabled"])
        self.assertTrue(any("stay off" in w for w in plan["warnings"]))

    def test_address_conflict_keeps_the_existing_pin(self):
        current = base_config()
        plan = cb.plan_import(current, self.parsed([cam(C, "Radar", assigned_ip="10.0.0.50"), cam(D, "Map", assigned_ip="10.0.0.51")]), "merge")
        cams = {c["id"]: c for c in plan["config"]["cameras"]}
        self.assertEqual(cams[A]["assigned_ip"], "10.0.0.50")
        self.assertNotIn("assigned_ip", cams[C])
        self.assertEqual(cams[D]["assigned_ip"], "10.0.0.51")
        self.assertEqual([(c["type"], c["camera"], c["other"]) for c in plan["conflicts"]], [("address", "Radar", "Scanner")])
        self.assertIn("Nothing on the network is changed", plan["conflicts"][0]["message"])

    def test_address_conflict_inside_the_file(self):
        plan = cb.plan_import({"cameras": []}, self.parsed([cam(C, "One", assigned_ip="10.0.0.7"), cam(D, "Two", assigned_ip="10.0.0.7")]), "replace")
        self.assertEqual([c["camera"] for c in plan["conflicts"]], ["Two"])

    def test_docker_port_moves_are_reported(self):
        current = base_config()
        ports = lambda i: (8100 + i, 8600 + i)
        plan = cb.plan_import(current, self.parsed([dict(current["cameras"][1])]), "replace", ports)
        self.assertEqual([c["type"] for c in plan["conflicts"]], ["ports"])
        self.assertIn("ONVIF 8101 / RTSP 8601 to ONVIF 8100 / RTSP 8600", plan["conflicts"][0]["message"])
        self.assertEqual(cb.plan_import(current, self.parsed([cam(C, "New")]), "merge", ports)["conflicts"], [])

    def test_fingerprint(self):
        current = base_config()
        parsed = self.parsed([cam(C, "Radar")])
        one, two = cb.plan_import(current, parsed, "merge"), cb.plan_import(current, parsed, "merge")
        self.assertEqual(one["fingerprint"], two["fingerprint"])
        self.assertNotEqual(one["fingerprint"], cb.plan_import(current, parsed, "replace")["fingerprint"])
        changed = dict(current, start_on_open=False)
        self.assertNotEqual(one["fingerprint"], cb.plan_import(changed, parsed, "merge")["fingerprint"])


class Backups(unittest.TestCase):
    def setUp(self):
        reset_folder()

    def test_nothing_to_back_up(self):
        self.assertEqual(cb.write_backup(CONFIG), (None, False))

    def test_copy_mode_name_and_dedupe(self):
        write_config(base_config())
        name, created = cb.write_backup(CONFIG, now=at(13))
        self.assertEqual((name, created), ("cameras.backup-20261213-100000.json", True))
        path = os.path.join(FOLDER, name)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(slurp(path, "rb"), slurp(CONFIG, "rb"))
        self.assertEqual(cb.write_backup(CONFIG, now=at(14)), (name, False))    # identical: not copied twice
        write_config(dict(base_config(), start_on_open=False))
        self.assertEqual(cb.write_backup(CONFIG, now=at(13))[0], "cameras.backup-20261213-100000-2.json")

    def test_rotation_keeps_the_newest_ten(self):
        for i in range(13):
            write_config(dict(base_config(), marker=i))
            cb.write_backup(CONFIG, now=at(1 + i))
        names = sorted(n for n in os.listdir(FOLDER) if n.startswith("cameras.backup-"))
        self.assertEqual(len(names), 10)
        self.assertEqual(names[0], "cameras.backup-20261204-100000.json")
        listed = cb.list_backups(FOLDER)
        self.assertEqual(listed[0]["name"], "cameras.backup-20261213-100000.json")
        self.assertEqual((listed[0]["created"], listed[0]["cameras"], listed[0]["camera_names"]), ("2026-12-13 10:00:00", 2, ["Scanner", "AirNav"]))
        open(os.path.join(FOLDER, "cameras.json.bak"), "w").close()               # other files are never rotated away
        cb.rotate(FOLDER, 2)
        self.assertTrue(os.path.exists(os.path.join(FOLDER, "cameras.json.bak")))
        self.assertEqual(len(cb.list_backups(FOLDER)), 2)
        os.unlink(os.path.join(FOLDER, "cameras.json.bak"))

    def test_read_backup_rejects_paths_and_links(self):
        write_config(base_config())
        name, _ = cb.write_backup(CONFIG, now=at(13))
        self.assertEqual(cb.read_backup(FOLDER, name)["cameras"][0]["id"], A)
        for bad in ("../cameras.json", "cameras.json", "cameras.backup-1.json", "/etc/passwd", None):
            with self.assertRaises(ValueError):
                cb.read_backup(FOLDER, bad)
        link = os.path.join(FOLDER, "cameras.backup-20261201-000000.json")
        os.symlink(CONFIG, link)
        with self.assertRaises(ValueError):
            cb.read_backup(FOLDER, os.path.basename(link))
        self.assertNotIn(os.path.basename(link), [b["name"] for b in cb.list_backups(FOLDER)])
        os.unlink(link)
        with self.assertRaises(FileNotFoundError):
            cb.read_backup(FOLDER, "cameras.backup-20200101-000000.json")
        with open(os.path.join(FOLDER, "cameras.backup-20200101-000001.json"), "w") as f:
            f.write("{broken")
        self.assertEqual(cb.list_backups(FOLDER)[-1]["cameras"], None)


class FakeRuntime:
    def __init__(self, state="running"):
        self.state = state


class ControllerFlow(unittest.TestCase):
    def setUp(self):
        reset_folder()
        write_config(base_config())
        self.ctl = ui_server.Controller()
        self.ctl.config = app_core.load_config()
        self.ctl.log = lambda message: None
        self.ctl.background = lambda target, *args, name="": target(*args)    # run the restarts inline
        self.calls = []
        self.ctl.stop_many = lambda specs: self.calls.append(("stop", [s["id"] for s in specs]))
        self.ctl.start_many = lambda specs: self.calls.append(("start", [s["id"] for s in specs]))
        self.ctl.restart = lambda spec: self.calls.append(("restart", spec["id"]))

    def backups(self):
        return [b["name"] for b in cb.list_backups(FOLDER)]

    def test_user_saves_keep_rolling_backups_and_pinning_does_not(self):
        self.ctl.add_camera({"name": "Radar", "url": "https://radar.example"})
        self.assertEqual(len(self.backups()), 1)
        saved = json.loads(slurp(os.path.join(FOLDER, self.backups()[0])))
        self.assertEqual(len(saved["cameras"]), 2)            # the configuration as it was before the save
        self.assertTrue(self.ctl.pin_addresses({B: "10.0.0.77"}))     # automatic address pinning: no extra backup
        self.assertEqual(len(self.backups()), 1)
        for i in range(12):
            with mock.patch.object(cb, "backup_name", lambda now=None, i=i: f"cameras.backup-20261201-1000{i:02d}.json"):
                self.ctl.update_camera(A, dict(self.ctl.find(A), name=f"Scanner {i}"))
        self.assertEqual(len(self.backups()), 10)

    def test_preview_then_apply_merge(self):
        data = cb.export_config(self.ctl.config, False, "x")
        data["cameras"].append(cam(C, "Radar"))
        data["cameras"][1]["fps"] = 5                         # AirNav: a stream-only change
        data["cameras"][0]["url"] = "https://example.com/new"  # Scanner: a source change
        self.ctl.runtimes = {A: FakeRuntime(), B: FakeRuntime(), C: FakeRuntime("stopped")}
        preview = self.ctl.import_preview({"data": data})
        self.assertEqual((preview["mode"], [c["name"] for c in preview["added"]], sorted(preview["restart"])), ("merge", ["Radar"], ["AirNav", "Scanner"]))
        self.assertNotIn("config", preview)
        self.assertEqual(self.backups(), [])                  # preview writes nothing
        before = slurp(CONFIG, "rb")
        with self.assertRaises(RuntimeError):
            self.ctl.import_apply({"data": data})               # no confirmed preview
        with self.assertRaises(RuntimeError):
            self.ctl.import_apply({"data": data, "fingerprint": "0" * 32})
        result = self.ctl.import_apply({"data": data, "fingerprint": preview["fingerprint"]})
        self.assertEqual((result["added"], result["replaced"], result["removed"]), (1, 2, 0))
        self.assertEqual(slurp(os.path.join(FOLDER, result["backup"]), "rb"), before)
        on_disk = json.loads(slurp(CONFIG))
        self.assertEqual([c["id"] for c in on_disk["cameras"]], [A, B, C])
        self.assertEqual(on_disk["alerts"]["webhook_url"], WEBHOOK)   # secrets not in the file: kept
        self.assertEqual(on_disk["unifi_password_saved"], True)
        self.assertIn(("restart", B), self.calls)                     # same address and ports
        self.assertIn(("stop", [A]), self.calls)
        self.assertIn(("start", [A]), self.calls)
        self.assertNotIn(C, [c[1] for c in self.calls if c[0] == "restart"])

    def test_replace_stops_removed_running_cameras(self):
        self.ctl.runtimes = {A: FakeRuntime(), B: FakeRuntime("stopped")}
        data = cb.export_config({"cameras": [cam(C, "Radar")]}, False, "x")
        preview = self.ctl.import_preview({"data": data, "mode": "replace"})
        self.assertEqual((sorted(c["name"] for c in preview["removed"]), preview["stop"]), (["AirNav", "Scanner"], ["Scanner"]))
        result = self.ctl.import_apply({"data": data, "mode": "replace", "fingerprint": preview["fingerprint"]})
        self.assertEqual(result["stopping"], ["Scanner"])
        self.assertEqual(self.calls, [("stop", [A])])
        self.assertNotIn(A, self.ctl.runtimes)
        self.assertEqual([c["id"] for c in self.ctl.config["cameras"]], [C])

    def test_restore_a_backup(self):
        self.ctl.add_camera({"name": "Radar", "url": "https://radar.example"})
        name = self.backups()[0]
        preview = self.ctl.import_preview({"backup": name})
        self.assertEqual((preview["mode"], [c["name"] for c in preview["removed"]], preview["source"]), ("replace", ["Radar"], "backup"))
        self.ctl.import_apply({"backup": name, "fingerprint": preview["fingerprint"]})
        self.assertEqual([c["id"] for c in self.ctl.config["cameras"]], [A, B])
        self.assertEqual(len(self.backups()), 2)              # the state before the restore is a backup too
        with self.assertRaises(LookupError):
            self.ctl.import_preview({"backup": "cameras.backup-20000101-000000.json"})
        with self.assertRaises(ValueError):
            self.ctl.import_preview({"backup": "../../cameras.json"})

    def test_invalid_input(self):
        for body in ({}, {"data": "not json"}, {"data": []}, {"data": {"format": "x"}}):
            with self.assertRaises(ValueError):
                self.ctl.import_preview(body)
        self.assertEqual(self.backups(), [])

    def test_stale_preview_is_refused(self):
        data = cb.export_config({"cameras": [cam(C, "Radar")]}, False, "x")
        preview = self.ctl.import_preview({"data": data})
        self.ctl.config["cameras"].append(cam(D, "Sneaky"))
        with self.assertRaises(RuntimeError):
            self.ctl.import_apply({"data": data, "fingerprint": preview["fingerprint"]})


class Routes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import urllib.request, urllib.error
        from http.server import ThreadingHTTPServer
        cls.urllib = urllib
        reset_folder()
        write_config(base_config())
        cls.ctl = ui_server.Controller()
        cls.ctl.config = app_core.load_config()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), ui_server.Handler)
        cls.httpd.daemon_threads = True
        ui_server.Handler.controller, ui_server.Handler.token, ui_server.Handler.httpd = cls.ctl, "tok", cls.httpd
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.httpd.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def req(self, method, path, body=None, raw=False):
        r = self.urllib.request.Request(self.base + path, method=method, data=None if body is None else json.dumps(body).encode())
        r.add_header("X-Auth-Token", "tok")
        if body is not None:
            r.add_header("Content-Type", "application/json")
        try:
            with self.urllib.request.urlopen(r, timeout=5) as resp:
                data = resp.read()
                return resp.status, (data if raw else json.loads(data or b"null")), resp.headers
        except self.urllib.error.HTTPError as err:
            return err.code, json.loads(err.read() or b"null"), err.headers

    def test_export_preview_apply_backups(self):
        status, data, headers = self.req("GET", "/api/config/export", raw=True)
        self.assertEqual(status, 200)
        self.assertIn('attachment; filename="browser2onvif-config-', headers["Content-Disposition"])
        self.assertNotIn(WEBHOOK.encode(), data)
        self.assertIn(WEBHOOK.encode(), self.req("GET", "/api/config/export?secrets=1", raw=True)[1])
        doc = json.loads(data)
        doc["cameras"].append(cam(C, "Radar"))
        status, preview, _ = self.req("POST", "/api/config/import/preview", {"data": doc})
        self.assertEqual((status, len(preview["added"])), (200, 1))
        self.assertEqual(self.req("POST", "/api/config/import/apply", {"data": doc, "fingerprint": "x"})[0], 409)
        self.assertEqual(self.req("POST", "/api/config/import/preview", {"data": {"format": "nope"}})[0], 400)
        self.assertEqual(self.req("POST", "/api/config/import/preview", {"backup": "cameras.backup-20000101-000000.json"})[0], 404)
        status, result, _ = self.req("POST", "/api/config/import/apply", {"data": doc, "fingerprint": preview["fingerprint"]})
        self.assertEqual((status, result["added"]), (200, 1))
        status, listed, _ = self.req("GET", "/api/config/backups")
        self.assertEqual((status, listed["keep"], listed["backups"][0]["name"]), (200, 10, result["backup"]))


class Ui(unittest.TestCase):
    def test_settings_panel(self):
        html = slurp(os.path.join(ROOT, "ui", "index.html"))
        js = slurp(os.path.join(ROOT, "ui", "app.js"))
        for ident in ("cfgExport", "cfgImport", "cfgFile", "cfgBackups", "cfgPreview", "cfgApply", "cfgCancel", "cfgSecrets"):
            self.assertIn('id="%s"' % ident, html)
            self.assertIn("#" + ident, js)
        self.assertIn("Export configuration (.json)", html)
        self.assertNotIn('id="cfgSecrets" type="checkbox" checked', html)   # secrets off by default
        section = js[js.index("// ---------- configuration backup & restore"):js.index("function openExternal")]
        self.assertNotIn("innerHTML", section)
        self.assertIn("confirm(", section)

    def test_native_window_can_pick_a_file(self):
        source = slurp(os.path.join(ROOT, "macos_shell", "main.m"))
        self.assertIn("runOpenPanelWithParameters", source)


if __name__ == "__main__":
    unittest.main(verbosity=1)

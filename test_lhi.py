import unittest
from unittest.mock import patch
from types import SimpleNamespace
import json
import lhi


class InspectorTests(unittest.TestCase):
    def test_cpu(self):
        self.assertEqual(lhi.usage([0]*8, [30,0,10,40,20,0,0,0]), (40,20))

    def test_reset(self):
        with self.assertRaises(ValueError):
            lhi.usage([1]*8, [0]*8)

    def test_order(self):
        for states, expected in [(["UNKNOWN","WARN","CRIT"],"CRIT"),
                                 (["UNKNOWN","WARN"],"WARN"), (["OK","UNKNOWN"],"UNKNOWN")]:
            self.assertEqual(lhi.overall([dict(status=x) for x in states]), expected)

    def snapshot(self, path="/"):
        options = SimpleNamespace(smart=[], interval=0.1, lang="ru", no_systemd=True,
                                  path=[path], warn=80, crit=90)
        with patch("lhi.cpu", side_effect=[[0]*8, [0,0,0,100,0,0,0,0]]), \
             patch("lhi.memory", return_value=dict(MemAvailable=5,MemTotal=100,SwapTotal=0)), \
             patch("lhi.time.sleep"):
            return lhi.inspect(options)

    def test_ram(self):
        rows = {r["check"]:r["status"] for r in self.snapshot()["checks"]}
        self.assertEqual(rows["RAM"], "CRIT")
        self.assertEqual(rows["Swap"], "OK")

    def test_reserved_blocks(self):
        stat = SimpleNamespace(f_blocks=110, f_bfree=30, f_bavail=20,
                               f_frsize=4096, f_files=100, f_ffree=10)
        with patch("lhi.os.statvfs", return_value=stat):
            disk, inode = self.snapshot()["checks"][-2:]
            self.assertEqual(disk["status"], "WARN")
            self.assertEqual(inode["status"], "CRIT")

    def test_missing(self):
        self.assertEqual(self.snapshot("/proc/never-here")["checks"][-1]["status"], "UNKNOWN")

    def test_html(self):
        self.assertIn("&lt;script&gt;", lhi.render(self.snapshot("/<script>"), "html"))

    def test_json(self):
        data = self.snapshot()
        self.assertEqual(json.loads(lhi.render(data, "json")), data)

    def test_units(self):
        with patch("lhi.subprocess.run", return_value=SimpleNamespace(stdout=b"demo.service loaded failed failed Demo\n")):
            self.assertEqual(lhi.failed(), ["demo.service"])

class ExtendedTests(unittest.TestCase):
    def test_smart(self):
        for rc, health, expected in [(0,True,"OK"), (8,False,"CRIT"), (2,True,"UNKNOWN"),
                                     (0,False,"CRIT"), (64,True,"WARN"), (0,None,"UNKNOWN")]:
            result = SimpleNamespace(returncode=rc,stdout=json.dumps({"smart_status":{"passed":health}}))
            with patch("lhi.subprocess.run",return_value=result):
                self.assertEqual(lhi.smart("/dev/sda")[0],expected)

    def test_nfs(self):
        raw = """device host:/data mounted on /mail with fstype nfs4 statvers=1.1
 per-op statistics
 READ: 20 24 2 0 0 0 0 0
 WRITE: 10 11 0 0 0 0 0 0
device /dev/sda mounted on / with fstype ext4
device server:/files mounted on /mnt with fstype nfs statvers=1.0"""
        first, second = lhi.nfs_stats(raw)
        self.assertEqual((first["ops"], first["retries"], first["timeouts"]), (30,5,2))
        self.assertEqual(second["count"],0)

    def test_net_reset(self):
        with self.assertRaises(ValueError):
            lhi.net_delta([1,0,0,0],[0,0,0,0])

    def test_packets(self):
        self.assertEqual(lhi.net_delta([9,3,1,1],[9,4,3,1]), [0,1,2,0])

    def test_task_identity(self):
        start = ({"D":{"10":"1","11":"2"},"Z":{}},0)
        end = ({"D":{"10":"1","11":"3"},"Z":{"23":"4"}},0)
        with patch("lhi.process_states",side_effect=[start,end]):
            rows = {r["check"]:r for r in InspectorTests().snapshot()["checks"]}
            self.assertEqual(rows["Tasks D"]["value"],"1 · PID 10")
            self.assertEqual(rows["Tasks Z"]["status"],"OK")

    def test_no_smart_default(self):
        with patch("lhi.smart") as fn:
            InspectorTests().snapshot()
            fn.assert_not_called()

    def test_oom(self):
        original = lhi.Path.read_text
        def read(path, *args, **kwargs):
            if str(path) == "/proc/vmstat":
                return "oom_kill 4\n"
            return original(path,*args,**kwargs)
        with patch.object(lhi.Path,"read_text",read):
            row = next(x for x in InspectorTests().snapshot()["checks"] if x["check"]=="OOM kills")
            self.assertEqual(row["status"],"WARN")
            self.assertTrue(row["value"].startswith("4 "))


class LinuxTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = lhi.Path(tmp.name)

    def test_md(self):
        for state, missing, action, result in [
            ("active", 0, "idle", "OK"), ("active", 1, "recover", "CRIT"),
            ("active", 0, "resync", "WARN"), ("inactive", 0, "idle", "WARN")
        ]:
            for field, value in dict(array_state=state, level="raid1", degraded=missing,
                                     sync_action=action).items():
                (self.root / field).write_text(str(value))
            self.assertEqual(lhi.md_health(self.root)[0], result)

    def test_sensor(self):
        sensor = self.root / "temp1_input"
        sensor.write_text("77000")
        self.assertEqual(lhi.temperature(sensor)[0], "UNKNOWN")
        (self.root / "temp1_max").write_text("77000")
        self.assertEqual(lhi.temperature(sensor)[0], "WARN")
        (self.root / "temp1_crit").write_text("95000")
        sensor.write_text("95000")
        self.assertEqual(lhi.temperature(sensor)[0], "CRIT")

    def test_rpm(self):
        data = """vim x86_64 1
vim i586 2
vim x86_64 3
kernel-image-6.12 x86_64 1
kernel-image-6.12 x86_64 2"""
        self.assertEqual(lhi.duplicate_packages(data), ["vim.x86_64 (1, 3)"])

    def test_kernel(self):
        raw = "\n".join(json.dumps(dict(MESSAGE=m)) for m in
                        ["I/O error", "BTRFS error", "Out of memory", "EDAC", "unknown"])
        self.assertEqual(lhi.kernel_summary(raw),dict({"I/O":1,"FS":1,"OOM":1,"hardware":1,"other":1}))

    def test_fanotify(self):
        proc = self.root / "731"
        (proc / "fd").mkdir(parents=True)
        (proc / "comm").write_text("kesl")
        (proc / "fd/5").symlink_to("anon_inode:[fanotify]")
        (proc / "fd/6").symlink_to("anon_inode:inotify")
        self.assertEqual(lhi.fanotify(self.root), (["kesl PID 731 · fanotify=1"],0))

    def test_os_release(self):
        path = self.root / "os-release"
        for name in ("ALT Server 11", "Astra Linux 1.8"):
            path.write_text(f'PRETTY_NAME="{name}"\n')
            self.assertEqual(lhi.distro(path),name)

    def test_dashboard(self):
        import demo
        result = lhi.render(demo.demo(), "html")
        self.assertEqual(result.count("<article "),6)
        self.assertIn("width:93.12%",result)


class OfflineTests(unittest.TestCase):
    def test_io(self):
        rates = lhi.disk_rates([0]*7, [10,2048,100,10,4096,300,1600], 2)
        self.assertEqual(rates, dict(iops=10, read_mib_s=0.5, write_mib_s=1,
                                     await_ms=20, busy_pct=80))
        self.assertIsNone(lhi.disk_rates([0]*7,[0]*7,1)["await_ms"])

    def test_password_dates(self):
        for value, expected in [("Jan 01, 2001","CRIT"), ("2001-01-01","CRIT"),
                                ("never","OK"), ("password must be changed","CRIT")]:
            self.assertEqual(lhi.password_expiry("Password expires : " + value)[0],expected)

    def test_engines(self):
        for engine in ("podman","docker"):
            with patch("lhi.query",return_value="running|Up 2 hours (unhealthy)\nexited|Exited (1)"):
                self.assertEqual(lhi.containers(engine)[0],"WARN")
            with patch("lhi.query",return_value="running|Up 2 hours (healthy)"):
                self.assertEqual(lhi.containers(engine)[0],"OK")

    def test_changes(self):
        old = dict(status="OK",value="40%",number=40)
        new = dict(status="WARN",value="87%",number=87)
        data = lhi.compare({"RAM":old,"stable":old,"gone":old},
                           {"RAM":new,"stable":old,"<b>":new},"ru")
        self.assertEqual(len(data["checks"]),3)
        html = lhi.render(data,"html")
        self.assertIn("Δ +47.00", html)
        self.assertIn("&lt;b&gt;", html)
        self.assertNotIn("stable",html)
        self.assertEqual(lhi.compare({},{},"en")["status"],"OK")

    def test_bad_json(self):
        with patch("lhi.Path.read_text", return_value='{"checks":[null]}'):
            with self.assertRaises(ValueError):
                lhi.read_snapshot("bad.json")

    def test_tls_thresholds(self):
        with patch("lhi.subprocess.run",return_value=SimpleNamespace(stdout=b"notAfter=stub")), \
             patch("lhi.time.time",return_value=1000000):
            for days,status in [(-1,"CRIT"),(7,"CRIT"),(30,"WARN"),(31,"OK")]:
                with patch("lhi.ssl.cert_time_to_seconds",return_value=1000000 + days*86400):
                    self.assertEqual(lhi.certificate(b"test")[0],status)

    def test_routes(self):
        args = SimpleNamespace(smart=[], interval=.1, lang="en", no_systemd=True, path=[],
                               warn=80,crit=90,network=True,dns=["localhost"],route=["127.0.0.1"])
        def response(cmd,*args):
            if "-j" in cmd:
                return '[{"ifname":"eth0","mtu":1500,"flags":["UP"],"operstate":"UP"}]'
            return "127.0.0.1 STREAM localhost" if cmd[0]=="getent" else "local 127.0.0.1 dev lo"
        with patch("lhi.query",side_effect=response):
            rows = {r["check"]:r for r in lhi.inspect(args)["checks"]}
        self.assertIn("1500",rows["MTU eth0"]["value"])
        self.assertEqual(rows["DNS localhost"]["status"],"OK")
        self.assertEqual(rows["Route 127.0.0.1"]["status"],"OK")

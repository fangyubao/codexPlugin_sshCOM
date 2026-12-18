import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
import workbench as w


class WorkbenchTests(unittest.TestCase):
    def test_samples(self):
        s = SimpleNamespace()
        with patch.object(w.time, "monotonic", side_effect=[10, 12]):
            self.assertNotIn("cpu", w.metrics(s, "ticks 100 20\nbytes 100 300"))
            data = w.metrics(s, "ticks 200 95\nbytes 200 500\nram 15.3\ndisk 32%\ntemp cpu 41700")
        self.assertEqual(data, {"cpu":25,"rx":50,"tx":100,"ram":15.3,"disk":32,"温度 · cpu":"41.7 °C"})

    def test_routing(self):
        for system in ("Darwin","Linux","Windows"):
            for page in ("monitor","hardware","environment"):
                s = SimpleNamespace(kind="ssh",connected=True,exec=Mock())
                outputs = [system] if system!="Windows" else ["","RDA-Windows"]
                s.exec.side_effect = [dict(stdout=line,exit_code=0) for line in outputs+["gcc /bin/gcc"]]
                result = w.inspect(s,page)
                self.assertEqual(result["system"],system)
                if page=="environment":
                    self.assertEqual(result["tools"]["gcc"],"/bin/gcc")
                    self.assertEqual(result["tools"]["make"],"")
                self.assertEqual(s.exec.call_args.args[0],w.command(system,page))

    def test_reject(self):
        with self.assertRaises(ValueError):
            w.command("Linux","unknown")
        with self.assertRaises(ValueError):
            w.inspect(SimpleNamespace(kind="serial"),"monitor")

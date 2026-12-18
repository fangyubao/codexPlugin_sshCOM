import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import folder_watch
import workspace_settings as ws
from mcp_transport import _tool_result


class LocalSFTP:
    def __init__(self, root):
        self.root=root

    def path(self,p):
        return self.root/p.lstrip("/")

    def normalize(self,p):
        return p

    def open(self,p,mode):
        return self.path(p).open(mode)

    def lstat(self,p):
        return self.path(p).lstat()

    def chmod(self,p,mode):
        self.path(p).chmod(mode)

    def posix_rename(self,p,q):
        self.path(p).replace(self.path(q))

    rename=posix_rename

    def remove(self,p):
        self.path(p).unlink()

    def listdir_attr(self,p):
        for f in self.path(p).iterdir():
            yield SimpleNamespace(filename=f.name,st_mode=f.stat().st_mode,st_size=f.stat().st_size,st_mtime=f.stat().st_mtime)

    def mkdir(self,p):
        self.path(p).mkdir()


class WorkspaceSettings(unittest.TestCase):
    def test_auto_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            local,remote=root/"local",root/"remote"
            local.mkdir()
            remote.mkdir()
            def cycle():
                return folder_watch.Pair(LocalSFTP(root),dict(local=str(local),remote="/remote"),
                                         root/"state.json",lambda:False,{}).run()
            x,y=local/"test",remote/"test"
            y.write_bytes(b"one")
            cycle()
            self.assertEqual(x.read_bytes(),b"one")
            x.write_bytes(b"two")
            cycle()
            self.assertEqual(y.read_bytes(),b"two")
            y.write_bytes(b"three")
            cycle()
            self.assertEqual(x.read_bytes(),b"three")
            x.write_bytes(b"four")
            y.write_bytes(b"five")
            self.assertEqual(cycle()["count"],1)
            self.assertEqual((x.read_bytes(),y.read_bytes()),(b"four",b"five"))
            x.unlink()
            self.assertEqual(cycle()["count"],1)
            self.assertFalse(x.exists())
            self.assertTrue(y.exists())

    def test_share(self):
        with tempfile.TemporaryDirectory() as tmp:
            local=Path(tmp).resolve()/"local"
            local.mkdir()
            (local/"子目录").mkdir()
            (local/"子目录"/"a").write_bytes(b"data")
            ftp=LocalSFTP(Path(tmp))
            ftp.mkdir("/remote")
            self.assertEqual(ws.sync(ftp,local,"/remote",True,False)["files"],1)
            self.assertFalse(ftp.path("/remote/子目录").exists())
            ws.sync(ftp,local,"/remote",True,True)
            self.assertEqual(ftp.path("/remote/子目录/a").read_bytes(),b"data")
            ftp.path("/remote/子目录/a").write_bytes(b"changed")
            ftp.path("/remote/b").write_bytes(b"second")
            self.assertEqual(ws.sync(ftp,local,"/remote",False,True)["skipped"],1)
            self.assertEqual((local/"子目录"/"a").read_bytes(),b"data")
            self.assertEqual((local/"b").read_bytes(),b"second")

    def test_private(self):
        result=_tool_result("remote_workspace_settings",{"variables":{"A":"private-value"}})
        self.assertNotIn("private-value",str(result["structuredContent"])+str(result["content"]))
        self.assertEqual(result["_meta"]["remote_settings"]["variables"]["A"],"private-value")

    def test_profiles(self):
        for osname,shell,profile in [("Linux","bash",".bashrc"),("Darwin","zsh",".zshrc"),("Windows","","EncodedCommand")]:
            s=SimpleNamespace(kind="ssh",connected=True,_bench_os=osname,exec=Mock(return_value={"stdout":shell,"exit_code":0}))
            args=dict(action="set",key="SDK_HOME",value="test-value ' $()",approved=True)
            ws.environment(s,args)
            self.assertIn(profile,s.exec.call_args.args[0])
            self.assertNotIn("test-value",s.exec.call_args.args[0])
            with self.assertRaises(ValueError):
                ws.environment(s,dict(args,key="bad key"))
            with self.assertRaises(ValueError):
                ws.environment(s,dict(args,approved=False))

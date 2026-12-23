import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import opl_session as opl
from opl_replay import Volume
from test_udpbd import Server
from virtual_exfat import CLUSTER, Node, entry


class OPLConfig(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        store=patch.object(opl,'STORE',self.root/'private'/'opl-config')
        store.start()
        self.addCleanup(store.stop)
        self.library=self.root/'library'
        (self.library/'DVD').mkdir(parents=True)
        self.iso=self.library/'DVD'/'Test.iso'
        self.iso.write_bytes(b'R'*512)

    def launch(self,source=None):
        session=opl.Session(source or self.library)
        self.addCleanup(session.library.lock.close)
        self.addCleanup(session.tmp.cleanup)
        server=Server(session.descriptor,'--virtual','--read-write',
                      '--opl-config-dump',str(session.library.work/'changes.bin'))
        self.addCleanup(server.close)
        return session,server

    def test_existing_cfg_global_and_isolation(self):
        (self.library/'CFG').mkdir()
        cfg=self.library/'CFG'/'SCUS_971.24.cfg'
        original=b'$Compatibility=0\r\n$VMC_0=TEST\r\n'
        cfg.write_bytes(original)
        (self.library/'VMC').mkdir()
        card=self.library/'VMC'/'TEST.bin'
        card.write_bytes(b'old card')
        (self.library/'OPL').mkdir()
        glo=self.library/'OPL'/'conf_opl.cfg'
        glo.write_bytes(b'language=0\n')
        s,server=self.launch()
        ext={Path(n).name:(p//512,z) for n,p,z in s.info['extents']}
        self.assertNotIn(card.name,ext)
        for name,old,new in [('scus_971.24.cfg',b'$Compatibility=0\r\n',b'$Compatibility=9\r\n'),
                             ('conf_opl.cfg',b'language=0\n',b'language=1\n')]:
            pos,length=ext[name]
            self.assertEqual(len(new),length)
            self.assertEqual(server.read(pos,1).rstrip(b'\0'),old)
            self.assertEqual(server.write(pos,new.ljust(512,b'\0')),0)
        pos,_=ext[self.iso.name]
        self.assertEqual(server.write(pos,b'T'*512),0)
        server.close()
        self.assertEqual(s.cleanup(),2)
        self.assertEqual(cfg.read_bytes(),original)
        self.assertEqual(glo.read_bytes(),b'language=0\n')
        self.assertEqual(card.read_bytes(),b'old card')
        self.assertEqual(self.iso.read_bytes(),b'R'*512)
        s,server=self.launch()
        for name,expected in [('scus_971.24.cfg',b'$Compatibility=9\r\n'),('conf_opl.cfg',b'language=1\n')]:
            pos=next(p//512 for n,p,z in s.info['extents'] if Path(n).name==name)
            self.assertEqual(server.read(pos,1).rstrip(b'\0'),expected)
        other=self.root/'other'
        other.mkdir()
        t,second=self.launch(other)
        self.assertNotEqual(t.library.path,s.library.path)
        self.assertFalse(any(n.endswith('.cfg') for n,_,_ in t.info['extents']))
        second.close(); t.cleanup()
        server.close(); s.cleanup()

    def test_new_cfg_and_no_vmc_assignment(self):
        s,server=self.launch()
        v=Volume(s.library.work)
        from io import BytesIO
        root=BytesIO()
        folder=next(c for name,di,c,*_ in v.entries(root,v.root) if name=='CFG' and di)
        data=b'$Compatibility=39\r\n$VMC_0=TEST\r\n$GSM=1\r\n'
        fake=Node(self.iso,'SCUS_971.24.cfg',False,self.iso.stat())
        fake.info=type('Stat',(),{'st_size':len(data),'st_mtime':1600000000})
        fake.cluster=2+(v.bound-v.heap)//CLUSTER
        fake.clusters=1
        self.assertEqual(server.write(v.offset(folder)//512,entry(fake,True).ljust(512,b'\0')),0)
        self.assertEqual(server.write(v.bound//512,data.ljust(512,b'\0')),0)
        server.close()
        self.assertEqual(s.cleanup(),1)
        self.assertEqual((s.library.config/'cfg'/'scus_971.24.cfg').read_bytes(),b'$Compatibility=39\r\n$GSM=1\r\n')
        self.assertFalse((self.library/'CFG').exists())

    def test_legacy_preferences(self):
        prefs=self.root/'prefs'
        opl.save_json(prefs,dict(folder=str(self.library),interface='127.0.0.1 — lo',vmc_enabled=True,vmc_libraries={'old':True}))
        self.assertEqual(opl.saved_launch(prefs),(self.library,'lo'))
        saved=opl.preferences(prefs,self.library,'127.0.0.1 — lo')
        self.assertNotIn('vmc_enabled',saved)
        self.assertNotIn('vmc_libraries',saved)

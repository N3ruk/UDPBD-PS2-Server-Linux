"""Common OPL config persistence for desktop and headless sessions."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import tempfile
from virtual_exfat import build_opl, Node, CLUSTER
from opl_replay import Volume, GAME, GLOBALS, MAX_CFG, clean

STORE = Path.home()/'.local/share/udpbd-ps2-server/opl-config'
SETTINGS = Path.home()/'.config/udpbd-ubuntu/carpetas.json'


def library_id(folder):
    root=Path(folder).resolve(strict=True)
    if not root.is_dir():
        raise ValueError('Biblioteca no disponible')
    info=root.stat()
    mount=root
    while not mount.is_mount() and mount.parent!=mount:
        mount=mount.parent
    device=None
    for link in Path('/dev/disk/by-uuid').glob('*'):
        try:
            if link.stat().st_rdev==info.st_dev:
                device=link.name
                break
        except OSError:
            continue
    key=[device or str(mount),str(root.relative_to(mount)),info.st_ino]
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()


def sync_dir(path):
    fd=os.open(path,os.O_DIRECTORY|os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic(path,data):
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    fd,tmp=tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(fd)
        os.replace(tmp,path)
        sync_dir(path.parent)
    finally:
        Path(tmp).unlink(missing_ok=True)


def save_json(path,value):
    atomic(path,(json.dumps(value,ensure_ascii=False,indent=2)+'\n').encode())


def read_preferences(path):
    if not path.exists():
        return {}
    values=json.loads(path.read_text())
    if not isinstance(values,dict):
        raise ValueError('Preferencias UDPBD no válidas')
    return values


def preferences(path,folder,interface):
    lib=library_id(folder)
    prefs=read_preferences(path)
    for name in ('vmc_libraries','vmc_enabled','persistent'):
        prefs.pop(name,None)
    prefs.update(folder=str(Path(folder).resolve()),interface=interface,library_id=lib)
    save_json(path,prefs)
    return prefs


def saved_launch(path=SETTINGS):
    pref=read_preferences(path)
    if not pref.get('folder') or not pref.get('interface'):
        raise ValueError('Configura primero la biblioteca y la red en el escritorio')
    folder=Path(pref['folder']).resolve(strict=True)
    interface=pref['interface'].rsplit(' — ',1)[-1]
    socket.if_nametoindex(interface)
    if pref.get('library_id',library_id(folder))!=library_id(folder):
        raise ValueError('La biblioteca ha cambiado. Confírmala en el escritorio.')
    return folder,interface


def private(path):
    path.mkdir(exist_ok=True,parents=True,mode=0o700)
    if path.is_symlink() or path.stat().st_uid!=os.getuid():
        raise ValueError('Directorio privado no seguro')
    path.chmod(0o700)
    sync_dir(path.parent)
    return path



class Library:
    def __init__(self,folder):
        self.folder=folder
        self.path=private(private(STORE)/library_id(folder))
        self.config=private(self.path/'config')
        self.work=self.path/'building'
        fd=os.open(self.path/'lock',os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
        self.lock=os.fdopen(fd,'r+b')
        try:
            fcntl.flock(self.lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            self.recover()
        except BaseException:
            self.lock.close()
            raise

    def recover(self):
        dump=self.work/'changes.bin'
        results=[]
        if dump.exists():
            with dump.open('rb') as f:
                results=list(Volume(self.work).changes(f))
            for key,data in results:
                section,name=key.split('/')
                atomic(private(self.config/section)/name,data)
        if self.work.exists():
            shutil.rmtree(self.work)
        return len(results)

    @staticmethod
    def read_node(node):
        fd=os.open(node.path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,'rb') as f:
            st=os.fstat(fd)
            if (st.st_dev,st.st_ino,st.st_size)!=(node.info.st_dev,node.info.st_ino,node.info.st_size):
                raise ValueError('El origen ha cambiado: '+node.name)
            return f.read(MAX_CFG+1)

    def prepare(self,descriptor,cancelled,progress,excluded):
        work=private(self.work)
        seed=private(work/'seed')
        originals={}

        def overlay(root,nodes):
            for section,dirname,accept in (
                    ('root',None,lambda n:n.lower() in GLOBALS),
                    ('cfg','CFG',GAME.fullmatch),
                    ('opl','OPL',lambda n:n.lower() in GLOBALS)):
                source=private(self.config/section)
                dest=private(seed/section)
                stored={p.name:p for p in source.iterdir() if accept(p.name) and not p.is_symlink() and p.is_file()}
                directory=root if not dirname else next((n for n in root.children if n.name.upper()==dirname),None)
                if directory is None and (section=='cfg' or stored):
                    directory=Node(root.path,dirname,True,root.info)
                    root.children.append(directory)
                    nodes.append(directory)
                if directory is None or not directory.directory:
                    continue
                targets={n.name.lower():n for n in directory.children if accept(n.name)}
                for name in sorted(set(stored)|set(targets)):
                    node=targets.get(name)
                    if node and node.directory:
                        continue
                    if name in stored:
                        with stored[name].open('rb') as f:
                            data=f.read(MAX_CFG+1)
                    elif node.info.st_size<=MAX_CFG:
                        data=self.read_node(node)
                    else:
                        continue
                    if len(data)>MAX_CFG:
                        continue
                    target=dest/name
                    atomic(target,clean(data))
                    if node is None:
                        node=Node(target,name,False,target.stat())
                        directory.children.append(node)
                        nodes.append(node)
                    node.path=target
                    node.info=target.stat()
                    originals[str(target)]=section+'/'+name

        info=build_opl(self.folder,descriptor,cancelled,progress,writable=True,prepare=overlay,excluded=excluded)
        with descriptor.open('rb') as f:
            f.seek(28)
            atomic(work/'metadata',f.read(info['metadata_bytes']))
        sources={}
        free=info['metadata_bytes']
        for path,pos,size in info['extents']:
            if path in originals:
                sources[originals[path]]=[pos,size]
            free=max(free,pos+((size+CLUSTER-1)//CLUSTER)*CLUSTER)
        save_json(work/'plan.json',dict(sources=sources,free=free))
        return info


class Session:
    def __init__(self,folder,cancelled=None,progress=None,runtime=None):
        self.tmp=tempfile.TemporaryDirectory(prefix='udpbd-session-',dir=runtime)
        self.descriptor=Path(self.tmp.name)/'unidad.udpv'
        self.library=None
        try:
            folder=Path(folder).resolve(strict=True)
            data=STORE.resolve().parent
            if self.descriptor.is_relative_to(folder) or folder.is_relative_to(data):
                raise ValueError('La carpeta no puede ser el almacén privado ni contener los temporales')
            exclude={data,Path.home()/'.local/state/udpbd-ubuntu',Path.home()/'.config/udpbd-ubuntu'}
            exclude.update(p for p in folder.iterdir() if p.name.casefold()=='vmc')
            self.library=Library(folder)
            self.info=self.library.prepare(self.descriptor,cancelled,progress,exclude)
        except BaseException:
            if self.library:
                self.library.lock.close()
            self.tmp.cleanup()
            raise

    def command(self,binary,interface,trace=None):
        args=[str(binary),'--read-write','--telemetry','--bind','0.0.0.0','--packet-delay-us','500',
              '--interface',interface,'--virtual','--opl-config-dump',str(self.library.work/'changes.bin')]
        if trace:
            args+=['--trace',str(trace)]
        return args+['--',str(self.descriptor)]

    def fds(self):
        return (self.library.lock.fileno(),)

    def cleanup(self):
        try:
            return self.library.recover()
        finally:
            self.library.lock.close()
            self.tmp.cleanup()

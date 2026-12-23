"""Extract only allowlisted OPL settings from an exFAT shutdown export."""
import json
import re
import struct
import zlib
from virtual_exfat import PARTITION, CLUSTER, SECTOR, checksum

MAX_CFG = 65536
GAME = re.compile(r'[A-Za-z0-9_-]{1,24}\.[A-Za-z0-9_.-]{1,24}\.cfg', re.I)
GLOBALS = frozenset('conf_opl.cfg conf_game.cfg conf_last.cfg conf_apps.cfg conf_network.cfg'.split())
SLOT = re.compile(rb'^\s*\$VMC_[01]\s*=',re.I)

def clean(data):
    return b''.join(line for line in data.splitlines(keepends=True) if not SLOT.match(line))


class Volume:
    """Read only initial metadata, private seeds and a complete shutdown export."""
    def __init__(self, path):
        self.path = path
        self.plan = json.loads((path/'plan.json').read_text())
        self.base = (path/'metadata').read_bytes()
        self.boot = PARTITION*SECTOR
        fat, _, heap, self.count, self.root = struct.unpack_from('<5I',self.base,self.boot+80)
        self.heap = self.boot+heap*SECTOR
        self.fat = self.boot+fat*SECTOR
        self.total = self.heap+self.count*CLUSTER
        self.bound = self.plan['free']
        self.by_cluster = {}
        self.seeds = {}
        for name,(pos,size) in self.plan['sources'].items():
            for i in range((size+CLUSTER-1)//CLUSTER):
                self.seeds[pos//CLUSTER+i]=(name,i*CLUSTER,size)

    def index(self, log):
        # Compact complete cluster overwrites; bound memory even for many tiny saves.
        while True:
            header = log.read(12)
            if not header:
                break
            if len(header)!=12:
                raise ValueError("Volcado OPL incompleto")
            magic, sector, size = struct.unpack('<III',header)
            pos = sector*SECTOR
            if magic!=0x31474643 or not 0<size<=512*SECTOR or size%SECTOR or pos+size>self.total:
                raise ValueError('Registro OPL no válido')
            payload = log.tell()
            block = log.read(size+4)
            if len(block)<size+4:
                raise ValueError("Volcado OPL incompleto")
            if zlib.adler32(block[:-4],zlib.adler32(header))!=struct.unpack('<I',block[-4:])[0]:
                raise ValueError('Volcado OPL dañado; no se sustituirán los ajustes')
            for cluster in range(pos//CLUSTER,(pos+size-1)//CLUSTER+1):
                begin = max(pos,cluster*CLUSTER)
                length = min(pos+size,(cluster+1)*CLUSTER)-begin
                records = self.by_cluster.setdefault(cluster, [])
                if length==CLUSTER:
                    records.clear()
                records.append((begin,length,payload+begin-pos))

    def read(self, log, pos, size):
        data = bytearray(size)
        if pos<len(self.base):
            part=self.base[pos:pos+size]
            data[:len(part)] = part
        for c in range(pos//CLUSTER,(pos+size-1)//CLUSTER+1):
            for start,n,where in self.by_cluster.get(c,()):
                lo,hi = max(start,pos),min(start+n,pos+size)
                if hi>lo:
                    log.seek(where+lo-start)
                    part=log.read(hi-lo)
                    if len(part)!=hi-lo:
                        raise ValueError('Lectura incompleta del diario')
                    data[lo-pos:hi-pos]=part
        return bytes(data)

    def offset(self, c):
        if not 2<=c<self.count+2:
            raise ValueError('Clúster fuera del volumen')
        return self.heap+(c-2)*CLUSTER

    def entries(self, log, first, length=0, contiguous=False):
        data=bytearray()
        seen=set()
        c=first
        while c<0xfffffff8:
            if c in seen or len(seen)>=128:
                raise ValueError('Directorio exFAT inválido o demasiado grande')
            seen.add(c)
            data+=self.read(log,self.offset(c),CLUSTER)
            if length and len(data)>=length:
                break
            c=c+1 if contiguous else struct.unpack('<I',self.read(log,self.fat+c*4,4))[0]
        i=0
        while i<len(data) and data[i]:
            if data[i]!=0x85:
                i+=32
                continue
            n=32*(1+data[i+1])
            entry=data[i:i+n]
            i+=n
            if (n<96 or len(entry)!=n or entry[32]!=0xc0 or
                    checksum(entry,16,(2,3))!=struct.unpack_from('<H',entry,2)[0]):
                raise ValueError('Entrada exFAT incompleta; diario conservado')
            raw=b''.join(entry[j+2:j+32] for j in range(64,n,32) if entry[j]==0xc1)
            name=raw[:2*entry[35]].decode('utf-16le')
            start,size=struct.unpack_from('<IQ',entry,52)
            valid=struct.unpack_from('<Q',entry,40)[0]
            yield name, bool(entry[4]&16), start, size, bool(entry[33]&2), valid

    def blocks(self, log, first, size, linear):
        current=first
        seen=set()
        for i in range((size+CLUSTER-1)//CLUSTER):
            pos=self.offset(current)
            if pos<len(self.base) or current in seen:
                raise ValueError('Ubicación de ajustes OPL no válida')
            seen.add(current)
            yield pos,min(CLUSTER,size-i*CLUSTER)
            if i+1<(size+CLUSTER-1)//CLUSTER:
                current=current+1 if linear else struct.unpack('<I',self.read(log,self.fat+current*4,4))[0]

    def changes(self, log):
        self.index(log)
        if not self.by_cluster:
            return
        seen=set()
        used=set()

        def collect(items, section, names):
            for name,directory,start,size,linear,valid in items:
                key=section+'/'+name.lower()
                if directory or not names(name) or not 0<=size<=MAX_CFG or valid!=size:
                    continue
                if key in seen or len(seen)>=4096:
                    raise ValueError('Ajustes OPL duplicados o demasiado numerosos')
                seen.add(key)
                blocks=list(self.blocks(log,start,size,linear))
                if not size:
                    if key in self.plan['sources']:
                        yield key,b''
                    continue
                result=bytearray()
                dirty=self.plan['sources'].get(key,[0,size])[1]!=size
                for pos,n in blocks:
                    cluster=pos//CLUSTER
                    if cluster in used:
                        raise ValueError('Clúster compartido entre ajustes OPL')
                    used.add(cluster)
                    original=self.seeds.get(cluster)
                    if pos<self.bound and (not original or original[0]!=key):
                        raise ValueError('OPL intenta leer ajustes de un origen ajeno')
                    dirty |= cluster in self.by_cluster
                    if original:
                        original_key,offset,total=original
                        with (self.path/'seed'/original_key).open('rb') as f:
                            f.seek(offset)
                            base=f.read(min(n,total-offset))
                        buf=bytearray(base.ljust(n,b'\0'))
                    else:
                        buf=bytearray(n)
                    for begin,length,source in self.by_cluster.get(cluster,()):
                        end=min(begin+length,pos+n)
                        if end>begin:
                            log.seek(source)
                            buf[begin-pos:end-pos]=log.read(end-begin)
                    result.extend(buf)
                if dirty or (blocks and all(pos>=self.bound for pos,_ in blocks)):
                    data=clean(bytes(result))
                    if not any(byte<32 and byte not in (9,10,13) for byte in data):
                        yield key,data

        root=list(self.entries(log,self.root))
        yield from collect(root,'root',lambda n:n.lower() in GLOBALS)
        for name,di,c,n,l,_ in root:
            if not di:
                continue
            if name.upper()=='CFG':
                yield from collect(self.entries(log,c,n,l),'cfg',GAME.fullmatch)
            elif name.upper()=='OPL':
                yield from collect(self.entries(log,c,n,l),'opl',lambda n:n.lower() in GLOBALS)

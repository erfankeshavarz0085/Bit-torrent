

import os, sys, time, socket, struct, hashlib, random, threading, argparse, urllib.parse, urllib.request

# ---------------- bencode ----------------

def bdec(b: bytes):
    i = 0
    def num():
        nonlocal i
        j = b.index(b'e', i)
        v = int(b[i+1:j]); i = j+1; return v
    def str_():
        nonlocal i
        j = b.index(b':', i); ln = int(b[i:j]); j += 1
        s = b[j:j+ln]; i = j+ln; return s
    def list_():
        nonlocal i
        i += 1; r = []
        while b[i:i+1] != b'e': r.append(val())
        i += 1; return r
    def dict_():
        nonlocal i
        i += 1; d = {}
        while b[i:i+1] != b'e':
            k = val(); v = val(); d[(k.decode() if isinstance(k, (bytes,bytearray)) else k)] = v
        i += 1; return d
    def val():
        nonlocal i
        c = b[i:i+1]
        if c == b'i': return num()
        if c == b'l': return list_()
        if c == b'd': return dict_()
        if c.isdigit(): return str_()
        raise ValueError('bad bencode')
    v = val(); return v

def benc(x):
    if isinstance(x, int): return b'i'+str(x).encode()+b'e'
    if isinstance(x, (bytes, bytearray)): return str(len(x)).encode()+b':'+bytes(x)
    if isinstance(x, str): return benc(x.encode())
    if isinstance(x, list): return b'l'+b''.join(benc(i) for i in x)+b'e'
    if isinstance(x, dict):
        items = sorted(((k.encode() if isinstance(k,str) else k), v) for k,v in x.items())
        return b'd'+b''.join(benc(k)+benc(v) for k,v in items)+b'e'
    raise TypeError('bad type')

# ---------------- metadata ----------------

class Meta:
    def __init__(self, path):
        raw = open(path,'rb').read(); m = bdec(raw)
        self.ann = m.get('announce'); self.annlist = sum((i if isinstance(i,list) else [i] for i in m.get('announce-list',[])), [])
        self.info = m['info']; self.info_b = benc(self.info); self.info_hash = hashlib.sha1(self.info_b).digest()
        self.piece_len = self.info['piece length']; pcs = self.info['pieces']
        self.pieces = (pcs.encode('latin1') if isinstance(pcs,str) else pcs)
        self.count = len(self.pieces)//20; self.hashes = [self.pieces[i*20:(i+1)*20] for i in range(self.count)]
        name = self.info.get('name'); self.name = name.decode() if isinstance(name,(bytes,bytearray)) else name
        if 'length' in self.info:
            self.single = True; self.total = self.info['length']; self.files = [(self.name, self.total)]
        else:
            self.single = False; self.files = []
            t = 0
            for f in self.info['files']:
                size = f['length']; p = [x.decode() if isinstance(x,(bytes,bytearray)) else x for x in f['path']]
                fp = os.path.join(*p); self.files.append((fp,size)); t += size
            self.total = t

# ---------------- storage ----------------

class Store:
    REQ = 16*1024
    def __init__(self, meta: Meta, outdir: str):
        self.m = meta; self.outdir = outdir; self.blk = meta.piece_len
        self.done = [False]*meta.count
        self.buf = [bytearray(self._len(i)) for i in range(meta.count)]
        self.got = [bytearray(self._len(i)) for i in range(meta.count)]  # 0/1 per byte
        self.req = [[0.0]*self._len(i) for i in range(meta.count)]
        self.lock = threading.Lock(); self.fin = threading.Event()
        self._prep()
    def _len(self,i):
        return self.blk if i < self.m.count-1 else self.m.total - self.blk*(self.m.count-1)
    def _prep(self):
        base = os.path.join(self.outdir, self.m.name)
        if self.m.single:
            os.makedirs(self.outdir, exist_ok=True)
            with open(base,'wb') as f: f.truncate(self.m.total)
        else:
            for p,sz in self.m.files:
                fp = os.path.join(base,p); os.makedirs(os.path.dirname(fp), exist_ok=True)
                with open(fp,'wb') as f: f.truncate(sz)
    def add(self, idx, off, data):
        with self.lock:
            if self.done[idx]: return 0
            end = min(off+len(data), len(self.buf[idx]))
            self.buf[idx][off:end] = data[:end-off]
            new = 0
            for k in range(off,end):
                if self.got[idx][k]==0: self.got[idx][k]=1; new+=1
                if self.req[idx][k]!=0.0: self.req[idx][k]=0.0
            if sum(self.got[idx]) >= len(self.buf[idx]):
                if hashlib.sha1(bytes(self.buf[idx])).digest()==self.m.hashes[idx]:
                    self._flush(idx); self.done[idx]=True; self.buf[idx]=bytearray(); self.got[idx]=bytearray(); self.req[idx]=[]
                    if all(self.done): self.fin.set()
                else:
                    # reset on hash fail
                    L = self._len(idx); self.buf[idx]=bytearray(L); self.got[idx]=bytearray(L); self.req[idx]=[0.0]*L
                    return 0
            return new
    def _flush(self, idx):
        start = idx*self.blk; data = bytes(self.buf[idx])
        if self.m.single:
            fp = os.path.join(self.outdir, self.m.name)
            with open(fp,'r+b') as f: f.seek(start); f.write(data)
        else:
            base = os.path.join(self.outdir, self.m.name)
            left = len(data); pos = 0; off = start
            for p,sz in self.m.files:
                if off >= sz: off -= sz; continue
                fp = os.path.join(base,p)
                take = min(left, sz-off)
                with open(fp,'r+b') as f: f.seek(off); f.write(data[pos:pos+take])
                left -= take; pos += take; off = 0
                if not left: break
    def want(self):
        with self.lock:
            for i in range(self.m.count):
                if self.done[i]: continue
                g = self.got[i]; r = self.req[i]
                for j in range(len(g)):
                    if g[j]==0 and r[j]==0.0:
                        take = min(Store.REQ, len(g)-j)
                        for k in range(j,j+take): r[k]=time.time()
                        return (i,j,take)
        return None
    def complete(self):
        with self.lock: return all(self.done)
    def have(self, idx):
        with self.lock: return 0 <= idx < self.m.count and self.done[idx]
    def read_piece(self, idx):
        L = self._len(idx); start = idx*self.blk
        if self.m.single:
            fp = os.path.join(self.outdir, self.m.name)
            with open(fp,'rb') as f: f.seek(start); return f.read(L)
        else:
            base = os.path.join(self.outdir, self.m.name); left=L; res=bytearray(); off=start
            for p,sz in self.m.files:
                if off>=sz: off-=sz; continue
                fp = os.path.join(base,p)
                with open(fp,'rb') as f:
                    f.seek(off); take=min(left, sz-off); res.extend(f.read(take))
                left-=take; off=0
                if not left: break
            return bytes(res)

# ---------------- trackers ----------------

def peer_id():
    return b'-MB0001-'+''.join(random.choice('0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ') for _ in range(12)).encode()

def _compact(peers: bytes):
    out=[]
    for i in range(0,len(peers),6):
        chunk = peers[i:i+6]
        if len(chunk)<6: break
        ip = socket.inet_ntoa(chunk[:4]); port = struct.unpack('!H', chunk[4:6])[0]
        if ip!='0.0.0.0': out.append((ip,port))
    return out

def http_peers(url, ih, pid, port, left):
    q = {
        'info_hash': ih,
        'peer_id': pid,
        'port': str(port).encode(),
        'uploaded': b'0', 'downloaded': b'0', 'left': str(left).encode(),
        'compact': b'1', 'event': b'started'
    }
    qs = '&'.join(f"{k}={urllib.parse.quote_from_bytes(v) if isinstance(v, (bytes,bytearray)) else urllib.parse.quote(str(v))}" for k,v in q.items())
    u = (url.decode() if isinstance(url, (bytes,bytearray)) else url)
    full = u + ('&' if '?' in u else '?') + qs
    try:
        r = urllib.request.urlopen(full, timeout=10).read(); d = bdec(r); p = d.get('peers', b'')
        return _compact(p if isinstance(p,(bytes,bytearray)) else b''.join(x for _ in p for x in [])) if isinstance(p,(bytes,bytearray)) else p
    except Exception:
        return []

def udp_peers(url, ih, pid, port, left):
    u = url.decode() if isinstance(url,(bytes,bytearray)) else url
    ph = urllib.parse.urlparse(u); host, prt = ph.hostname, ph.port or 80
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(5)
    try:
        tx = random.getrandbits(32); s.sendto(struct.pack('!QII', 0x41727101980, 0, tx), (host, prt))
        resp,_ = s.recvfrom(1024);
        if len(resp)<16: return []
        act,rx = struct.unpack('!II', resp[:8]);
        if act!=0 or rx!=tx: return []
        conn_id = struct.unpack('!Q', resp[8:16])[0]
        tx = random.getrandbits(32)
        pkt = struct.pack('!QII20s20sQQQIIIiH', conn_id, 1, tx, ih, pid, 0, left, 0, 2, 0, random.getrandbits(32), -1, port)
        s.sendto(pkt,(host,prt)); resp,_ = s.recvfrom(4096)
        if len(resp)<20: return []
        peer_bytes = resp[20:]
        return _compact(peer_bytes)
    except Exception:
        return []
    finally:
        s.close()

# ---------------- peer ----------------

CHOKE, UNCHOKE, INTERESTED, NOT_INTERESTED, HAVE, BITFIELD, REQUEST, PIECE, CANCEL = range(9)

class Peer(threading.Thread):
    def __init__(self, addr, ih, pid, store: Store, max_out=5):
        super().__init__(daemon=True); self.addr=addr; self.ih=ih; self.pid=pid; self.st=store
        self.s=None; self.choked=True; self.pending=set(); self.max_out=max_out
    def run(self):
        try:
            self.s = socket.socket(socket.AF_INET, socket.SOCK_STREAM); self.s.settimeout(10); self.s.connect(self.addr); self.s.settimeout(5)
            pstr=b'BitTorrent protocol'; hs = struct.pack('!B',len(pstr))+pstr+b'\x00'*8+self.ih+self.pid; self.s.sendall(hs)
            r = self._recv(68)
            if not r or r[28:48]!=self.ih: return
            self._send(struct.pack('!IB',1,INTERESTED))
            while not self.st.complete():
                h = self._recv(4)
                if not h: break
                ln = struct.unpack('!I',h)[0]
                if ln==0: continue
                p = self._recv(ln)
                if not p: break
                mid = p[0]
                if mid==UNCHOKE:
                    self.choked=False; threading.Thread(target=self._pump,daemon=True).start()
                elif mid==CHOKE:
                    self.choked=True
                elif mid==HAVE:
                    idx = struct.unpack('!I', p[1:5])[0]
                    # minimal: no rarest-first; just note
                elif mid==BITFIELD:
                    pass
                elif mid==PIECE:
                    idx = struct.unpack('!I', p[1:5])[0]; off = struct.unpack('!I', p[5:9])[0]
                    data = p[9:]; self.st.add(idx, off, data); self._unpend(idx,off,len(data))
        except Exception:
            pass
        finally:
            try:
                if self.s: self.s.close()
            except Exception: pass
    def _recv(self,n):
        d=b''
        try:
            while len(d)<n:
                c = self.s.recv(n-len(d))
                if not c: return None
                d+=c
        except socket.timeout:
            return None
        return d
    def _send(self, m):
        try: self.s.sendall(m)
        except Exception: pass
    def _pump(self):
        while not self.st.complete() and not self.choked:
            if len(self.pending)>=self.max_out: time.sleep(0.02); continue
            req = self.st.want()
            if not req: time.sleep(0.1); continue
            i,off,ln = req
            self.pending.add((i,off,ln))
            self._send(struct.pack('!IBIII',13,REQUEST,i,off,ln))
            time.sleep(0.01)
    def _unpend(self,i,off,ln):
        dead=[]
        for r in list(self.pending):
            if r[0]==i:
                ro,rl=r[1],r[2]
                if not (off+ln<=ro or off>=ro+rl): dead.append(r)
        for r in dead:
            try: self.pending.remove(r)
            except KeyError: pass

# ---------------- simple uploader ----------------

def serve(store: Store, ih, pid, port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(('',port)); s.listen(5)
        while True:
            c,a = s.accept()
            threading.Thread(target=_handle, args=(c,ih,pid,store), daemon=True).start()
    finally:
        s.close()

def _handle(c, ih, pid, store: Store):
    try:
        hs = _rx(c,68)
        if not hs or hs[28:48]!=ih: c.close(); return
        p=b'BitTorrent protocol'; c.sendall(struct.pack('!B',len(p))+p+b'\x00'*8+ih+pid)
        while True:
            h=_rx(c,4); 
            if not h: break
            ln=struct.unpack('!I',h)[0]
            if ln==0: continue
            pld=_rx(c,ln)
            if not pld: break
            mid=pld[0]
            if mid==INTERESTED:
                try: c.sendall(struct.pack('!IB',1,UNCHOKE))
                except Exception: pass
            elif mid==REQUEST:
                i=struct.unpack('!I', pld[1:5])[0]; off=struct.unpack('!I', pld[5:9])[0]; ln=struct.unpack('!I', pld[9:13])[0]
                if not store.have(i): continue
                data = store.read_piece(i)[off:off+ln]
                msg = struct.pack('!IBI', 9+len(data), PIECE, i)+struct.pack('!I',off)+data
                try: c.sendall(msg)
                except Exception: pass
    except Exception:
        pass
    finally:
        try: c.close()
        except Exception: pass

def _rx(s,n):
    d=b''
    try:
        while len(d)<n:
            c=s.recv(n-len(d))
            if not c: return None
            d+=c
    except socket.timeout:
        return None
    return d

# ---------------- engine ----------------

class TinyBT:
    def __init__(self, torrent, port=6881, outdir='downloads', max_peers=40):
        self.meta = Meta(torrent); self.port=port; self.outdir=outdir; self.pid=peer_id()
        self.store = Store(self.meta, outdir); self.max_peers=max_peers
        self.trackers = [x for x in ([self.meta.ann]+self.meta.annlist) if x]
        self.peers=[]
    def run(self):
        print(f"File: {self.meta.name}")
        print(f"Size: {self.meta.total} bytes")
        threading.Thread(target=serve, args=(self.store,self.meta.info_hash,self.pid,self.port), daemon=True).start()
        self._bootstrap()
        for ip,pt in self.peers[:self.max_peers]:
            Peer((ip,pt), self.meta.info_hash, self.pid, self.store).start()
        threading.Thread(target=self._refresh, daemon=True).start()
        threading.Thread(target=self._progress, daemon=True).start()
        self.store.fin.wait(); print('Download complete!')
    def _bootstrap(self):
        P=[]
        for t in self.trackers:
            ts = t.decode() if isinstance(t,(bytes,bytearray)) else t
            if ts.startswith('udp:'): P += udp_peers(ts, self.meta.info_hash, self.pid, self.port, self.meta.total) or []
            elif ts.startswith('http:') or ts.startswith('https:'):
                P += http_peers(ts, self.meta.info_hash, self.pid, self.port, self.meta.total) or []
        seen=set(); U=[]
        for p in P:
            if p not in seen: seen.add(p); U.append(p)
        self.peers = U; print(f"Peers found: {len(self.peers)}")
    def _refresh(self):
        while not self.store.complete():
            time.sleep(30); self._bootstrap()
    def _progress(self):
        while not self.store.fin.wait(5):
            got = sum(sum(x) for x in self.store.got if isinstance(x, bytearray))
            pct = (got / self.meta.total * 100) if self.meta.total else 0
            left = sum(1 for d in self.store.done if not d)
            print(f"Progress: {pct:.2f}% - {left} pieces remaining")

# ---------------- cli ----------------

def main():
    ap = argparse.ArgumentParser(description='mini bt client')
    ap.add_argument('torrent'); ap.add_argument('--port', type=int, default=6881)
    ap.add_argument('--outdir', default='downloads'); ap.add_argument('--max-peers', type=int, default=40)
    a = ap.parse_args()
    TinyBT(a.torrent, a.port, a.outdir, a.max_peers).run()

if __name__=='__main__':
    main()

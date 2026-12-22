"""Exact rectilinear/metal-polygon conductor connectivity, not LVS or PEX.

Only drawing conductors carry current. TEXT on drawing/label/pin purposes binds
at its actual point; pin polygons never manufacture a connection. Coordinates
stay in GDS database units (rational under magnification/arrays). No tolerance,
nearest-neighbour clustering, bounding-box fill, or global-name net merging.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
import struct

from analog_env import gds_exact_polygons as polygons

def _gds_records(data):
    """Reject truncated streams instead of scoring a parsed prefix as complete."""
    pos = 0
    if len(data) < 6 or data[2:4] != b"\x00\x02":
        raise ValueError("Missing GDS HEADER")
    while pos + 4 <= len(data):
        size, kind = struct.unpack(">HH", data[pos:pos+4])
        if size < 4 or size % 2 or pos + size > len(data):
            raise ValueError("Truncated or malformed GDS record")
        payload = data[pos+4:pos+size]
        pos += size
        yield kind, payload
        if kind == 0x0400:
            if any(data[pos:]):
                raise ValueError("Non-padding bytes after ENDLIB")
            return
    raise ValueError("Missing GDS ENDLIB")


LAYERS = {(64, 20): 'nwell', (64, 18): 'dnwell', (65, 20): 'diff',
          (65, 44): 'tap', (66, 20): 'poly', (66, 44): 'licon',
          (67, 20): 'li1', (67, 44): 'mcon', (68, 20): 'met1',
          (68, 44): 'via', (69, 20): 'met2', (69, 44): 'via2',
          (70, 20): 'met3', (70, 44): 'via3', (71, 20): 'met4',
          (71, 44): 'via4', (72, 20): 'met5', (79, 20): 'urpm',
          (86, 20): 'rpm', (95, 20): 'npc', (93, 44): 'nsdm',
          (94, 20): 'psdm'}
CONDUCTORS = ('diff', 'tap', 'poly', 'li1', 'met1', 'met2', 'met3', 'met4', 'met5')
for _layer, _name in ((65, 'diff'), (66, 'poly'), (67, 'li1'), (68, 'met1'),
                      (69, 'met2'), (70, 'met3'), (71, 'met4'), (72, 'met5')):
    LAYERS[(_layer, 13)] = _name + '_res'
# Official TEXT purpose table: diff.label is 65/6, tap.label is 65/5.
# Do not interchange these same-layer-number materials or invent tap.pin.
LABELS = {(n, dt): name for (n, drawing), name in LAYERS.items()
          if name in CONDUCTORS and name not in ('diff', 'tap')
          for dt in (drawing, 5, 16, 0, 23)}
LABELS.update({(65, dt): 'diff' for dt in (20, 6, 16, 23)})
LABELS.update({(65, dt): 'tap' for dt in (44, 5)})
STACK = (('li1', 'mcon', 'met1'), ('met1', 'via', 'met2'),
         ('met2', 'via2', 'met3'), ('met3', 'via3', 'met4'), ('met4', 'via4', 'met5'))
POWER = frozenset(('VDD', 'VPWR', 'AVDD'))
GROUND = frozenset(('VSS', 'VGND', 'GND', 'AVSS'))


def intersection(a, b):
    r = (max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3]))
    return r if r[0] < r[2] and r[1] < r[3] else None


def connected(a, b):
    """Positive area or shared positive-length edge; a point is not a wire."""
    dx, dy = min(a[2], b[2])-max(a[0], b[0]), min(a[3], b[3])-max(a[1], b[1])
    return dx >= 0 and dy >= 0 and (dx > 0 or dy > 0)


def intervals_union(items):
    out = []
    for lo, hi in sorted(items):
        if hi <= lo:
            continue
        if out and lo <= out[-1][1]:
            out[-1] = (out[-1][0], max(hi, out[-1][1]))
        else:
            out.append((lo, hi))
    return out


def union(boxes):
    """Canonical x sweep union. Redundant fracture coordinates disappear."""
    events = defaultdict(list)
    for b in set(map(tuple, boxes)):
        if len(b) != 4 or not b[0] < b[2] or not b[1] < b[3]:
            raise ValueError('Invalid positive-area rectangle')
        events[b[0]].append((1, b)); events[b[2]].append((-1, b))
    active, previous, out = set(), {}, []
    xs = sorted(events)
    for i, x in enumerate(xs[:-1]):
        for sign, b in events[x]:
            if sign == 1:
                active.add(b)
            else:
                active.remove(b)
        current = {}
        for y0, y1 in intervals_union((b[1], b[3]) for b in active):
            key = (y0, y1)
            if key in previous:
                index = previous[key]; old = out[index]
                out[index] = (old[0], y0, xs[i+1], y1)
            else:
                index = len(out); out.append((x, y0, xs[i+1], y1))
            current[key] = index
        previous = current
    return sorted(out)


def difference(a, b):
    out=[]
    index=SpatialIndex([(cut,None) for cut in union(b)])
    for source in union(a):
        pieces=[source]
        for cut,_ in sorted(index.query(source)):
            new=[]
            for p in pieces:
                q=intersection(p,cut)
                if q is None:
                    new.append(p);continue
                x0,y0,x1,y1=p;l,d,r,u=q
                new.extend(t for t in ((x0,y0,l,y1),(r,y0,x1,y1),(l,y0,r,d),(l,u,r,y1))
                           if t[0]<t[2] and t[1]<t[3])
            pieces=new
        out.extend(pieces)
    return union(out)


def area(boxes):
    return sum((b[2]-b[0])*(b[3]-b[1]) for b in boxes)


class DisjointSet:
    def __init__(self, n):
        self.parent = list(range(n))

    def root(self, i):
        while self.parent[i] != i:
            self.parent[i] = self.parent[self.parent[i]]; i = self.parent[i]
        return i

    def join(self, a, b):
        a, b = self.root(a), self.root(b)
        self.parent[max(a, b)] = min(a, b)


def components(boxes):
    boxes = union(boxes)
    ds = DisjointSet(len(boxes))
    index=SpatialIndex([(b,i) for i,b in enumerate(boxes)])
    for i,b in enumerate(boxes):
        for other,j in index.query(b):
            if j<i and connected(b,other):
                ds.join(i,j)
    groups = defaultdict(list)
    for i, b in enumerate(boxes):
        groups[ds.root(i)].append(b)
    return list(groups.values())


def _real(raw):
    if len(raw) != 8:
        raise ValueError('Malformed GDS real')
    return (-1 if raw[0] & 128 else 1) * Fraction(int.from_bytes(raw[1:], 'big'), 1 << 56) * Fraction(16) ** ((raw[0] & 127)-64)


def _polygon(points):
    if len(points) < 5 or points[0] != points[-1]:
        raise ValueError('Open/degenerate GDS boundary')
    edges = list(zip(points, points[1:]))
    # Even-odd scanline cancels retraced cutlines, retaining keyhole holes.
    # Proper crossings are not the weakly-simple contours accepted here.
    for i, (a, b) in enumerate(edges):
        if a[0] != b[0] and a[1] != b[1]:
            raise ValueError('Unsupported nonrectilinear boundary')
        for c, d in edges[:i]:
            if a[0] == b[0] and c[1] == d[1]:
                if min(c[0], d[0]) < a[0] < max(c[0], d[0]) and min(a[1], b[1]) < c[1] < max(a[1], b[1]):
                    raise ValueError('Properly crossing boundary')
            elif a[1] == b[1] and c[0] == d[0]:
                if min(a[0], b[0]) < c[0] < max(a[0], b[0]) and min(c[1], d[1]) < a[1] < max(c[1], d[1]):
                    raise ValueError('Properly crossing boundary')
    ys = sorted({p[1] for p in points})
    out = []
    for y0, y1 in zip(ys, ys[1:]):
        xs = sorted(a[0] for a,b in edges if a[0] == b[0] and min(a[1],b[1]) <= y0 < max(a[1],b[1]))
        if len(xs) % 2:
            raise ValueError('Unpaired boundary edges')
        out.extend((l,y0,r,y1) for l,r in zip(xs[::2],xs[1::2]) if l < r)
    if not out:
        return []
    return union(out)


def _path(e, scale=1):
    """Orthogonal GDS PATH: exact miter joins and type 0/2/4 end planes.

    Negative WIDTH is absolute in database units, unaffected by hierarchy MAG.
    Circular type 1 ends have no finite exact rectangle representation.
    """
    points = e['xy']; width = e.get('width', 0); kind = e.get('pathtype', 0)
    if kind not in (0, 2, 4) or not width or len(points) < 2:
        raise ValueError('Unsupported or malformed PATH width/end type')
    half = Fraction(abs(width), 2) / (scale if width < 0 else 1)
    begin = e.get('begin', 0) if kind == 4 else half if kind == 2 else 0
    end = e.get('end', 0) if kind == 4 else half if kind == 2 else 0
    segments = list(zip(points, points[1:])); boxes = []
    for i, ((x,y),(u,v)) in enumerate(segments):
        if (x == u) == (y == v):
            raise ValueError('Unsupported nonorthogonal/zero-length PATH segment')
        b = begin if i == 0 else 0; z = end if i == len(segments)-1 else 0
        sign = 1 if (u-x if y == v else v-y) > 0 else -1
        lo, hi = ((x-b*sign,u+z*sign) if y == v else (y-b*sign,v+z*sign))
        if sign*(hi-lo) <= 0:
            raise ValueError('PATH extension consumes terminal segment')
        boxes.append((min(lo,hi),y-half,max(lo,hi),y+half) if y == v
                     else (x-half,min(lo,hi),x+half,max(lo,hi)))
    for a,b,c in zip(points,points[1:],points[2:]):
        if a[0] == b[0] == c[0] or a[1] == b[1] == c[1]:
            if (b[0]-a[0])*(c[0]-b[0])+(b[1]-a[1])*(c[1]-b[1]) <= 0:
                raise ValueError('Unsupported reversing PATH')
        else:
            x,y=b; boxes.append((x-half,y-half,x+half,y+half))
    return union(boxes)


@dataclass
class Geometry:
    layers: dict
    labels: list
    unit_um: object = 1
    oblique: dict = field(default_factory=dict)


def read_gds(path, top_cell=None):
    """Exact weakly-simple Manhattan boundaries, orthogonal PATH and TEXT."""
    data = Path(path).read_bytes()
    cells, cell, element, unit = {}, None, None, None
    for kind, payload in _gds_records(data):
        if kind == 0x0305:
            if len(payload) != 16 or unit is not None:
                raise ValueError('Malformed/duplicate UNITS')
            unit = _real(payload[8:]) * 1000000
            if unit <= 0:
                raise ValueError('Invalid GDS units')
        elif kind == 0x0502:
            if cell is not None or element is not None:
                raise ValueError('Nested GDS structure')
            cell = {'boxes': defaultdict(list), 'labels': [], 'refs': [], 'paths': [], 'oblique': defaultdict(list), 'name': None}
        elif kind == 0x0606:
            name = payload.rstrip(b'\0').decode('ascii')
            if cell is None or cell['name'] is not None or name in cells:
                raise ValueError('Duplicate/orphan structure name')
            cell['name'] = name
            cells[name] = cell
        elif kind in (0x0800,0x0900,0x0A00,0x0B00,0x0C00,0x2D00):
            if cell is None or element is not None:
                raise ValueError('Nested/orphan element')
            element = {'kind':kind, 'dt':0, 'xy':[], 'mag':1, 'angle':0, 'flags':0}
        elif kind == 0x0700:
            if cell is None or cell['name'] is None or element is not None:
                raise ValueError('Unclosed or unnamed GDS structure/element')
            cell = None
        elif kind == 0x0400:
            if cell is not None or element is not None:
                raise ValueError('Unclosed GDS structure')
        elif element is not None:
            e = element
            if kind in (0x0D02,0x0E02,0x1602,0x2E02,0x1A01,0x2102):
                if len(payload) != 2:
                    raise ValueError('Malformed element integer')
                e[{0x0D02:'layer',0x0E02:'dt',0x1602:'dt',0x2E02:'dt',0x1A01:'flags',0x2102:'pathtype'}[kind]] = struct.unpack('>H',payload)[0]
            elif kind in (0x0F03,0x3003,0x3103):
                if len(payload) != 4:
                    raise ValueError('Malformed PATH integer')
                e[{0x0F03:'width',0x3003:'begin',0x3103:'end'}[kind]] = struct.unpack('>i',payload)[0]
            elif kind == 0x1003:
                if len(payload) % 8:
                    raise ValueError('Malformed XY')
                e['xy'] = list(struct.iter_unpack('>ii',payload))
            elif kind in (0x1206,0x1906):
                e['ref' if kind == 0x1206 else 'text'] = payload.rstrip(b'\0').decode('ascii')
            elif kind == 0x1302:
                if len(payload) != 4:
                    raise ValueError('Malformed COLROW')
                e['array'] = struct.unpack('>HH',payload)
            elif kind in (0x1B05,0x1C05):
                e['mag' if kind == 0x1B05 else 'angle'] = _real(payload)
            elif kind == 0x1100:
                layer = LAYERS.get((e.get('layer'),e['dt']))
                if e['kind'] == 0x0900 and layer:
                    cell['paths'].append((layer,e.copy()))
                if e['kind'] in (0x0800,0x2D00) and layer:
                    if any(a[0]!=b[0] and a[1]!=b[1] for a,b in zip(e['xy'],e['xy'][1:])):
                        if layer not in ('met1','met2','met3','met4','met5'):
                            raise ValueError('Unsupported nonrectilinear boundary on '+layer)
                        cell['oblique'][layer].extend(polygons.triangles(e['xy']))
                    else:
                        cell['boxes'][layer].extend(_polygon(e['xy']))
                elif e['kind'] == 0x0C00:
                    label_layer = LABELS.get((e.get('layer'),e['dt']))
                    if label_layer:
                        if len(e['xy']) != 1 or 'text' not in e:
                            raise ValueError('Malformed conductor TEXT')
                        cell['labels'].append((label_layer,*e['xy'][0],e['text']))
                elif e['kind'] in (0x0A00,0x0B00):
                    if (e['flags'] & 0x7fff or e['mag'] <= 0 or e['angle'] % 90
                            or len(e['xy']) != (3 if e['kind'] == 0x0B00 else 1) or 'ref' not in e
                            or (e['kind'] == 0x0B00 and (not e.get('array') or min(e['array']) < 1))):
                        raise ValueError('Unsupported or malformed GDS reference')
                    cell['refs'].append(e)
                element = None
    refs = {e['ref'] for c in cells.values() for e in c['refs']}
    roots = set(cells)-refs
    if unit is None or refs-set(cells):
        raise ValueError('Missing units or ambiguous/unresolved hierarchy')
    if top_cell is not None:
        if top_cell not in cells:
            raise ValueError('Missing units or ambiguous/unresolved hierarchy')
        selected_root = top_cell
    else:
        if len(roots) != 1:
            raise ValueError('Missing units or ambiguous/unresolved hierarchy')
        selected_root = next(iter(roots))
    memo = {}

    def flatten(name, ancestry=(), scale=1):
        if name in ancestry or len(ancestry) > 16:
            raise ValueError('Cyclic or unsupported deep hierarchy')
        if (name, scale) in memo:
            return memo[name, scale]
        c = cells[name]
        boxes = {k:list(v) for k,v in c['boxes'].items()}; labels = list(c['labels'])
        oblique = {k:list(v) for k,v in c['oblique'].items()}
        for layer, e in c['paths']:
            boxes.setdefault(layer, []).extend(_path(e, scale))
        for e in c['refs']:
            sub, texts, slants = flatten(e['ref'], ancestry+(name,), scale*e['mag'])
            ox, oy = e['xy'][0]; offsets = [(ox,oy)]
            if e['kind'] == 0x0B00:
                cols, rows = e['array']; cx,cy = e['xy'][1]; rx,ry = e['xy'][2]
                offsets = [(ox+Fraction(i*(cx-ox),cols)+Fraction(j*(rx-ox),rows),
                            oy+Fraction(i*(cy-oy),cols)+Fraction(j*(ry-oy),rows))
                           for i in range(cols) for j in range(rows)]

            def transform(x,y):
                if e['flags'] & 0x8000:
                    y = -y
                for _ in range(int(e['angle']//90) % 4):
                    x,y = -y,x
                return x*e['mag'], y*e['mag']
            for dx,dy in offsets:
                for k, items in sub.items():
                    dest = boxes.setdefault(k,[])
                    for x0,y0,x1,y1 in items:
                        a,b = transform(x0,y0); d,f = transform(x1,y1)
                        dest.append((min(a,d)+dx,min(b,f)+dy,max(a,d)+dx,max(b,f)+dy))
                for k, items in slants.items():
                    dest = oblique.setdefault(k, [])
                    for points in items:
                        transformed = [(a+dx,b+dy) for a,b in (transform(x,y) for x,y in points)]
                        if polygons.signed_area(transformed)<0:
                            transformed.reverse()
                        dest.append(transformed)
                for layer,x,y,text in texts:
                    x,y = transform(x,y); labels.append((layer,x+dx,y+dy,text))
        memo[name, scale] = boxes,labels,oblique
        return boxes,labels,oblique
    # Check unreachable cycles too, rather than accepting a partial library.
    for name in cells:
        flatten(name)
    boxes, labels, oblique = flatten(selected_root)
    def compact(v):
        return v.numerator if isinstance(v,Fraction) and v.denominator == 1 else v
    boxes={k:union(tuple(map(compact,b)) for b in v) for k,v in boxes.items()}
    labels=[(k,compact(x),compact(y),t) for k,x,y,t in labels]
    oblique={k:[[(compact(x),compact(y)) for x,y in p] for p in ps] for k,ps in oblique.items()}
    return Geometry(boxes, sorted(set(labels)), unit, oblique)


class SpatialIndex:
    """Exact AABB broad phase only; every candidate uses exact predicates."""
    def __init__(self, items):
        self.items = items if len(items)<=8 else None
        self.children = []
        self.box = (min((b[0] for b,v in items),default=0),min((b[1] for b,v in items),default=0),
                    max((b[2] for b,v in items),default=0),max((b[3] for b,v in items),default=0))
        if self.items is None:
            axis = 0 if self.box[2]-self.box[0]>=self.box[3]-self.box[1] else 1
            ordered=sorted(items,key=lambda item:item[0][axis]+item[0][axis+2]);mid=len(items)//2
            self.children=[SpatialIndex(ordered[:mid]),SpatialIndex(ordered[mid:])]

    def query(self, box):
        a=self.box;b=box
        if a[2]<b[0] or b[2]<a[0] or a[3]<b[1] or b[3]<a[1]:return
        if self.items is not None:
            for a,value in self.items:
                if a[2]>=b[0] and b[2]>=a[0] and a[3]>=b[1] and b[3]>=a[1]:
                    yield a,value
        else:
            for child in self.children:yield from child.query(box)


def _resolve_label_set(labels, default):
    if labels is None:
        return default
    if isinstance(labels, (str, bytes)):
        raise ValueError('Supply label override must be an iterable of label names, not a string')
    resolved = frozenset(str(name).strip().upper() for name in labels if str(name).strip())
    if not resolved:
        raise ValueError('Supply label override must contain at least one non-empty label')
    return resolved


class Connectivity:
    def __init__(self, geometry, *, power_labels=None, ground_labels=None):
        power_names = _resolve_label_set(power_labels, POWER)
        ground_names = _resolve_label_set(ground_labels, GROUND)
        if power_names & ground_names:
            raise ValueError('Overlapping power and ground label overrides')
        self.power_label_names = power_names
        self.ground_label_names = ground_names
        self.geometry = geometry
        self.layers = {k:union(v) for k,v in geometry.layers.items()}
        self.parts, self.nodes = {}, []
        for name in CONDUCTORS:
            bodies = self.layers.get(name+'_res', [])
            if name == 'poly':
                bodies = bodies + self.layers.get('rpm',[]) + self.layers.get('urpm',[])
            # Poly remains continuous across the gate. Only S/D is cut by poly.
            if name in ('diff','tap'):
                bodies = bodies + self.layers.get('poly',[])
            shape = difference(self.layers.get(name,[]), bodies)
            self.parts[name] = []
            for comp in components(shape):
                self.parts[name].append(len(self.nodes)); self.nodes.append((name,comp))
        # Union topology is computed on the actual polygons, not their bounds.
        # Triangulation seams disappear when local components are collapsed.
        self.node_polygons = defaultdict(list)
        for layer, shapes in geometry.oblique.items():
            if self.layers.get(layer+'_res'):
                raise ValueError('Oblique resistor subtraction is unsupported: '+layer)
            for shape in shapes:
                i=len(self.nodes);self.nodes.append((layer,[]))
                self.parts[layer].append(i);self.node_polygons[i].append(shape)
        local=DisjointSet(len(self.nodes))
        for layer in CONDUCTORS:
            items=[(b,(i,None)) for i in self.parts[layer] for b in self.nodes[i][1]]
            items += [(polygons.bounds(p),(i,p)) for i in self.parts[layer] for p in self.node_polygons[i]]
            index=SpatialIndex(items)
            for i in self.parts[layer]:
                for p in self.node_polygons[i]:
                    for b,(j,q) in index.query(polygons.bounds(p)):
                        if i!=j and polygons.overlap(p,q if q is not None else polygons.rectangle(b),edge=True):
                            local.join(i,j)
        grouped=defaultdict(list)
        for i in range(len(self.nodes)):grouped[local.root(i)].append(i)
        old,oldpoly=self.nodes,self.node_polygons
        self.nodes=[];self.node_polygons=defaultdict(list);self.parts={k:[] for k in CONDUCTORS}
        for ids in grouped.values():
            layer=old[ids[0]][0];i=len(self.nodes)
            self.nodes.append((layer,union(b for j in ids for b in old[j][1])))
            self.node_polygons[i]=[p for j in ids for p in oldpoly[j]]
            self.parts[layer].append(i)
        self.index={layer:SpatialIndex(
            [(b,(i,None)) for i in ids for b in self.nodes[i][1]]+
            [(polygons.bounds(p),(i,p)) for i in ids for p in self.node_polygons[i]])
            for layer,ids in self.parts.items()}
        self.ds = DisjointSet(len(self.nodes))
        self.interfaces, self.invalid_cuts = [], []
        self.contacted_taps = set()
        self.material_index = {k:SpatialIndex([(b,None) for b in boxes]) for k,boxes in self.layers.items()}
        for bot,cut,top in (('diff','licon','li1'),('tap','licon','li1'),('poly','licon','li1'),*STACK):
            counts = defaultdict(int)
            for c in components(self.layers.get(cut,[])):
                lower = self.hits(bot,c); upper = self.hits(top,c)
                if not lower or not upper:
                    continue
                if len(lower) != 1 or len(upper) != 1:
                    raise ValueError('Ambiguous cut spanning disconnected conductors: '+cut)
                a,b = lower[0],upper[0]
                self.ds.join(a,b); counts[(a,b)] += 1
                if bot == "tap":
                    self.contacted_taps.add(a)
            if cut != 'licon':
                self.interfaces.extend((cut,a,b,n) for (a,b),n in sorted(counts.items()))
        self.net_labels = defaultdict(set); self.unbound_labels = []
        for layer,x,y,text in geometry.labels:
            matches = [i for b,(i,p) in self.index[layer].query((x,y,x,y)) if p is None or polygons.contains(p,x,y)]
            roots = {self.ds.root(i) for i in matches}
            if len(roots) > 1:
                raise ValueError('Ambiguous TEXT landing on multiple nets')
            if roots:
                self.net_labels[roots.pop()].add(text.strip())
            else:
                self.unbound_labels.append((layer,text))
        self.power, self.ground = set(),set()
        for net,names in self.net_labels.items():
            upper = {n.upper() for n in names}
            if upper & self.power_label_names:
                self.power.add(net)
            if upper & self.ground_label_names:
                self.ground.add(net)
        if self.power & self.ground:
            raise ValueError('Conflicting power and ground labels on one connected net')

    def layer_hits(self, layer, boxes):
        index=self.material_index.get(layer)
        return sorted({b for a in boxes for b,_ in index.query(a) if intersection(a,b)}) if index else []

    def hits(self, layer, boxes):
        hits=set()
        for a in boxes:
            for b,(i,p) in self.index[layer].query(a):
                if intersection(a,b) and (p is None or polygons.overlap(polygons.rectangle(a),p)):
                    hits.add(i)
        return sorted(hits)

    def net(self, node):
        return self.ds.root(node)

    def named_net(self, name):
        ids = [net for net,names in self.net_labels.items() if name in names]
        if len(ids) != 1:
            raise ValueError('Policy net name is absent or physically disconnected: '+name)
        return ids[0]

"""Rational polygon predicates; no grid rounding or external geometry engine."""
from fractions import Fraction


def cross(a, b, c):
    return (b[0]-a[0])*(c[1]-a[1])-(b[1]-a[1])*(c[0]-a[0])


def signed_area(p):
    return sum(a[0]*b[1]-a[1]*b[0] for a,b in zip(p,p[1:]+p[:1]))


def clip(subject, convex):
    """Exact Sutherland-Hodgman intersection, CCW clipping contour."""
    out = list(subject)
    for a,b in zip(convex,convex[1:]+convex[:1]):
        old,out = out,[]
        if not old:
            break
        for p,q in zip(old,old[1:]+old[:1]):
            cp,cq = cross(a,b,p),cross(a,b,q)
            if cp >= 0:
                out.append(p)
            if (cp < 0) != (cq < 0):
                t = Fraction(cp,cp-cq)
                out.append((p[0]+t*(q[0]-p[0]),p[1]+t*(q[1]-p[1])))
    return out


def rectangle(b):
    x,y,u,v=b
    return [(x,y),(u,y),(u,v),(x,v)]


def bounds(p):
    return min(x for x,y in p),min(y for x,y in p),max(x for x,y in p),max(y for x,y in p)


def triangles(points):
    """Validate simple contours, then exact deterministic ear decomposition."""
    if len(points)<4 or points[0]!=points[-1]:
        raise ValueError('Open polygon')
    p=list(points[:-1])
    # Drop consecutive redundant points only.
    changed=True
    while changed and len(p)>3:
        changed=False
        for i in range(len(p)):
            a,b,c=p[i-1],p[i],p[(i+1)%len(p)]
            if cross(a,b,c)==0 and min(a[0],c[0])<=b[0]<=max(a[0],c[0]) and min(a[1],c[1])<=b[1]<=max(a[1],c[1]):
                p.pop(i);changed=True;break
    if len(set(p))!=len(p):
        raise ValueError('Unsupported oblique keyhole contour')
    for i,(a,b) in enumerate(zip(p,p[1:]+p[:1])):
        for j,(c,d) in enumerate(zip(p,p[1:]+p[:1])):
            if j<=i+1 or (i==0 and j==len(p)-1):continue
            if max(min(a[0],b[0]),min(c[0],d[0]))>min(max(a[0],b[0]),max(c[0],d[0])) or max(min(a[1],b[1]),min(c[1],d[1]))>min(max(a[1],b[1]),max(c[1],d[1])):continue
            if cross(a,b,c)*cross(a,b,d)<=0 and cross(c,d,a)*cross(c,d,b)<=0:
                raise ValueError('Intersecting oblique contour')
    if signed_area(p)==0:raise ValueError('Zero-area polygon')
    if signed_area(p)<0:p.reverse()
    out=[]
    while len(p)>3:
        for i,b in enumerate(p):
            a,c=p[i-1],p[(i+1)%len(p)]
            if cross(a,b,c)<=0:continue
            if any(cross(a,b,q)>=0 and cross(b,c,q)>=0 and cross(c,a,q)>=0 for q in p if q not in (a,b,c)):continue
            out.append([a,b,c]);p.pop(i);break
        else:raise ValueError('Undecomposable polygon')
    return out+[p]


def overlap(a,b, edge=False):
    """Positive-area intersection, optionally positive-length shared boundary."""
    p=clip(a,b)
    if p and signed_area(p)!=0:return True
    if edge and len(set(p))>1:return True
    return False


def contains(p,x,y):
    return all(cross(a,b,(x,y))>=0 for a,b in zip(p,p[1:]+p[:1]))

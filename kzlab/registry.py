"""Variant registry: name -> (family, generator, kwargs). Mirrors lab/build_lib.py exactly."""
import itertools
from . import strategies as S

VARIANTS = {}
for L, lv, b in itertools.product((2, 3, 5), (("swing",), ("swing", "asia", "pd")), ("none", "with")):
    VARIANTS[f"SWEEP_L{L}_{'sw' if len(lv)==1 else 'all'}_{b}"] = ("SWEEP", S.sweep, dict(L=L, levels=lv, bias=b))
for L, b in itertools.product((2, 3, 5), ("none", "with")):
    VARIANTS[f"BOSFVG_L{L}_{b}"] = ("BOSFVG", S.bos_fvg, dict(L=L, bias=b))
for b in ("ema", "both"):
    VARIANTS[f"EMAPB_{b}"] = ("EMAPB", S.ema_pb, dict(bias=b))
for n, b in itertools.product((6, 10), ("notagainst", "with")):
    VARIANTS[f"SQZ_n{n}_{b}"] = ("SQZ", S.squeeze, dict(nsq=n, bias=b))
VARIANTS["FADE_bb2"] = ("FADE", S.range_fade, {})
for b in ("none", "with"):
    VARIANTS[f"ORB_{b}"] = ("ORB", S.orb, dict(bias=b))


def generate(mk, name, iid, tf, rr):
    fam, fn, kw = VARIANTS[name]
    if fam == "ORB":
        out = fn(mk, iid, "M5", rr=rr, **kw)
    else:
        out = fn(mk, iid, tf, rr=rr, **kw)
    for t in out:
        t["strat"] = name; t["fam"] = fam
    return out

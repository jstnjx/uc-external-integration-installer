"""Validation, redaction and local management helpers."""
from __future__ import annotations

import io
import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import PurePosixPath


def build_profile(value):
    if not isinstance(value, dict) or set(value) - {"dockerfile","source_subdir","build_args","command","platform","mounts","force_source"}:
        raise ValueError("Unsupported build profile fields")
    out = {}
    for key in ("dockerfile","source_subdir"):
        path = value.get(key,"")
        if not isinstance(path,str) or len(path)>250 or "\\" in path or "\0" in path or PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts:
            raise ValueError("Build paths must be relative to the repository")
        if path:
            out[key] = path
    args = value.get("build_args",{})
    if not isinstance(args,dict) or len(args)>50 or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}",k) or not isinstance(v,str) or len(v)>4096 or "\0" in v for k,v in args.items()):
        raise ValueError("Invalid Docker build arguments")
    if any(re.search(r"token|secret|password|credential|api.?key",k,re.I) for k in args):
        raise ValueError("Do not put credentials in Docker build arguments")
    if args:
        out["build_args"]=args
    command = value.get("command",[])
    if not isinstance(command,list) or len(command)>64 or any(not isinstance(x,str) or not x or "\0" in x or len(x)>4096 for x in command):
        raise ValueError("Runtime command must be an argument array")
    if command:
        out["command"]=command
    platform = value.get("platform","")
    if platform not in ("","linux/amd64","linux/arm64","linux/arm/v7"):
        raise ValueError("Unsupported platform")
    if platform:
        out["platform"]=platform
    mounts = value.get("mounts",[])
    if not isinstance(mounts,list) or len(mounts)>32 or any(not isinstance(m,dict) or set(m)-{"name","target","read_only"} for m in mounts):
        raise ValueError("Invalid managed volume mappings")
    if mounts:
        out["mounts"]=mounts
    if value.get("force_source") or any(k in out for k in ("dockerfile","source_subdir","build_args","platform")):
        out["force_source"]=True
    return out


def update_controls(value):
    if not isinstance(value,dict) or set(value)-{"channel","ref","image","skip","postpone_until","suspended"}:
        raise ValueError("Invalid update controls")
    channel=value.get("channel","release")
    if channel not in ("release","branch","commit","image"):
        raise ValueError("Unsupported update channel")
    ref=value.get("ref","")
    if not isinstance(ref,str) or len(ref)>200 or ref.startswith("-") or any(c.isspace() for c in ref) or any(c in ref for c in ("..","@{","\\","~","^",":","?","*","[")):
        raise ValueError("Invalid Git ref")
    if channel=="branch" and not ref:
        raise ValueError("Branch name required")
    if channel=="commit" and not re.fullmatch(r"[a-fA-F0-9]{40}",ref):
        raise ValueError("Full Git commit SHA required")
    image=value.get("image","")
    if not isinstance(image,str) or len(image)>400 or (channel=="image" and not re.fullmatch(r"[a-z0-9][a-z0-9./:_-]*:[A-Za-z0-9_][A-Za-z0-9_.-]*",image)):
        raise ValueError("Specify a Docker repository and explicit tag")
    skip=value.get("skip",[])
    if not isinstance(skip,list) or len(skip)>100 or any(not isinstance(x,str) or not x or len(x)>200 for x in skip):
        raise ValueError("Invalid excluded versions")
    until=value.get("postpone_until","")
    if until:
        dt=datetime.fromisoformat(until.replace("Z","+00:00"))
        if dt.tzinfo is None:
            raise ValueError("Postponement must include a timezone")
        until=dt.astimezone(timezone.utc).isoformat()
    return {"channel":channel,"ref":ref,"image":image,"skip":list(dict.fromkeys(skip)),
            "postpone_until":until,"suspended":bool(value.get("suspended",False))}


def apply_exclusions(rec, result, now=None):
    controls=rec.get("update_controls") or {}
    reasons=[]
    if result.get("latest_version") in controls.get("skip",[]):
        reasons.append("Excluded release")
    until=controls.get("postpone_until")
    if until:
        try:
            if datetime.fromisoformat(until) > (now or datetime.now(timezone.utc)):
                reasons.append("Updates postponed")
        except ValueError:
            pass
    return {**result,"blocked":bool(reasons),"blocked_reason":"; ".join(reasons),"auto_blocked":bool(reasons or controls.get("suspended"))}


def presentation(value):
    if not isinstance(value,dict) or set(value)-{"label","icon","tags","group"}:
        raise ValueError("Invalid instance presentation")
    out={}
    for key,limit in (("label",120),("icon",24),("group",60)):
        v=value.get(key,"")
        if not isinstance(v,str) or len(v)>limit or any(ord(c)<32 for c in v):
            raise ValueError("Invalid "+key)
        out[key]=v.strip()
    tags=value.get("tags",[])
    if not isinstance(tags,list) or len(tags)>30 or any(not isinstance(t,str) or not t.strip() or len(t)>60 or any(ord(c)<32 for c in t) for t in tags):
        raise ValueError("Invalid tags")
    out["tags"]=list(dict.fromkeys(t.strip() for t in tags))
    return out


SECRET_KEY=re.compile(r"password|passwd|secret|credential|token|cookie|authorization|api.?key|(^|_)pin($|_)|private.?key|webhook",re.I)
SECRET_TEXT=re.compile(r"(?i)(\b(?:password|passwd|secret|token|api[_-]?key|authorization|cookie|pin|credential)[\w.-]*\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)")
URL_SECRET=re.compile(r"(https?://|wss?://)[^\s/@]+:[^\s/@]+@")
TOKEN_TEXT=re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,}|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)\b")


def scrub(value, secrets=()):
    if isinstance(value,dict):
        return {k:("[redacted]" if SECRET_KEY.search(str(k)) else scrub(v,secrets)) for k,v in value.items()}
    if isinstance(value,list):
        return [scrub(x,secrets) for x in value]
    if not isinstance(value,str):
        return value
    for secret in sorted(set(s for s in secrets if isinstance(s,str) and len(s)>=4),key=len,reverse=True):
        value=value.replace(secret,"[redacted]")
    value=URL_SECRET.sub(r"\1[redacted]@",value)
    value=re.sub(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9+/=_.-]+",r"\1 [redacted]",value)
    value=SECRET_TEXT.sub(r"\1[redacted]",value)
    return TOKEN_TEXT.sub("[redacted]",value)


def support_zip(sections,secrets=()):
    stream=io.BytesIO()
    with zipfile.ZipFile(stream,"w",compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("README.txt","Generated diagnostic bundle. Credentials and known environment values are redacted; review before sharing. Raw configuration files, environment values and setup payloads are excluded.\n")
        for name,value in sections.items():
            archive.writestr(name+".json",json.dumps(scrub(value,secrets),ensure_ascii=False,indent=2))
    return stream.getvalue()

def local_dependency_checks(root):
    """Check explicitly local dependencies; do not pretend to resolve packages."""
    from pathlib import Path
    root=Path(root).resolve()
    issues=[]
    files=list(root.glob("requirements*.txt"))[:20]
    seen=set()
    def check(origin,value):
        if value.startswith("file:"):
            value=value[5:]
        if not value or "://" in value or value.startswith("git+"):
            return
        target=(origin.parent/value).resolve()
        if not target.is_relative_to(root):
            issues.append(f"{origin.name}: local path {value} is outside build context")
        elif not target.exists():
            issues.append(f"{origin.name}: local path {value} does not exist in inspected checkout")
    while files and len(seen)<50:
        path=files.pop()
        if path in seen or not path.is_file() or not path.resolve().is_relative_to(root) or path.stat().st_size>256*1024:
            continue
        seen.add(path)
        for line in path.read_text(errors="replace").splitlines():
            line=line.split(" #",1)[0].strip()
            if line.startswith(("-r ","--requirement ")):
                value=line.split(None,1)[1]
                check(path,value)
                files.append(path.parent/value)
            else:
                value=re.sub(r"^(?:-e|--editable)\s+","",line)
                if value.startswith(("./","../","file:")):
                    check(path,value.split(";",1)[0].strip())
    package=root/"package.json"
    if package.is_file() and package.resolve().is_relative_to(root) and package.stat().st_size<=256*1024:
        try:
            data=json.loads(package.read_text())
            for key in ("dependencies","devDependencies","optionalDependencies"):
                for value in (data.get(key) or {}).values():
                    if isinstance(value,str) and value.startswith(("file:","link:")):
                        check(package,value.split(":",1)[1])
        except (ValueError,TypeError,AttributeError):
            issues.append("package.json could not be parsed")
    return list(dict.fromkeys(issues))[:50]
